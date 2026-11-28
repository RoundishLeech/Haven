# Haven bootstrap and storage architecture

This is the current design direction, not an implemented system or a complete security design. It separates the services needed to authenticate and unlock a Haven from the user's encrypted data, avoiding a dependency on that data to start those services.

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

The sign-up site is outside the Haven and provides configuration to provisioning; it is not the Haven's identity provider or an unlock authority. A self-hosted setup may need a different entry point. DNS and certificate issuance are shown conceptually: the challenge, renewal, credential storage, and communication paths remain to be designed.

- **OS disk:** An immutable guest OS is the goal. Flatcar Container Linux is a candidate with read-only OS components and A/B updates, not a fully unwritable disk. Writable configuration, runtime state, updates, and logs need explicit placement. The container runtime is part of the guest environment; application dependencies remain in containers.
- **Bootstrap disk:** An unencrypted disk holds the minimum state needed to start ingress, authentication, and the unlock interface while user data is locked. It is sensitive even without user documents: identity databases and sessions, TLS keys, service credentials, configuration, logs, images and writable layers may reside there. Exact placement and any separately encrypted files remain design decisions.
- **User data disks:** Separate encrypted disks hold user data and application persistence. Storage-dependent applications must not start or write to fallback paths until the correct disks are unlocked and mounted. LUKS2/dm-crypt is a candidate, not a selected implementation.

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

This illustrates the intended dependency order, not a chosen protocol or implementation. Authentication authorizes a request; it does not itself supply the cryptographic key. A separate user-controlled secret or equivalent key mechanism is needed to unlock storage. Its provisioning, transport, handling, recovery and possible alternatives remain to be designed. Initial disk creation and user ownership establishment are distinct first-run steps, not shown as a completed unlock flow.

If authentication, certificate availability, authorization, unlock, or mount verification fails, the user data stays locked and dependent applications do not start. Provide safe retry and recovery paths without formatting an existing disk or logging secrets. A reboot returns to the locked state unless a separately designed unlock mechanism changes that behavior.

## Security boundaries and unresolved work

- **Bootstrap trust:** The unencrypted disk and its backups need strict access controls, integrity protection, minimal data, secret management, patching and recovery. Selective encryption only protects files if the key is protected separately. Compromising bootstrap services or their mutable configuration could allow an attacker to impersonate users or capture a subsequently supplied unlock secret.
- **Boot and runtime integrity:** Read-only OS components and A/B updates improve consistency but do not alone verify the boot chain or protect mutable state, container images and configuration. Define a trusted boot, image verification, update and rollback strategy, including its limitations on the chosen host.
- **Least privilege:** The unlock utility needs narrowly scoped device and mount privileges and access to only the intended disks. Do not give the public-facing proxy or identity provider the Docker socket or disk access. Restrict its interface, authorize each request, and prevent it from mounting arbitrary paths or devices.
- **Secrets and recovery:** Do not put disk-unlock material in sign-up data, environment variables, host provisioning metadata or logs. Design secure entry and transient handling, credential rotation and revocation, and an independently stored and tested recovery key. Back up identity, certificates, encryption metadata and user data appropriately without assuming the provider can unlock them.
- **HTTPS and identity bootstrap:** Specify certificate issuance and renewal while locked, protection of TLS and DNS credentials, initial ownership, MFA, and identity-provider recovery without requiring the encrypted user disks. A trusted HTTPS connection must be available before a user submits credentials or an unlock secret.
- **Locked-state exposure:** Only the minimum bootstrap endpoints should be accessible before unlock. Apply firewall rules that account for Docker and IPv4/IPv6, rate limiting, monitoring and safe failure behavior. Decide the placement of Docker images, layers, logs and volumes so sensitive application data cannot spill onto the bootstrap disk.
- **Hosting trust:** Encryption protects user data at rest while locked, not against a privileged hypervisor operator inspecting memory or modifying a running VM, nor against guest compromise after unlock. This design does not claim confidential computing.

The details above are prerequisites for a secure implementation, not guarantees that the conceptual architecture already provides them.

## References

- [Flatcar: immutability, updates and rollbacks](https://www.flatcar.org/docs/latest/getting-started/learning-series/immutability-updates-rollbacks/)
- [Flatcar: customizing Docker](https://www.flatcar.org/docs/latest/orchestrate/containers/customizing-docker/)
- [Authentik: backup and restore](https://docs.goauthentik.io/sys-mgmt/ops/backup-restore/)
- [Docker Engine security](https://docs.docker.com/engine/security/)
