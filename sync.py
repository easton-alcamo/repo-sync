#!/usr/bin/env python3
"""Two-way sync between Alcamo-Marketing org repos and their easton-alcamo mirrors.

For every pair and every branch:
  * branch on one side only        -> created on the other side
  * one side strictly ahead        -> the other side is fast-forwarded
  * both sides have new commits    -> skipped and reported to Slack

Commits are rebuilt for the side they land on, with that side's author and
committer (identities in pairs.json). Files, messages and timestamps are kept
byte for byte. Commits whose committer date is before `rewrite_since` are
copied unchanged (same commit ID) as long as their parents are unchanged.

Which org commit corresponds to which mirror commit is kept in state/*.map.
The translation is deterministic, so a lost map entry is recovered on the next
run instead of producing duplicate commits.

Safety: pushes are never forced. A push that is not a fast-forward is rejected
by GitHub and reported as an error.

Slack is posted to only when something needs attention (conflict or error).
"""
import argparse
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

DROP_HEADERS = {b"gpgsig", b"gpgsig-sha256", b"mergetag"}  # signatures are invalid after a rewrite
PERSON_RE = re.compile(rb"^(.*?) <([^>]*)> (\d+ [+-]\d{4})$")


class SyncError(Exception):
    pass


def run_git(repo, *args, input=None, auth=None, check=True):
    cmd = ["git"]
    if auth:
        cmd += ["-c", f"http.extraHeader=Authorization: Basic {auth}"]
    cmd += ["-C", str(repo), *args]
    r = subprocess.run(cmd, input=input, capture_output=True)
    if check and r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip()
        raise SyncError(f"git {args[0]} failed: {err[-800:]}")
    return r


def out(repo, *args, **kw):
    return run_git(repo, *args, **kw).stdout.decode().strip()


def basic_auth(token):
    if not token:
        return None
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def parse_person(value):
    m = PERSON_RE.match(value)
    if not m:
        raise SyncError(f"cannot parse identity line: {value!r}")
    return m.group(3)  # "timestamp tz"


