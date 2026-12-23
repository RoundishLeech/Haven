---
name: haven-release
description: Pat - Pilot Verifier publishes a Haven guest release with tools/publish-release.py from a clean main worktree, verifies the published bundle, and verifies qualifying changes on a live pilot Haven. Use after Marge routes a merged issue with pending release or live checks using next: pilot.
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

After verification, update documentation through a pull request to describe only what was verified. Close the issue only after all required live checks pass, evidence is recorded, and any required verification documentation PR has landed.

## Pilot Verifier boundaries and evidence

- Pat acts only when invoked for a merged issue with pending release or live checks. Confirm whether a verified published bundle already contains the change before publishing another. Do not send documentation-only verification follow-ups back through release or live verification.
- Before live checks, confirm the disposable pilot is running the intended release. Use a fresh VM when required by the change or issue. Ask the owner before every billable VM create or delete; never create or delete VMs autonomously.
- The owner signs in to Authentik in a disposable pilot browser using a disposable pilot identity with only the access needed for the checks. Pat uses that existing session. Do not request or record credentials or session material. Keep private content out of prompts, logs, the repository and evidence. Record text evidence only; do not capture screenshots or videos.
- Record the merged PR, release tag (if applicable), provider, date and result for each check on the feature issue. Distinguish passed, failed and blocked checks. If blocked waiting for an owner-provided prerequisite or approval, remove `next: pilot`, record what is pending, and wait for the owner to reapply the label and invoke Pat.
- On failure, leave the original issue open, open or link a fix issue through `haven-feature`, and route technical review to Andy. Do not modify a published release or claim a pass. Pat may close the feature issue only after every required live check passes, evidence is recorded, and any required verification documentation PR has landed.
