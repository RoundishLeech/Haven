# Pilot controller

This Python 3 standard-library CLI validates a version 1 non-secret request and performs Voyager catalog preflight. It also contains an **experimental, billable** Voyager create operation and a local SQLite inventory. The create and recovery paths have not been verified against the live API. The controller does not configure a guest or DNS, initialize disks, verify disk persistence or device mapping, or implement deletion.

Copy `example-request.json` to a secure operator machine and replace its placeholder project and SSH key IDs and hostname. The plan, location, image and disk offer IDs are examples, not permanent defaults. Never put credentials or other secrets in the request.

```sh
python3 controller/haven.py validate request.json
python3 controller/haven.py preflight request.json
```

Preflight prompts for a Voyager bearer token without echoing it and sends GET requests to the fixed Voyager HTTPS origin. It checks project access, plan, visible location, Debian 13 image compatibility and additional-disk offers, including a reported disk-count limit and any enabled offer size limit. Catalog availability does not guarantee provisioning. An HTTP 403 is an authorization failure, not an empty catalog.

To avoid repeated prompts, copy `.env.template` to `.env` and add the token as an unquoted value on the `VOYAGER_API_TOKEN=` line. The file is read only when explicitly supplied:

```sh
python3 controller/haven.py preflight request.json --env-file .env
```

The same option works for `create` and `reconcile`; without it, the hidden prompt remains the default. The file supports blank lines, comments starting with `#`, and exactly one `VOYAGER_API_TOKEN` entry. It does not expand variables or support quoted values. Missing or invalid files cause an error rather than falling back to a prompt. `.env` files are ignored by Git, but that does not protect an already tracked file, backups, or other copies. Store the file with access restricted to the operator, outside the repository if preferred; never commit or share it. The token is stored in plaintext, so use the prompt if that is unsuitable.

## Creation and inventory

Use only a trusted, access-restricted operator machine and directory. The inventory stores the non-secret request and provider resource IDs, not the token. Treat the inventory and request as sensitive operational data. The pilot disks are unencrypted: use test data only.

Before any create, independently confirm pricing, stopped-resource billing, quotas, firewall and network exposure, and the intended SSH public key. The creation request uses provider networking and initial-state defaults, which have not been verified. A server may start and incur charges. The operation has not been tested live; review the request and provider behavior before use.

All operators must use the **same authoritative inventory** and coordinate externally: do not use separate copies, manually create the same hostname, or run multiple independent controllers. SQLite enforces unique project/hostname reservations only within that database. A stale copy or external creation can lead to duplicates. Use a local filesystem with reliable SQLite locking and durable writes; don't use an unverified network filesystem. When moving the inventory to another operator session, ensure no runner is active and transfer the complete, current database securely.

The explicit authorization flag allows one creation attempt:

```sh
python3 controller/haven.py create request.json --inventory /secure/path/inventory.sqlite --authorize-create
python3 controller/haven.py status request.json --inventory /secure/path/inventory.sqlite
python3 controller/haven.py reconcile request.json --inventory /secure/path/inventory.sqlite
```

Create validates the request and catalog, checks project SSH key IDs and existing server names, then commits creation intent before sending one POST. Repeating create for a recorded project and hostname is refused, even if the request changed. The inventory must be preserved; deleting or replacing it defeats this protection. The request file must match the recorded request to inspect or reconcile it.

If creation times out, returns an error, the process is interrupted, or recording the response fails, **do not retry**. `status` shows the recorded phase; `reconcile` lists matching provider server IDs for manual investigation. A pending intent can also mean the POST was never sent. Neither absence nor a matching hostname proves the outcome: check provider tasks and inventory and consult Voyager if needed. Automatic adoption, clearing an uncertain intent and retrying are not implemented. Do not remove the inventory or create a new one as a workaround.

When a server ID was recorded, `reconcile` checks project server inventory and records uniquely named additional disk IDs. It refuses ambiguous or changed identities. A recorded ID is not proof of disk size, readiness, persistence or a stable guest device mapping. This command never formats, attaches, changes or deletes disks. DNS and guest setup are not implemented.
