# Haven bootstrap and storage architecture

This is the current design direction, not an implemented system or a complete security design. It separates the services needed to authenticate and unlock a Haven from the user's encrypted data, avoiding a dependency on that data to start those services. Outstanding work and decisions are tracked in [GitHub Issues](https://github.com/RoundishLeech/Haven/issues).

## Deployment and storage

```mermaid
flowchart TB
    User["User"]
    Signup["Separate sign-up and commerce site"]
    Provisioner["Provider or self-hosted provisioning"]
    DNS["DNS and certificate services"]

    User -->|"Select configuration and commit"| Signup
    Signup -->|"Authorized non-secret configuration"| Provisioner
    Provisioner -->|"Creates VM, disks and networking"| VM
    Provisioner -->|"Configures DNS as applicable"| DNS
    User -->|"HTTPS"| Firewall
    DNS -.->|"DNS and certificate issuance"| Ingress

    subgraph VM["User's Haven VM"]
        Firewall["Network boundary and firewall"]
        subgraph OS["OS disk: immutable OS image"]
            Flatcar["Flatcar candidate: read-only OS and A/B updates"]
        end
        subgraph Bootstrap["Unencrypted bootstrap disk: sensitive state"]
            Ingress["NGINX ingress"]
            Identity["Authentik and required identity services"]
            Unlock["Unlock interface and privileged unlock utility"]
            BootstrapState["Bootstrap configuration, runtime state and protected secrets"]
        end
        subgraph Data["Encrypted user data disks"]
            UserData["Persistent user and application data"]
        end
        Apps["Optional application containers"]

        Flatcar -.->|"Runs container runtime and services"| Ingress
        Firewall --> Ingress
        Ingress --> Identity
        Ingress --> Unlock
        Ingress -->|"After unlock"| Apps
        Identity -.->|"Authorizes unlock request"| Unlock
        Unlock -->|"Unlocks and mounts"| Data
        Apps -->|"After mount"| UserData
        BootstrapState -.-> Identity
        BootstrapState -.-> Ingress
        BootstrapState -.-> Unlock
    end
```

The sign-up site is outside the Haven and provides configuration to provisioning; it is not the Haven's identity provider or an unlock authority. DNS and certificate issuance are shown conceptually.

- **OS disk:** An immutable guest OS is the goal. Flatcar Container Linux is a candidate with read-only OS components and A/B updates, not a fully unwritable disk. The container runtime is part of the guest environment; application dependencies remain in containers.
- **Bootstrap disk:** An unencrypted disk holds the minimum state needed to start ingress, authentication, and the unlock interface while user data is locked. It is sensitive even without user documents: identity databases and sessions, TLS keys, service credentials, configuration, logs, images and writable layers may reside there.
- **User data disks:** Separate encrypted disks hold user data and application persistence. Storage-dependent applications must not start or write to fallback paths until the correct disks are unlocked and mounted. LUKS2/dm-crypt is a candidate, not a selected implementation.

## Container storage and service layout

Guest application and infrastructure services are deployed as containers. Docker is the selected runtime for the pilot; the host OS still supplies the runtime, mount management and other essential host tooling. The pilot uses unencrypted bootstrap and user disks and is limited to disposable test data. Encrypting the user disk and unlocking it are later goals, not pilot capabilities.

The design separates services by when their storage is available:

```text
/srv/haven/
├── bootstrap/                    Unencrypted bootstrap disk
│   ├── runtime/
│   │   ├── docker/               Docker data-root
│   │   └── containerd/           containerd image/snapshot storage
│   ├── config/                   Bootstrap stack and non-secret configuration
│   ├── secrets/                  Bootstrap service credentials and TLS keys
│   └── state/                    Bootstrap service and identity state
└── sacred/                       User disk; encrypted in the target design
    ├── config/                   User stack and non-secret configuration
    ├── secrets/                  User-service secrets
    ├── state/                    User-service persistent state
    └── files/                    User files
        ├── photos/               Immich originals (uploads and library)
        └── Pictures/             Owner's photos; Immich external library (read-only)
```

Confirmed user-file decisions:

