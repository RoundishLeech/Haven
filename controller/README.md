# Pilot controller

This Python 3 standard-library CLI validates a non-secret request and uses Voyager to inspect, create and delete a pilot VM. It does not use a local controller inventory. Create sends non-secret cloud-init user data to initialize the guest disks, install Docker and run the guest First Run Process. The controller also creates Azure DNS records. Only guest storage initialization has been exercised on Voyager; the combined deployment and Azure DNS have not been live-tested.

The pilot disks are unencrypted: **use disposable test data only**. A VM may incur charges, and deleting it may delete its disks and data. Before creating or deleting anything, check pricing, quotas, firewall and network exposure, and the intended SSH key.

## Configuration and preflight

Keep the existing non-secret request JSON, or copy `example-request.json` to a secure operator machine and replace its placeholder project and SSH key IDs. Its hostname is the default for the create prompt and the default target for status and delete. The plan, location, image and disk offer IDs are examples, not permanent defaults. Never put credentials or other secrets in the request.

The optional non-secret `acme_email` field defaults to `hosting@hvn.nz` and is included in guest first-boot configuration.

Fresh first boots record both disk UUIDs. First Run provisioning and its service verify both mounts and are stopped by systemd if either mount or Docker stops.

Copy `.env.template` to `.env` and enter the Voyager token and Azure tenant ID, subscription ID, resource group, client ID and client secret as unquoted values. Use a dedicated Azure service principal with permissions limited to the `hvn.nz` DNS zone. The file is read only when explicitly supplied with `--env-file .env`; read-only commands without it prompt for the Voyager token. Create requires the file and all Azure values. The file supports blank lines, comments starting with `#`, and one entry per supported key. It does not expand variables or support quoted values. Missing or invalid files cause an error rather than falling back to a prompt. `.env` is ignored by Git, but that does not protect an already tracked file, backups, or other copies. Store it with restricted access and never commit or share it. Credentials are stored in plaintext.

```sh
python3 controller/haven.py validate request.json
python3 controller/haven.py preflight request.json --env-file .env
```

Preflight checks project access, plan, visible location, Debian 13 image compatibility and additional-disk offers. Catalog availability does not guarantee provisioning. An HTTP 403 is an authorization failure, not an empty catalog. Credentials are sent to the fixed Voyager HTTPS origin; redirects are not followed.

## Inspect and create

```sh
python3 controller/haven.py status request.json --env-file .env
python3 controller/haven.py create request.json --env-file .env --authorize-create
```

Status queries Voyager for matching servers in the configured project and their disks. It reports all matches and warns about incomplete details. Server status does not establish guest readiness; disk IDs do not establish guest device mapping. Create checks the catalog, project SSH keys and project server inventory and refuses a matching hostname before sending one billable POST. It prints the returned server ID; acceptance does not mean guest setup succeeded.

For create, enter a lowercase Haven label such as `haven1` or the full hostname `haven1.hvn.nz` at the prompt. Press Enter to use the request's hostname. The chosen value is validated before provider access and does not change the request file. For noninteractive use, pass `--hostname haven1` to create instead of prompting.

The controller is stateless: **record the selected hostname and server ID**. If the selected hostname differs from the request file, supply `--hostname haven1` to subsequent `status` and `delete` commands; otherwise they target the request file's hostname. Delete still requires the exact server ID and confirmation.

The controller authenticates to Azure and checks for existing A, AAAA or CNAME records for the base, `auth` and `files` names before creating the VM. After creation it waits up to five minutes for the matching server to report `started`, not processing, and a public primary IPv4, checks the DNS names again, and creates three Azure A records using conditional create. It prints the server ID immediately after Voyager accepts creation, then reports each created record and the intended HTTPS URL. It does not publish IPv6, verify DNS propagation, issue a certificate or confirm guest readiness. Azure DNS functionality has not been verified against a live Azure account.

Existing DNS records block creation rather than being overwritten or adopted. If a VM is created but IP allocation or DNS fails, **do not repeat create**. The error reports the VM ID and any confirmed records; inspect Voyager and Azure manually, including any uncertain DNS write. DNS changes are not rolled back automatically and the delete command does not remove DNS records. Independently verify record ownership and explicitly clean them up if needed.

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

After successful disk initialization, `guest/setup-runtime.py` installs Debian's `docker.io`, `docker-cli` and `containerd` packages using the configured Debian repositories. Package versions are not pinned, and repository access is required. The installer masks daemon startup until their settings and systemd guards are installed. Docker's data-root and containerd's root are placed under `/srv/haven/bootstrap/runtime`. Both services require the bootstrap mount and check its saved filesystem UUID at startup; losing the mount stops the services. A pre-existing runtime or configuration causes setup to stop rather than migrate or overwrite it.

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

The guest installs and starts Debian's `systemd-timesyncd` and requires a synchronized system clock. It verifies that NGINX serves the HTTP-01 webroot locally, then waits up to 30 minutes for the base, `auth` and `files` names to resolve to the same public IPv4 assigned to a guest interface. It then uses Let's Encrypt HTTP-01 on port 80 to obtain one trusted certificate for all three names. If Voyager uses a public address not present on a guest interface, this check fails rather than guessing. Allow inbound IPv4 ports 80 and 443 and outbound NTP (UDP 123), DNS, HTTPS and package-registry access. Docker-published ports can bypass host firewall rules; verify provider and host firewall behavior before deployment. No IPv6 ports or DNS records are intentionally published.

