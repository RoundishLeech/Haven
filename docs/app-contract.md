# Haven App Contract

This is the agreed design direction for how apps, both curated and user-installed, use the shared resources a Haven provides. It is not implemented yet. Open questions are tracked in [#130](https://github.com/RoundishLeech/Haven/issues/130), under the app lifecycle feature [#11](https://github.com/RoundishLeech/Haven/issues/11). Decisions move into this document once they are agreed.

## Principle

The Haven belongs to the user, who can install whatever they want. Haven provides the environment and the shared platform resources: ingress, identity, the sacred filesystem, networking and the container runtime. The contract defines how an app may use those resources so that one app cannot damage the platform or other apps.

Haven does not decide which apps a user may run. It decides how platform resources are granted, and it makes visible any change that puts the Haven outside the supported configuration.

This builds on the existing rule that Haven uses apps as their upstream projects designed them (see "Optional pilot apps" in [architecture.md](architecture.md)).

## Two zones

| Zone | Owner | Contents | Who may change it |
|---|---|---|---|
| **Platform** | Haven, shared by every app | NGINX and ports 80/443, Authentik, the sacred disk layout (including every app's `state` and `secrets`), the `haven-apps` network, the Docker daemon and socket, Haven's own services and backups | The supported path is `haven-app`, acting on what recipes declare. The user can make other changes through tier 2 (see [Tiers](#tiers)). |
| **App space** | The user | Everything inside an app's containers, its own `state` folder and its settings | The user and the app, freely |

```mermaid
flowchart TB
    User["User"]
    Hermes["Hermes agent<br/>(skill + narrow tools)"]
    HavenApp["haven-app<br/>(validator and installer)"]
    Overrides["Override folders<br/>nginx/overrides, authentik/overrides<br/>(user-owned, tier 2)"]

    subgraph Platform["Platform zone: owned by Haven, shared"]
        NGINX["NGINX ingress"]
        Authentik["Authentik"]
        Sacred["Sacred filesystem<br/>state, secrets, files roles"]
        Network["haven-apps network"]
        Docker["Docker daemon and socket"]
    end

    subgraph AppSpace["App space: owned by the user"]
        AppA["App A containers<br/>and own state"]
        AppB["App B containers<br/>and own state"]
    end

    User -->|"Describes the app, approves"| Hermes
    User -->|"Approves, or runs directly"| HavenApp
    Hermes -->|"Narrow tools only"| HavenApp
    HavenApp -->|"Grants resources declared in recipes"| Platform
    User -.->|"Deliberate tier 2 changes"| Overrides
    Overrides -.->|"Included, never written by Haven"| NGINX
    Overrides -.->|"Included, never written by Haven"| Authentik
    Platform -->|"Route, auth, mounts, secrets, network"| AppSpace
```

## Recipes are requests for platform resources

A recipe is an app's request for platform resources. Each resource has a fixed type, and `haven-app` grants each type the same way for every app. The current [recipe.json](../guest/apps/vaultwarden/recipe.json) files already cover part of this.

| Resource | What the recipe declares | How Haven grants it |
|---|---|---|
| **Route** | Web service, port, health path, request size, blocked paths | NGINX server block for `<name>.<host>`; no published ports |
| **Auth policy** | `forward`, header SSO, or native OIDC; `direct_paths` for native clients | Authentik provider, application and policy, named with the app's prefix |
| **Mount roles** | Role for each volume: `state`, `secrets`, `files` or a `files` subfolder (`photos`, `media/music`, `media/video`, `books`, `downloads`), read-only or read-write | Bind mounts and ACLs on the sacred disk for the app's own account |
| **Secrets** | Placeholders the app needs | Generated into `secrets/<app>/app.env`; values shared between apps only through declared exports |
| **Network** | Joining `haven-apps`, and dependencies on other apps | Network attachment; dependency order |
| **Exceptions** | Any tier 1 or tier 2 item, with a reason | Granted only after approval (see [Tiers](#tiers)) and recorded in the recipe |

Container naming is fixed:
- The web service is `haven-app-<name>`, which gives the hostname `<name>.<host>`.
- Other services in the app are `haven-app-<name>-<service>` and get no route.
- Reserved names (`auth`, `home` and other platform hostnames) are rejected.

Imported compose files are checked against an **allow-list** of compose fields. Fields not on the list are rejected unless an approved exception covers them. Every app runs as its own non-root account with capabilities dropped and `no-new-privileges`, unless an approved exception says otherwise. Haven never falls back to root automatically when an install fails.

The per-app special cases currently in `prepare()` in [haven-app.py](../guest/haven-app.py) move into recipe fields, so that any app, curated or imported, can be fully described by its recipe.

## Tiers

Every recipe is classified into a tier from the resources and exceptions it requests.

| Tier | What it covers | Examples | How it is handled |
|---|---|---|---|
| **0: Follows the rules** | Normal use of platform resources | A web app with a route, mount roles and secrets | Installs after the user confirms. Fully supported. |
| **1: Risk stays within the app** | Only the app itself is exposed | Root inside the container, extra capabilities, a non-web port on a free host port, GPU devices | The risk is explained and the user approves it. The approval is recorded in the recipe and shown in status. Still supported. |
| **2: Touches the platform** | Could damage the shared environment | Docker socket, `privileged`, host networking, binding 80/443, mounting another app's data or system paths, custom NGINX or Authentik config | Allowed, because it is the user's Haven. Only the user can turn it on, deliberately. Hermes cannot request it. The Haven is marked **out of support** while it is in place. |

The exact placement of individual items is tracked in [#130](https://github.com/RoundishLeech/Haven/issues/130).

Tier 2 has two routes:
- **App exceptions:** the user installs with an explicit opt-in, such as `haven-app install --unsupported`.
- **Custom platform config:** fixed override folders, such as `nginx/overrides/` and an `authentik/overrides/` blueprint folder. Haven includes these files but never writes to them.

Removing the tier 2 apps or overrides returns the Haven to support.

## Haven protects the platform too

- **Rebuild from recipes.** NGINX and Authentik config is rebuilt from recipes plus the override folders. Changes made anywhere else are reported, never silently kept or silently overwritten. Haven replaces them only after the user confirms.
- **Separate names.** Each app's Authentik objects, hostnames and secrets use the app's own prefix.
- **Resource limits.** Haven applies default memory and CPU limits so that one app cannot starve the platform. Haven fills in a default when a recipe declares none.
- **Fail closed.** An app gets no route until its auth setup succeeds; NGINX rejects unknown hostnames.
- **`haven-app doctor`.** Checks every app against its recipe and lists changes from the expected setup, active overrides, and tier 1 and tier 2 items. Its output is the definition of "supported" for service requests.

## Hermes as the install assistant

Hermes helps the user turn an upstream compose file or app into a valid recipe. It handles the parts that need judgement:
- working out which service is the web app and its port
- reading the app's documentation to map OIDC settings and find `direct_paths`
- suggesting mount roles
- explaining failures from logs and suggesting fixes such as `PUID`/`PGID` or mount ownership, rather than root

Hermes has no shell, Docker socket or sudo access. It works only through narrow tools provided by `haven-app`:

| Tool | Purpose |
|---|---|
| `validate_draft` | Dry run of the validator. Returns the tier and specific errors, so Hermes can fix the draft and retry. |
| `submit_draft` | Puts the recipe in a staging area for the user to review. |
| `install` | Installs an approved draft. Works only for the exact draft the user approved. |
| `app_logs(name)` | Read-only access to an app's logs for diagnosing failures. |

Hermes cannot approve tier 1 items, request tier 2, or write to the override folders. Every decision is the user's.

The Hermes skill is the contract written for the model: the recipe schema, mount roles, naming rules, tiers, a "never do" list and worked examples. Its schema section is generated from the same definition the validator uses, so the two cannot drift apart.

```mermaid
sequenceDiagram
    actor User
    participant Hermes as Hermes agent
    participant HA as haven-app
    participant P as Platform

    User->>Hermes: "Install this app" (compose or URL)
    Hermes->>Hermes: Analyse compose and docs, draft recipe
    Hermes->>User: Questions (web service, mount roles, auth)
    User->>Hermes: Answers
    loop Until valid
        Hermes->>HA: validate_draft(recipe)
        HA-->>Hermes: Tier and errors
    end
    Hermes->>HA: submit_draft(recipe)
    HA->>User: Draft, tier and any exceptions with reasons
    User->>HA: Approve (tier 0 or 1)
    Hermes->>HA: install(approved draft)
    HA->>P: Mounts, secrets, Authentik, NGINX route
    HA->>HA: Health and auth checks, rollback on failure
    HA-->>Hermes: Result
    Hermes-->>User: Done, or explanation and suggested fix
```

Imports also work without Hermes. Hermes is an optional app, and the validator and installer are the same whichever way a recipe is produced.

## Implementation sequence

1. Move the per-app special cases in `prepare()` into recipe fields, using a new curated app such as Navidrome ([#122](https://github.com/RoundishLeech/Haven/issues/122)) as the first test case.
2. Build the validator (`haven-app import --check`), including tier classification.
3. Add `haven-app doctor`.
4. Add the Hermes skill and narrow tools.

## Related issues

- [#11](https://github.com/RoundishLeech/Haven/issues/11): optional application deployment lifecycle
- [#18](https://github.com/RoundishLeech/Haven/issues/18): app selection and catalogue
- [#85](https://github.com/RoundishLeech/Haven/issues/85): app-to-app network policy (required before header SSO is safe)
- [#129](https://github.com/RoundishLeech/Haven/issues/129): container update management
- [#130](https://github.com/RoundishLeech/Haven/issues/130): open questions for this contract
