# Provisioning a Haven on Debian

This document is an initial design, not an installation guide. It describes one possible provider-specific provisioning path on a vanilla Debian host with administrative scripting access. The guest deployment is not implemented. In particular, a standard Debian installation is not an immutable Haven guest image.

For the guest's proposed three-disk bootstrap architecture, see the [architecture and unlock diagrams](architecture.md). For shared infrastructure, see the [hosting provider environment](hosting-provider.md). Outstanding work and decisions are tracked in [GitHub Issues](https://github.com/RoundishLeech/Haven/issues).

## Voyager pilot observations

On 2026-11-28, operator-run authenticated requests listed an Auckland location, Debian 13 image version 59 and project-specific plans. The image was visible, not deprecated, reported SSH-key support and listed cloud-init version v2. Memory - Small (plan 39) listed Debian 13 and Auckland, with 2 vCPUs, 8 GiB RAM and a 50 GiB OS disk; its enabled additional-disk count limit was seven. The additional-disk offer 1 listed that plan and location. The offer's reported 20 GiB maximum was disabled, not an enforced limit.

The operator selected a prototype configuration with a 50 GB bootstrap disk and a 20 GB user-data disk, and reported prices of $36.96/month for the server and $13.30/month for the two disks, before 15% tax. These are point-in-time quotes, not guarantees of billing or proof that stopping the VM stops charges. All pilot disks are unencrypted and must contain only test data.

The operator's unauthenticated `/auth` request returned 401, and authenticated project and catalog requests succeeded from their browser. The general `/plans` endpoint returned 403; the project-specific plans endpoint succeeded. The controller environment could not resolve the API hostname, so these results were not independently reproduced there. Catalog entries do not establish successful provisioning, disk persistence or device mapping. The [pilot controller](../controller/README.md) includes a read-only preflight and an experimental create operation; see the controller documentation for its verified scope.

## Boundaries and prerequisites

The **host provisioning tier** creates and connects the VM and its virtual disks. The **user's Haven** is the guest environment, initialized for the user and responsible for its services and encrypted data. Proxmox or a Haven-centric provider could implement the provisioning tier differently without changing the intended guest architecture.

Before provisioning, the operator needs a Debian host with KVM-capable hardware and virtualization enabled, adequate CPU, memory and disk space, network connectivity, and a domain under their control. Public services also need appropriate IP addressing or port forwarding and firewall rules; some home connections use carrier-grade NAT or block incoming ports. DNS administration and, for automated DNS challenges, a supported DNS provider API are external dependencies. A hosted VM's administrator can potentially access guest memory and observe data while it is in use; disk encryption alone does not protect against a malicious host.

## Candidate components

### 1. Create the virtual machine

- **KVM and QEMU** provide virtualization; **libvirt** manages VMs, networks and storage; **virt-install** or the libvirt API can create the VM from a script. KVM access and guest architecture compatibility are prerequisites.
- Build or obtain a trusted, versioned Haven guest image and verify its integrity. It must provide the intended immutable OS and an update/rollback mechanism; an ordinary writable Debian cloud image could be used for an early experiment but does not meet that goal by itself.
- A first-boot mechanism such as **cloud-init**, if included in the guest image, can pass non-secret instance configuration and initiate setup. Each instance needs an identity, CPU and memory allocation, disks, networking and a restricted recovery/administration path. Keep passwords, private keys and disk-unlock material out of cloud-init metadata, logs and host-side scripts.
- Bridged or routed networking, or NAT with explicit port forwarding, can be used according to the host environment. Provisioning must account for both IPv4 and IPv6 and limit exposed services.

### 2. Configure storage

- Attach an OS disk for the guest image, an unencrypted bootstrap disk for the minimum pre-unlock services and their state, and one or more separate encrypted user data disks (for example, raw or qcow2 backed by host storage). Disks need adequate capacity and reliable identification inside the guest.
- Inside the guest, a candidate stack is **LUKS2/dm-crypt** for encrypted block devices, managed with **cryptsetup**, with a filesystem and mount points on the unlocked devices. The user must have control of the key material. Do not format a disk until its identity and initial state have been verified.
- Keep user application data, databases and volumes on appropriately protected storage; ensure it is unlocked and mounted before dependent containers start. Bootstrap identity services require their own state while user data is locked: protect that sensitive unencrypted state and prevent user data from spilling onto bootstrap storage.
- Encrypted, independently recoverable backups and tested restoration are required, including recovery of encryption keys. Snapshots alone are not a backup, and application-consistent database backups require coordination. Lost keys may make encrypted data unrecoverable.

