# Repository instructions

## Documentation

- Keep repository documentation clear, concise, unambiguous and suitable as a reference for agents.
- Include only verified facts and explicitly confirmed decisions. Do not document speculation, unconfirmed proposals, open questions, outstanding work or decisions awaiting investigation.
- Distinguish confirmed design decisions from implemented behavior; do not describe planned features or security protections as already implemented. Preserve verified limitations and security warnings.
- Track outstanding work and decisions in GitHub Issues, using sub-issues under the appropriate epic or feature. Check for an existing issue before creating one; update it when appropriate.
- Once a decision is confirmed, update the relevant documentation to describe the decision and its actual implementation status. Keep issue tracking separate from reference documentation.
- If an issue cannot be created or updated, report the blocker rather than placing unresolved material in repository documentation or presenting it as confirmed.

## Workflow

- Every change starts from a GitHub issue and lands through a pull request that is squash-merged to `main`. Do not commit directly to `main`.
- Stop after opening the pull request; do not merge it yourself. The `Andy - Haven Architect` agent reviews pull requests for architecture and security. The `Marge - Merge Gatekeeper` agent checks the merge gates and squash-merges on the owner's behalf. Both agents are defined in `.github/agents/`.
- `Del - Delivery Manager` maintains agent and process documentation, reviews only owner-selected merged PRs for process, and grooms the backlog for process readiness. Del does not make technical decisions, implement features, perform architecture/security review, or merge PRs. Only the owner applies `next: del` to route work to Del.
- `Pat - Pilot Verifier` owns post-merge guest release publishing and live verification. Marge routes qualifying merged work with outstanding release or live checks to Pat; Pat acts only when invoked. Pat may close an issue only after all required live checks pass, evidence is recorded, and any required verification documentation PR has landed.
- Handoffs: the `next: andy`, `next: developer` and `next: marge` labels on issues and PRs show who acts next. Marge applies the issue-only `next: pilot` label after a qualifying merge; it is removed while Pat is blocked waiting for an owner-provided prerequisite, and the owner reapplies it when Pat can resume. For work merged before Pat was introduced, the owner records the merged PR and pending checks on the issue, applies `next: pilot`, then explicitly invokes Pat; the label alone does not authorize or trigger work. Documentation-only verification follow-ups are not routed back through release or live verification. `next: del` is an owner-applied routing signal; agents must not apply it to assign work to Del. Labels and commit statuses are workflow signals, not authorization controls. Andy records his PR verdict as the `haven/architect-review` commit status on the reviewed commit. Branch protection on `main` requires that status and the `unit` check.
- Work in a separate Git worktree and branch per change, for example `git worktree add ../Haven.worktrees/<topic> -b copilot/<topic> origin/main`. Keep the primary checkout on a clean, up-to-date `main`, and leave other people's uncommitted work untouched.
- Ask the owner to confirm design choices that affect behaviour, security or scope before implementing them, and record the decisions in the issue.
- Before opening a pull request, run the unit tests from `controller/` as a normal user with `python3 -m unittest`; all must pass. Tests must not need root or write outside temporary directories.
- Pat publishes qualifying guest releases only from a clean, up-to-date `main` with `tools/publish-release.py`, following `.github/skills/haven-release/`. Pat asks the owner before every billable VM create or delete and never creates or deletes VMs autonomously.
- Close a feature issue only after it has been verified on a live pilot Haven. Until then, documentation must state that the behaviour has not been verified on a live system.
- Follow the skills in `.github/skills/`: `haven-feature` for any change, `haven-app` when adding or changing an optional app, and `haven-release` for publishing and live verification.

## SSH to Havens

- The owner sets up SSH access to a new or rebuilt Haven. Before connecting, the owner verifies the host key through the provider's authenticated console, adds it to `known_hosts` and loads the private key with `ssh-add`.
- If you are asked to connect and the host key is unknown or changed, or the agent has no key loaded (`ssh-add -l`), stop and ask the owner to complete these steps. Do not disable or weaken host-key checking (`StrictHostKeyChecking`, `UserKnownHostsFile=/dev/null`), trust a key from `ssh-keyscan` or a first connection, remove `known_hosts` entries, or create, read, copy, load or unlock private keys or passphrases.
