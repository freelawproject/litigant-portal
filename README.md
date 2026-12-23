# Litigant Portal

An access to justice portal that helps people navigate a legal case without an attorney. Self-represented litigants get plain-language, jurisdiction-specific guidance: an AI-guided chat, step-by-step Topic Flows for common case types, and document assembly for court forms. Built by [Free Law Project](https://free.law).

## Quick Start

```bash
cp .env.example .env            # Add your AWS_BEARER_TOKEN_BEDROCK
make docker                     # Start dev environment
```

Visit http://localhost (Caddy serves on port 80). The development container runs the Django ASGI application with automatic reload for Python and template changes. Tailwind watches for CSS changes, and Django serves local static files directly.

## Documentation

| Doc                                                   | Description                                                 |
| ----------------------------------------------------- | ----------------------------------------------------------- |
| [Docs index](docs/README.md)                          | The reference shelf: AI tooling, wiki, docassemble          |
| [Agent dev guide](docs/ai-tooling/AGENT_DEV_GUIDE.md) | Building agents on the chat engine                          |
| [docassemble](docs/docassemble.md)                    | Document assembly: authoring, local docassemble, QA hosting |
| [Security](docs/wiki/SECURITY.md)                     | Security architecture: CSP, headers, secrets                |

## Tech Stack

- **Backend:** Django 6.0
- **Components:** Django Cotton (server-rendered)
- **Styling:** Tailwind CSS v4 (standalone CLI)
- **Reactivity:** Alpine.js (CSP build)
- **AI:** LiteLLM (provider-agnostic chat engine)
- **Document assembly:** docassemble (path-routed add-on service)
- **Database:** PostgreSQL (pgvector)
- **Caching:** Redis

## Production

Build the image with `docker/django/Dockerfile`. The build compiles Tailwind CSS and translation catalogs. Before starting the web containers, run these commands once per deployment in a temporary container using the new image.

```sh
manage collectstatic --noinput
manage migrate --noinput
manage sync_corpus --strict
manage bootstrap_superuser
```

The default command, `web-prod`, checks for unapplied migrations with `manage migrate --check`. If the check passes, it starts Uvicorn on port **8000** and one warm chat worker. `WEB_CONCURRENCY` controls the number of Uvicorn processes. Each container scales chat independently, up to two processes with 24 chat threads each by default. See [chat worker limits and rollout](litigant_portal/workers/README.md#running-a-worker) before deploying.

Each web worker opens PostgreSQL connections on demand, up to `POSTGRES_POOL_MAX_SIZE` (a positive integer, default `12`). When the pool is full, a request that needs the database waits up to 3 seconds for a connection. PostgreSQL may still show pooled sessions as idle.

To budget connections, multiply the web pool size by the number of Uvicorn processes per container, add the [chat worker budget](litigant_portal/workers/README.md#database-connections), then multiply by the peak number of containers sharing the database, including overlap during deployments. Leave room for management commands and other clients.

**Deployment principles:** the deploying court is a client too — minimize what a partner must operate. A partner points **one CNAME** at the app (`portal.theircourt.gov`) and everything serves under it: LP at `/`, add-on services by path (e.g. docassemble at `/interview/`), never a new subdomain — each subdomain is another DNS ticket for a court's IT. New add-on services claim a path, not a hostname. The portal is fully self-hostable; nothing may depend on infrastructure only we can run. Partner-facing data surfaces are validated contracts, not tool bindings — a conformant Topic Flow corpus works identically whether hand-authored, exported from a CMS, or AI-generated.

**Runtime dependencies:**

- **PostgreSQL** with the **pgvector** extension.
- **Redis**

**Required environment** (see `.env.example`):

| Variable                                                                                  | Description                                     |
| ----------------------------------------------------------------------------------------- | ----------------------------------------------- |
| `SECRET_KEY`                                                                              | Django secret key; required when `DEBUG=false`  |
| `DEBUG=false`, `DEPLOYMENT_ENV`                                                           | Prod mode + environment label (`qa` / `prod`)   |
| `ALLOWED_HOSTS`                                                                           | Comma-separated hostnames the app serves        |
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | Postgres connection                             |
| `REDIS_URL`                                                                               | Redis connection URL                            |
| `AWS_BEARER_TOKEN_BEDROCK`                                                                | AWS Bedrock API key                             |
| `AWS_REGION`                                                                              | Source region for model discovery and inference |

**Email (optional):** set `EMAIL_HOST`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` and `DEFAULT_FROM_EMAIL` to send invites, password reset links and email confirmation links over SMTP. `EMAIL_PORT` defaults to 587 and `EMAIL_USE_TLS` to true. For a port with implicit TLS (465), set `EMAIL_USE_SSL=true`, which turns `EMAIL_USE_TLS` off. With `EMAIL_HOST` set, the instance does not start without `DEFAULT_FROM_EMAIL`. Without `EMAIL_HOST` the instance sends no mail: admins set passwords on the Users tab, and the login page has no "Forgot your password?" link. The exception is `DEBUG`, which prints mail to the console when `EMAIL_HOST` is unset; with `EMAIL_HOST` set, mail goes out over SMTP whether `DEBUG` is on or off. With `EMAIL_HOST` set, a person who signs up must confirm their email address before they can sign in (`ACCOUNT_EMAIL_VERIFICATION` is `mandatory`), whether `DEBUG` is on or off; without `EMAIL_HOST` there is no confirmation step. After setting it up, send yourself a reset link and open it, to check that it points at the instance's own `https` address. See [Permissions](docs/wiki/permissions.md#users-tab-behavior).

**Two-factor sign-in for staff:** with `STAFF_TWO_FACTOR_REQUIRED=true`, every staff account (superuser, FLP Staff, Court Admin) must set up an authenticator app before anything else opens. The rule is off by default; staff can still set up two-factor from the menu. The secrets are encrypted with a key made from `TWO_FACTOR_KEY`: set it once per instance and keep it (the instance warns at startup when it is not set). If it changes, put the old key in `TWO_FACTOR_KEY_FALLBACKS` (comma separated), or every staff account needs a two-factor reset. See [Permissions](docs/wiki/permissions.md#two-factor-sign-in) for the reset, and the shell command for a locked-out superuser.

**Client address behind CloudFront:** with `TRUST_CLOUDFRONT_VIEWER_ADDRESS=true`, per-IP rate limits count the address in the `CloudFront-Viewer-Address` header. Set it only where CloudFront's origin request policy forwards that header and the load balancer accepts traffic only from CloudFront. See [Login Rate Limits](docs/wiki/SECURITY.md#login-rate-limits).

**Anonymous session timeout (optional):** `ANONYMOUS_SESSION_TIMEOUT_SECONDS` ends a visitor's session after this many seconds with no request, when they are not logged in. The default is 1800 (30 minutes). `0` turns it off. Logged-in users are not affected.

FLP curates model families in `litigant_portal/agents/bedrock.py`. `MODEL_MAPPING` names supported families, and the ordered Economy, Balanced, and Best lists in `MODEL_CHOICES` enable them. Dropdowns show available models with their resolved version and tier. An unset fast model uses the first available Economy choice; an unset assistant uses the first available Balanced choice, falling back only to Economy. Economy includes GPT Luna, Claude Haiku, and GLM Flash in that order. Judging stays disabled until selected. With the current curation, assistant/fast defaults are GPT Terra/GPT Luna, replacing the previous GPT Luna/Claude Haiku defaults. Saved selections are retained when unavailable or when discovery cannot confirm availability.

Each deployment uses its Bedrock key and `AWS_REGION` to discover the latest eligible release in the selected family. For that release, inference prefers a native regional route, then a compatible regional Mantle route, then an inference profile whose destinations all stay in the US. Global routing is excluded. `BEDROCK_ALLOWED_GEOGRAPHY` is optional: omitted or blank values default to `US`, and other values are rejected before discovery. `AWS_REGION` is optional: omitted or blank values default to `us-east-1`, and explicit region overrides are preserved. Local Compose uses the same region and geography defaults. A complete catalog, including native model access, is cached for one hour per credential and configuration fingerprint. Partial catalogs are cached for five minutes and sanitized discovery failures for one minute. Complete and partial catalogs refresh on request after 55 and four minutes respectively, while concurrent readers can reuse the unexpired snapshot. Refresh starts are shared across workers and limited to once per minute per fingerprint. Failed refreshes fail closed; expired catalogs are not reused. Family selections can adopt a newer eligible release after refresh, and accounts with different access can resolve differently. Authorization or missing-model errors request a refresh within that limit; ordinary bad-input errors do not. Failed inference is never replayed automatically. Attachments that the assistant cannot consume inline become reader stubs. The reader prefers the selected assistant when capable, otherwise the first enabled capable model in Economy, Balanced, then Best order without changing the saved selection. Titles, judging, and document reading use curated low-effort GPT options independently of pricing metadata; reader answers that reach the output limit are marked incomplete in the tool result and displayed response. The key needs permission to list foundation models and inference profiles, check foundation model availability, list Mantle models, and invoke the selected models.

## Contributing

Issue-first workflow, Conventional Commits, WCAG AA floor — see [CONTRIBUTING.md](CONTRIBUTING.md). A signed [CLA](https://cla-assistant.io/freelawproject/litigant-portal) is required before merge (one click, covers all FLP repos); see the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

AGPL-3.0. See [LICENSE](LICENSE).
