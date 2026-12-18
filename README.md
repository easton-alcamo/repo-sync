# repo-sync

Daily two-way sync between `Alcamo-Marketing` org repos and their `easton-alcamo` mirrors.

## What it does

Every day at 10:00 AM Central / 11:00 AM Eastern, all year (and on demand), for every pair in `pairs.json` and every branch:

| Situation | Action |
|---|---|
| Branch exists on one side only | Created on the other side |
| One side is strictly ahead | Other side is fast-forwarded |
| Both sides have new commits | Branch skipped, alert posted to #easton_private |
| Already in sync | Nothing |

- **Author rewrite.** Commits landing in a mirror are authored and committed as `easton-alcamo <easton@alcamomarketing.com>`. Commits landing in the org become `euisungkang <euisungkang@gmail.com>`. This applies to everyone's commits, including colleagues'. Files, commit messages (including trailers) and author/committer timestamps are kept byte for byte.
- **Go-live cutoff.** Commits whose committer date is before `rewrite_since` are copied unchanged, with the same commit ID, as long as their parents are unchanged. Everything after that is rewritten.
- **Commit map.** `state/*.map` records which org commit corresponds to which mirror commit, so rewritten commits aren't bounced back. The workflow commits it after each run. If it's ever lost, the next run rebuilds it without duplicating commits, because the rewrite is deterministic.
- **Hub and spoke.** `qad-roi` has two mirrors. A commit in either mirror goes to the org and then to the other mirror in the same run.
- **Never forces.** Every push is a normal push. Anything that isn't a fast-forward is rejected by GitHub and reported.
- **Slack only when needed.** Clean runs post nothing. Conflicts post an alert and the job still succeeds. Errors (auth, unreachable repo, rejected push) post an alert and the job fails.

## Not handled (by design)

- **Branch deletions don't propagate.** A branch deleted on one side is recreated from the other on the next run.
- **Tags aren't synced.**
- **Signatures are dropped on rewritten commits** (GitHub's "Verified" badge), because the signature no longer matches.
- **Commit IDs quoted inside messages** (reverts, cherry-picks) refer to the original side's IDs.

## Setup

1. **Secrets** (Settings → Secrets and variables → Actions → New repository secret):
   - `ORG_TOKEN`: fine-grained token from **euisungkang**. Resource owner **Alcamo-Marketing**; repos qad-roi, alcamo-audits, dbtal-dashboard, liveops-roi, VitalEdgeCalculator, GTMForecastCalculator; **Contents: Read and write**, **Workflows: Read and write**.
   - `MIRROR_TOKEN`: fine-grained token from **easton-alcamo**. Resource owner **easton-alcamo**; the 7 mirror repos; **Contents: Read and write**, **Workflows: Read and write**.
   - `SLACK_WEBHOOK_URL`: incoming webhook for #easton_private.
2. **Dry run:** Actions → repo-sync → Run workflow (dry run is checked by default). Read the log: it lists every create and fast-forward it *would* do.
3. **First real run:** Run workflow with dry run unchecked, or wait for the schedule.

## Changing things

- **Add a pair:** add a line to `pairs.json`. Add `"skip": true` to pause one.
- **Change identities or cutoff:** edit `identities` / `rewrite_since` in `pairs.json`.
- **Tests:** `python3 tests/test_sync.py` runs 29 end-to-end checks against local repos.
