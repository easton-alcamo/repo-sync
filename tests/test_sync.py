#!/usr/bin/env python3
"""End-to-end tests for sync.py using local bare repos in place of GitHub.

Run: python3 tests/test_sync.py
"""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
SYNC = HERE / "sync.py"
CUTOFF_TS = 1_800_000_000          # 2027-01-15; commits before this are "pre-go-live"
BEFORE, AFTER = CUTOFF_TS - 86400 * 30, CUTOFF_TS + 3600
ORG_ID = ("euisungkang", "euisungkang@gmail.com")
MIR_ID = ("easton-alcamo", "easton@alcamomarketing.com")

slack_posts = []


class Hook(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        slack_posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


def sh(*args, cwd=None, env=None, check=True):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run(args, cwd=cwd, env=e, capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(f"{args} failed:\n{r.stdout}\n{r.stderr}")
    return r.stdout.strip()


class World:
    def __init__(self, root):
        self.root = Path(root)
        self.n = 0

    def bare(self, name):
        p = self.root / f"{name}.git"
        sh("git", "init", "-q", "--bare", "-b", "main", str(p))
        return p

    def clone(self, bare, name):
        p = self.root / "wc" / name
        if p.exists():
            shutil.rmtree(p)
        sh("git", "clone", "-q", str(bare), str(p))
        return p

    def commit(self, wc, who, ts, msg=None, fname=None):
        self.n += 1
        fname = fname or f"f{self.n}.txt"
        (wc / fname).write_text(f"content {self.n}\n")
        sh("git", "add", "-A", cwd=wc)
        env = {"GIT_AUTHOR_NAME": who[0], "GIT_AUTHOR_EMAIL": who[1], "GIT_COMMITTER_NAME": who[0],
               "GIT_COMMITTER_EMAIL": who[1], "GIT_AUTHOR_DATE": f"{ts} -0600", "GIT_COMMITTER_DATE": f"{ts} -0600"}
        sh("git", "commit", "-q", "-m", msg or f"commit {self.n}", cwd=wc, env=env)
        return sh("git", "rev-parse", "HEAD", cwd=wc)


def tip(bare, branch):
    r = subprocess.run(["git", "-C", str(bare), "rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
                       capture_output=True, text=True)
    return r.stdout.strip() or None


def raw(bare, sha):
    return subprocess.run(["git", "-C", str(bare), "cat-file", "commit", sha], capture_output=True).stdout


def field(bare, sha, fmt):
    return sh("git", "-C", str(bare), "log", "-1", f"--format={fmt}", sha)


def run_sync(cfg_path, state, work, dry=False, webhook=None):
    cmd = [sys.executable, str(SYNC), "--config", str(cfg_path), "--state-dir", str(state), "--workdir", str(work)]
    if dry:
        cmd.append("--dry-run")
    env = dict(os.environ, SLACK_WEBHOOK_URL=webhook or "", DRY_RUN="false")
    r = subprocess.run(cmd, capture_output=True, text=True, env=env)
    return r.returncode, r.stdout + r.stderr


def main():
    srv = http.server.HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    webhook = f"http://127.0.0.1:{srv.server_port}/hook"
    results = []

    def check(name, cond, detail=""):
        results.append((name, bool(cond)))
        print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -- {detail}"))

    tmp = tempfile.mkdtemp()
    w = World(tmp)
    org, mirA, mirB = w.bare("org"), w.bare("mirA"), w.bare("mirB")

    # --- initial history: identical on all three ---
    o = w.clone(org, "o")
    w.commit(o, ("FarmerKiki", "kiki@x.com"), BEFORE - 500)
    w.commit(o, ORG_ID, BEFORE - 400)
    sh("git", "push", "-q", "origin", "main", cwd=o)
    for m in (mirA, mirB):
        sh("git", "push", "-q", str(m), "main", cwd=o)
    # org-only branch (pre-go-live)
    sh("git", "checkout", "-q", "-b", "canary", cwd=o)
    canary = w.commit(o, ("ethan-AM", "ethan@x.com"), BEFORE - 300)
    sh("git", "push", "-q", "origin", "canary", cwd=o)
    # mirror A ahead on main by 2 pre-go-live commits + mirror-only branch
    a = w.clone(mirA, "a")
    w.commit(a, MIR_ID, BEFORE - 200)
    a_ahead = w.commit(a, MIR_ID, BEFORE - 100)
    sh("git", "push", "-q", "origin", "main", cwd=a)
    sh("git", "checkout", "-q", "-b", "codex/fix", cwd=a)
    codex = w.commit(a, MIR_ID, BEFORE - 50)
    sh("git", "push", "-q", "origin", "codex/fix", cwd=a)

    cfg = {
        "rewrite_since": "2027-01-15T02:00:00+00:00",  # == CUTOFF_TS
        "identities": {"org": {"name": ORG_ID[0], "email": ORG_ID[1]},
                       "mirror": {"name": MIR_ID[0], "email": MIR_ID[1]}},
        "pairs": [{"org": "o/r", "mirror": "a/r", "org_url": str(org), "mirror_url": str(mirA)},
                  {"org": "o/r", "mirror": "b/r", "org_url": str(org), "mirror_url": str(mirB)}],
    }
    cfgp = Path(tmp) / "pairs.json"
    cfgp.write_text(json.dumps(cfg))
    state, work = Path(tmp) / "state", Path(tmp) / "work"

    # 0. dry run pushes nothing
    before = {r: {b: tip(r, b) for b in ("main", "canary", "codex/fix")} for r in (org, mirA, mirB)}
    rc, log = run_sync(cfgp, state, work, dry=True)
    after = {r: {b: tip(r, b) for b in ("main", "canary", "codex/fix")} for r in (org, mirA, mirB)}
    check("dry run exits 0 and changes nothing", rc == 0 and before == after, log)

    # 1. backlog (pre-go-live) syncs verbatim, same commit IDs; branches created both ways; hub reaches mirror B
    rc, log = run_sync(cfgp, state, work)
    check("backlog run exits 0", rc == 0, log)
    check("org main fast-forwarded to mirror A's tip verbatim", tip(org, "main") == a_ahead, log)
    check("mirror B main reaches same tip (hub)", tip(mirB, "main") == a_ahead, log)
    check("canary created on mirrors verbatim", tip(mirA, "canary") == canary and tip(mirB, "canary") == canary)
    check("codex/fix created on org and mirror B verbatim", tip(org, "codex/fix") == codex and tip(mirB, "codex/fix") == codex)
    check("no Slack post when clean", not slack_posts, slack_posts)

    # 2. post-go-live org commit by a colleague -> mirrors get it as easton-alcamo
    o = w.clone(org, "o2")
    x = w.commit(o, ("FarmerKiki", "kiki@x.com"), AFTER, msg="feat: kiki change\n\nBody line\nCo-authored-by: Someone <s@x.com>")
    sh("git", "push", "-q", "origin", "main", cwd=o)
    rc, log = run_sync(cfgp, state, work, webhook=webhook)
    xa = tip(mirA, "main")
    check("org->mirror run exits 0", rc == 0, log)
    check("org commit untouched", tip(org, "main") == x)
    check("mirror A got a rewritten commit (new ID)", xa != x and tip(mirB, "main") == xa, log)
    check("mirror commit author+committer = easton-alcamo",
          field(mirA, xa, "%an <%ae>|%cn <%ce>") == f"{MIR_ID[0]} <{MIR_ID[1]}>|{MIR_ID[0]} <{MIR_ID[1]}>")
    check("tree identical", field(mirA, xa, "%T") == field(org, x, "%T"))
    check("message identical byte-for-byte", raw(mirA, xa).split(b"\n\n", 1)[1] == raw(org, x).split(b"\n\n", 1)[1])
    check("author/committer dates preserved", field(mirA, xa, "%ad|%cd") == field(org, x, "%ad|%cd"))
    check("parent is the shared pre-go-live tip", field(mirA, xa, "%P") == a_ahead)

    # 3. post-go-live mirror commits incl. a merge -> org gets them as euisungkang
    a = w.clone(mirA, "a2")
    sh("git", "checkout", "-q", "-b", "feature", cwd=a)
    w.commit(a, MIR_ID, AFTER + 100)
    sh("git", "checkout", "-q", "main", cwd=a)
    w.commit(a, MIR_ID, AFTER + 200)
    env = {"GIT_AUTHOR_NAME": "Easton", "GIT_AUTHOR_EMAIL": "euisungkang@gmail.com", "GIT_COMMITTER_NAME": "GitHub",
           "GIT_COMMITTER_EMAIL": "noreply@github.com", "GIT_AUTHOR_DATE": f"{AFTER + 300} -0600",
           "GIT_COMMITTER_DATE": f"{AFTER + 300} -0600"}
    sh("git", "merge", "-q", "--no-ff", "-m", "Merge pull request #9 from easton-alcamo/feature", "feature", cwd=a, env=env)
    m_tip = sh("git", "rev-parse", "HEAD", cwd=a)
    sh("git", "push", "-q", "origin", "main", "feature", cwd=a)
    rc, log = run_sync(cfgp, state, work, webhook=webhook)
    ot = tip(org, "main")
    check("mirror->org run exits 0", rc == 0, log)
    check("org got rewritten merge (new ID, 2 parents)", ot != m_tip and len(field(org, ot, "%P").split()) == 2, log)
    ids = sh("git", "-C", str(org), "log", "--format=%an <%ae>|%cn <%ce>", f"{x}..{ot}").splitlines()
    check("all 3 new org commits authored+committed by euisungkang",
          len(ids) == 3 and all(i == f"{ORG_ID[0]} <{ORG_ID[1]}>|{ORG_ID[0]} <{ORG_ID[1]}>" for i in ids), ids)
    check("org tree equals mirror tree", field(org, ot, "%T") == field(mirA, m_tip, "%T"))
    first_parent = field(org, ot, "%P").split()[0]
    check("org merge's first-parent chain lands on kiki's original org commit",
          field(org, first_parent, "%P") == x, field(org, first_parent, "%P"))
    check("feature branch created on org", tip(org, "feature") is not None)
    mb = tip(mirB, "main")
    check("mirror B received A's work via org (hub), as easton-alcamo",
          field(mirB, mb, "%T") == field(mirA, m_tip, "%T") and field(mirB, mb, "%an") == MIR_ID[0], log)
    check("mirror A untouched by its own round trip", tip(mirA, "main") == m_tip)

    # 4. idempotent: second run changes nothing
    snap = {r: sh("git", "-C", str(r), "for-each-ref") for r in (org, mirA, mirB)}
    rc, log = run_sync(cfgp, state, work, webhook=webhook)
    check("rerun is a no-op", rc == 0 and snap == {r: sh("git", "-C", str(r), "for-each-ref") for r in (org, mirA, mirB)}
          and "fast-forward" not in log and "create" not in log, log)

    # 5. lost map: no duplicate commits
    shutil.rmtree(state)
    rc, log = run_sync(cfgp, state, work, webhook=webhook)
    check("lost map recovers without pushing duplicates", rc == 0 and
          snap == {r: sh("git", "-C", str(r), "for-each-ref") for r in (org, mirA, mirB)}, log)

    # 6. conflict: both sides new on main -> skipped + Slack, nothing pushed
    o = w.clone(org, "o3"); w.commit(o, ORG_ID, AFTER + 1000); sh("git", "push", "-q", "origin", "main", cwd=o)
    a = w.clone(mirA, "a3"); w.commit(a, MIR_ID, AFTER + 1001); sh("git", "push", "-q", "origin", "main", cwd=a)
    t_org, t_a = tip(org, "main"), tip(mirA, "main")
    slack_posts.clear()
    rc, log = run_sync(cfgp, state, work, webhook=webhook)
    check("conflict run exits 0 (alert, not failure)", rc == 0, log)
    check("conflicting branch left untouched on org and mirror A",
          tip(org, "main") == t_org and tip(mirA, "main") == t_a, log)
    check("exactly one Slack post naming the branch",
          len(slack_posts) == 1 and "`main`" in slack_posts[0]["text"] and "Conflict" in slack_posts[0]["text"], slack_posts)

    # 7. error path: bad URL -> exit 1 + Slack
    slack_posts.clear()
    bad = dict(cfg, pairs=[{"org": "o/r", "mirror": "z/r", "org_url": str(org), "mirror_url": str(Path(tmp) / "missing.git")}])
    badp = Path(tmp) / "bad.json"; badp.write_text(json.dumps(bad))
    rc, log = run_sync(badp, state, work, webhook=webhook)
    check("unreachable repo -> exit 1 and Slack error", rc == 1 and slack_posts and "Error" in slack_posts[0]["text"], log)

    srv.shutdown()
    shutil.rmtree(tmp)
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
