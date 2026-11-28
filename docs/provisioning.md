# Provisioning a Haven on Debian

This document is an initial design, not an installation guide. It describes one possible provider-specific provisioning path on a vanilla Debian host with administrative scripting access. Nothing here is implemented or a final platform choice. In particular, a standard Debian installation is not an immutable Haven guest image.

For the guest's proposed three-disk bootstrap architecture, see the [architecture and unlock diagrams](architecture.md). For the shared infrastructure needed before provisioning multiple users' VMs, see the [hosting provider environment](hosting-provider.md).

## Boundaries and prerequisites

The **host provisioning tier** creates and connects the VM and its virtual disks. The **user's Haven** is the guest environment, initialized for the user and responsible for its services and encrypted data. Proxmox or a Haven-centric provider could implement the provisioning tier differently without changing the intended guest architecture.

Before provisioning, the operator needs a Debian host with KVM-capable hardware and virtualization enabled, adequate CPU, memory and disk space, network connectivity, and a domain under their control. Public services also need appropriate IP addressing or port forwarding and firewall rules; some home connections use carrier-grade NAT or block incoming ports. DNS administration and, for automated DNS challenges, a supported DNS provider API are external dependencies. A hosted VM's administrator can potentially access guest memory and observe data while it is in use; disk encryption alone does not protect against a malicious host.

## Candidate components

### 1. Create the virtual machine

- **KVM and QEMU** provide virtualization; **libvirt** manages VMs, networks and storage; **virt-install** or the libvirt API can create the VM from a script. Verify KVM access and select a compatible guest architecture.
- Build or obtain a trusted, versioned Haven guest image and verify its integrity. It must provide the intended immutable OS and an update/rollback mechanism; an ordinary writable Debian cloud image could be used for an early experiment but does not meet that goal by itself.
- A first-boot mechanism such as **cloud-init**, if included in the guest image, can pass non-secret instance configuration and initiate setup. Define an instance identity, CPU and memory allocation, boot disk, data disks, networking and a restricted recovery/administration path. Keep passwords, private keys and disk-unlock material out of cloud-init metadata, logs and host-side scripts.
- Choose bridged or routed networking, or NAT with explicit port forwarding, according to the host environment. Provisioning must account for both IPv4 and IPv6 and limit exposed services.

### 2. Configure storage

- Attach an OS disk for the guest image, an unencrypted bootstrap disk for the minimum pre-unlock services and their state, and one or more separate encrypted user data disks (for example, raw or qcow2 backed by host storage). Choose capacities and define how disks are identified reliably inside the guest.
- Inside the guest, a candidate stack is **LUKS2/dm-crypt** for encrypted block devices, managed with **cryptsetup**, with a filesystem and mount points on the unlocked devices. The user must have control of the key material; initialization, unlock, recovery and key rotation are still design decisions. Do not format a disk until its identity and initial state have been verified.
- Keep user application data, databases and volumes on appropriately protected storage; ensure it is unlocked and mounted before dependent containers start. Bootstrap identity services require their own state while user data is locked: protect that sensitive unencrypted state and define placement for OS writes, Docker images, writable layers and logs so user data cannot spill onto bootstrap storage.
- Plan encrypted, independently recoverable backups and test restoration, including encryption keys. Snapshots alone are not a backup, and application-consistent database backups require coordination. Lost keys may make encrypted data unrecoverable.

### 3. Install and run Docker

- The guest image needs **Docker Engine**, **containerd**, the Docker CLI and the **Compose plugin**, or an equivalent versioned deployment mechanism. Prefer baking the runtime into the immutable guest image and updating it through the image lifecycle rather than installing it ad hoc on every boot. Application dependencies live in container images, not as host OS packages.
- Define versioned service configuration and image versions for NGINX, Authentik and selected applications. Set up persistent volumes, service startup ordering, secrets handling and a container update/rollback strategy. Do not expose the Docker API publicly.
- Configure the guest firewall together with Docker's networking and published ports. Docker port publishing can bypass ordinary UFW/firewalld rules; follow Docker's documented firewall integration for the chosen backend and verify actual IPv4 and IPv6 reachability. Initially expose only required ingress ports.

