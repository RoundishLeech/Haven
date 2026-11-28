# Pilot controller

This Python 3 standard-library CLI validates a version 1 non-secret request and performs a read-only Voyager catalog preflight. It does not create resources, reconcile inventory, set up a guest, or configure DNS. It does not verify SSH key IDs, quotas, pricing, actual disk attachment, networking or backup coverage.

Copy `example-request.json` to a secure operator machine and replace its placeholder project and SSH key IDs and hostname. The plan, location, image and disk offer IDs are examples, not permanent defaults. Never put credentials or other secrets in the request.

```sh
python3 controller/haven.py validate request.json
python3 controller/haven.py preflight request.json
```

Preflight prompts for a Voyager bearer token without echoing it and sends only GET requests to the fixed Voyager HTTPS origin. It checks project access, plan, Auckland or another visible location, Debian 13 image compatibility and additional-disk offers, including a reported disk-count limit and any enabled offer size limit. Catalog availability does not guarantee that provisioning will succeed. An HTTP 403 is an authorization failure, not an empty catalog.

Run on a trusted operator machine with restricted access. The pilot uses unencrypted disks and test data only. Do not copy tokens or account details into issue comments or logs. Preflight cannot run from an environment unable to resolve or reach `cloudserver.nz`.
