# Hosting provider environment

This document outlines the infrastructure a Haven-centric hosting provider needs before provisioning users' Havens. It is a proposed design, not an implemented deployment or a final product selection. Self-hosting will be covered separately.

The provider operates the VM provisioning tier described in the [README](../README.md). Each user's Haven remains a separate, controlled VM containing its own containerized applications, NGINX ingress, Authentik identity provider and encrypted data disks. See the [architecture](architecture.md) for the proposed pre-unlock bootstrap layer and the [Debian provisioning design](provisioning.md) for a candidate per-VM setup sequence.

## Responsibility and trust boundaries

The provider supplies compute, virtual disks, connectivity, provisioning and infrastructure operations. The user's Haven supplies application services, application identity and guest-side encryption. Shared infrastructure must not turn users' applications or databases into shared tenant services by default.

Provider administration and customer account management must be separate from each Haven's Authentik deployment. A provider portal login must not implicitly grant application access or unlock a user's disks.

Guest-side encryption protects stored data when locked, but does not prevent a privileged hypervisor operator from inspecting a running VM's memory or modifying its execution. Hosted Haven is not, by itself, a confidential-computing guarantee. Any operator-assisted recovery or key escrow would require an explicit design and user agreement; it is not assumed here.

## Required infrastructure

### Compute and virtualization

Provide hardware with virtualization support, sufficient memory, storage throughput and network capacity. Debian with KVM/QEMU and libvirt, or Proxmox VE, are candidate virtualization platforms; the initial supported platform remains to be selected. These are alternative provider implementations, not layers that must all be installed together.

The platform needs:

- A managed inventory of hypervisors and their available CPU, RAM, disk space and network resources.
- VM lifecycle APIs or restricted administrative tooling for creation, start, stop, resize, rebuild and deletion.
- Per-Haven resource allocations, quotas and I/O controls so one user's workload cannot exhaust the host.
- Private management access, host patching, firmware maintenance and a restricted recovery console.

One host can support an initial pilot with multiple Havens, but its failure affects all residents. Production availability requirements determine whether additional hosts, spare capacity, redundant power and network paths, and automated failover are needed. Do not promise high availability merely because multiple hosts exist.

### Storage

Provide a storage backend that can allocate separate OS, bootstrap and user data disks for every Haven, track ownership and enforce capacity limits. The bootstrap disk is unencrypted but contains sensitive operational state and requires protection. Local storage, replicated storage or shared storage are choices to evaluate against the availability target; a distributed storage cluster is not an automatic prerequisite.

Keep the immutable guest image lifecycle separate from persistent user disks. The guest initializes and encrypts user data disks using the user's key material; provider-side disk encryption can supplement, but must not replace, guest-side encryption.

Infrastructure prerequisites include capacity and performance monitoring, disk health alerts, growth procedures, and a documented failure/replacement process. Reserve space for snapshots, image updates and restores as well as running VMs. Define retention and sanitization procedures for deleted disks, replicas and backups.

Disks and snapshots must never be attached to another user's VM through provisioning mistakes. Backups and migration traffic need access controls and transport protection. Memory snapshots, crash dumps and suspend images can contain decrypted secrets and must not be treated as ordinary encrypted-disk backups.

### Networking and tenant isolation

Provide Internet transit, routing, address allocation and an edge firewall. Assign each Haven a defined network identity and enforce isolation between Havens and from the provider management network. VLANs, routed segments or virtual network filtering are candidate mechanisms; the exact topology remains open.

Maintain separate trust zones for public guest traffic, infrastructure management, and storage/backup traffic, using physical or logical separation appropriate to the deployment. Enforce anti-spoofing and prevent guest access to hypervisor APIs, management services and other tenants' private networks.

Choose how public traffic reaches each VM:

- **Per-Haven public addresses:** Direct routing or explicit one-to-one mappings simplify independent HTTPS and mail endpoints, but consume address space.
- **Shared public ingress:** Requires a defined tenant-routing layer and protocol-specific handling. HTTPS routing alone does not solve SMTP routing or outbound mail identity.

Preserve NGINX inside each Haven as its ingress reverse proxy. If a provider edge routing layer is added, decide whether it forwards encrypted traffic or terminates TLS; TLS termination at the provider changes the trust model and must not be assumed. SMTP and any other non-HTTP protocols need an explicit routing and NGINX stream-proxy design.

Define allowed inbound and outbound traffic for IPv4 and IPv6, including guest firewall and Docker behavior. Plan bandwidth quotas, abuse controls and a response to denial-of-service attacks, including upstream assistance where needed.

### DNS and domain management

Provide reliable authoritative DNS, either operated by the provider or through an external DNS service. Define a naming scheme for provider-assigned Haven domains and a process for verifying and connecting user-owned domains. The provider does not necessarily need to run its own DNS servers.

Provisioning needs scoped DNS automation for A/AAAA records and any required challenge records. Include record ownership, propagation checks, reconciliation and removal on deprovisioning. Do not give guests credentials that can edit other tenants' DNS zones.

Provide guest DNS resolution and reliable time synchronization; certificate validation, authentication and TOTP depend on accurate time. DNS, time and management access must remain available when individual Havens are stopped or locked.

### TLS certificate lifecycle

Provide an ACME-compatible issuance and renewal path for each Haven's app, API and authentication hostnames. The default design keeps TLS private keys and NGINX termination within the user's Haven; any alternative requires an explicit decision.

The hosting environment must support either HTTP-01 routing to the guest's unauthenticated challenge path or a narrowly scoped DNS-01 integration. A provider-operated DNS challenge service is an option that avoids distributing broad DNS API credentials. Plan certificate authority rate limits across provider-owned domains, retry/backoff behavior, staging tests and expiry alerts.

