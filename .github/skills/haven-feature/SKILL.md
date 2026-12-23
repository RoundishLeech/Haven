---
name: haven-feature
description: End-to-end process for any Haven change, from GitHub issue through design decisions, worktree, implementation, tests, docs and pull request, then (after Marge - Merge Gatekeeper merges) release and live verification by Pat - Pilot Verifier. Use when starting, continuing or finishing a feature, fix or hardening change in the Haven repository.
---

# Haven feature process

Follow these steps in order. Do not skip a step; if one cannot be completed, stop and report the blocker.

## 1. Issue

- Find the existing issue (`gh issue list --search ...`) or create one as a sub-issue under the right epic or feature.
- The issue holds the scope, open questions, decisions and outstanding work. Repository docs do not.

## 2. Decisions

- List the choices that affect behaviour, security, data retention or scope. Research upstream sources (release notes, source code) rather than guessing.
- Ask the owner to confirm each choice, then record the decisions in an issue comment before implementing.

## 3. Environment and worktree

- Check `gh auth status`, `git config user.name` and `git config user.email`. If pushes fail with a password prompt, run `gh auth setup-git`.
- Create a worktree from the latest `main`; never work in a checkout that has someone else's uncommitted changes:

  ```sh
  git fetch origin
  git worktree add ../Haven.worktrees/<topic> -b copilot/<topic> origin/main
  ```

## 4. Implement

- Follow existing patterns; read the nearest similar feature first.
- Guest code (`guest/`) uses the Python standard library only and LF line endings. Container images are pinned by digest.
- For optional apps, also follow the `haven-app` skill.
- Changes to foundation scripts (`guest/bootstrap.py`, `guest/setup-*.py`, `guest/init-storage.py`, `guest/first-run.py`, `guest/haven-install.py`) are not applied by `haven-app dev-reset`; live verification needs a fresh pilot VM.
- For security or hardening changes, note what is protected, the failure mode (fail closed or open), how to disable or roll back, and any new outbound network access. Request a security review of the diff.

## 5. Test

- Add a few focused unit tests in the existing `controller/test_*.py` files for behaviour the change introduces or fixes.
- Tests patch system paths (`patch.object(module, "CONSTANT", tmp_path)`), ownership changes and subprocess calls. They must not need root or write outside temporary directories.
- Run the whole suite from `controller/` as a normal user: `python3 -m unittest`. All tests must pass; container integration tests run only with `HAVEN_CONTAINER_TESTS=1`.

## 6. Documentation

- Update `docs/architecture.md`, `controller/README.md` and `README.md` only with implemented behaviour and confirmed decisions, per `AGENTS.md`.
- State that the behaviour has not yet been verified on a live Haven until step 9 is done.

## 7. Pull request

- Commit with the `Co-authored-by` trailer when an agent made the change. Push the branch and open a PR using the template, referencing the issue (`Refs #N`). Add the `next: andy` label to the PR (`gh pr edit <N> --add-label "next: andy"`), and remove `next: developer` from the issue.
- Wait for the `Tests` check to pass. Fix any failures on the branch.
- Stop here. Do not merge the PR. **Andy - Haven Architect** reviews it for architecture and security, and sets the `haven/architect-review` commit status. Then **Marge - Merge Gatekeeper** checks the merge gates and squash-merges it. Branch protection on `main` requires the `unit` and `haven/architect-review` checks.
- If either agent moves the PR to `next: developer`, push fixes to the same branch, then replace `next: developer` with `next: andy`. A new commit needs a new review from Andy.
- **Del - Delivery Manager** may review the process on owner-selected merged PRs and groom issues for process readiness. This is post-merge and does not replace Andy's or Marge's review. Only the owner applies `next: del`; do not use it to hand off work to Del.

## 8. After merge: clean up and hand off

Continue only after Marge has merged the PR.

- Remove the worktree: `git worktree remove ../Haven.worktrees/<topic>`.
- Update the primary checkout: `git switch main && git pull --ff-only`.
- Do not publish releases or perform live verification as the developer. For a qualifying merge with an outstanding release or live check, Marge records the merged PR and pending checks on the linked issue and applies `next: pilot`; Pat acts only when invoked.
- Do not route a documentation-only verification follow-up back through release or live verification.

## 9. Release, live verification and close

- Pat - Pilot Verifier handles this step when invoked for an issue with pending release or live checks. Pat follows the `haven-release` skill, publishes qualifying guest releases, verifies the listed checks on a live pilot Haven and records the release tag, provider, date and result for each check on the issue.
- Pat removes `next: pilot` while blocked waiting for an owner-provided prerequisite or approval, records what is pending, and waits for the owner to reapply the label and invoke Pat.
- On failure, Pat leaves the original issue open and opens or links a fix issue through this skill, routing technical review to Andy. Do not edit a published release or claim a pass.
- Update documentation to describe only the verified behavior through a pull request. Pat may close the issue only after all required live checks pass, evidence is recorded, and any required verification documentation PR has landed. Create sub-issues for remaining work.
