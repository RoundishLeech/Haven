# Pilot controller

This Python 3 standard-library CLI validates a non-secret request and uses Voyager to inspect, create and delete a pilot VM. It does not use a local controller inventory. Create sends non-secret cloud-init user data to initialize guest disks and install the Docker runtime on first boot. Guest storage initialization has been exercised on Voyager; the runtime setup has not. DNS and guest services are not configured.

The pilot disks are unencrypted: **use disposable test data only**. A VM may incur charges, and deleting it may delete its disks and data. Before creating or deleting anything, check pricing, quotas, firewall and network exposure, and the intended SSH key.

## Configuration and preflight

Keep the existing non-secret request JSON, or copy `example-request.json` to a secure operator machine and replace its placeholder project and SSH key IDs and hostname. The plan, location, image and disk offer IDs are examples, not permanent defaults. Never put credentials or other secrets in the request.

The optional non-secret `acme_email` field defaults to `hosting@hvn.nz` and is included in guest first-boot configuration. Certificate issuance is not implemented yet.

Fresh first boots record the sacred disk UUID and provide a mount-verification command for future user-data services. Those services and their startup guards are not implemented yet; recording the UUID alone does not protect writes.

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

For create, set `hostname` in the request to a single Haven label under `hvn.nz`, for example `haven1.hvn.nz`. The controller authenticates to Azure and checks for existing A, AAAA or CNAME records for the base, `auth` and `files` names before creating the VM. After creation it waits up to five minutes for the matching server to report `started`, not processing, and a public primary IPv4, checks the DNS names again, and creates three Azure A records using conditional create. It prints the server ID immediately after Voyager accepts creation, then reports each created record and the intended HTTPS URL. It does not publish IPv6, verify DNS propagation, issue a certificate or confirm guest readiness. Azure DNS functionality has not been verified against a live Azure account.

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

The marker confirms only that initialization reported both mounts, not that guest services or the Haven are ready. If it is absent, inspect `/var/log/cloud-init.log` and `/var/log/cloud-init-output.log`; these may contain sensitive operational information. Do not put credentials in the guest script or user data. The fstab entries use `nofail`; no service-start gate is implemented, so do not write service data to these paths unless the expected filesystems are verified mounted.

After successful disk initialization, `guest/setup-runtime.py` installs Debian's `docker.io`, `docker-cli` and `containerd` packages using the configured Debian repositories. Package versions are not pinned, and repository access is required. The installer masks daemon startup until their settings and systemd guards are installed. Docker's data-root and containerd's root are placed under `/srv/haven/bootstrap/runtime`. Both services require the bootstrap mount and check its saved filesystem UUID at startup; losing the mount stops the services. A pre-existing runtime or configuration causes setup to stop rather than migrate or overwrite it.

Package index refresh retries transient failures and stops if any repository remains unavailable; installation retains the preconfigured package configuration files without prompting. If runtime setup fails, leave the daemon masks in place, inspect the logs and rebuild a fresh disposable VM rather than rerunning the first-boot scripts.

On the guest, check runtime setup with:

```sh
cat /var/lib/haven/runtime-ready
systemctl status docker.service containerd.service --no-pager
docker info --format '{{.DockerRootDir}}'
containerd config dump | grep '^root = '
```

The runtime marker is written only after the services start and the configured storage paths are checked. Inspect cloud-init output and `journalctl -u docker -u containerd` if it is missing. This does not install Compose or applications, and no user-disk service-start guard is implemented.

**Coordinate operators manually:** an inventory check is not a lock, and two independent runs can create duplicates. The script does not retain previous requests or their outcomes. After a timeout, interruption, error or unclear result, do not retry create or delete. Inspect Voyager's inventory and tasks, resolve the outcome manually and confirm it is safe before acting again. An absent server is not proof that an interrupted request will not complete later; contact Voyager if necessary.

The prior SQLite inventory is no longer used. Retain any historical inventory separately; do not delete or edit it to bypass the older controller's guard.

## Teardown

Inspect the matching project and hostname first. Select the exact server ID shown by Voyager:

```sh
python3 controller/haven.py delete request.json --env-file .env --server-id 123 --authorize-delete
```

The CLI checks for one matching server and complete disk details, displays the project, server and disks, and asks the operator to type `DELETE 123`. It rechecks the inventory before sending one DELETE. It reports the returned task and a subsequent inventory observation, but **does not establish that deletion completed or billing stopped**. The command exits nonzero while that outcome is unverified. Inspect Voyager and resolve the outcome before another delete or create. Do not retry an uncertain operation merely because the server is absent from one listing.

DNS and other external resources are not removed by this command. Identify and explicitly clean up only resources belonging to this deployment, and verify cleanup and billing with the relevant providers. Preserve anything needed for the separate reboot, persistence and independent backup/restore demonstrations.
