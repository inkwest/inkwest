# 007 — Sandbox and LLM broker hardening

**Status**: in progress
**Requested by**: Damien Degois
**Date**: 2026-11-24

## Problem

Deployed environments already run with the sandbox and the LLM broker on, but the code defaults
are still off, and a security review found gaps around that posture: the shipped squid example
lets the sandbox reach every backend route (with dev auto-login, every request is admin), a
`sandbox_env_file` can still copy a real model credential into each container while the broker is
on, production boots with the `SECRET_KEY` placeholder the templates ship, malformed, padded or
missing sandbox settings pass boot and fail per turn, and the single-worker broker guard runs after
metrics, DB, listener and container side effects. Templates, scripts and docs drift from the code
(compose overrides `backend/.env` with empty values, the production compose file does not boot,
`sandbox-pull.sh` forces an ECR login, the broker guide says squid needs no change, several docs
and comments claim the MCP proxy host is the OAuth2 redirect host, stale file references).

## Solution

A fresh install gets the safe posture by default and refuses to boot, naming the setting and the
opt-out but never a secret, when a configuration would leak a model credential, expose the backend
to the sandbox, or fail on every turn. The squid example lets the sandbox reach the two backend
proxy routes and nothing else on that host; an old fragment that widened `Safe_ports` beyond 80
and 443 fails closed until migrated. Templates, scripts and docs match the code.

## Scope

MR 1, security, and everything an operator needs to run it:
- Sandbox and broker on by default, `llm_broker_base_url` accepted as the broker host.
- Boot refusals: `SECRET_KEY` placeholders in production; malformed or loopback broker / MCP proxy
  URLs; missing or whitespace-only sandbox settings; broker on with a model credential in
  `sandbox_env_file`. Single-worker guard before any side effect.
- Squid example: path-scoped backend rule, backend ACLs seeded with the sentinel hosts, generic
  egress on a port ACL that legacy fragments cannot widen.
- Compose files: no empty default that overrides `backend/.env` or breaks a typed setting; the
  production file boots from its documented prerequisites.
- `scripts/sandbox-pull.sh` registry handling, which the enable steps call.
- Operator docs and templates: enable steps, squid fragment and migration, rollback, conf.d path,
  OAuth2 redirect host, guard location, standalone `uvicorn` commands, production prerequisites.

MR 2, cleanup: stale `Dockerfile.agent` references and sandbox/broker "today's behavior" wording.

## Out of scope

- Deployment manifests: the repo ships example configs only.
- Path filtering for an HTTPS backend host: squid sees only the CONNECT target.
- The OAuth2 MCP single-worker guard ordering (same shape, not a sandbox/broker setting).
- Public ECR authentication in `sandbox-pull.sh` (public images pull anonymously).
- Path-parameter (`..;`) handling inside `mcp_proxy.py` before it joins the upstream path: squid
  denies the form for the sandbox here; the route guard is a follow-up ticket.

## Acceptance criteria

- [ ] ~~**AC1** Both defaults true.~~ Merged into AC2.
- [ ] **AC2** With `SANDBOX_ENABLED` / `LLM_BROKER_ENABLED` absent from env and env file, both load
  as true. Settings strip leading/trailing whitespace from every setting this AC requires and from
  `SANDBOX_ENV_FILE`, without raising; whitespace-only counts as unset (a padded valid env-file path
  still works). With the sandbox on, boot fails when the toolbox image,
  squid image, `SANDBOX_SQUID_CONF`, `SANDBOX_SQUID_CONFD` or `SANDBOX_SQUID_ERRORS` is unset
  (non-empty only: dind resolves the paths); with broker+sandbox on, when the bearer, region or
  broker host is unset. Each input is tested alone, and the error names the missing settings. It
  offers `SANDBOX_ENABLED=false` only when `claude-cli` is enabled; `inkwest-agent` still needs
  `AWS_REGION` with the broker off. Sandbox off with no `claude-cli` in `AGENTIC_ENGINES` fails boot:
  agent engines need the sandbox, and a Claude turn would silently run on the unsandboxed CLI the
  operator did not enable (a test pins that fallback first). The suggested opt-out is a CLI-only
  configuration, tested as a change that boots and routes a Claude turn to `claude-cli`.
