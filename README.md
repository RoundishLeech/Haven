# Haven

Haven is a self-contained virtual machine intended to house and run an individual's applications and data. Its applications are accessed through web interfaces and APIs, and its services run in Docker containers.

This repository is at the concept stage. The architecture below describes project goals, not features that are already implemented. Outstanding work and decisions are tracked in [GitHub Issues](https://github.com/RoundishLeech/Haven/issues).

## Initial pilot

The first planned vertical slice is an operator-provisioned pilot VM on Voyager Hosting in New Zealand, using Debian 13. It will delegate a subdomain such as `haven1.hvn.nz` from Azure DNS to an authoritative DNS server on the VM, and use a Let's Encrypt base and wildcard certificate. NGINX, Authentik and a basic file browser will run in containers with private Docker networking. Hosting-provider integrations are to be kept separate. The controller also has an experimental Vultr backend; its preflight, create, status and delete commands have run against a live Vultr account.

The pilot will use separate bootstrap and user disks **without encryption**. It is not for end users or sensitive data. This is a planned pilot, not an implemented service; the immutable guest OS and user-controlled encrypted storage remain project goals. The [pilot controller](controller/README.md) provides catalog preflight and an experimental Voyager creation operation, but does not deploy a complete Haven.

## Design principles

- **Self-contained:** Haven runs as a virtual machine that brings together an individual's applications and data. It is intended for both local and hosted environments.
- **Web and API access:** User-facing access is provided through web applications and APIs. Haven also accepts standard email traffic directly.
- **Existing open-source applications:** A core ethos of Haven is to reuse open-source software, promote maintainers' projects and make good use of their functionality within a preconfigured secure environment, rather than building those applications from scratch.
- **Immutable operating system:** The VM's operating system is immutable and separate from application runtime dependencies. Docker manages those dependencies as part of the containerized services.
- **User-controlled encrypted storage:** User data is stored on virtual disks within the VM, encrypted with the user's keys.
- **Containerized services:** Applications and supporting services run in Docker containers rather than being installed directly into the operating system.

## Intended capabilities

Haven is intended to provide a range of personal services, including:

- Email hosting. The optional Mail pilot uses Stalwart as the mail server and Bulwark as the webmail client, with Authentik sign-in and one owner mailbox on the Haven's delegated subdomain. It is for disposable, local test messages only: SMTP listeners are not exposed, remote recipients are not delivered, and mail DNS is unchanged.
- Directory browsing, with an application such as Filestash.
- AI agent harnesses.
- Document authoring and storage.
- Generation and storage of the user's security keys and encryption certificates.

Except for the private Mail pilot, these are goals, not implemented services. Public email hosting is not implemented.

## Architecture overview

Haven has two architectural tiers:

1. **VM provisioning:** The virtual machine is provisioned in a provider-specific manner. Deployment is intended primarily for self-hosted or Haven-centric hosting environments, rather than AWS or Azure. Debian and Proxmox are candidate hosts.
2. **The user's Haven:** Inside the VM, each user's Haven is a controlled environment set up from scratch when it is created. Its operating system, containerized services, and encrypted storage form the internal environment described below, separate from provider-specific provisioning.

The proposed guest uses an immutable OS image, an unencrypted bootstrap disk for ingress and authentication, and separate encrypted user data disks. Bootstrap services are intended to run while user data remains locked. See the [architecture and unlock diagrams](docs/architecture.md) for the trust boundaries and startup sequence.

- **Ingress:** NGINX is the proposed reverse proxy for ingress. Haven should also provide firewall functionality and accept standard email traffic directly.
- **Runtime:** Docker runs the services and manages their runtime dependencies. The immutable VM operating system provides the underlying host environment.
- **Identity and authentication:** Haven envisions using the open-source Authentik project as a single identity provider. The intended approach is common authentication at the reverse proxy: unauthenticated web clients are redirected to Authentik's SSO page, then returned to the requested application after authentication.
- **Storage:** Separate user data disks are encrypted with the user's keys. The unencrypted bootstrap disk contains sensitive operational state and requires protection.
- **Keys and certificates:** Haven should generate and store security keys and encryption certificates under user control.

## Provisioning

See the [Debian provisioning design](docs/provisioning.md) for a proposed host and guest setup sequence and candidate components.

The [hosting provider environment](docs/hosting-provider.md) describes infrastructure prerequisites for operating multiple isolated Havens.