### 4. Configure DNS

- Choose a domain and hostnames for Haven's web apps, APIs and identity provider. At the authoritative DNS provider, create **A and/or AAAA records** pointing to the reachable address; publish only address families that are actually reachable and secured. A script can use the provider's API, or the records can be configured manually.
- Set up routing or port forwarding from that address to the guest, along with host and guest firewall rules. DNS resolution alone does not make the VM reachable. If the public IP changes, plan a secure DNS update mechanism.
- Email hosting additionally needs domain-specific DNS and connectivity, including MX, SPF, DKIM and DMARC, plus appropriate outbound delivery and reverse DNS. Mail configuration is a separate design task and may depend on the ISP or hosting provider.

### 5. Issue and renew TLS certificates

- Use an **ACME client** and a public certificate authority such as Let's Encrypt for the chosen public domain names. NGINX terminates HTTPS and serves the certificate to web and API clients. Select and integrate an ACME client; the certificate lifecycle is not yet implemented.
- With **HTTP-01**, publicly route TCP port 80 to the guest and allow NGINX to serve the ACME challenge path without SSO authentication. With **DNS-01**, the client creates a TXT record via the DNS provider; this supports wildcard certificates and does not require public port 80 for validation. DNS-01 still requires control of a suitable public domain and does not by itself make applications reachable. Use narrowly scoped DNS credentials and protect them.
- Store certificate private keys securely, automate renewal and reload NGINX after a successful renewal, and monitor failures and expiry. Test issuance and renewal using the CA's staging environment first. Public CAs cannot issue certificates for arbitrary internal-only names; private domains require a separate trust and certificate strategy.

## Suggested provisioning sequence

1. Validate host virtualization, resources, network, domain and DNS access. Select the guest image and verify its integrity.
2. Create and attach the boot and data disks, define the VM and networking, and boot the guest with non-secret first-boot configuration.
3. Configure and verify host and guest firewalls and forwarding. Bring up the container runtime, minimal NGINX ingress, Authentik and the unlock interface using bootstrap storage, without requiring the encrypted user disks.
4. Create DNS records and verify resolution and reachability. Issue a certificate using the selected ACME challenge, configure trusted HTTPS, then verify renewal and NGINX reload, including while user data is locked.
5. Establish user ownership and initialize encrypted data storage safely on first run. Authenticate the user, authorize unlock, and use separately protected user-controlled key material to unlock and mount storage. The exact initialization, unlock and recovery workflows remain to be designed.
6. Start storage-dependent applications only after their mounts are verified. Configure SSO and service-specific storage, and verify isolation, access controls, backup and recovery. Email-specific DNS and ingress are configured separately when that service is introduced.

## Decisions still needed

- Guest image build, immutability, update and rollback approach, including evaluation of Flatcar; exact Debian/KVM host support targets.
- How user-controlled keys are provisioned, how storage is unlocked after reboot without exposing keys to the host provisioning process, and how recovery works.
- Domain ownership and DNS provider integration, addressing and port forwarding, and whether HTTP-01 or DNS-01 is preferred for each deployment.
- How to secure and recover first-boot administration, the identity provider, secrets and certificates, including bootstrapping dependencies between storage, authentication and HTTPS.
- Application placement, service configuration, backups and the firewall policy, including Docker and IPv6 behavior.

## References

- [Debian Wiki: KVM](https://wiki.debian.org/KVM)
- [libvirt documentation](https://libvirt.org/docs.html)
- [Docker Engine installation on Debian](https://docs.docker.com/engine/install/debian/)
- [Docker packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/)
- [Let's Encrypt ACME challenge types](https://letsencrypt.org/docs/challenge-types/)
