---
name: haven-app
description: Checklist for adding or changing an optional Haven app installed by haven-app (recipe.json, compose.yml, Authentik forward auth and OIDC, NGINX route, secrets, dev-reset, docs and tests). Use with the haven-feature skill.
---

# Adding or changing an optional app

Read `guest/haven-app.py` and the most similar existing app in `guest/apps/` first. Recent examples: `vscode` (built image, forward auth only) and `vaultwarden` (OIDC SSO, direct client API paths).

## Upstream research

- Use the latest stable release unless the owner decides otherwise. Read its release notes and the configuration source, not only third-party guides.
- Confirm which paths are unauthenticated, which clients (browser extension, desktop, mobile) call which paths, and whether the image runs as an arbitrary non-root UID.
- Ask the owner about hostname, sign-up, sharing and other behaviour choices.
- Use the app as upstream designed it. Haven adds no runtime wrappers or glue between apps (see "Optional pilot apps" in `docs/architecture.md`). If the app lacks a function, another app provides it; configure the app only through its own configuration, API or admin tooling at install.

## Recipe (`guest/apps/<app>/recipe.json`)

- `title`, `description`, `icon`, `upstream` (`container` `haven-app-<app>`, `port`, `health` path), `client_max_body_size`, `state_dirs`.
- `auth`: `forward` or `forward-header`. Every app is behind Authentik forward auth.
- `web_host` if the hostname differs from the app name; `protected_hosts` for extra forward-auth hostnames.
- `blocked_paths`: unauthenticated or administrative paths NGINX must return 403 for.
- `direct_paths`: only paths native clients call with the app's own tokens and that cannot follow a sign-in redirect. Each one bypasses forward auth; justify it in the PR.
- `oidc` when the app supports Authentik sign-in: `client_type`, `signing` (`asymmetric` when the app validates tokens with JWKS), `extra_scopes`, `email_verified_claim`, `redirect_uris`.
- `build: true` only when a local Dockerfile is needed; its base image must be pinned by digest.

## Compose (`guest/apps/<app>/compose.yml`)

- Image pinned as `name:tag@sha256:<digest>`.
- `user: "${APP_UID}:${APP_GID}"` unless the image needs root to start, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`.
- No `ports:`; network `haven-apps` (external). No Docker socket.
- Secrets through `env_file: ["${SECRETS}/app.env"]`; data bind-mounted from `${STATE}` with `create_host_path: false`.
- `extra_hosts: ["auth.${HAVEN_HOSTNAME}:10.249.0.254"]` when the app calls Authentik.
- Disable the app's own administration, sign-up and password login where Authentik replaces them.

## haven-app.py

- Add the app to `APPS` (the install page and `install-all` use it).
- Generate secrets in `ensure_secrets()`; add owner-supplied secrets to `PRESERVED_SECRETS`.
- Add the app to `PRESERVED_STATE` only when dev-reset must keep its data (owner workspaces, vaults).
- Add any new recipe option to `recipe()` validation, and any new Authentik object to both `provision_authentik()` and `deprovision_authentik()`, saving its ID in the record before the next API call.

## Tests (`controller/test_guest_haven_app.py`)

- NGINX route: forward auth on `/`, blocked paths return 403, direct paths have no `auth_request`.
- Compose hardening and security-relevant settings.
- Authentik provisioning payload (client type, signing key, scopes, grant types, redirect URIs) and deprovisioning of any new object.

## Docs

- Add the app to the app lists in `docs/architecture.md` (Install page, `haven-app`, dev-reset) and `controller/README.md`.
- Add one bullet under the optional apps in `docs/architecture.md` describing sign-in, disabled features, blocked and direct paths, data location and dev-reset behaviour, marked as not yet verified on a live Haven.

## Live checks to list in the issue

- Install from the Install page; the app appears on Homepage.
- Unauthenticated `/` redirects to Authentik; blocked paths return 403.
- Sign-in works from each supported client; data survives `haven-app recreate <app>` and, if preserved, `dev-reset`.