### 3. Install and run Docker

- The guest image needs **Docker Engine**, **containerd**, the Docker CLI and the **Compose plugin**, or an equivalent versioned deployment mechanism. Prefer baking the runtime into the immutable guest image and updating it through the image lifecycle rather than installing it ad hoc on every boot. Application dependencies live in container images, not as host OS packages.
- Service configuration and image versions for NGINX, Authentik and selected applications must be versioned. Persistent volumes, startup ordering, secrets handling and container update/rollback are required. Do not expose the Docker API publicly.
- Configure the guest firewall together with Docker's networking and published ports. Docker port publishing can bypass ordinary UFW/firewalld rules; follow Docker's documented firewall integration for the chosen backend and verify actual IPv4 and IPv6 reachability. Initially expose only required ingress ports.

### 4. Configure DNS

- Haven's web apps, APIs and identity provider use domain names and hostnames. At the authoritative DNS provider, **A and/or AAAA records** point to the reachable address; publish only address families that are actually reachable and secured. Records can be configured through a provider API or manually.
- Routing or port forwarding connects the address to the guest, along with host and guest firewall rules. DNS resolution alone does not make the VM reachable. Changing public IP addresses require secure DNS updates.
- Email hosting additionally needs domain-specific DNS and connectivity, including MX, SPF, DKIM and DMARC, plus appropriate outbound delivery and reverse DNS. Mail configuration is a separate design task and may depend on the ISP or hosting provider.

### 5. Issue and renew TLS certificates

- An **ACME client** and a public certificate authority such as Let's Encrypt can provide certificates for public domain names. NGINX terminates HTTPS and serves the certificate to web and API clients.
- With **HTTP-01**, publicly route TCP port 80 to the guest and allow NGINX to serve the ACME challenge path without SSO authentication. With **DNS-01**, the client creates a TXT record via the DNS provider; this supports wildcard certificates and does not require public port 80 for validation. DNS-01 still requires control of a suitable public domain and does not by itself make applications reachable. Use narrowly scoped DNS credentials and protect them.
- Store certificate private keys securely, automate renewal and reload NGINX after a successful renewal, and monitor failures and expiry. Test issuance and renewal using the CA's staging environment first. Public CAs cannot issue certificates for arbitrary internal-only names; private domains require a separate trust and certificate strategy.

## Suggested provisioning sequence

1. Validate host virtualization, resources, network, domain and DNS access. Select the guest image and verify its integrity.
2. Create and attach the boot and data disks, define the VM and networking, and boot the guest with non-secret first-boot configuration.
3. Configure and verify host and guest firewalls and forwarding. Bring up the container runtime, minimal NGINX ingress, Authentik and the unlock interface using bootstrap storage, without requiring the encrypted user disks.
4. Create DNS records and verify resolution and reachability. Issue a certificate using the selected ACME challenge, configure trusted HTTPS, then verify renewal and NGINX reload, including while user data is locked.
5. Establish user ownership and initialize encrypted data storage safely on first run. Authenticate the user, authorize unlock, and use separately protected user-controlled key material to unlock and mount storage.
6. Start storage-dependent applications only after their mounts are verified. Configure SSO and service-specific storage, and verify isolation, access controls, backup and recovery. Email-specific DNS and ingress are configured separately when that service is introduced.

## References

- [Debian Wiki: KVM](https://wiki.debian.org/KVM)
- [libvirt documentation](https://libvirt.org/docs.html)
- [Docker Engine installation on Debian](https://docs.docker.com/engine/install/debian/)
- [Docker packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/)
- [Let's Encrypt ACME challenge types](https://letsencrypt.org/docs/challenge-types/)