- [ ] **AC3** `APP_ENV=production` with `SECRET_KEY` equal (after stripping) to the code default,
  to the placeholder in the root `.env.example`, or to the `SECRET_KEY` default in
  `docker-compose.yml` fails boot. The test reads both files, not a copy of their strings; a valid
  production key and a development placeholder still boot.
- [ ] **AC4** `LLM_BROKER_BASE_URL` and `MCP_PROXY_BASE_URL` are stripped at load, and when set must
  be `http` or `https` with no userinfo, no empty port, a port in 1-65535 if given, no query or
  fragment (empty `?` or `#` included), and no whitespace or control character inside. The host is
  checked as an IP literal first (bracketed for IPv6), otherwise as a DNS name: labels 1-63 chars of
  letters, digits and inner hyphens, at most 253 chars, final label not all digits. With the
  sandbox on, loopback and unspecified hosts (`localhost`, `*.localhost`, `127.0.0.0/8`, `::1`,
  `0.0.0.0`, `::`) are refused, and an `http` URL must have an empty or `/` path. Anything else fails
  boot, broker on or off. Validation runs in `validate_settings`; no error or traceback contains the
  configured value. Named cases: both `sandbox._SELF_HOST_SENTINELS` hosts and an external `https`
  MCP URL next to an in-pod broker URL pass through their consumers; `a..b`, `-a`, `a_b`,
  `10.0.0.256` and `localhost` fail.
- [ ] ~~**AC5** Strip at load.~~ Merged into AC2 and AC4.
- [ ] **AC6** One validator, run at boot and before each container is provisioned, refuses
  (broker+sandbox on) a `sandbox_env_file` that sets or bare-names a model credential:
  `AWS_BEARER_TOKEN_BEDROCK`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
  `CLAUDE_CODE_OAUTH_TOKEN`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`; with the broker off those <!-- pragma: allowlist secret -->
  keys are allowed. Parsing follows `docker --env-file` (BOM, leading whitespace, CRLF and `KEY=`
  count; a `#` line does not). With the sandbox on, broker on or off, a configured file that is
  missing, unreadable, a directory or not UTF-8 fails closed, and no value, raw file byte or record
  copied from Docker's own error reaches an error or traceback. The test declares the six keys
  itself, covers each assigned and bare, and covers the sandbox-on/broker-off cell.
- [ ] **AC7** The broker single-worker check runs in `validate_settings`. With metrics on and
  otherwise valid settings, `WEB_CONCURRENCY>1` with broker+sandbox on fails before the metrics
  server, DB init, pubsub listener and orphan reap run. Two workers with either flag off and an
  empty OAuth2 MCP catalog boot; a populated catalog still trips the OAuth2 guard. These lifespan
  tests run the real `validate_settings`, and the single-worker success test (both flags on) turns
  red if the `> 1` boundary moves. No doc or comment claims an unconditional worker guard or places
  the broker guard in the lifespan.
- [ ] **AC8** Squid example policy:
  - `squid.conf` declares the backend host and port ACLs before `include /conf.d/*.conf`, seeded
    with the `sandbox._SELF_HOST_SENTINELS` hosts and port 8000 (a pytest asserts the set equals
    the constant). Generic traffic is gated by a port ACL defined only in `squid.conf` (80, 443),
    so a fragment widening `Safe_ports` opens nothing; that denial's error page names the migration
    step.
  - Active order: S3 deny, backend allow (`localnet`, HTTP, `!CONNECT`, backend host, backend port,
    `/api/mcp-proxy/` or `/api/llm-proxy/`, and no dot-segment), backend deny (every other request to
    a backend host), generic port deny, `CONNECT !SSL_ports` deny, generic allows, `deny all`. The
    existing order test locks it on active directives, including the no-dot-segment term on the
    allow line.
  - Allowed: `GET`, `POST` on both prefixes and `DELETE` on `/api/mcp-proxy/`, on a seeded host and
    on a fragment host, including a port outside 80/443; an `allowed_domains` host on 443; CONNECT to
    an `https` MCP host listed only in `allowed_domains`.
  - Denied: any other path on a backend host, upper-case or near-miss prefixes, a port in neither the
    seed nor a fragment, CONNECT to a backend host, an unallowlisted host on a backend port,
    dot-segments in any case or encoding (`..`, `.%2e`, `%2e.`, `%2E%2E`) followed by `/`, `%2f`,
    `;`, `%3b`, `?` or the end of the path, and a legacy fragment (backend host in `allowed_domains`,
    `Safe_ports` widened to its port) on a non-sentinel host until migrated, while the migrated
    fragment restores only the two prefixes.
  - The `test_egress.py` emulator learns the backend ACLs (`dstdomain`, `port`, `urlpath_regex` with
    its per-ACL `-i` kept) and runs the full matrix in pytest. A probe against a real `ubuntu/squid`
    (version recorded), with an origin stub recording what reaches it, covers what the emulator
    cannot: the include and placeholder parsing with any conf.d, `error_directory`, IP literals
    resolved through `--add-host`, CONNECT, the legacy fragment before and after migration, one
    allow and one deny per rule class, and one encoded dot-segment under an allowed prefix. Each denial fixture also shows an allowed prefix reaching the
    stub.
