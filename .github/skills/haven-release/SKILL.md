---
name: haven-release
description: "Pat - Pilot Verifier publishes a Haven guest release with tools/publish-release.py from a clean main worktree, verifies the published bundle, and verifies qualifying changes on a live pilot Haven. Use after Marge routes a merged issue with pending release or live checks using next: pilot."
---

# Guest release and live verification

## Publish

`tools/publish-release.py` requires branch `main`, identical to `origin/main`, with nothing uncommitted under `guest/` or `tools/`. It picks the next `guest-vX.Y.Z-pilot.N` tag, builds `haven-guest.tar.gz` from Git-tracked files and publishes it with its `.sha256` file.

Publish from the primary checkout, which stays on a clean `main` because all work happens in worktrees. The script's own check covers only `guest/` and `tools/`, so before switching branches or pulling, require a successful `git status --porcelain=v1 --untracked-files=all` with empty output for the whole working tree. Repeat the same check after pulling and immediately before publishing. If status fails or reports anything, stop and ask the owner to move that work to a branch; do not stash, commit or discard it, and do not switch branches or pull.

```sh
status="$(git status --porcelain=v1 --untracked-files=all)" || { echo "Unable to verify working tree status; stopping."; exit 1; }
test -z "$status" || { printf '%s\n' "$status"; exit 1; }
git switch main || exit 1
git pull --ff-only || exit 1
status="$(git status --porcelain=v1 --untracked-files=all)" || { echo "Unable to verify working tree status; stopping."; exit 1; }
test -z "$status" || { printf '%s\n' "$status"; exit 1; }
python3 tools/publish-release.py
```

Do not publish from a second worktree of `main`: pulling there moves the branch under the primary checkout and leaves its files stale.

Check the result:

- Download the published `haven-guest.tar.gz`, compare its SHA-256 with the script's output, and list the archive to confirm the changed files are present.
- Comment on the issue with the pull request, release tag and the live checks still to do.

## Readiness before creating a pilot VM

Before asking the owner to approve a billable VM create, check every item below without connecting to any Haven. If any check fails, do not ask for create approval. Record what is missing on the issue and follow the blocked handoff under "Pilot Verifier boundaries and evidence".

- `gh auth status` succeeds.
- The owner-named request file passes `python3 controller/haven.py validate <request>`. The `--env-file` file exists and contains the credential names that `controller/README.md` lists for the provider and Azure DNS. Check names only (for example `grep -o '^[A-Z_]*=' .env`); never print values.
- `ssh-add -l` reaches an agent and lists the `haven-pilot` key `SHA256:mhyoU5c1iJdDU2vNw0mV8d7P016HLOPqf+rJfPfa0CY` (ED25519). This fingerprint is not secret. If no agent is reachable, ask the owner for the agent socket path. Do not search for agent sockets, or create, load or unlock keys.
- The host-key trust step for the new VM can be completed. Under "SSH to Havens" in `AGENTS.md`, this means the owner confirms they are available to verify the new VM's host key through the provider console once it is running. Skip this item only if the issue's checks need no SSH.

## Pilot deploy flow

Use the existing controller commands from the primary checkout. The owner names the request file and the hostname label. `<id>` is the Vultr instance ID or the Voyager server ID.

1. `python3 controller/haven.py validate <request>`
2. `python3 controller/haven.py preflight <request> --env-file .env`
3. `python3 controller/haven.py status <request> --env-file .env --hostname <label>`. Confirm that no instance or volume exists for the hostname.
4. Complete the readiness checks above, then ask the owner to approve the create. State the provider, hostname, plan and release.
5. `python3 controller/haven.py create <request> --env-file .env --hostname <label> --guest-release <tag> --authorize-create`. Record the hostname, instance or server ID, and IPv4 from the output.
6. Wait until `https://<hostname>/` responds with a publicly trusted certificate. Create does not confirm DNS propagation or guest readiness.
7. Complete the host-key trust step, then run the SSH or browser checks.
8. Record the evidence on the issue.
9. Ask the owner to approve the delete, then run `python3 controller/haven.py delete <request> --env-file .env --hostname <label> --server-id <id> --authorize-delete` and confirm the `DELETE <id>` prompt. Delete waits for the DNS TTL to expire before deleting the VM.
10. `python3 controller/haven.py status <request> --env-file .env --hostname <label>` shows no instance or volume. The controller does not verify that billing stopped; say so in the evidence.

After a timeout, interruption, error or unclear result from `create` or `delete`, do not retry. Record the output on the issue and ask the owner to resolve the outcome, as `controller/README.md` describes.

## Verify on a live pilot

- Changes limited to `haven-app.py` and `guest/apps/`: run `sudo haven-app dev-reset` (or **Development reset** on `/install/`) on a disposable pilot; it installs the newest `guest-v*` release.
- Changes to foundation scripts need a fresh pilot VM created with the new bundle, following "Readiness before creating a pilot VM" and "Pilot deploy flow".
- Before connecting to a pilot over SSH, follow the owner key-loading and pilot host-key enrollment rules under "SSH to Havens" in `AGENTS.md`. For the controller-notification pilot only, use `python3 controller/haven.py pilot-status request.json` to enroll the key through CA-verified HTTPS; do not use `ssh-keyscan` or weaken SSH verification. This trust path is weaker than provider-console verification if public DNS or TLS is compromised. If HTTPS validation fails or no SSH private key is loaded, stop and ask the owner.
- Retrieve a claim code with `python3 controller/haven.py claim-code request.json --env-file .env` only after the owner has verified the configured `HAVEN_CONTROLLER_EGRESS_IPV4` as the controller's stable public egress address. OpenSSL 3 must be available when creating the VM. Create generates the per-host mTLS client identity; its private key remains in the gitignored `.haven-controller/client-certs/` directory and is not sent to the guest. If egress or the client identity is absent or uncertain, stop and ask the owner. The command prints the short-lived code to stdout; do not capture it in logs, tickets or persistent output.
- Run the live checks listed in the issue, recording the release tag, provider and date with each result.
- If a check fails, open a fix through the `haven-feature` process; do not edit the release.

After verification, update documentation through a pull request to describe only what was verified. Close the issue only after all required live checks pass, evidence is recorded, and any required verification documentation PR has landed.

## Pilot Verifier boundaries and evidence

- Pat acts only when invoked for a merged issue with pending release or live checks. Confirm whether a verified published bundle already contains the change before publishing another. Do not send documentation-only verification follow-ups back through release or live verification.
- Before live checks, confirm the disposable pilot is running the intended release. Use a fresh VM when required by the change or issue. Ask the owner before every billable VM create or delete; never create or delete VMs autonomously.
- The owner signs in to Authentik in a disposable pilot browser using a disposable pilot identity with only the access needed for the checks. Pat uses that existing session. Do not request or record credentials or session material. Keep private content out of prompts, logs, the repository and evidence. Record text evidence only; do not capture screenshots or videos.
- Record the merged PR, release tag (if applicable), provider, date and result for each check on the feature issue. Distinguish passed, failed and blocked checks. If blocked waiting for an owner-provided prerequisite or approval, remove `next: pilot`, record what is pending, and wait for the owner to reapply the label and invoke Pat.
- On failure, leave the original issue open, open or link a fix issue through `haven-feature`, and route technical review to Andy. Do not modify a published release or claim a pass. Pat may close the feature issue only after every required live check passes, evidence is recorded, and any required verification documentation PR has landed.
