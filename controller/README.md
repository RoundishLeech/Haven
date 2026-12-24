# Pilot controller

This Python 3 standard-library CLI validates a non-secret request and uses the provider named in its `provider` field, `voyager` or `vultr`, to inspect, create and delete a pilot VM. The Voyager workflow is described first; see [Vultr provider](#vultr-provider) for the differences. It does not use a local controller inventory. Create sends a small non-secret cloud-init bootstrap that downloads a checksummed guest release to initialize the disks, install Docker and run the guest First Run Process. The controller also creates Azure DNS records. When controller claim-code retrieval is enabled, OpenSSL 3 is required to generate its per-host mTLS client identity. The release-download bootstrap has not been live-tested on Voyager.

The pilot disks are unencrypted: **use disposable test data only**. A VM may incur charges, and deleting it may delete its disks and data. Before creating or deleting anything, check pricing, quotas, firewall and network exposure, and the intended SSH key.

## Configuration and preflight

Keep the existing non-secret request JSON, or copy `example-request.json` to a secure operator machine and replace its placeholder project and SSH key IDs. Its hostname is the default for the create prompt and the default target for status and delete. The plan, location, image and disk offer IDs are examples, not permanent defaults. Never put credentials or other secrets in the request.

The optional non-secret `acme_email` field defaults to `hosting@hvn.nz` and is included in guest first-boot configuration.

Create requires a guest bundle, given in one of three ways:

- `guest_bundle` with `url` and `sha256` fields: the versioned public GitHub Release asset URL and its independently checked, 64-character lowercase SHA-256. URLs must use HTTPS and cannot contain credentials or fragments; HTTPS redirects are supported for GitHub's asset hosting. The controller does not fetch this asset or establish its availability before the billable create.
- `guest_bundle` with only `release`: a `guest-vX.Y.Z` or `guest-vX.Y.Z-pilot.N` tag, or `"newest"`.
- `--guest-release TAG` or `--guest-release newest` on `create`, which overrides the request's `guest_bundle`.

Releases are looked up only in `RoundishLeech/Haven`. `newest` is the most recently published non-draft `guest-v*` release, including pre-releases, found through the unauthenticated GitHub API (limited to 60 requests an hour per IP address). For a release, the controller downloads its `haven-guest.tar.gz.sha256` and `haven-guest.tar.gz` and checks that they match. It then prints the tag, URL and SHA-256 and uses them as `url` and `sha256`. All of this happens after hostname selection and before credentials are read or anything billable is created. The hash comes from the same release as the archive, so it shows the download is intact, not that the bundle is authentic; use `url` and an independently checked `sha256` to pin a bundle.

Replace the example request's release placeholders, or use `release`, before creating a VM. Older requests without `guest_bundle` remain usable for validate, preflight, status and delete, but create needs `--guest-release`. The controller validates the settings before reading credentials.

Fresh first boots record both disk UUIDs. First Run provisioning and its service verify both mounts and are stopped by systemd if either mount or Docker stops.

Copy `.env.template` to `.env` and enter the Voyager token and Azure tenant ID, subscription ID, resource group, client ID and client secret as unquoted values. Use a dedicated Azure service principal with permissions limited to the `hvn.nz` DNS zone. Optionally set `HAVEN_CONTROLLER_EGRESS_IPV4` only after verifying it is the controller's stable public egress IPv4; a missing value disables claim-code retrieval. When set, create generates an ECDSA mTLS client key and certificate locally. The private key is stored with mode `0600` in the gitignored `.haven-controller/client-certs/` directory; only the public certificate is included in cloud-init. The key is removed after `pilot-status` observes a terminal FirstRun state or a provider deletion is confirmed. Uncertain deletion does not remove it. Unlinking does not guarantee secure erasure from backups or storage media.

The file is read only when explicitly supplied with `--env-file .env`; read-only commands without it prompt for the Voyager token. Create requires the file and all Azure values. The file supports blank lines, comments starting with `#`, and one entry per supported key. It does not expand variables or support quoted values. Missing or invalid files cause an error rather than falling back to a prompt. `.env` is ignored by Git, but that does not protect an already tracked file, backups, or other copies. Store it with restricted access and never commit or share it. Credentials are stored in plaintext.

```sh
python3 controller/haven.py validate request.json
python3 controller/haven.py preflight request.json --env-file .env
```

Preflight checks project access, plan, visible location, Debian 13 image compatibility and additional-disk offers. Catalog availability does not guarantee provisioning. An HTTP 403 is an authorization failure, not an empty catalog. Credentials are sent to the fixed Voyager HTTPS origin; redirects are not followed.

Voyager HTTP errors include the response body on the console, limited to 8 KiB, with empty, unreadable and truncated bodies identified explicitly. The configured Voyager API token and bearer-token strings are redacted; control characters are escaped. Other provider-returned information may be sensitive: inspect it before sharing or saving console output. HTTP diagnostics do not retry requests or change the uncertain-outcome warning for create and delete failures.

## Guest release packaging

Releases are published from `main`. Install the GitHub CLI and run `gh auth login` once with an account that has repository write access. Then, on an up-to-date `main`, run:

```sh
python3 tools/publish-release.py --dry-run
python3 tools/publish-release.py --request request.json
```

The publisher refuses to run unless the checkout is on `main`, matches `origin/main` after a fetch, and has no uncommitted changes under `guest/` or `tools/`. It selects the next `guest-vX.Y.Z-pilot.N` tag unless `--tag` is given, refuses existing tags, builds with `tools/build-release.py`, and checks the checksum file against the archive. It then creates a pre-release targeting the full `HEAD` commit ID, downloads the published archive to check its SHA-256, and prints the `guest_bundle` settings. With `--request`, it writes them into that request file, which it rewrites as indented JSON. Requests that use `release` or `--guest-release` do not need updating. `--dry-run` performs the checks and build without publishing. If the download check fails, the release has already been published; inspect or delete it on GitHub. `haven-app dev-reset` uses the newest `guest-v*` release, including pre-releases, so a new release affects existing pilots that are reset.

The builder can also be run alone with `python3 tools/build-release.py`. It uses Python 3 and Git, packages only Git-tracked files under `guest/`, and normalizes archive order, ownership, permissions and timestamps, including the gzip header. It reads tracked files from the working tree; commit guest changes before publishing. `.gitattributes` checks out `guest/` files with LF line endings on every platform, and the builder refuses any guest file containing CRLF, which would break script shebangs such as `haven-app`'s. Repeating the build from the same contents produces the same archive and checksum. It does not build or bundle container images; the guest still pulls those separately.

The archive and checksum are public release assets. `guest_bundle.url` is `https://github.com/RoundishLeech/Haven/releases/download/TAG/haven-guest.tar.gz` and `guest_bundle.sha256` is the verified hash. Do not use a moving `latest` URL; `release: "newest"` resolves to a fixed tag URL at create time. A checksum supplied alongside a bundle is not a signature: the operator must trust the source and verify the selected hash. There is no signed-update mechanism.

The cloud-init payload contains only the bootstrap script, non-secret bundle, disk and instance settings, the optional public mTLS client certificate, and `ssh_pwauth: false`, which turns off SSH password login from first boot; no client or SSH private key is sent. The controller rejects payloads of 16 KiB or more. The bootstrap relies on the Debian image's Python 3 and trusted CA certificates, downloads into a temporary directory with up to three attempts and a 60-second socket timeout, and refuses non-HTTPS redirects. It checks the complete archive's SHA-256 **before extraction or any provisioning script runs**, rejects archive traversal and link entries, and requires the existing provisioning files.

After verification it installs the guest files, installs `haven-first-boot.service`, runs storage initialization and runtime setup in that order, reloads systemd, then queues First Run without waiting. Existing provisioning files or `/var/lib/haven/bundle-install-attempted` block another installation. A failed bootstrap returns nonzero and reports the failure in cloud-init output; do not remove its marker to retry. Inspect the failure and rebuild a fresh disposable VM.

## Inspect and create

```sh
python3 controller/haven.py status request.json --env-file .env
python3 controller/haven.py create request.json --env-file .env --authorize-create
python3 controller/haven.py pilot-status request.json
python3 controller/haven.py claim-code request.json --env-file .env
```

Status queries Voyager for matching servers in the configured project and their disks. It reports all matches and warns about incomplete details. Server status does not establish guest readiness; disk IDs do not establish guest device mapping. Create checks the catalog, project SSH keys and project server inventory and refuses a matching hostname before sending one billable POST. It prints the returned server ID; acceptance does not mean guest setup succeeded.

For create, enter a lowercase Haven label such as `haven1` or the full hostname `haven1.hvn.nz` at the prompt. Press Enter to use the request's hostname. The chosen value is validated before provider access and does not change the request file. For noninteractive use, pass `--hostname haven1` to create instead of prompting.

The controller is stateless: **record the selected hostname and server ID**. If the selected hostname differs from the request file, supply `--hostname haven1` to subsequent `status` and `delete` commands; otherwise they target the request file's hostname. Delete still requires the exact server ID and confirmation.

Each Haven's subdomain, such as `haven1.hvn.nz`, is delegated to an authoritative DNS server (Knot) on the Haven VM. The controller authenticates to Azure and refuses to proceed if any record set exists at the label, below it, or at the nameserver name `ns-<label>.hvn.nz`. Labels are therefore limited to 60 characters. After creation it waits up to five minutes for the matching server to report `started`, not processing, and a public primary IPv4, then checks the names again. It creates two record sets using conditional create: first an A record `ns-<label>.hvn.nz` pointing to the VM, then an NS record `<label>.hvn.nz` pointing to that name. The nameserver name is outside the delegated zone, so no glue records are required. It prints the server ID immediately after Voyager accepts creation, then reports each created record and the intended HTTPS URL. It does not publish IPv6, verify DNS propagation, issue a certificate or confirm guest readiness. On 2026-12-19, create and delete created and removed both delegation record sets in the live Azure zone.

Existing DNS records block creation rather than being overwritten or adopted. If a VM is created but IP allocation or DNS fails, **do not repeat create**. The error reports the VM ID and any confirmed records; inspect Voyager and Azure manually, including any uncertain DNS write. DNS changes are not rolled back automatically; the delete command removes them as described under Teardown.

**Create automatically formats two disks on the new VM.** It sends bootstrap first and sacred second, and assumes Voyager places them at QEMU SCSI targets 2 and 3 respectively. This is a pilot-specific assumption, not a documented Voyager guarantee. The guest checks the exact device links, expected sizes, mounts, partitions, holders and signatures before formatting. It uses ext4 and mounts by UUID at `/srv/haven/bootstrap` and `/srv/haven/sacred`. Only disposable unencrypted test data is permitted.

The guest-local `guest/init-storage.py` runs through cloud-init once on a newly created VM; it is not applied retroactively. A local attempt marker prevents a second run, including after a partial failure. Do not remove the marker to retry: diagnose, explicitly tear down the disposable VM and create a fresh one. On the guest, inspect the result with:

```sh
cloud-init status --long
cat /var/lib/haven/storage-ready
findmnt --mountpoint /srv/haven/bootstrap
findmnt --mountpoint /srv/haven/sacred
sudo grep -F 'Haven storage initialization' /var/log/cloud-init-output.log
```

The marker confirms only that initialization reported both mounts, not that guest services or the Haven are ready. If it is absent, inspect `/var/log/cloud-init.log` and `/var/log/cloud-init-output.log`; these may contain sensitive operational information. Do not put credentials in the guest script or user data. The fstab entries use `nofail`; do not manually write to either disk path without verifying its mount.

Cloud-init schedules `haven-first-boot.service` without waiting for it. A successful cloud-init status therefore only means the job was queued, not that First Run succeeded. Check the service and its journal for the result.

After successful disk initialization, `guest/setup-runtime.py` installs Debian's `docker.io`, `docker-cli` and `containerd` packages using the configured Debian repositories. First Run installs the `docker-compose` package used by `haven-app`. Package versions are not pinned, and repository access is required. The installer masks daemon startup until their settings and systemd guards are installed. Docker's data-root and containerd's root are placed under `/srv/haven/bootstrap/runtime`. Both services require the bootstrap mount and check its saved filesystem UUID at startup; losing the mount stops the services. A pre-existing runtime or configuration causes setup to stop rather than migrate or overwrite it.

Package index refresh retries transient failures and stops if any repository remains unavailable; installation retains the preconfigured package configuration files without prompting. If runtime setup fails, leave the daemon masks in place, inspect the logs and rebuild a fresh disposable VM rather than rerunning the first-boot scripts.

On the guest, check runtime setup with:

```sh
cat /var/lib/haven/runtime-ready
systemctl status docker.service containerd.service --no-pager
docker info --format '{{.DockerRootDir}}'
containerd config dump | grep '^root = '
```

The runtime marker is written only after the services start and the configured storage paths are checked. Inspect cloud-init output and `journalctl -u docker -u containerd` if it is missing.

## Guest First Run

During guest FirstRun provisioning, `[Haven]` messages on the VM console show each stage starting, completing or failing. Long stages report that they are still working every 30 seconds, with elapsed time, including package installation, image downloads/builds, DNS propagation and identity-service initialization. These are liveness updates, not proof of readiness; the guest reports HTTPS readiness only after its local trusted HTTPS check passes. The same progress messages appear in `journalctl -u haven-first-boot.service -u haven-pilot.service`. Progress messages do not include credentials or the claim code.

The guest installs and starts Debian's `systemd-timesyncd` and requires a synchronized system clock. It then writes `/etc/ssh/sshd_config.d/00-haven.conf` with `PasswordAuthentication no` and `KbdInteractiveAuthentication no`, checks the configuration with `sshd -t`, reloads `ssh.service`, and fails unless `sshd -T` reports both settings as `no`. SSH accepts keys only and is intended for pilot troubleshooting. Disabling password login has not yet been verified on a live Haven. It then installs UFW and replaces any firewall rules the provider image shipped with: it resets UFW, denies inbound and routed traffic by default, allows outbound traffic, allows inbound IPv4 TCP 22, UDP and TCP 53, and TCP 80 and 443, turns UFW logging off so blocked-packet messages do not fill the console, and enables UFW. Setup fails if UFW does not report itself active. It requires exactly one public IPv4 on a guest interface; if Voyager uses a public address not present on a guest interface, setup fails rather than guessing. It then configures Knot as the authoritative server for the Haven zone on that address and 127.0.0.1. The zone contains apex and wildcard A records, NS and SOA records naming `ns-<label>.hvn.nz`, and CAA records allowing only Let's Encrypt. Zone updates are accepted only from 127.0.0.1, only with a locally generated TSIG key, and only for TXT records at `_acme-challenge`. Responses are rate-limited. The guest waits up to 30 minutes for the base and `auth` names to resolve to its address. It queries the IPv4 resolvers listed in `/etc/resolv.conf` directly with `kdig`, ignoring loopback addresses and the VM's own address, so the hosts file and the local Knot server cannot satisfy the check; setup fails if no such resolver is configured. It then uses Let's Encrypt DNS-01, through certbot's `dns-rfc2136` plugin and the local Knot server, to obtain one certificate for `<hostname>` and `*.<hostname>`. Additional application hostnames therefore need no DNS or certificate changes. Port 80 only redirects Haven names to HTTPS. Allow inbound IPv4 ports 53 (UDP and TCP), 80 and 443 and outbound NTP (UDP 123), DNS, HTTPS and package-registry access in any provider firewall. Docker-published ports, including NGINX's 80 and 443, bypass UFW rules; only NGINX publishes ports. Verify provider and host firewall behavior before deployment. No IPv6 ports or DNS records are intentionally published.

SSH access remains owner-managed: the owner loads the private key for the provider's SSH key with `ssh-add`. For disposable pilot provisioning, `pilot-status` uses normal CA-verified HTTPS to read the guest's single ED25519 public host key and records it for the exact hostname in `known_hosts`, replacing only that hostname's existing entries after validating the response. This is an explicit weaker trust path than reading the fingerprint through the provider console; public DNS or TLS compromise could substitute the key. Do not use this enrollment for general or production SSH access. Never use `ssh-keyscan` alone to verify a key. In the VS Code app, SSH refuses unknown hosts and loaded keys must be loaded again after each container restart; see [Optional pilot apps](../docs/architecture.md#optional-pilot-apps).

NGINX, FirstRun, Homepage, Authentik server/worker and PostgreSQL share one Docker bridge. Only NGINX publishes host ports. This network is **not** an isolation boundary between the containers; FirstRun sends the password and bootstrap token to Authentik over HTTP on this bridge, and other containers on the bridge can reach Homepage directly. NGINX mounts `/srv/haven/bootstrap/first-run/config/apps` for per-app server configurations written by `haven-app`; it is initially empty. Optional apps run on the separate `haven-apps` bridge, which NGINX joins at `10.249.0.254`. The `auth` HTTPS route is available only after successful FirstRun. The Authentik 2026.11.0, Homepage 2.9.1, PostgreSQL 16, NGINX 1.30 and Python 3.13 base images are pinned by digest in `guest/setup-first-run.py`. Debian packages and packages installed when building FirstRun are not pinned.

First Run allows up to 15 minutes for Authentik containers to become healthy at each worker startup; a temporary unhealthy status during initialization does not immediately fail the build. It also waits for the Authentik flows and embedded outpost needed by Homepage, and for Homepage's container health check. Once those prerequisites are ready and the guest has checked trusted HTTPS locally, the VM writes a random five-digit claim code to a root-only file on the unencrypted bootstrap disk and displays it on the restricted console. `claim-code` retrieves it through a separate HTTPS endpoint only when the configured controller egress IPv4 matches the allowlist; without a verified stable controller egress address, retrieval is denied. The command prints the code to stdout, so do not capture its output in logs or tickets. The code expires after 15 minutes, is single-use, and five incorrect submissions permanently lock the claim. Limits persist across reboots. Expiry, lockout or interrupted owner setup requires a fresh deployment. Protect console access and the code.

`pilot-status` polls fixed guest progress milestones and enrolls the single ED25519 host key through normal CA-verified HTTPS. The endpoint exposes no claim code. Both endpoints are HTTPS-only and return non-cacheable responses; NGINX disables access logging on them. The claim-code route requires both the configured source IPv4 allowlist and the per-host mTLS client certificate. The certificate is public; its private key remains on the controller. The guest removes the plaintext code file at boot as well as on claim, expiry or lockout, so after a reboot the controller route cannot retrieve that code; use the still-valid code from the restricted console. Pilot host-key enrollment trusts public DNS and the public CA/TLS path, and is weaker than provider-console fingerprint verification if either is compromised. These controller notifications and enrollment have not yet been verified on a live Haven.

Visit the reported `https://<hostname>/` URL only after checking that the browser trusts the certificate and the hostname is correct. Enter **disposable test details and a disposable password only**. After the claim, FirstRun uses a temporary Authentik API token to create the supplied username as an administrator, sets its password and verifies the account. It configures an Authentik proxy provider and embedded outpost for Homepage, then revokes the token before completing; it does not persist the password. FirstRun also creates a `haven-app-admin` service account and stores its API token at `/srv/haven/sacred/secrets/haven-app-admin-token` with root-only file permissions. Its role has global view/create/change/delete permissions for Authentik Applications, proxy providers and OAuth2 providers, view permission for scope mappings and flows, view/change permissions for outposts, and view permission for certificate-key pairs. The certificate-key pair permission lets it list keypair metadata such as names and fingerprints to select the signing key for public OIDC clients such as Mail; it does not grant the separate permissions needed to read certificate or private-key contents. Havens claimed before this permission was added need a fresh deployment to install Mail. It cannot create, change or delete scope mappings, whose expressions run as Python inside Authentik; FirstRun instead creates the `Haven email without verification status` scope mapping with its temporary token, and `haven-app` attaches it to apps that need it. Havens claimed before FirstRun created this mapping need a fresh deployment to install Vaultwarden. This has not yet been verified on a freshly deployed Haven. It is not a superuser, but it can manage every Application, proxy provider, OAuth2 provider and outpost in this Authentik instance; the token is on the unencrypted sacred disk. A successful submission displays a completion message and a link to Homepage at the same hostname. NGINX checks authentication with Authentik before forwarding requests to Homepage; failures do not grant access. FirstRun is no longer available after completion. Homepage configuration is stored on the unencrypted bootstrap disk at `/srv/haven/bootstrap/first-run/config/homepage`, initially with no app links; it has no Docker socket access. A failed or interrupted claim requires a fresh disposable deployment. FirstRun saves the other owner form fields and generates an unencrypted Ed25519 SSH keypair and a local self-signed X.509 personal CA keypair in `/srv/haven/sacred/first-run`, with root-restricted permissions. These test keys are not delivered via the UI; a privileged guest operator can inspect their files. No key backup or recovery is provided.

The optional Vultr Serverless Inference key field is for an inference API key, not the Vultr account API key. FirstRun stores a supplied key in `/srv/haven/sacred/secrets/hermes/vultr-inference-api-key`, readable only by root. It does not validate the key against Vultr. `haven-app install hermes` requires the key; `haven-app install openwebui` installs Hermes first and connects Open WebUI to its API.

The Authentik bootstrap token and a random, inaccessible default-admin password are generated in the guest before the first Authentik worker starts. The worker is replaced without those bootstrap variables before FirstRun is exposed. The token is stored in a restricted guest file until the owner is provisioned and the token revoked. The bootstrap process applies only to a new Authentik database; do not reset an existing deployment to apply it.

The bootstrap disk holds ACME keys, certificates, the zone data and TSIG key, Authentik credentials and database state. The pilot zone has a single nameserver on the VM and no DNSSEC; if the VM or Knot is unavailable, the Haven's names stop resolving. Knot listens on the address found at setup and requires the bootstrap mount. Renewal requires both `haven-pilot.service` and `knot.service` to be active. Both disks are unencrypted. The renewal timer runs twice daily, reloads NGINX after a successful check and reports failures through systemd:

```sh
sudo systemctl status haven-first-boot.service haven-pilot.service haven-cert-renew.timer --no-pager
sudo journalctl -u haven-first-boot.service -u haven-pilot.service -u haven-cert-renew.service --no-pager
sudo docker ps -a --filter label=org.haven.pilot=true
sudo systemctl start haven-cert-renew.service
sudo python3 /usr/local/lib/haven/setup-first-run.py --renew-dry-run
```

The service checks renewal; it does not force issuance when a certificate is not due. The dry run uses Let's Encrypt staging to exercise renewal without replacing the live certificate. A local timer failure is not an external alert. Container crashes after startup require operator inspection. The controller's DNS success and URL are not proof that guest provisioning or HTTPS succeeded. Do not rerun first-boot scripts after a partial failure: inspect the VM, explicitly tear it down with the delete command, and deploy a fresh disposable VM.

After a successful claim, install optional apps on the VM as root. Each install downloads pinned images and can take several minutes; it reports `https://<app>.<hostname>/` when the route is verified:

```sh
sudo haven-app install filestash    # or immich, mail, hermes, openwebui, vscode, vaultwarden
sudo haven-app status
sudo haven-app recreate immich      # or --all; keeps data
sudo haven-app remove immich        # keeps data and secrets
sudo haven-app install-all          # installs every app not yet installed
sudo haven-app seed-demo            # optional fictional demo files, mail, calendar, tasks and contacts
sudo journalctl -u haven-apps.service --no-pager
```

For app development on a disposable pilot Haven, `sudo haven-app dev-reset` (or **Development reset** on `/install/`) deletes app data (except VS Code settings and extensions, and Vaultwarden vaults; projects are in `files/code/`) and reinstalls every app from the newest `guest-v*` GitHub release, including pre-releases. To test code, merge it and publish the release first. The reset replaces only `haven-app.py`, the app recipes and the demo pack, and deletes unchanged demo files, so changes to foundation scripts, including `haven-install.py`, still need a fresh VM. The release's own `.sha256` file checks download integrity, not authenticity. Behaviour and limitations are described under [Optional pilot apps](../docs/architecture.md#optional-pilot-apps).

### Open WebUI audio on an existing install

On a fresh Open WebUI v0.14.0 database, startup seeds the Vultr settings from the environment. `haven-app` puts the installer copy of the Vultr key in the root-only `/srv/haven/sacred/secrets/openwebui/app.env`, not in the Compose files. Open WebUI also stores both audio keys in its database under `state/openwebui/` on the unencrypted pilot disk and shows them to its administrator. Protect backups and other state copies as credentials, including those made before a rotation.

An already-started database keeps its existing settings on recreate, even if you have never opened the Audio page. To enable audio without resetting data, sign in as the Open WebUI administrator and open **Admin Panel > Settings > Audio**:

1. Set both speech-to-text and text-to-speech engines to **OpenAI**. Set both API base URLs to `https://api.vultrinference.com/v1` and enter the Vultr Serverless Inference key in both API key fields.
2. Set the speech-to-text model to `whisper-large-v3-turbo`, the text-to-speech model to `qwen3-tts-12hz-1.7b`, and the default voice to `aiden`. Save the settings.
3. In your personal audio settings, select English for transcription and leave automatic playback off. Use push-to-talk to transcribe a message and **Read Aloud** to hear a reply.

When rotating the audio credential, update both key fields and save; changing the installer key file alone does not change the stored keys. Open WebUI sends recordings and Read Aloud text directly to Vultr and retains recordings and generated speech in its local audio cache. See [Optional pilot apps](../docs/architecture.md#optional-pilot-apps) for the pilot limitations. Audio has not yet been verified on a live Haven.

`seed-demo` adds the fictional Nete Energy Co-op and Repair Café story described under [Demo data](../docs/architecture.md#demo-data). Install Mail first to also seed mail, calendar, tasks and contacts; Stalwart restarts twice while it runs. Photos go to `files/Pictures/Demo/`, which Immich reads as an external library and scans nightly. This has not yet been verified on a live Haven.

Store only disposable data in these apps; both disks are unencrypted. Immich mobile apps and machine learning are not available.

**Coordinate operators manually:** an inventory check is not a lock, and two independent runs can create duplicates. The script does not retain previous requests or their outcomes. After a timeout, interruption, error or unclear result, do not retry create or delete. Inspect Voyager's inventory and tasks, resolve the outcome manually and confirm it is safe before acting again. An absent server is not proof that an interrupted request will not complete later; contact Voyager if necessary.

The prior SQLite inventory is no longer used. Retain any historical inventory separately; do not delete or edit it to bypass the older controller's guard.

## Vultr provider

Vultr support is implemented against the Vultr API v2 documentation and mocked tests. Preflight, create, status and delete have run successfully against a live Vultr account. Copy `request.json.template` at the repository root to `request.json` (ignored by Git) and replace the placeholder SSH key ID. It has no `guest_bundle`, so create it with `--guest-release`. `example-vultr-request.json` is the same request with a placeholder `guest_bundle`. The request contains `region`, `plan`, `os_id` (Debian 13), `sshkey_ids`, and `disks.bootstrap` and `disks.sacred`, each with `size_gb` and `block_type` (`high_perf` 10-10,000 GB or `storage_opt` 40-40,000 GB). Voyager-only fields and `firewall_group_id` are rejected: instances are created without a Vultr firewall group, so guest UFW is the only firewall and SSH (TCP 22, key-only) is reachable from any address. Creating instances without a firewall group has not yet been verified on a live Haven. Add `VULTR_API_KEY` to `.env`; read-only commands without `--env-file` prompt for it. Restrict the key's API access control list to the operator's address in the Vultr portal.

```sh
python3 controller/haven.py validate vultr-request.json
python3 controller/haven.py preflight vultr-request.json --env-file .env
python3 controller/haven.py create vultr-request.json --env-file .env --authorize-create
python3 controller/haven.py status vultr-request.json --env-file .env
python3 controller/haven.py delete vultr-request.json --env-file .env --server-id INSTANCE_UUID --authorize-delete
```

Preflight checks that the region offers each block type and currently lists the plan, that `os_id` is a Debian 13 image, and that the SSH keys exist. Instances are created with IPv6 disabled. Quotas and prices are not checked.

Create refuses to proceed if an instance labelled with the hostname, or a volume labelled `<hostname> bootstrap` or `<hostname> sacred`, already exists. It creates both block-storage volumes, waits for Vultr to report each `mount_id`, then creates the instance with backups and DDoS protection disabled and the `haven-pilot` tag. The guest receives each volume's `/dev/disk/by-id/virtio-<mount_id>` link in its non-secret first-boot configuration. Before each live attach, the controller waits for the instance to be active and running, with `server_status: ok` and a public IPv4. It confirms each attachment before proceeding to the next volume or DNS delegation. If the attach call loses its connection, the controller polls the volume's attachment state without resending the attach request. An unconfirmed attachment stops deployment before DNS changes.

The guest waits up to 15 minutes for both links, then checks their size, partitions, holders, mounts and signatures before formatting. Vultr sizes are in GB; the guest accepts a device between the decimal and binary size. Role selection relies on Vultr's documented `mount_id` device link. On a live Vultr Debian 13 guest on 2026-12-19, each attached volume appeared as `/dev/disk/by-id/virtio-<mount_id>` pointing to the matching volume, and storage initialization and runtime setup completed. That image shipped with UFW active, denying inbound traffic except TCP 22; guest releases built before the host-firewall stage cannot complete DNS delegation on it. This guest storage support requires a guest release built from this version.

Volume and instance IDs are printed as each create is accepted. Any failure after the first volume create reports the created IDs; **do not repeat create**. Inspect Vultr and delete unwanted resources manually. Stopped instances and detached volumes continue to be billed.

Delete requires the exact instance UUID. It shows the instance, the matching volumes and the DNS records, asks for `DELETE <uuid>`, deletes DNS and waits as described under Teardown, then deletes the instance. After Vultr reports the volumes detached, it deletes both volumes and checks that no matching instance or volume remains. This **permanently deletes both volumes and their data**. It does not verify that billing stopped. Reused SSH keys are not changed.

## Teardown

Inspect the matching project and hostname first. Select the exact server ID shown by Voyager:

```sh
python3 controller/haven.py delete request.json --env-file .env --server-id 123 --authorize-delete
```

Delete requires `--env-file` with Voyager and Azure credentials. The CLI checks for one matching server and complete disk details. It also lists the Azure record sets for the Haven's names. It displays the project, server, disks and DNS records to delete, then asks the operator to type `DELETE 123`. It refuses to proceed if any record is unexpected: anything other than the delegation NS record, or A records for the delegation or legacy base, `auth` and `files` names pointing to the server's primary IPv4. After confirmation it rechecks the server inventory and confirms the DNS records are unchanged. It then deletes the NS record before the A records, using ETag-conditional requests. If any DNS deletion fails, the VM is not deleted. It then waits 330 seconds, longer than the 300-second record TTL, so cached delegations expire while the VM still holds the IP. It rechecks that the DNS records are gone and the inventory is unchanged, then sends one VM DELETE. If this wait is interrupted, wait at least five minutes before rerunning delete. It reports the returned task and a subsequent inventory observation, but **does not establish that deletion completed or billing stopped**. The command exits nonzero while that outcome is unverified. Inspect Voyager and resolve the outcome before another delete or create. Do not retry an uncertain operation merely because the server is absent from one listing.

Other external resources are not removed by this command. Identify and explicitly clean up only resources belonging to this deployment, and verify cleanup and billing with the relevant providers. Preserve anything needed for the separate reboot, persistence and independent backup/restore demonstrations.

## Tests

Run the unit tests from `controller/` as a normal user with `python3 -m unittest`. They patch system paths and ownership changes, and must not need root or write outside temporary directories. Container integration tests run only with `HAVEN_CONTAINER_TESTS=1`; the app storage permission test runs only as root with `setfacl` and `setpriv`.