- [ ] ~~**AC9** Sandbox env template.~~ Merged into AC11.
- [ ] **AC10** In both compose files, every forwarded `Settings` key whose compose default is empty
  (`${VAR:-}`) uses the bare form (`- VAR`); a pytest parses both files and fails on any
  `${<Settings key>:-}`. Precedence, documented in the templates: an `=` entry in compose wins over
  `backend/.env`; a bare entry takes the shell or root `.env` value when set and otherwise falls
  through, like an unlisted key, to `backend/.env` (dev only: production mounts no `backend/.env`).
  `docker-compose.yml` forwards `MCP_PROXY_BASE_URL`, `LLM_BROKER_BASE_URL` and
  `LLM_BROKER_ENABLED`, and neither file forwards `MCP_OAUTH_REDIRECT_BASE` (asserted absent from
  both rendered environments with the key set in the shell). `docker-compose.prod.yml` sets `SANDBOX_ENABLED=false` and
  `LLM_BROKER_ENABLED=false` literally and requires `KUBECONFIG_DIR` (`${KUBECONFIG_DIR:?…}`). One
  test renders each file (`docker compose --env-file /dev/null -f <file> config`, empty shell,
  dummy values for the `${VAR:?}` inputs), drops `null` entries, loads `Settings` and checks
  representative keys of each precedence kind; the production flags stay false with `true` in the
  shell.
- [ ] **AC11** Templates and operator docs match the code, checked by one test: the rendered
  `docker-compose.yml` env plus `backend/.env.example` as dotenv and a copied
  `backend/sandbox.env.example` pass `Settings` and `validate_settings` in three cells, each
  asserting the effective flags: the shipped default (sandbox off), then the template's documented
  enable sequence applied (image set, `SANDBOX_ENABLED=true`, MCP proxy URL from the root template)
  with the broker block uncommented using dummy bearer and region, and the same with the broker off;
  the
  documented production prerequisites in `QUICKSTART.md` (`SECRET_KEY` from `openssl rand -hex 32`,
  `OIDC_ENABLED=true` with the OIDC setup link, `POSTGRES_*`, `KUBECONFIG_DIR`) plus the rendered
  `docker-compose.prod.yml` env pass them too. The test fails if `backend/sandbox.env.example` gains
  an uncommented model credential or `CLAUDE_CODE_USE_BEDROCK`. Also:
  - the root `.env.example` uses `http://host.docker.internal:8000` for the MCP proxy, and the
    `MCP_OAUTH_REDIRECT_BASE` example lives in `backend/.env.example` (dev; production uses
    `FRONTEND_URL`);
  - `docs/llm-auth-broker.md`, `backend/.env.example` and `docs/mcp-oauth2-proxy.md` describe the
    AC8 fragment (plain-HTTP backend hosts only; an `https` MCP host stays in `allowed_domains`), the
    real conf.d path (`/conf.d/*.conf`), the migration of a legacy fragment, and the Bedrock rollback
    restoring the bearer and `CLAUDE_CODE_USE_BEDROCK`; none says the real bearer sits in the
    sandbox today, and `sandbox/squid.conf` keeps no legacy backend example;
  - no doc, comment or test says the MCP proxy host is the OAuth2 redirect host; a test derives the
    callback with an MCP proxy host distinct from both callback sources;
  - `backend/app/core/config.py` no longer claims an empty `SANDBOX_SQUID_ERRORS` falls back to
    stock pages;
  - both standalone `uvicorn` commands (`QUICKSTART.md`, `backend/README.md`) set
    `SANDBOX_ENABLED=false`.