- `files/` is the owner's personal files root. Filestash has read/write access to all of it, including `files/photos/`.
- Immich keeps its originals in `files/photos/`. Installing Immich also creates `files/Pictures/`, which Immich reads, without changing it, as an external library; see [Optional pilot apps](#optional-pilot-apps). Its database, thumbnails, transcoded video, profile images and backups go in `state/immich/`; machine learning is disabled. Changing Immich-managed files outside Immich can leave its database out of step; the owner has accepted this risk.
- Each app keeps its persistent state in `state/<app>/` and its secrets in `secrets/<app>/`.
- The pilot keeps the example 20 GiB sacred disk.

On fresh pilot VMs, guest setup verifies the disks before creating the sacred layout and the separate non-login Linux accounts `haven-filestash`, `haven-immich`, `haven-openwebui` and `haven-hermes`. The accounts own their own state directories; secrets are root-only. Newer app recipes create their matching non-login account and state directory when installed. POSIX ACLs grant Filestash read/write access to `files/`, grant Immich traversal of `files/` and read/write access to `files/photos/`, and grant Hermes read-only access to `files/`. Installing VS Code grants its account read/write access to `files/`, recursively. Default ACLs apply to new files and directories under those paths, subject to their creation modes. Open WebUI and Mail have no user-file access. These accounts and directories do not install or start apps; the owner installs apps with `haven-app` after the claim.

Bootstrap services and their required Compose files, configuration, secrets and persistent state must be available before user-disk unlock. User services can keep their Compose files, configuration, secrets and state on the user disk and start only after it is unlocked and verified. A service's files can be moved between the two layouts as its security or availability needs change, but moving required bootstrap state to the user disk makes that service unavailable until unlock.

Docker and containerd storage belong on the bootstrap disk, configured before the runtime starts or pulls images. Docker `data-root` alone may not relocate containerd image and snapshot storage; configure and verify the paths for the selected runtime. User data must use explicit mounts from the user disk, not default Docker volumes or container writable layers. The bootstrap mount must be verified before starting the runtime, and user mounts before starting dependent services; automatic container restarts must not bypass those checks or write to fallback directories.

Both disks may contain sensitive material: `.env` files, credentials, identity state, TLS keys, logs and container metadata need restricted access and protected backups. Runtime images and caches are distinct from state needed for recovery. Encrypting files only provides at-rest protection if their keys are protected separately; placing the key beside the data does not achieve that separation.

## Pilot networking, naming and first run

The pilot uses a single shared Docker bridge network for NGINX, Authentik, FirstRun and future application containers. Only NGINX publishes host ports. Containers on the shared network can communicate directly, including with databases; this is not a database isolation boundary. NGINX uses Docker's network DNS and dynamic upstream resolution for FirstRun. Authentik's unconfigured setup interface is not publicly exposed, and the `auth` route is available only after a successful claim. Optional apps run on a second Docker bridge, `haven-apps` (`10.249.0.0/24`), created at setup. NGINX joins it at the fixed address `10.249.0.254`; app containers join only this network and publish no ports. App containers can reach each other and the internet on this bridge; it is not an isolation boundary between apps. It is not a Docker `internal` network because container-name resolution failed on internal networks in testing and Hermes needs outbound HTTPS to Vultr Serverless Inference. App web interfaces use recipe-defined NGINX hostnames and require the completed claim and Authentik forward-auth before proxying. Mail's authenticated JMAP operations use Stalwart bearer tokens; its discovery paths are reachable without a token as required by JMAP clients, and browser CORS is limited to the webmail origin.

The operator controls `hvn.nz` in Azure DNS. The operator-side controller coordinates DNS updates through Azure's API using narrowly scoped credentials supplied locally; Azure credentials are not placed in guest user-data. The controller's Voyager status exposes VM IP addresses, Its create operation uses local `.env` Azure configuration to delegate the Haven's subdomain to the VM. Its delete operation removes that delegation before deleting the VM. On 2026-12-19 the controller created and then deleted both delegation records in the live Azure zone during a Vultr deployment. Publish only address families whose connectivity and security are verified.

```text
Operator controller                       New Haven VM
  |-- accept final Haven name                  |
  |-- Voyager: create VM with hostname ------->|
  |-- wait for allocated IP                    |-- initialize guest
  |-- Azure: ns-<label> A + <label> NS        |-- serve <label>.hvn.nz zone (Knot)
  |-- report DNS configured and HTTPS URL      |-- wait for delegated DNS
                                              |-- generate local ACME/TLS keys
                                              |-- DNS-01 via local Knot (TSIG)
                                              |-- obtain base + wildcard certificate
  Controller -- HTTPS status + host key -----> NGINX -> FirstRun
  Controller -- allowlisted mTLS claim code --> NGINX -> FirstRun
  User -- HTTPS owner claim -----------------> NGINX -> FirstRun
                                              |-- owner and secret setup
                                              |-- disable FirstRun on completion
```

The final Haven name is collected by the controller before creating the VM and passed as non-secret user-data; no temporary hostname or controller-to-FirstRun webhook is required. The controller polls fixed guest progress milestones and retrieves the public SSH host key through CA-verified HTTPS. It retrieves the claim code from a separate endpoint requiring both the controller's configured stable public egress IPv4 and a per-deployment mTLS client certificate. OpenSSL 3 generates the client identity locally; its private key stays in a gitignored directory and only the public certificate is passed in guest configuration. FirstRun collects first name, surname, preferred first name, external email, external mobile and the Authentik username, and handles first-provisioning secret generation and storage, not hostname selection. The pilot uses disposable test data because its disks are unencrypted.

### Optional pilot apps

Homepage provides an **Install apps** tile linking to `https://<hostname>/install/`. NGINX requires a completed owner claim and the same Authentik forward-auth check as Homepage. The page lists the Filestash, Immich, Mail, Hermes Agent, Open WebUI, VS Code and Vaultwarden recipes; installation requires a same-origin POST with a confirmation token. It starts a background `haven-app install <app>` job, displays its status and refreshes while the job runs. Only one web installation runs at a time. The install tile is retained when apps are installed or removed. This interface does not accept user-supplied Compose files or expose removal and recreation of individual apps. The planned design for user-installed apps, including how apps request platform resources, support tiers and Hermes-assisted installs, is in [app-contract.md](app-contract.md).

FirstRun provisions `haven-install.socket` and `haven-install.service`. The Python service runs as root on the guest to reuse `haven-app` and its host storage checks; it is not another container and does not listen on TCP. The socket lives under the root-only `/run/haven-install/` directory. Only its socket file is bind-mounted into NGINX, read-only, with permissions allowing the container's worker to connect. Homepage has no Docker socket or installer credentials. Job status and root-only logs are stored in `bootstrap/first-run/state/install-jobs/`; after a service restart unfinished jobs are marked interrupted, not silently retried. Operators inspect the log and use `haven-app` to resolve incomplete cleanup. Docker daemon access effectively grants control over the host. Installation and removal must not delete user files on the sacred disk.

`haven-app` (`guest/haven-app.py`, linked as `/usr/local/sbin/haven-app`) installs, recreates and removes Filestash, Immich, Mail, Hermes Agent, Open WebUI, VS Code and Vaultwarden from root on the VM after a completed claim. Recipes and Compose files are in `guest/apps/<app>/`; images are pinned by digest. A recipe with `"build": true` has its image built on the VM from the recipe's `Dockerfile`, whose base image is pinned by digest; `install` and `recreate` rebuild it without the build cache, so packages installed on top of the base are not pinned. Each install renders the Compose project to `sacred/config/<app>/`, generates secrets in `sacred/secrets/<app>/`, and starts containers according to their recipe's runtime identity. Hermes's image starts as root to initialize s6, then maps its `hermes` user to Haven's non-login `haven-hermes` UID/GID; its gateway runs as that user. Each app install creates the required Authentik proxy and OIDC providers and applications using the `haven-app-admin` token, adds proxy providers to the embedded outpost, writes `bootstrap/first-run/config/apps/<app>.conf`, validates and reloads NGINX, verifies that unauthenticated requests are redirected to Authentik and that the recipe's blocked paths return 403, retrying each until the NGINX reload takes effect or the check times out, and adds the app to Homepage. A failed install removes what it created except data and secrets. `remove` keeps `state/<app>/` and `secrets/<app>/`. `haven-apps.service` starts installed apps after `haven-pilot.service` and continues past individual app failures. `install-all` installs every app in the installed recipes that is not already installed and continues past individual failures. Installing Open WebUI also installs its Hermes dependency; Hermes cannot be removed while Open WebUI remains installed. If a recipe's Linux account or its state or secrets directory is missing, `install` creates them, so a newer release can add an app.

Haven uses open-source apps as their upstream projects designed them. It adds no runtime wrappers, glue commands or shim services between apps. `haven-app` is install and deployment tooling: at install it configures an app only through that app's own configuration, API or admin tooling, for example secrets, SSO, libraries and API keys. At runtime apps reach each other only through features they provide themselves, such as REST APIs, JMAP and API keys. When no installed app provides a needed function, another app does it, for example a Hermes scheduled task or a cron job, rather than Haven-specific code.

`haven-app dev-reset` is a **destructive development tool for disposable pilot Havens, not a user feature**. It is available on every pilot Haven, including as **Development reset** on `/install/`. That form needs a confirmation checkbox, and the reset runs as an installer job like an installation. The reset:

1. Picks the newest published `guest-v*` GitHub release, including pre-releases, and downloads `haven-guest.tar.gz`. It checks the archive against the release's `.sha256` file. Because the checksum comes from the same release, this checks download integrity, not authenticity. A release whose `haven-app` lacks `install-all` is rejected before any change.
2. Tears down every app whose configuration exists: its Homepage entry, NGINX route, Authentik applications and providers, and containers. Apps have no per-app DNS records; the wildcard zone and certificate cover them. If any teardown fails, the reset stops before deleting data or replacing code.
3. Deletes the contents of each app's `state/<app>/` and generated secrets, keeping the FirstRun Vultr Serverless Inference key and all of `state/vscode/` (VS Code settings and extensions) and `state/vaultwarden/` (Vaultwarden vaults). User files under `files/`, including Immich originals in `files/photos/`, are kept, except unchanged demo files (see [Demo data](#demo-data)). Immich's database is deleted, so it no longer tracks those originals.
4. Replaces `haven-app.py`, `apps/` and the demo pack `demo/` from the release. The running `haven-app` performs the copy, so a reset from a release without demo pack support installs the new `haven-app` but not `demo/`; a second reset installs it. Foundation scripts, including `haven-install.py`, are unchanged; changing them needs a fresh VM.
5. Runs the new `haven-app install-all`.

There is no backup or rollback. After a reset job, `haven-install.service` exits and systemd restarts it on the next request, so the page shows the new app list.

Haven enables the authorization-code grant when creating Authentik OIDC providers. Public clients use Authentik's built-in `authentik Self-signed Certificate` so resource servers can verify tokens through JWKS; confidential clients retain Authentik's default HS256 signing.

- Filestash uses Authentik forward auth only. Its passthrough identity provider maps every signed-in session to the local backend rooted at `files/`; its admin console is locked by an invalid password hash and `/admin` is blocked at NGINX. Sharing is disabled.
- Open WebUI uses forward auth and trusts `X-Haven-Email` and `X-Haven-Name`, which NGINX sets from Authentik's response and which overwrite client-supplied values. The first signed-in user becomes its administrator. Its OpenAI-compatible connection targets the Hermes API server; Ollama is disabled. Push-to-talk transcription uses Vultr Serverless Inference `whisper-large-v3-turbo`. Manual Read Aloud sends reply text to Vultr's `qwen3-tts-12hz-1.7b` model, with `aiden` as the default voice. Open WebUI sends recordings directly to Vultr. Select English in Open WebUI's audio settings; automatic playback remains off.
  - On a fresh database, Open WebUI v0.14.0 seeds its audio settings from the environment at startup. `haven-app` puts the Vultr key in the root-only `secrets/openwebui/app.env`, not in the Compose files. Open WebUI also stores the audio keys in its database under `state/openwebui/` on the unencrypted pilot disk and exposes them in its admin audio settings. Treat backups and copies of that state as credential-bearing, including copies made before a key rotation. The shared-network/header-auth exposure risk is tracked in [#85](https://github.com/RoundishLeech/Haven/issues/85).
  - Recreate does not replace existing audio settings, even if the owner never opened the Audio settings page. Use [Open WebUI's admin audio settings](../controller/README.md#open-webui-audio-on-an-existing-install) to configure an existing install or rotate its audio keys without resetting data. Update both audio keys when rotating; replacing the key file alone does not update the database.
  - Open WebUI keeps uploaded recordings and generated speech in its audio cache under `state/openwebui/`; pruning is tracked in [#138](https://github.com/RoundishLeech/Haven/issues/138). Audio has not yet been verified on a live Haven.
- Hermes Agent uses Vultr Serverless Inference with the `deepseek-v4.1-flash-1214` model. FirstRun accepts an optional Vultr Serverless Inference API key and stores it in the root-only file `/srv/haven/sacred/secrets/hermes/vultr-inference-api-key`; installing Hermes requires that key. The agent's shell runs inside the Hermes container as its non-root user, without a Docker socket. It has a read-only bind mount of `/srv/haven/sacred/files` at `/files` and starts its terminal there. Hermes is available at `https://hermes.<hostname>` through NGINX forward auth and its own Authentik OIDC login. The Open WebUI-to-Hermes API uses a separate generated bearer key and is not published on a host port. Hermes joins the shared `haven-apps` network, so it can communicate with peer app containers and the internet; this network is not an isolation boundary. Read-only access prevents file modification, not reading or transmission of file contents to the inference provider.
- Immich uses forward auth and, behind it, Authentik OIDC (HS256, confidential client, auto-launch). `haven-app` creates the Immich administrator with the owner's FirstRun email so the first OIDC sign-in links to it. Password login, OIDC auto-registration and machine learning are disabled. Install and recreate also mount `files/Pictures/` read-only at `/pictures` and grant the `haven-immich` account read access to it with POSIX ACLs, including default ACLs for new files. If the install record has no Pictures library, `haven-app` creates one: it enables password login, recreates the Immich server, signs in as the administrator with the generated password from `secrets/immich/haven.json`, creates an external library named **Pictures** for `/pictures`, starts a scan, signs out, and then disables password login and recreates the server again, including after a failure. Existing installs get the library with `haven-app recreate immich`. Immich scans the library nightly at 00:00 in the container's time zone; file watching is off, so photos added to `files/Pictures/` appear after the next scan or a manual scan under Administration > External Libraries. Immich does not change files in an external library. The external library has not yet been verified on a live Haven. Immich reaches `auth.<hostname>` through NGINX on `haven-apps`. Mobile apps are not supported because forward auth blocks their API access.
- VS Code is [code-server](https://github.com/coder/code-server) at `https://vscode.<hostname>`. Its image is built on the VM from the pinned `codercom/code-server` base, adding command-line tools listed in `guest/apps/vscode/Dockerfile`; the image's `sudo` rule and setuid `fixuid` are removed, and the container runs as the non-login `haven-vscode` UID/GID with all capabilities dropped and `no-new-privileges`. Authentik forward auth is the only sign-in; code-server's own password is disabled. Its home, holding settings and extensions, is `state/vscode/`. code-server runs with `--enable-remote-storage`, so browser state, including extension sign-ins such as GitHub Copilot, is stored in `state/vscode/` and shared across browsers. There is no keyring in the container, so these secrets are stored unencrypted, are readable by processes running as `haven-vscode`, and are kept by dev-reset. Workspace Trust is disabled with `--disable-workspace-trust`, so every folder opened is trusted without a prompt, and its tasks, debug configurations and extensions can run automatically. `files/` is mounted read/write at `/files`; install creates `files/code/`, which code-server opens by default, for projects (one subfolder each) and `.code-workspace` files. It has no Docker socket. Its terminal can reach peer app containers and the internet on `haven-apps`. Extensions come from Open VSX, not Microsoft's marketplace. code-server runs under one `ssh-agent` per container, started as `haven-vscode`; code-server, its terminals and extensions share it through `SSH_AUTH_SOCK`. The agent socket is in a private directory under the container's `/tmp`, not on the sacred disk. Haven does not load keys or store passphrases: the owner keeps SSH keys, `config` and `known_hosts` in `/home/coder/.ssh` (`state/vscode/.ssh`, kept by recreate and dev-reset) and loads a passphrase-protected key with `ssh-add`. Loaded keys are lost when the container restarts and must be loaded again. While a key is loaded, any process running as `haven-vscode`, including extensions and coding agents, can use it. The image sets `StrictHostKeyChecking yes` in `/etc/ssh/ssh_config.d/00-haven.conf`, so SSH refuses hosts without a matching `known_hosts` entry; a user `~/.ssh/config` can override it. The SSH agent and host-key setting have not yet been verified on a live Haven.
- Vaultwarden 1.38.0 is a Bitwarden-compatible store for passwords and passkeys for external sites, at `https://vaultwarden.<hostname>`. It runs as the non-login `haven-vaultwarden` UID/GID with all capabilities dropped and `no-new-privileges`; its database and attachments are in `state/vaultwarden/`. Sign-in is SSO-only through Authentik OIDC (RS256, confidential client, PKCE, `offline_access` refresh tokens); Vaultwarden's password and passkey login, self-registration, invitations, password hints, Send and icon downloads are disabled, and its `/admin` page is disabled and blocked by NGINX, as is `/icons`. The first SSO sign-in creates the user's vault; Vaultwarden still requires a master password to encrypt it, and trusted-device encryption lets enrolled devices unlock without it. Authentik's email scope marks addresses as unverified, so this app's provider uses the `Haven email without verification status` mapping, created by FirstRun, which omits `email_verified`; removing the app leaves the mapping in place. The web vault is behind forward auth; `/api`, `/identity`, `/notifications`, `/events` and `/attachments` bypass forward auth so Bitwarden browser extensions and desktop and mobile apps, configured with the server URL `https://vaultwarden.<hostname>`, can use Vaultwarden's own tokens. This configuration has not yet been verified on a live Haven.
- Mail is an optional private pilot: Stalwart stores and serves one mailbox on the Haven hostname, and Bulwark provides browser webmail. FirstRun saves the Authentik username so `haven-app` can pre-create that matching mailbox as a Stalwart administrator; the username must be a local part or use the Haven hostname as its domain. Bulwark and Stalwart's admin/account pages use Authentik OIDC; NGINX also requires Authentik for both web UIs. Stalwart logs to the container console. Its JMAP endpoint is reachable through `mail.<hostname>` with authenticated JMAP operations and CORS limited to `webmail.<hostname>`. SMTP listeners are removed after setup, no container ports are published, and remote-recipient delivery is routed locally instead of to external mail servers. No MX or other mail DNS records are changed. The temporary Stalwart recovery credential is removed after setup. Mail data is on the unencrypted pilot disk and must contain disposable test messages only.

The FirstRun Vultr Serverless Inference key is separate from the Vultr account API key. FirstRun stores it only in the root-only Hermes secret file, separate from the owner profile. It does not validate the key or contact Vultr.

The pilot claim uses a cryptographically random five-digit, single-use code generated on the guest and stored in a root-only file on the unencrypted bootstrap disk, not in user-data or general logs. It is also displayed on the restricted VM console. A separate HTTPS endpoint returns it only to the configured controller egress IPv4 and after mTLS client-certificate verification; a missing egress setting disables retrieval, while invalid egress configuration is rejected before VM creation. The controller command prints the code to stdout, which must not be captured in logs or tickets. The plaintext file is removed at boot and on claim, expiry or lockout. The code expires 15 minutes after the HTTPS UI is ready and locks after five incorrect attempts; expiry and lockout survive restarts and require a fresh deployment. This short code is a temporary workaround, not a substitute for Authentik-based validation in the longer term. FirstRun is a guest container, not the public sign-up or commerce site; it stops after successful completion and the proxy serves a static completion page.

After a successful pilot claim, FirstRun saves the test owner details and Authentik username, and generates a disposable SSH keypair and a local, self-signed X.509 CA keypair for the owner's future personal certificates. Public trust and a dedicated CA service such as step-ca are not required for this personal CA. Authentik is configured separately; its unconfigured setup interface is not exposed publicly, and a successful claim does not imply an Authentik owner account exists. Key access through the UI, redundancy and recovery are not implemented. Keys stay out of user-data and logs. These are separate from the publicly trusted ingress ACME and TLS keys.

The pilot pins Authentik 2026.11.0, NGINX 1.30, PostgreSQL 16 and the FirstRun Python base image by digest. Host packages and packages installed inside the FirstRun image are not pinned, except Falco, which is pinned by package version.

For a selected Haven name `havenname`, the final base hostname is `havenname.hvn.nz`. The operator delegates `havenname.hvn.nz` to an authoritative DNS server on the Haven VM, which owns the zone. Applications use dedicated hostnames such as `auth.havenname.hvn.nz` and `filebrowser.havenname.hvn.nz`. The zone's wildcard A record and a certificate with subject alternative names `havenname.hvn.nz` and `*.havenname.hvn.nz` cover them without per-application DNS or certificate changes. A wildcard covers one label only. For the pilot the zone has one nameserver on the VM, no DNSSEC, and CAA records managed by the guest.

Let's Encrypt supplies certificates. The controller passes the configurable, non-secret ACME contact (default `hosting@hvn.nz`) to the guest. After the controller delegates the zone to the allocated IP, the guest waits for the expected public resolution. It then performs DNS-01 validation by publishing challenge TXT records in its own zone, using a TSIG key that is accepted only from localhost. ACME account and TLS private keys are generated and retained on the guest; neither Azure credentials nor private keys are passed between the guest and controller. The claim code is generated only after the guest verifies trusted HTTPS locally. A systemd timer checks certificate renewal and reloads NGINX. On 2026-12-09 the operator reported a fresh Voyager deployment completing delegated DNS, wildcard issuance and the dashboard. On 2026-12-19 an in-guest `systemctl reboot` of a claimed Vultr pilot with Filestash and Open WebUI installed remounted both volumes and restarted the guest services and apps, with their data intact. Renewal dry run has not been live-tested.

The controller reports DNS configuration separately from guest readiness: a created VM or DNS record does not establish successful TLS issuance or FirstRun availability. Its pilot status poll uses fixed progress milestones and a strict response schema. Host-key enrollment uses the single ED25519 public key returned over normal CA-verified HTTPS and replaces only entries for the exact hostname after response validation. This trusts public DNS and TLS and is weaker than provider-console fingerprint verification if either is compromised; it is intended only for disposable pilot automation. Status and claim-code responses are HTTPS-only and non-cacheable, and NGINX disables their access logs. The claim-code route also checks the controller's mTLS client certificate and source IP. These notifications and enrollment have not yet been verified on a live Haven.

### Demo data

`sudo haven-app seed-demo` adds an optional, fictional story for demonstrations: the owner is general manager of Nete Energy Co-op, an invented community energy cooperative in Mol, Belgium, which hosts a monthly Repair Café. It is never seeded automatically; there is no install option. The pack is `guest/demo/` and is installed with the guest release at `/usr/local/lib/haven/demo/`. All text is in English, all people and organisations are invented, and email addresses use `example.*` domains. Dates are relative to the first seed day, which is stored in `sacred/state/demo-data/manifest.json`, so later runs keep the same dates. Times use the `Europe/Brussels` time zone.

- **Files:** PDFs and text files go to `files/Demo/`, and 18 photos go to `files/Pictures/Demo/` with `CREDITS.txt`. The photos are CC0 or public-domain images from Wikimedia Commons; their sources are in `guest/demo/photos/manifest.json`, and their metadata, including EXIF, was removed. File modification times are set to story dates. PDFs are rendered from text on the VM with Helvetica and Courier, so only Windows-1252 characters are supported. Existing files are never overwritten.
- **Mail, calendar, tasks and contacts:** If Mail is installed, `seed-demo` sets a new random Stalwart recovery admin credential, recreates Stalwart, and signs in to the owner's account through Stalwart's master-user syntax (`<owner address>%admin`). It imports 34 plain-text messages into Inbox and Sent, some with PDF or photo attachments, and creates calendar events, tasks and contacts over JMAP. It then clears the credential and recreates Stalwart again, including after a failure. Tasks appear in Bulwark only after **Settings > Calendar > Enable tasks** is turned on. The JMAP ids are recorded in `state/mail/demo-seed.json`.
- **Reruns:** A rerun creates only items that are missing, including items the owner deleted. It reports how many items were created, already present or left unchanged, and exits with an error if any were rejected.
- **Development reset:** dev-reset deletes demo files whose SHA-256 still matches the manifest, then their empty folders and the manifest. Changed demo files and `files/Pictures/` are kept. Mail data is deleted with the rest of Mail's state.

Seeding mail, calendar, tasks and contacts, and showing demo photos in Immich, have not yet been verified on a live Haven.

### Malware scanning and runtime monitoring

ClamAV and Falco run as host services, not containers, because both need direct access to the VM's filesystem or kernel. Guest setup installs them on fresh VMs; `haven-app dev-reset` does not add them to existing Havens. This has not yet been tested on a live VM.

- **Scheduled malware scan:** Debian's `clamav` and `clamav-freshclam` packages are installed, and `clamav-freshclam.service` keeps signatures updated. `haven-malware-scan.timer` runs `haven-malware-scan.service` nightly between 02:30 and 03:00 (missed runs run at next boot). It first verifies both disk mounts, then runs `clamscan --recursive --infected --cross-fs=no` over `/srv/haven/bootstrap` and `/srv/haven/sacred`. `--cross-fs=no` skips other filesystems mounted beneath them, such as Docker's overlay mounts of running containers; their layers are scanned in place on the bootstrap disk. The scan is report-only: it does not move or delete files. Detections and scan errors are written to the journal and leave the unit failed (`systemctl --failed`, `journalctl -u haven-malware-scan.service`).
- **Scan isolation:** clamscan parses untrusted files, so it runs as the `clamav` user with only `CAP_DAC_READ_SEARCH`, which lets it read every file regardless of ownership or ACLs but not write. systemd sandboxing makes the filesystem read-only and removes network access. The unit sets no memory limit, so its journal summary records peak usage. ClamAV's Docker guide recommends 3 GiB minimum and 4 GiB preferred. Scanning does not block uploads; on-access scanning (`clamonacc`) needs a resident `clamd` and is not enabled. ClamAV's default file and scan size limits apply, so content beyond them, such as most of a large video, is not scanned.
- **Runtime monitoring:** Falco 0.45.2 is installed from Falco's signed apt repository using the modern eBPF driver (`falco-modern-bpf.service`). The repository signing key (fingerprint `478B2FBBC75F4237B731DA4365106822B35B1B1F`) ships in the guest bundle as `guest/falcosecurity-B35B1B1F.asc` instead of being downloaded on the VM. Automatic rule updates through `falcoctl` are disabled. If Falco is not running without restarts 20 seconds after it starts, setup logs a warning to the guest setup journal and continues without it. Falco uses its default rules and its container plugin, which reads container metadata through the Docker socket. Alerts go only to the journal through syslog (`journalctl -u falco-modern-bpf.service`). Falco alerts and does not block. Default rules are not tuned for Haven; VS Code terminals and Hermes are expected to trigger shell-in-container alerts.

## Unlock and startup

```mermaid
sequenceDiagram
    actor User
    participant OS as Guest OS and runtime
    participant Proxy as NGINX
    participant IdP as Authentik
    participant Unlock as Unlock interface and privileged utility
    participant Disk as Encrypted user data disks
    participant Apps as Storage-dependent applications

    OS->>Proxy: Start bootstrap ingress
    OS->>IdP: Start identity services and required state
    OS->>Unlock: Start unlock service
    Note over Disk,Apps: User data remains locked and applications are not started
    User->>Proxy: Connect over HTTPS
    Proxy->>IdP: Authenticate user
    IdP-->>User: Authentication succeeds
    User->>Proxy: Request unlock with separate user-controlled secret
    Proxy->>Unlock: Forward authorized unlock request and secret
    Unlock->>Unlock: Validate authorization and target disk
    Unlock->>Disk: Unlock and mount using secret
    Disk-->>Unlock: Mount ready
    Unlock->>OS: Signal storage readiness
    OS->>Apps: Start applications after required mounts are verified
    Apps-->>User: Applications available through ingress
```

This illustrates the intended dependency order, not a chosen protocol or implementation. Authentication authorizes a request; it does not itself supply the cryptographic key. A separate user-controlled secret or equivalent key mechanism is needed to unlock storage. Initial disk creation and user ownership establishment are distinct first-run steps, not shown as a completed unlock flow.

If authentication, certificate availability, authorization, unlock, or mount verification fails, the user data stays locked and dependent applications do not start. Provide safe retry and recovery paths without formatting an existing disk or logging secrets. A reboot returns to the locked state unless a separately designed unlock mechanism changes that behavior.

## Security boundaries

- **Bootstrap trust:** The unencrypted disk and its backups need strict access controls, integrity protection, minimal data, secret management, patching and recovery. Selective encryption only protects files if the key is protected separately. Compromising bootstrap services or their mutable configuration could allow an attacker to impersonate users or capture a subsequently supplied unlock secret.
- **Boot and runtime integrity:** Read-only OS components and A/B updates improve consistency but do not alone verify the boot chain or protect mutable state, container images and configuration.
- **Least privilege:** The unlock utility needs narrowly scoped device and mount privileges and access to only the intended disks. Do not give the public-facing proxy or identity provider the Docker socket or disk access. Restrict its interface, authorize each request, and prevent it from mounting arbitrary paths or devices.
- **Secrets and recovery:** Disk-unlock material must not be put in sign-up data, environment variables, host provisioning metadata or logs. Recovery must not assume the provider can unlock user data.
- **HTTPS and identity bootstrap:** A trusted HTTPS connection must be available before a user submits credentials or an unlock secret, without requiring the encrypted user disks.
- **Locked-state exposure:** Only the minimum bootstrap endpoints should be accessible before unlock. Firewall controls must account for Docker and IPv4/IPv6, and sensitive application data must not spill onto the bootstrap disk.
- **Hosting trust:** Encryption protects user data at rest while locked, not against a privileged hypervisor operator inspecting memory or modifying a running VM, nor against guest compromise after unlock. This design does not claim confidential computing.

The details above are prerequisites for a secure implementation, not guarantees that the conceptual architecture already provides them.

## References

- [Flatcar: immutability, updates and rollbacks](https://www.flatcar.org/docs/latest/getting-started/learning-series/immutability-updates-rollbacks/)
- [Flatcar: customizing Docker](https://www.flatcar.org/docs/latest/orchestrate/containers/customizing-docker/)
- [Authentik: backup and restore](https://docs.goauthentik.io/sys-mgmt/ops/backup-restore/)
- [Docker Engine security](https://docs.docker.com/engine/security/)
- [ClamAV: memory requirements](https://docs.clamav.net/manual/Installing/Docker.html#memory-ram-requirements)
- [Falco: install on a host](https://falco.org/docs/setup/packages/)