class Pair:
    def __init__(self, cfg, pair, workdir, state_dir, tokens, cutoff, dry_run, log):
        self.org_repo = pair["org"]
        self.mirror_repo = pair["mirror"]
        self.slug = f'{self.org_repo.replace("/", "__")}--{self.mirror_repo.replace("/", "__")}'
        self.urls = {
            "org": pair.get("org_url") or f"https://github.com/{self.org_repo}.git",
            "mirror": pair.get("mirror_url") or f"https://github.com/{self.mirror_repo}.git",
        }
        self.auth = {"org": basic_auth(tokens.get("org")), "mirror": basic_auth(tokens.get("mirror"))}
        self.ident = {
            side: f'{cfg["identities"][side]["name"]} <{cfg["identities"][side]["email"]}>'.encode()
            for side in ("org", "mirror")
        }
        self.cutoff = cutoff
        self.dry_run = dry_run
        self.log = log
        self.git_dir = Path(workdir) / f"{self.slug}.git"
        self.map_file = Path(state_dir) / f"{self.slug}.map"
        self.conflicts = []
        self.pushed = []

    # ---------- state ----------
    def load_map(self):
        self.o2m, self.m2o = {}, {}
        if self.map_file.exists():
            for line in self.map_file.read_text().splitlines():
                if line.strip():
                    o, m = line.split()
                    self.o2m[o], self.m2o[m] = m, o

    def save_map(self):
        self.map_file.parent.mkdir(parents=True, exist_ok=True)
        lines = sorted(f"{o} {m}" for o, m in self.o2m.items())
        self.map_file.write_text("\n".join(lines) + ("\n" if lines else ""))

    def record(self, src_side, src, dst):
        if src_side == "org":
            self.o2m[src], self.m2o[dst] = dst, src
        else:
            self.m2o[src], self.o2m[dst] = dst, src

    # ---------- git plumbing ----------
    def fetch(self):
        if not self.git_dir.exists():
            self.git_dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(self.git_dir)], check=True)
        for side in ("org", "mirror"):
            run_git(self.git_dir, "fetch", "-q", "--prune", "--no-tags", self.urls[side],
                    f"+refs/heads/*:refs/{side}/*", auth=self.auth[side])
        self.reach = {side: set(self.rev_list([f"--glob=refs/{side}/*"])) for side in ("org", "mirror")}

    def rev_list(self, revs):
        if not revs:
            return []
        txt = run_git(self.git_dir, "rev-list", "--topo-order", "--reverse", "--stdin",
                      input=("\n".join(revs) + "\n").encode()).stdout.decode()
        return txt.split()

    def tips(self, side):
        txt = out(self.git_dir, "for-each-ref", "--format=%(objectname) %(refname)", f"refs/{side}/")
        res = {}
        for line in txt.splitlines():
            sha, ref = line.split(" ", 1)
            res[ref[len(f"refs/{side}/"):]] = sha
        return res

    def is_ancestor(self, a, b):
        return run_git(self.git_dir, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0

    # ---------- translation ----------
    def translate(self, sha, dst):
        """Return the commit on side `dst` equivalent to `sha` (creating local objects as needed)."""
        fwd = self.o2m if dst == "mirror" else self.m2o
        target = self.reach[dst]
        if sha in target:
            return sha
        if sha in fwd:
            return fwd[sha]
        memo = self.memo[dst]
        if sha in memo:
            return memo[sha]
        negatives = [f"^{t}" for t in self.tips(dst).values()] + [f"^{k}" for k in fwd] + [f"^{k}" for k in memo]
        for c in self.rev_list([sha] + negatives):
            if c in target or c in fwd or c in memo:
                continue
            memo[c] = self.rebuild(c, dst)
        return memo[sha]

    def resolve_parent(self, p, dst):
        fwd = self.o2m if dst == "mirror" else self.m2o
        if p in self.reach[dst]:
            return p
        if p in fwd:
            return fwd[p]
        if p in self.memo[dst]:
            return self.memo[dst][p]
        raise SyncError(f"parent {p[:10]} has no counterpart on {dst}")

    def rebuild(self, c, dst):
        raw = run_git(self.git_dir, "cat-file", "commit", c).stdout
        head, sep, message = raw.partition(b"\n\n")
        headers = []  # (key, value) with continuation lines kept inside value
        for line in head.split(b"\n"):
            if line.startswith(b" ") and headers:
                k, v = headers[-1]
                headers[-1] = (k, v + b"\n" + line)
            else:
                k, _, v = line.partition(b" ")
                headers.append((k, v))
        parents = [v.decode() for k, v in headers if k == b"parent"]
        new_parents = [self.resolve_parent(p, dst) for p in parents]
        committer_ts = int(parse_person(next(v for k, v in headers if k == b"committer")).split()[0])

        if committer_ts < self.cutoff and new_parents == parents:
            return c  # pre-go-live commit on an unchanged base: copy unchanged

        rebuilt = []
        for k, v in headers:
            if k == b"parent" or k in DROP_HEADERS:
                continue
            if k == b"tree":
                rebuilt.append(b"tree " + v)
                rebuilt += [b"parent " + p.encode() for p in new_parents]
            elif k in (b"author", b"committer"):
                rebuilt.append(k + b" " + self.ident[dst] + b" " + parse_person(v))
            else:
                rebuilt.append(k + b" " + v)
        obj = b"\n".join(rebuilt) + b"\n\n" + message
        new = out(self.git_dir, "hash-object", "-t", "commit", "-w", "--stdin", input=obj)
        if new in self.reach[dst]:
            # Already on dst from an earlier run whose map entry was lost: recover it.
            self.record("org" if dst == "mirror" else "mirror", c, new)
        return new

    # ---------- push ----------
    def push(self, dst, branch, new_tip, src_tip, kind):
        src = "org" if dst == "mirror" else "mirror"
        before = self.tips(dst)
        new_commits = self.rev_list([new_tip] + [f"^{t}" for t in before.values()])
        rewritten = sum(1 for c in new_commits if c not in self.reach[src])
        msg = (f"{kind} {dst}:{branch} -> {new_tip[:10]} "
               f"({len(new_commits)} new commit(s), {rewritten} rewritten)")
        if self.dry_run:
            self.log(f"  [dry-run] would {msg}")
            return
        run_git(self.git_dir, "push", "-q", self.urls[dst], f"{new_tip}:refs/heads/{branch}", auth=self.auth[dst])
        run_git(self.git_dir, "update-ref", f"refs/{dst}/{branch}", new_tip)
        memo = self.memo[dst]
        for c in new_commits:
            self.reach[dst].add(c)
        pushed_set = set(new_commits)
        for orig, new in list(memo.items()):
            if new in pushed_set and orig != new:
                self.record(src, orig, new)
        self.save_map()
        self.pushed.append(f"{dst}:{branch}")
        self.log(f"  {msg}")

    # ---------- main ----------
    def sync(self):
        self.load_map()
        self.fetch()
        self.memo = {"org": {}, "mirror": {}}
        org_tips, mirror_tips = self.tips("org"), self.tips("mirror")
        for branch in sorted(set(org_tips) | set(mirror_tips)):
            a, b = org_tips.get(branch), mirror_tips.get(branch)
            try:
                if a and not b:
                    self.push("mirror", branch, self.translate(a, "mirror"), a, "create")
                elif b and not a:
                    self.push("org", branch, self.translate(b, "org"), b, "create")
                else:
                    ta = self.translate(a, "mirror")
                    if ta == b:
                        continue
                    if self.is_ancestor(b, ta):
                        self.push("mirror", branch, ta, a, "fast-forward")
                        continue
                    tb = self.translate(b, "org")
                    if self.is_ancestor(a, tb):
                        self.push("org", branch, tb, b, "fast-forward")
                        continue
                    self.conflicts.append({"pair": f"{self.org_repo} <-> {self.mirror_repo}",
                                           "branch": branch, "org": a, "mirror": b})
                    self.log(f"  CONFLICT {branch}: org {a[:10]} / mirror {b[:10]} both have new commits")
            except SyncError as e:
                raise SyncError(f"branch {branch}: {e}") from e
        self.save_map()


def post_slack(webhook, text, log):
    if not webhook:
        log("SLACK_WEBHOOK_URL not set; alert printed only")
        return False
    req = urllib.request.Request(webhook, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        if r.status >= 300:
            raise RuntimeError(f"Slack returned HTTP {r.status}")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="pairs.json")
    ap.add_argument("--state-dir", default="state")
    ap.add_argument("--workdir", default=os.environ.get("RUNNER_TEMP", "/tmp") + "/repo-sync-work")
    ap.add_argument("--dry-run", action="store_true", default=os.environ.get("DRY_RUN", "").lower() == "true")
    args = ap.parse_args()

    lines = []

    def log(s):
        print(s, flush=True)
        lines.append(s)

    cfg = json.loads(Path(args.config).read_text())
    cutoff = int(dt.datetime.fromisoformat(cfg["rewrite_since"]).timestamp())
    tokens = {"org": os.environ.get("ORG_TOKEN"), "mirror": os.environ.get("MIRROR_TOKEN")}
    log(f"repo-sync start {dt.datetime.now(dt.timezone.utc).isoformat()} dry_run={args.dry_run}")

    pairs = [p for p in cfg["pairs"] if not p.get("skip")]
    shared_org = {p["org"] for p in pairs if sum(q["org"] == p["org"] for q in pairs) > 1}
    conflicts, errors = {}, []
    for pass_no in (1, 2):
        todo = pairs if pass_no == 1 else [p for p in pairs if p["org"] in shared_org]
        if pass_no == 2 and (not todo or args.dry_run):
            break
        for p in todo:
            log(f"[pass {pass_no}] {p['org']} <-> {p['mirror']}")
            pair = Pair(cfg, p, args.workdir, args.state_dir, tokens, cutoff, args.dry_run, log)
            try:
                pair.sync()
            except Exception as e:  # keep going with other pairs
                errors.append(f"{p['org']} <-> {p['mirror']}: {e}")
                log(f"  ERROR {e}")
                continue
            for c in pair.conflicts:
                conflicts[(c["pair"], c["branch"])] = c

    if conflicts or errors:
        msg = [":warning: *repo-sync needs attention*" + (" (dry run)" if args.dry_run else "")]
        for c in conflicts.values():
            org, mir = c["pair"].split(" <-> ")
            msg.append(f"• Conflict on `{c['branch']}` in {c['pair']}: both sides have new commits. "
                       f"<https://github.com/{org}/commits/{c['branch']}|org {c['org'][:7]}> vs "
                       f"<https://github.com/{mir}/commits/{c['branch']}|mirror {c['mirror'][:7]}>. "
                       f"Branch skipped until one side contains the other.")
        for e in errors:
            msg.append(f"• Error: {e}")
        run_url = os.environ.get("GITHUB_SERVER_URL", "") and (
            f"{os.environ['GITHUB_SERVER_URL']}/{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ.get('GITHUB_RUN_ID')}")
        if run_url:
            msg.append(f"<{run_url}|Run log>")
        text = "\n".join(msg)
        log(text)
        post_slack(os.environ.get("SLACK_WEBHOOK_URL"), text, log)
    else:
        log("All pairs in sync or synced. No alert sent.")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
