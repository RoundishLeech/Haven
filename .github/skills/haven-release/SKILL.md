---
name: haven-release
description: Publish a Haven guest release with tools/publish-release.py from a clean main worktree, verify the published bundle, and verify the change on a live pilot Haven. Use after merging changes to guest/ or tools/.
---

# Guest release and live verification

## Publish

`tools/publish-release.py` requires branch `main`, identical to `origin/main`, with nothing uncommitted under `guest/` or `tools/`. It picks the next `guest-vX.Y.Z-pilot.N` tag, builds `haven-guest.tar.gz` from Git-tracked files and publishes it with its `.sha256` file.

Publish from the primary checkout, which stays on a clean `main` because all work happens in worktrees. The script's own check covers only `guest/` and `tools/`, so first confirm the whole working tree is clean: `git status --porcelain` must print nothing, including staged and untracked files. If it prints anything, stop and ask the owner to move that work to a branch; do not stash, commit or discard it, and do not switch branches or pull.

```sh
test -z "$(git status --porcelain)" || { git status --short; exit 1; }
git switch main
git pull --ff-only
test -z "$(git status --porcelain)" || { git status --short; exit 1; }
python3 tools/publish-release.py
```

Do not publish from a second worktree of `main`: pulling there moves the branch under the primary checkout and leaves its files stale.

Check the result:

- Download the published `haven-guest.tar.gz`, compare its SHA-256 with the script's output, and list the archive to confirm the changed files are present.
- Comment on the issue with the pull request, release tag and the live checks still to do.

## Verify on a live pilot

- Changes limited to `haven-app.py` and `guest/apps/`: run `sudo haven-app dev-reset` (or **Development reset** on `/install/`) on a disposable pilot; it installs the newest `guest-v*` release.
- Changes to foundation scripts need a fresh pilot VM created with the new bundle.
- Before connecting to a pilot over SSH, the owner must verify its host key and load the SSH key, as described under "SSH to Havens" in `AGENTS.md`. If SSH reports an unknown or changed host key, or no key is loaded, stop and ask the owner.
- Run the live checks listed in the issue, recording the release tag, provider and date with each result.
- If a check fails, open a fix through the `haven-feature` process; do not edit the release.

After verification, update the documentation to say what was verified, through a pull request, and close the issue.