- [ ] **AC12** `scripts/sandbox-pull.sh`, tested with stubbed `aws` and `docker` on `PATH` and
  replaying the template's enable sequence (image set, sandbox still off): a private ECR registry
  logs in, in its region, before pulling; `ghcr.io/…` pulls without `aws`; a local image keeps the
  inspect path; a quoted image pulls the unquoted ref; no image configured (blank, whitespace-only,
  absent or commented-out key, or no `backend/.env`) exits 0 with a notice and zero `aws` / `docker`
  calls. No default AWS profile, no `sandbox-agent-build-local` reference.
- [ ] ~~**AC13** Stale references.~~ Moved to the Phase 3 DoD.

## Phases

### Phase 1 — Defaults and boot validation (MR 1)
- Work: stage the resolved defaults flip; settings stripping; URL, sandbox-setting, `SECRET_KEY`
  and env-file checks; broker single-worker check into `validate_settings`; compose files.
- **Covers**: AC2, AC3, AC4, AC6, AC7, AC10
- **Data model impact**: none
- **DoD**: `git ls-files -u` empty; `pytest tests/` green; each changed behavior has a test red on
  `a6b999a`; existing tests stay green; `git grep -nE 'WEB_CONCURRENCY ?> ?1' -- ':!specs/'` hits all
  state their real condition.

### Phase 2 — Squid example, script and operator docs (MR 1)
- Work: `sandbox/squid.conf`, `sandbox/conf.d/README.md`, error pages, AC8 emulator and probe;
  `sandbox-pull.sh` and its test; templates and docs in AC11.
- **Covers**: AC8, AC11, AC12
- **Data model impact**: none
- **DoD**: AC8 probe passes on the recorded squid image; emulator matrix and order test green;
  AC11 render-and-validate test green in all three cells;
  stubbed-`PATH` test green; `shellcheck scripts/sandbox-pull.sh` clean;
  `git grep -niE "oauth2? (redirect|callback)" -- ':!specs/'` passages read and correct;
  `pre-commit run --all-files` green.

### Phase 3 — Cleanup (MR 2)
- Work: stale references.
- **Covers**: none
- **Data model impact**: none
- **DoD**: `git grep -n 'Dockerfile\.agent' -- ':!specs/'` empty; no sandbox/broker doc or comment
  presents the broker-off path as the current default (case-insensitive multi-line search for
  `today'?s\s+(behaviou?r|path|default)` and `today the`); `pre-commit run --all-files` green.

## Data model impact (summary)

None.

## Open questions

None.

## Decisions

- Defaults flip lands in MR 1, not alone: the boot refusals are what make the flip safe.
- MR 1 carries every template and doc an operator needs to run the new defaults; MR 2 is cleanup.
- Backend ACLs live in `squid.conf` before the include, seeded with the sentinel hosts and port
  8000, so any conf.d parses, a sentinel backend needs no fragment, and a fragment's same-name ACLs
  accumulate onto them.
- Generic egress uses a port ACL only `squid.conf` defines. A legacy fragment that widened
  `Safe_ports` for a backend on a non-standard port stops working until migrated: with
  `APP_ENV`/`OIDC_ENABLED` at their defaults, the old rule hands the sandbox the dev admin, so a
  loud failure is the safer upgrade. A legacy backend on 80/443 is covered by the documented
  migration only.
- Backend hosts and ports are two independent ACLs, not pairs: every backend host serves the same
  app, so a cross pairing only reaches the same two prefixes. A fragment host thus also gets port
  8000 at those prefixes, even if its 8000 is another listener.
- AC6 covers model credentials in the sandbox env file, not every secret it could hold.
- The env file is re-validated before each container but Docker still reads it by path: the file is
  backend configuration, and whoever can rewrite it can already rewrite the backend env. Expanding
  it into `-e KEY=VAL` would put the values in `ps` and in Docker error logs.
- Production compose pins the sandbox and broker off: it wires no Docker daemon, so a shell
  override could only break boot.