NGINX, FirstRun, Homepage, Authentik server/worker and PostgreSQL share one Docker bridge. Only NGINX publishes host ports. This network is **not** an isolation boundary between the containers; FirstRun sends the password and bootstrap token to Authentik over HTTP on this bridge, and other containers on the bridge can reach Homepage directly. The `auth` HTTPS route is available only after successful FirstRun; the `files` route and file application are not implemented. The Authentik 2026.11.0, Homepage 2.9.1, PostgreSQL 16, NGINX 1.30 and Python 3.13 base images are pinned by digest in `guest/setup-first-run.py`. Debian packages and packages installed when building FirstRun are not pinned.

First Run allows up to 15 minutes for Authentik containers to become healthy at each worker startup; a temporary unhealthy status during initialization does not immediately fail the build. It also waits for the Authentik flows and embedded outpost needed by Homepage, and for Homepage's container health check. Once those prerequisites are ready and the guest has checked trusted HTTPS locally, the VM writes a random five-digit claim code **only to its restricted console**. Access the console promptly: the code expires after 15 minutes, is single-use, and five incorrect submissions permanently lock the claim. Limits persist across reboots. Expiry, lockout or interrupted owner setup requires a fresh deployment. Protect access to the console and do not copy the code into logs or tickets.

Visit the reported `https://<hostname>/` URL only after checking that the browser trusts the certificate and the hostname is correct. Enter **disposable test details and a disposable password only**. After the claim, FirstRun uses a temporary Authentik API token to create the supplied username as an administrator, sets its password and verifies the account. It configures an Authentik proxy provider and embedded outpost for Homepage, then revokes the token before completing; it does not persist the password. A successful submission displays a completion message and a link to Homepage at the same hostname. NGINX checks authentication with Authentik before forwarding requests to Homepage; failures do not grant access. FirstRun is no longer available after completion. Homepage configuration is stored on the unencrypted bootstrap disk at `/srv/haven/bootstrap/first-run/config/homepage`, initially with no app links; it has no Docker socket access. A failed or interrupted claim requires a fresh disposable deployment. FirstRun saves the other owner form fields and generates an unencrypted Ed25519 SSH keypair and a local self-signed X.509 personal CA keypair in `/srv/haven/sacred/first-run`, with root-restricted permissions. These test keys are not delivered via the UI; a privileged guest operator can inspect their files. No key backup or recovery is provided.

The Authentik bootstrap token and a random, inaccessible default-admin password are generated in the guest before the first Authentik worker starts. The worker is replaced without those bootstrap variables before FirstRun is exposed. The token is stored in a restricted guest file until the owner is provisioned and the token revoked. The bootstrap process applies only to a new Authentik database; do not reset an existing deployment to apply it.

The bootstrap disk holds ACME keys, certificates, Authentik credentials and database state. Both disks are unencrypted. The renewal timer runs twice daily, reloads NGINX after a successful check and reports failures through systemd:

```sh
sudo systemctl status haven-first-boot.service haven-pilot.service haven-cert-renew.timer --no-pager
sudo journalctl -u haven-first-boot.service -u haven-pilot.service -u haven-cert-renew.service --no-pager
sudo docker ps -a --filter label=org.haven.pilot=true
sudo systemctl start haven-cert-renew.service
sudo python3 /usr/local/lib/haven/setup-first-run.py --renew-dry-run
```

The service checks renewal; it does not force issuance when a certificate is not due. The dry run uses Let's Encrypt staging to exercise renewal without replacing the live certificate. A local timer failure is not an external alert. Container crashes after startup require operator inspection. The controller's DNS success and URL are not proof that guest provisioning or HTTPS succeeded. Do not rerun first-boot scripts after a partial failure: inspect the VM, explicitly tear it down, clean up its DNS records, and deploy a fresh disposable VM.

**Coordinate operators manually:** an inventory check is not a lock, and two independent runs can create duplicates. The script does not retain previous requests or their outcomes. After a timeout, interruption, error or unclear result, do not retry create or delete. Inspect Voyager's inventory and tasks, resolve the outcome manually and confirm it is safe before acting again. An absent server is not proof that an interrupted request will not complete later; contact Voyager if necessary.

The prior SQLite inventory is no longer used. Retain any historical inventory separately; do not delete or edit it to bypass the older controller's guard.

## Teardown

Inspect the matching project and hostname first. Select the exact server ID shown by Voyager:

```sh
python3 controller/haven.py delete request.json --env-file .env --server-id 123 --authorize-delete
```

The CLI checks for one matching server and complete disk details, displays the project, server and disks, and asks the operator to type `DELETE 123`. It rechecks the inventory before sending one DELETE. It reports the returned task and a subsequent inventory observation, but **does not establish that deletion completed or billing stopped**. The command exits nonzero while that outcome is unverified. Inspect Voyager and resolve the outcome before another delete or create. Do not retry an uncertain operation merely because the server is absent from one listing.

DNS and other external resources are not removed by this command. Identify and explicitly clean up only resources belonging to this deployment, and verify cleanup and billing with the relevant providers. Preserve anything needed for the separate reboot, persistence and independent backup/restore demonstrations.
