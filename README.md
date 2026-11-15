# Haven

Haven is a self-contained virtual machine intended to house and run an individual's applications and data. Its applications are accessed through web interfaces and APIs, and its services run in Docker containers.

This repository is at the concept stage. The architecture below describes project goals, not features that are already implemented. Open decisions should be resolved before treating them as implementation requirements.

## Design principles

- **Self-contained:** Haven runs as a virtual machine that brings together an individual's applications and data. It is intended for both local and hosted environments.
- **Web and API access:** User-facing access is provided through web applications and APIs. Haven also accepts standard email traffic directly.
- **Existing open-source applications:** Haven uses existing open-source applications to provide its capabilities, rather than building those applications from scratch.
- **Immutable operating system:** The VM's operating system is immutable and separate from application runtime dependencies. Docker manages those dependencies as part of the containerized services.
- **User-controlled encrypted storage:** User data is stored on virtual disks within the VM, encrypted with the user's keys.
- **Containerized services:** Applications and supporting services run in Docker containers rather than being installed directly into the operating system.

## Intended capabilities

Haven is intended to provide a range of personal services, including:

- Email hosting, with an application such as Roundcube for webmail access.
- Directory browsing, with an application such as Filestash.
- AI agent harnesses.
- Document authoring and storage.
- Generation and storage of the user's security keys and encryption certificates.

These are goals; the services, interfaces, and deployment details remain to be designed.

## Architecture overview

Haven has two architectural tiers:

1. **VM provisioning:** The virtual machine is provisioned in a provider-specific manner. Deployment is intended primarily for self-hosted or Haven-centric hosting environments, rather than AWS or Azure. A vanilla Debian or Proxmox environment is a likely host, but specific platforms and provisioning mechanisms have not yet been selected.
2. **The user's Haven:** Inside the VM, each user's Haven is a controlled environment set up from scratch when it is created. Its operating system, containerized services, and encrypted storage form the internal environment described below, separate from provider-specific provisioning.

```text
Users / API clients             Email servers
        |                            |
        | Web applications and APIs  | Standard email traffic
        +-------------+--------------+
                      v
           VM network boundary and firewall
                      |
                      v
              NGINX reverse proxy
                      |
                      v
     Docker containers: applications and supporting services
                      |
                      v
            Encrypted virtual disks: user data
```

- **Ingress:** NGINX is the reverse proxy for ingress. Haven should also provide firewall functionality. Haven accepts email traffic directly, including SMTP; the exact protocols, proxy configuration, network rules, and service exposure remain to be defined.
- **Runtime:** Docker runs the services and manages their runtime dependencies. The immutable VM operating system provides the underlying host environment.
- **Identity and authentication:** Haven envisions using the open-source Authentik project as a single identity provider for access to Haven. The intended approach is common authentication at the reverse proxy: unauthenticated web clients are redirected to Authentik's SSO page, then returned to the requested application after authentication. This aims to reduce application-specific authentication configuration; integration details and API authentication remain to be designed. MFA methods are to be confirmed, with TOTP likely initially and WebAuthn later. Recovery options remain to be defined.
- **Storage:** Virtual disks hold user data and are encrypted with the user's keys. Disk layout, encryption, key management, backup, and recovery are not yet specified.
- **Keys and certificates:** Haven should generate and store security keys and encryption certificates. How these are protected and recovered, including the keys needed to unlock storage, remains to be designed.

## Provisioning

See the [Debian provisioning design](docs/provisioning.md) for a proposed host and guest setup sequence, candidate components, and unresolved decisions.

The [hosting provider environment](docs/hosting-provider.md) describes infrastructure prerequisites for operating multiple isolated Havens. A separate self-hosting environment document is planned.

## Open design questions

- Which virtualization platforms and Haven-centric hosting environments should be supported, and how should provider-specific provisioning work?
- How will the user unlock encrypted storage at startup and recover it if keys are lost?
- Which email protocols are required, and how will NGINX proxy them?
- What firewall behavior and network exposure are required, including interactions with Docker networking?
- How will the immutable operating system and containerized services be updated and rolled back?
- How will APIs authenticate, and how will applications integrate with proxy authentication where additional configuration is needed?
- Which MFA methods and recovery options will be supported?
- What are the authorization, backup, and disaster-recovery requirements?
- Which capabilities should be included in the first usable release?