Certificates and ACME account state need protected persistence. The proposed unencrypted bootstrap layer makes ingress and identity available while user data is locked, but certificate issuance, renewal and credential protection in that state still need to be designed and demonstrated before production.

### Email-capable connectivity

Direct email hosting requires more than web ingress. Before offering it, the provider needs:

- Permitted inbound and outbound SMTP connectivity and suitable mail host addressing.
- Control of reverse DNS through its address supplier, with forward/reverse naming and outbound mail identity designed together.
- Automation or user guidance for MX, SPF, DKIM and DMARC records; DKIM private keys remain protected within the Haven.
- Mail queue and deliverability monitoring, an abuse contact, and procedures for spam complaints, compromised accounts and address reputation problems.

Shared outbound IPs couple users' reputations. Dedicated addresses or an explicitly designed relay service are options to evaluate, not assumed components. Email must not become an unauthenticated open relay, and provider abuse controls must not rely solely on browser SSO.

### Provisioning control plane and image distribution

Provide an operator-controlled provisioning service or automation runner with a durable inventory. A custom public portal is not required initially; restricted operator tooling can provide the first interface.

Record each Haven's owner reference, instance ID, host placement, disks, network assignments, DNS records, image version and lifecycle state. Use least-privilege credentials for virtualization, DNS and backup integrations, protected in a provider secrets store rather than source control or instance metadata.

Automation must be repeatable and detect partial failures. Reserve resources before use, avoid duplicate allocations, reconcile recorded state with real infrastructure, and require explicit authorization for destructive operations. Record audit events without logging user secrets.

Maintain a trusted, versioned guest-image repository and an image build/release process that verifies artifacts. Each Haven must receive a fresh instance identity and unique secrets at birth; do not clone initialized user disks or shared private keys. Container image distribution also needs a trusted source and version policy; a provider registry mirror is optional.

Define a first-boot handoff that securely establishes user ownership and key generation inside the guest. The process must not depend on embedding disk-unlock keys in provider scripts. The guest image's immutability, update and rollback mechanism remains a separate design decision.

### Provider access and operational services

Before accepting tenants, provide MFA-protected operator accounts, role-based permissions, restricted remote administration and audited emergency access. Management APIs and VM consoles must not be publicly accessible without the appropriate controls. Separate provider secrets from user keys.

Collect infrastructure metrics and actionable alerts for hosts, storage, networks, provisioning failures, backup failures and certificate expiry. Define the boundary for guest health reporting: application content, private keys and user documents must not flow into central logs. Restrict access to telemetry and set retention limits.

Provide patching and maintenance procedures, an incident response process and customer communications. Availability targets must cover planned reboots and maintenance as well as hardware failure.

### Backup and disaster recovery

Provide a backup destination in a separate failure domain with access controls and a defined retention policy. Establish recovery point and recovery time targets, then size backup bandwidth and restore capacity accordingly. Replication and snapshots do not replace independent backups.

Back up provider inventory, configuration and automation state as well as each Haven's required disks. Coordinate application-consistent backups inside the guest where necessary. Preserve guest encryption in exported disk backups and protect backup metadata; never assume that the provider can unlock restored user data.

Test a complete recovery onto replacement infrastructure, including routing, DNS and user-controlled unlock. Recovery keys and any required encryption metadata need an explicit recovery plan; keeping the only recovery copy inside the encrypted Haven is insufficient.

## Initial environment versus resilient production

| Area | Initial multi-Haven pilot | Production readiness |
| --- | --- | --- |
| Compute | One managed virtualization host with tenant quotas | Capacity and redundancy appropriate to an agreed availability target |
| Storage | Separate per-Haven disks with monitoring | Failure/replacement, growth and recovery procedures demonstrated |
| Network | Isolated guest and management traffic, controlled public routing | Capacity planning, abuse response and tested failure handling |
| Shared services | DNS, time, provisioning inventory, secrets and image source | Recoverable services that do not depend on one tenant's Haven |
| Backups | Independent backup destination and a successful restore | Scheduled restore exercises and measured recovery targets |
| Operations | Restricted operator access, audit trail and alerts | Defined maintenance, incident response and customer support |

This is a distinction in availability and operating maturity, not permission to omit isolation, secure access or backups during a pilot.

## Prerequisite acceptance checklist

- [ ] Select the initial virtualization and storage platforms and establish per-Haven resource limits.
- [ ] Demonstrate that two test Havens cannot access each other's disks, private traffic or management interfaces.
- [ ] Confirm public addressing, IPv4/IPv6 rules, DNS ownership and the ingress routing model.
- [ ] Validate SMTP connectivity and reverse DNS before promising email hosting.
- [ ] Verify image integrity and unique instance identity without cloning user secrets.
- [ ] Demonstrate interrupted provisioning recovery without duplicate resources or destructive retries.
- [ ] Resolve secure first-boot ownership, disk unlock and HTTPS bootstrap; test reboot with locked storage.
- [ ] Demonstrate certificate issuance, renewal and expiry alerting without cross-tenant DNS permissions.
- [ ] Restore a Haven from independent backup onto replacement infrastructure using the user's recovery process.
- [ ] Document provider access boundaries, retention, maintenance, incident response and availability targets.

## Decisions to resolve

Select the initial hypervisor, storage backend and public IP model; define the domain and certificate delegation model; and agree on the pilot's capacity and availability goals. User key recovery, unlock/bootstrap behavior and the immutable guest-image lifecycle remain unresolved cross-cutting requirements, not problems that the hosting layer can silently bypass.
