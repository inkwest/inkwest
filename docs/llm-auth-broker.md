# LLM auth broker

**Status — implemented; ON by default (`LLM_BROKER_ENABLED=true`), inert while `SANDBOX_ENABLED=false`.** Port of
the OAuth2 MCP reverse-proxy pattern (`docs/mcp-oauth2-proxy.md`) to the **model inference call**
itself.

## TL;DR

The sandboxed engines (Claude CLI, inkwest-agent, opencode) reach Bedrock only through squid. Without the
broker, the **real** `AWS_BEARER_TOKEN_BEDROCK` is set in the sandbox container's base env via `sandbox_env_file` (`--env-file`, readable at `/proc/1/environ`), so a
compromised sandbox holds a valid Bedrock credential. The broker removes that: the sandbox
carries only a short-lived, opaque **per-turn grant**; a backend reverse-proxy verifies it,
swaps in the real bearer, and forwards to Bedrock. The real credential lives only in the
backend process. Every sandboxed transport sends `Authorization: Bearer …` — the Claude CLI
(`ANTHROPIC_BEDROCK_BASE_URL`), the inkwest-agent's boto3 (`endpoint_url`), and opencode's AI
SDK (`opencode.json` `provider.amazon-bedrock.options.baseURL`) — with **no SigV4**, so the
broker is a pure header swap + transparent byte passthrough; the eventstream is streamed back
untouched. Since the budget-accuracy work the broker additionally **meters** each data-plane
call: a passive tee (`app/services/llm_metering.py`) observes the forwarded bytes and, in a
detached post-stream task (bounded concurrency + pending cap, one idempotent retry — a slow
billing DB never sits in the proxied call's teardown), persists one authoritative
`usage_records` row per Bedrock call
(`source='broker'`, cache tokens included, shared per-turn `turn_id`) — with the broker on,
the orchestrators skip their own budget row (see `docs/BUDGET.md`). The bytes themselves are
still forwarded unmodified; a metering failure only logs `llm_proxy_metering_*` warnings and
bumps `inkwest_llm_metering_failures_total{reason}` — it never breaks the stream. A stream cut
mid-call (user Stop) is still billed by AWS: invoke-stream falls back to the Anthropic
self-report seen so far; converse-stream has no pre-terminal usage, so the cut call yields no
row and counts as a `no_usage` miss (stop semantics in `docs/BUDGET.md`).

## Components

| Piece | File | Role |
|---|---|---|
| Broker route (data plane) | `app/api/routes/llm_proxy.py` | `POST /api/llm-proxy/model/{id}/{op}` — verify grant, RESTRICT (`model_id` ∈ enabled registry models/ARNs, `op` ∈ `converse`/`converse-stream`/`invoke`/`invoke-with-response-stream`), swap `Authorization` → real bearer, stream to `bedrock-runtime.<region>.amazonaws.com`, and meter the response (one `source='broker'` usage row per call). |
| Metering tee | `app/services/llm_metering.py` | Decodes the forwarded bytes (eventstream via botocore / JSON body) into the billed token counts — `invocationMetrics` is the invoke-stream truth, Converse `usage` accepts both cache-key spellings; fail-safe (parse failure ⇒ no row + warning, never touches the stream). |
| Broker route (control plane) | same file | `GET /api/llm-proxy/{resource}` for a read-only allowlist (`inference-profiles`, `foundation-models`) → `bedrock.<region>.amazonaws.com`. Claude Code lists these to resolve a model to its **regional inference profile** (bare on-demand ids aren't invocable in regions like `eu-west-1`) and points the GETs at the same base URL — without this leg, resolution 404s and the data-plane invoke then fails. Same grant verify + bearer swap. |
| Grant store | `app/services/llm_proxy_token.py` | In-process registry of opaque per-turn grants. `mint` at turn start, `verify` by lookup, `burn` at turn end. **Not a JWT** — a JWT can't be revoked before expiry; the grant must die when the turn ends. |
| Wiring | `app/services/llm_broker.py` | `cli_broker_env` / `agent_broker_env` (inject), `agent_bedrock_endpoint_url`, `burn_env` (revoke). The single gate + base-URL derivation for all three engines (opencode reuses `agent_broker_env` + points its `provider.amazon-bedrock.options.baseURL` at the broker via its per-turn `opencode.json`). |
| Backend bearer | `Settings.aws_bearer_token_bedrock` | The real Bedrock API key, read from the backend process env `AWS_BEARER_TOKEN_BEDROCK`. |

Upstream is structured as a dispatch (`_UPSTREAMS`, `bedrock-bearer` today) so a Mantle /
direct-Anthropic-key shape can be added later without touching the route body.

## Enable

0. **Precondition — single worker / single replica.** The grant store is in-process, so with
   `LLM_BROKER_ENABLED=true` and `SANDBOX_ENABLED=true` the backend **refuses to start**
   (`validate_settings`, before any startup side effect) when `WEB_CONCURRENCY>1`. It cannot detect `uvicorn/gunicorn --workers N` set without that env var,
   nor cross-host replicas — those must be single-replica or sticky-routed by deployment. Reconcile
   topology to single-worker **before** enabling the sandbox (the broker rides it), or the boot fails fast.
1. **Strip the sandbox cred first**: remove `AWS_BEARER_TOKEN_BEDROCK` (and any other model
   credential) from `sandbox_env_file`, assigned or bare-named; boot refuses a model credential
   in `sandbox_env_file` while the broker is on. `CLAUDE_CODE_USE_BEDROCK` /
   `ANTHROPIC_BEDROCK_BASE_URL` there are harmless (the orchestrator injects them per turn via
   `docker exec -e`, which overrides the env-file), but point them at nothing real or drop them
   for clarity.
2. **Backend process env**: `LLM_BROKER_ENABLED=true`, `AWS_BEARER_TOKEN_BEDROCK=<real key>`,
   `AWS_REGION=<region>`. The bearer lives **only here** now — and the model-catalog discovery
   (`model_catalog`) reads it from the **backend settings** too (never `sandbox.env`), so
   stripping the sandbox cred in step 1 doesn't break catalog refresh. Enable at least one model
   in admin settings: the broker is **fail-closed**, so with no enabled models the CLI turn is
   refused with a clear error (the agent path 403s — see Restriction).
3. **A broker host must be set** — the broker base URL is `<host>/api/llm-proxy`, where the
   host is `LLM_BROKER_BASE_URL` when set, else the `MCP_PROXY_BASE_URL` host (one host for
   both, the previous default). Splitting them keeps model traffic pod-local while the MCP
   host stays external; broker traffic sent there would hairpin through the shared load
   balancer, whose 60s idle timeout severs a response the model is still preparing. Either way
   squid must let the host through (see Squid below). Prefer a plain-HTTP host: an `https`
   backend host must sit in `allowed_domains`, which opens every backend route through it
   (squid cannot path-filter CONNECT). A sentinel host (see `sandbox._SELF_HOST_SENTINELS`)
   is additionally mapped to the backend's own address via `--add-host`. If neither is set the
   backend **refuses to boot** (`validate_settings`): no grant would reach the sandbox and
   the env file is refused if it carries a model key, so every model call would fail.

> **inkwest-agent engine — rebuild the agent image first.** The agent only routes through the
> broker if its baked-in `inkwest_agent` honours `bedrock_endpoint_url` (added in
> `PROTOCOL_VERSION = 5`). A toolbox image built before that ignores/rejects the field and would
> call Bedrock directly with the now-stripped key — broken model calls. Rebuild + redeploy the
> agent toolbox image (protocol ≥ v5 — v5 is the minimum, current images ship newer) **before**
> step 1 when the `inkwest-agent` engine is in use.
> This leg also requires the `inkwest-agent` engine enabled via `AGENTIC_ENGINES` (the CLI leg
> does not). Broker-OFF turns are unaffected: the orchestrator omits the unset field from the
> turn-spec, so an older agent still parses it.

> **opencode engine — rebuild the agent image + allowlist `models.dev`.** opencode ships in the
> same agent image (pinned `OPENCODE_VERSION`), so enabling it needs an image rebuild + redeploy,
> and its per-run model-catalog fetch needs `models.dev` on the squid allowlist. Broker wiring is
> automatic (the orchestrator writes the proxy `baseURL` into the per-turn `opencode.json` and
> injects the grant via `docker exec -e`); enable it via `AGENTIC_ENGINES` (e.g.
> `claude-cli,opencode`). With the broker on, `AWS_REGION` must be set in the backend env
> (`validate_settings` enforces it whenever the broker runs with a sandboxed engine).

## Rollback (fully reversible)

Set `LLM_BROKER_ENABLED=false` **and** restore `AWS_BEARER_TOKEN_BEDROCK` and
`CLAUDE_CODE_USE_BEDROCK=1` in `sandbox_env_file` (the commented lines in
`backend/sandbox.env.example`). The engines stop injecting the per-turn grant and
`CLAUDE_CODE_USE_BEDROCK`, so the sandbox container's base env carries both from
`sandbox_env_file` again. No schema, no data migration.

## Squid

The sandbox reaches the backend only at `/api/mcp-proxy/` and `/api/llm-proxy/`, over plain
HTTP; squid denies every other request to a backend host (`ERR_BACKEND_PATH`).

- The sentinel hosts (`host.docker.internal`, `inkwest-backend.internal`) on port 8000 are
  seeded in `sandbox/squid.conf`: no fragment needed.
- Another plain-HTTP backend host or port: a fragment in `sandbox/conf.d/` (mounted at
  `/conf.d/*.conf`), `acl` lines only, never `http_access`:
  ```
  acl backend_hosts dstdomain <host>
  acl backend_ports port <port>
  ```
  Hosts and ports are independent: each backend host also gets 8000, the sentinels get the
  fragment port, always at the two prefixes only.
- An `https` MCP host is reached by CONNECT (no path visible), so it stays in
  `allowed_domains`. Never put a plain-HTTP backend host in `allowed_domains`: that opens
  every route. An `https` backend host has no other option and gets the same exposure; use a
  plain-HTTP host with `backend_hosts` instead.
- **Migrating a legacy fragment** (backend in `allowed_domains`, `Safe_ports` widened): replace
  `acl allowed_domains dstdomain <host>` with `acl backend_hosts dstdomain <host>` and
  `acl Safe_ports port <port>` with `acl backend_ports port <port>`, then recreate the proxies.
  Until then a backend on a port other than 80/443 fails closed (`ERR_EGRESS_PORT`); one on
  80/443 stays fully open and must be migrated too.

`.amazonaws.com` Bedrock hosts stay open at the network level, but with no Bedrock credential
in the sandbox they are no longer a credentialed egress path. Details:
`sandbox/conf.d/README.md`.

## Security model

- **Per-turn grant, burned on turn end.** Minted at turn start, injected into the sandbox,
  and `burn`ed in the orchestrator `finally` (every exit path — cancel/error included, after
  the agent process is gone). A token exfiltrated from a sandbox is dead the moment the turn
  ends; the exfiltration window is the turn's duration, not a fixed lifetime — and within it
  the grant is bounded to `_MAX_CALLS_PER_GRANT` requests (see the backstops below).
- **Restriction (fail-closed).** Only enabled registry models (their ARNs + regional
  inference-profile ids) and the allowed Bedrock ops pass the broker. **No enabled rows ⇒
  nothing invocable** (unlike the default-open model picker — the broker is a credential gate).
  A grant cannot invoke an unconfigured model. The broker also strips any `x-amz-*` SigV4/
  session-token header from the sandbox's request, so a compromised sandbox can't inject AWS
  signing material onto the broker's authenticated upstream call (`x-amzn-bedrock-*` is kept).
- **Binding (current limit).** The grant carries `user_id`/`session_id` for audit, but the
  broker does not cross-check them against the request — Bedrock's URL has no session field.
  Isolation comes from the short, burned lifetime, **not** from per-call session enforcement. A
  grant alive mid-turn is interchangeable across enabled models. Tightening this (per-session
  model allowlist, or a forgeable-proof session binding) is deferred.
- **Single-replica — ENFORCED.** The grant store is in-process; a sandbox's broker call must
  reach the **same** backend process that minted its grant. The backend fail-fasts at startup
  when `LLM_BROKER_ENABLED=true`, `SANDBOX_ENABLED=true` and `WEB_CONCURRENCY>1` (`validate_settings`, before any startup side effect); `--workers N` without
  that env var, and cross-host replicas, are undetectable from app code and need single-replica
  deployment or sticky routing.
- **TTL backstop + store cap + call cap + stream cap.** A 2 h TTL cleans up a grant orphaned
  when the backend is SIGKILLed before its `finally` runs; the explicit `burn` is the primary
  path. The store is also hard-capped (`_MAX_GRANTS`) — at the cap, mint evicts the
  oldest-expiring grant, so a burst of un-burned grants can't grow memory without bound between
  TTLs. Each grant additionally dies after `_MAX_CALLS_PER_GRANT` (500) verified requests —
  legit turns use tens — bounding the cost amplification of a grant that outlives its turn (a
  compromised sandbox in the crash-orphan window can no longer hammer Bedrock until the TTL).
  Each proxied response stream is force-closed at a 2 h total wall-clock ceiling
  (`LLM_PROXY_STREAM_MAX_SECONDS`) so a slowloris upstream can't pin a worker slot past the
  inter-byte idle timeout.
- **Recognizable grant.** Every grant is prefixed `inkwest-ephemeral-` (256-bit CSPRNG suffix),
  so it's instantly distinguishable in logs / `/proc/<pid>/environ` / a Bedrock error body from
  a real Bedrock key (`ABSK…`) — the prefix is cosmetic; the suffix is what's unguessable.
- **Network exposure.** The grant is the route's only application-level auth, so `/api/llm-proxy`
  must NOT sit on a public ingress: the sandbox reaches it solely via a squid-allowlisted host —
  the in-pod `llm_broker_base_url` sentinel when set (mapped by `--add-host`, traffic never
  leaves the pod), else the `mcp_proxy_base_url` host. Keep it off the public ALB / restrict it
  so a leaked grant alone isn't usable off-host for its lifetime.

## Scope

In scope: all three sandboxed engines (CLI + inkwest-agent + opencode) — they cross the sandbox boundary, so the
broker keeps the real Bedrock credential out of the container. (There is no non-sandboxed
in-process inference path anymore; the legacy SDK/Converse orchestrators were removed.)
