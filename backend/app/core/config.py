"""
Application configuration using pydantic-settings.
"""

import ipaddress
import os
import re
import socket
import unicodedata
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.push_keys import is_p256_public_key, is_vapid_subject, load_vapid

# Captured once at import (≈ process startup). When no build-time VERSION is
# injected (the "dev" sentinel below), the backend reports this startup-stamped
# version so every restart looks like a fresh deploy to the update-banner check
# letting the banner be exercised locally without building an image.
# The leading "v" matches the prod build convention (Dockerfile VERSION=v…, git tags).
_DEV_VERSION = f"v0.0.0-dev-{datetime.now().strftime('%Y%m%d-%H%M%S')}"


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Database
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/inkwest"

    # Postgres schema the app's tables live in; core.database pins it onto search_path.
    db_schema: str = "inkwest"

    # DEPRECATED, ignored — TEMPORARY migration shim. AI_PROVIDER was removed (dispatch
    # is engine-only — see AGENTIC_ENGINES). Kept only as an accepted-but-unused field
    # so a stale value lingering in a .env file, compose env_file, or k8s manifest does
    # not trip pydantic-settings' extra=forbid and crash startup during migration.
    # Nothing reads it. Drop once every env (local + the deployed
    # manifests) has been scrubbed of AI_PROVIDER.
    ai_provider: str | None = None

    # Agentic engines enabled in this deployment (CSV). An engine is *which
    # agentic loop* runs a turn — the single driver of a turn, decoupled from the
    # inference backend (the CLI/sandbox configures its own):
    #   - claude-cli    : Claude Code CLI in the sandbox (Claude models only)
    #   - inkwest-agent : the custom Converse loop (all Bedrock vendors)
    #   - opencode      : the opencode CLI agent in the sandbox (all Bedrock vendors)
    # Default `claude-cli` preserves today's behavior exactly (no AWS needed until
    # an agent engine is enabled). The catalog is engine-aware (see app.services.engines
    # / model_catalog): non-Claude Bedrock models are only surfaced when an *agent*
    # engine (inkwest-agent or opencode) that can run them is enabled.
    # See docs/SANDBOXED_AGENT_RUNTIME.md (decision #7).
    agentic_engines: str = "claude-cli"

    # Anthropic settings. The default model is NOT env-configured: it lives in
    # the database (admin Model screen), falling back to the newest model of
    # the provider's catalog (see app.services.model_catalog).
    anthropic_api_key: str | None = None

    # AWS Bedrock settings
    aws_region: str | None = None
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    # Real Bedrock API key (bearer) the LLM auth broker swaps the sandbox's per-turn grant
    # for (app.api.routes.llm_proxy). Read from the backend process env
    # AWS_BEARER_TOKEN_BEDROCK — the SAME var name that used to ride sandbox_env_file INTO
    # the sandbox. When llm_broker_enabled is on it lives ONLY in the backend process: both
    # the Claude CLI and boto3 send it to Bedrock as `Authorization: Bearer …` (no SigV4),
    # so the broker is a pure header swap. Unset = broker route returns 503 (not configured).
    aws_bearer_token_bedrock: str | None = None

    # Claude CLI settings (for local development without API costs)
    claude_cli_path: str = "claude"  # Path to claude binary
    claude_cli_timeout: int = 120  # Longer timeout for CLI
    # Inactivity guard for the agent/CLI stdout stream: if the subprocess emits no line
    # for this many seconds it's treated as stalled (killed, turn errored) instead of
    # hanging the chat process loop forever. Resets on every emitted line — a live turn
    # (long tool call, model thinking) keeps it alive; only true silence trips it. Must
    # exceed the worst-case legit gap (cold sandbox + MCP handshake + slow tool).
    agent_stream_idle_timeout: int = 120
    # Second, independent guard: max seconds with no *client-visible* progress (assistant
    # text, tool start/result) while the agent is still writing stdout. The idle guard above
    # resets on ANY line, so an agent that keeps emitting keepalives/partials while advancing
    # nothing renews it forever and hangs the turn until the user gives up (observed: 55 min).
    # Must exceed the slowest legitimate single step — a long model completion with thinking,
    # or one slow tool call — since neither emits a client-visible event until it lands.
    # 0 disables it.
    agent_progress_timeout: int = 900
    # Comma-separated model IDs the CLI's backend serves (Anthropic API, Bedrock
    # profiles, gateway...). There is no catalog API for this provider, so the
    # operator declares it; selected models are passed via `claude --model`.
    # Order matters: the FIRST entry is the zero-config default model.
    # Empty = fall back to the pricing-table catalog.
    claude_cli_models: str = ""

    # Kubernetes
    kubeconfig_dir: str = "/etc/inkwest/kubeconfigs"
    kubectl_timeout: int = 30

    # Build metadata, injected as env vars at image build time (see Dockerfile:
    # VERSION / COMMIT_HASH). Surfaced read-only via /version so the SPA can detect
    # a newer deployment and prompt a reload. Defaults are dev/local placeholders.
    version: str = "dev"
    commit_hash: str = "unknown"
    build_timestamp: str = "unknown"

    # App
    app_env: Literal["development", "production"] = "development"
    frontend_url: str = "http://localhost:3000"
    cors_origins: str = ""  # Comma-separated allowed origins; empty = frontend_url only
    # Comma-separated Host header allowlist (TrustedHostMiddleware). Empty = disabled.
    # Opt-in on purpose: a strict allowlist would reject k8s/ALB liveness probes that send
    # the pod IP as Host, so the operator sets the public hostname(s) here explicitly
    # (wildcards like `*.example.com` are supported). Production warns when left empty.
    trusted_hosts: str = ""
    secret_key: str = "change-me-in-production"  # For JWT signing
    system_prompt_extra: str = ""  # Extra instructions appended to the default system prompt

    # ==========================================================================
    # OIDC Authentication
    # ==========================================================================
    oidc_enabled: bool = False
    oidc_issuer_url: str | None = None  # e.g., https://accounts.google.com
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_redirect_uri: str | None = None  # e.g., http://localhost:8000/api/auth/callback
    oidc_scopes: str = "openid profile email"  # Space-separated scopes
    oidc_roles_claim: str = "roles"  # Claim path for roles in ID token
    oidc_admin_role: str = "admin"  # Role name that grants admin access
    login_redirect_mode: Literal["auto", "prompt"] = "prompt"

    # ==========================================================================
    # Budget Management
    # ==========================================================================
    # Off by default: Inkwest targets trusted single-org deployments, so LLM cost abuse is not a
    # front-line concern. The mechanism is fully available — enable it (admin UI or env) to
    # get a server-side spend ceiling; when on, the chat gate fails CLOSED on a check error
    # (see chat._budget_block_reason). Admin-overridable at runtime.
    budget_enabled: bool = False
    # Per-user default spend cap in USD/month applied to every user without a more
    # specific (user/role/global) budget row. 0 = no default cap. Admin-overridable
    # at runtime via the budget_enabled / default_monthly_cost_limit_usd app settings.
    default_monthly_cost_limit_usd: float = 0.0
    default_daily_token_limit: int = 100000  # Default daily limit per user
    default_monthly_token_limit: int = 2000000  # Default monthly limit per user
    global_daily_token_limit: int = 1000000  # Global daily limit
    global_monthly_token_limit: int = 20000000  # Global monthly limit

    # ==========================================================================
    # Rate limiting (in-process; single-replica, like the other in-RAM stores)
    # ==========================================================================
    # Abuse/DoS/cost control. Per-IP token buckets on HTTP routes (a stricter bucket on
    # /api/auth to blunt credential brute-force) plus a per-user cap on WS turn starts (the
    # expensive LLM path). OFF by default for trusted single-org deployments. The
    # mechanism is fully available — enable it (and tune the limits below) if the tool is
    # ever exposed more broadly. In-process (single-replica); pair with an ingress/WAF limit.
    rate_limit_enabled: bool = False
    rate_limit_ip_per_minute: int = 120  # general /api/* requests per client IP
    rate_limit_auth_ip_per_minute: int = 20  # /api/auth/* per client IP (login/callback/ticket)
    rate_limit_turn_per_user_per_minute: int = 30  # WS chat turn starts (message/retry) per user
    # Trusted reverse-proxy hops in front of the app (ALB = 1). The client IP is taken
    # `n` positions from the RIGHT of X-Forwarded-For (the entry the trusted proxy appended),
    # so a client-spoofed leading XFF cannot evade the per-IP limit. 0 = ignore XFF entirely
    # (use the socket peer) for a directly-exposed deployment.
    rate_limit_trusted_proxy_hops: int = 1

    # ==========================================================================
    # Interactive Flow
    # ==========================================================================
    default_confirmation_mode: str = "expensive"  # none, tools, expensive, iterations, all
    default_cost_threshold_cents: int = 10  # Confirm when cost > $0.10
    default_iteration_interval: int = 5  # Confirm every 5 iterations

    # ==========================================================================
    # Web Search
    # ==========================================================================
    web_search_enabled: bool = False
    web_search_provider: str = "brave"  # brave, serpapi, google
    web_search_api_key: str | None = None
    web_search_max_results: int = 5
    # Comma-separated trusted domains
    web_search_trusted_domains: str = (
        "kubernetes.io,docs.docker.com,helm.sh,prometheus.io,grafana.com"
    )
    # Comma-separated blocked domains
    web_search_blocked_domains: str = ""

    # ==========================================================================
    # External Access Connectors (AWS / GitLab)
    # ==========================================================================
    connectors_enabled: bool = False
    # Backend callback URL the IdPs redirect to. Defaults to
    # f"{frontend_url}/api/connectors/callback" when unset.
    connector_redirect_base: str | None = None

    # AWS IAM Identity Center (SSO). Device Authorization Grant -> SSO token -> STS creds.
    aws_sso_enabled: bool = False
    aws_sso_start_url: str | None = None  # https://<org>.awsapps.com/start
    aws_sso_region: str | None = None  # region hosting Identity Center
    aws_sso_oidc_client_id: str | None = None  # pre-provisioned IdC OAuth app
    aws_sso_oidc_client_secret: str | None = None  # optional (confidential client)
    aws_sso_oidc_issuer: str | None = None  # e.g. https://oidc.<region>.amazonaws.com
    aws_cli_path: str = "aws"
    # Defense in depth: regex matched (case-insensitive) against "<account_name>.<role_name>"
    # to restrict which roles are offered/mintable. Empty/unset → no filter (all roles).
    aws_sso_role_filter: str | None = None

    # GitLab OAuth (public PKCE client -> no secret). Read-only scopes only.
    gitlab_enabled: bool = False
    gitlab_base_url: str = "https://gitlab.com"
    gitlab_oauth_client_id: str | None = None
    gitlab_oauth_scopes: str = "read_api read_repository"

    # ==========================================================================
    # Per-conversation Docker sandbox (claude-cli provider only)
    # Each conversation IS its own claude-toolbox container, paired with a sibling
    # squid proxy on an internal-only network; the toolbox's only egress path is the
    # proxy's domain allowlist. The backend drives the host Docker daemon via the
    # `docker` CLI (Docker-out-of-Docker). See app.services.sandbox.
    # On by default: off runs the engine inside the backend container, with its filesystem and
    # unrestricted egress. Turning it off is an explicit operator choice (SANDBOX_ENABLED=false).
    # ==========================================================================
    sandbox_enabled: bool = True
    sandbox_docker_path: str = "docker"
    sandbox_toolbox_image: str = ""  # claude-toolbox image (claude + kubectl + aws)
    # Image the broker spawns the inkwest-agent worker in (P1.3). Empty = reuse
    # sandbox_toolbox_image (the toolbox bakes the agent in, see agent/Dockerfile); set this to point at a dedicated agent image later (decision #6).
    sandbox_agent_image: str = ""
    # The sandbox container's HOME. Claude Code state (durable, for --resume) and the creds
    # tmpfs are anchored here, and CLAUDE_CONFIG_DIR is set to <home>/.claude so it works
    # regardless of the image's own HOME env. Set this to your image's home directory.
    sandbox_home: str = "/home/sandbox"
    sandbox_squid_image: str = ""  # squid proxy image
    # Host path, required with the sandbox on, bind-mounted read-only as the squid config.
    # The conf's access_log MUST target the mounted logs dir
    # (/var/log/squid/access.log), and its allowlist must cover .eks.amazonaws.com +
    # the chosen Claude backend endpoint.
    sandbox_squid_conf: str = ""
    # Host path, required with the sandbox on, bind-mounted read-only as the squid
    # error_directory (/etc/squid/errors): the LLM-parseable error templates in
    # sandbox/errors. The checked-in squid.conf sets error_directory, so squid FATALs
    # without it.
    sandbox_squid_errors: str = ""
    # Host path, required with the sandbox on, bind-mounted read-only at a DEDICATED /conf.d
    # in the proxy: the
    # checked-in squid.conf `include`s /conf.d/*.conf, so local/site-specific ACL fragments
    # (e.g. extra allowed_domains for a VPN) can extend the policy without editing the
    # tracked squid.conf. A dedicated dir (not the image's /etc/squid/conf.d) avoids pulling
    # in the stock image's `http_access allow localnet` and fails CLOSED when unmounted. A
    # committed placeholder keeps the glob non-empty (squid FATALs on a zero-match include).
    sandbox_squid_confd: str = ""
    # Optional resolver for the proxy container (`docker run --dns`). The stock squid
    # image often can't resolve public names via the host's stub resolver — set this
    # (e.g. 1.1.1.1, as in the POC) when egress fails with DNS errors. Empty = default.
    sandbox_proxy_dns: str = ""
    # Host path to the sandbox .env — provider-agnostic model-backend creds for the
    # in-toolbox `claude` (Anthropic API / Bedrock / Vertex / gateway). Mounted into
    # the backend; passed to the conversation container via `docker run --env-file`.
    sandbox_env_file: str = ""
    # Host root for per-conversation dirs (logs/, home/, workdir/). Bind-mounted into
    # the backend at the same path so it can create the dirs the daemon then binds.
    sandbox_sessions_root: str = "/var/lib/inkwest/sessions"
    # Root for per-session AWS/kube credentials, on a RAM-backed (tmpfs) volume shared
    # between the backend and the dind daemon so the daemon can bind-mount each session's
    # `<id>/.aws` into its conversation container — without the secrets ever touching
    # disk. When set, it becomes the AWS creds base (see connector_exec._aws_base); empty
    # falls back to the backend-local /dev/shm projection (no sandbox propagation).
    sandbox_creds_root: str = ""
    sandbox_idle_ttl: int = 1800  # reap a conversation idle longer than this (s)
    sandbox_provision_timeout: int = 60  # wait for proxy healthy + toolbox up (s)
    sandbox_cpu_limit: str = "1.0"  # docker run --cpus, per container
    sandbox_memory_limit: str = "1g"  # docker run --memory, per container
    sandbox_pids_limit: int = 512  # docker run --pids-limit, per container
    # Per-user ceiling on concurrent conversation sandboxes (each = conv + squid
    # container pair). When a user's new turn would exceed it, their oldest IDLE
    # sandbox(es) are soft-reaped (durable dir kept → cold-start later); in-use ones
    # are never killed, so an all-busy user runs briefly over-cap. 0 = unlimited. This
    # is only the boot default — the live value is admin-tunable (app_settings) without
    # a restart; see app.services.sandbox._max_sessions_per_user.
    sandbox_max_sessions_per_user: int = 5

    # File attachments uploaded into a conversation's /workdir and referenced to the
    # agent as @/workdir/<file>. Sandbox/claude-cli only (the only orchestrator with a
    # workdir + @-syntax). Limits guard host disk and prompt size; only these
    # extensions are accepted (comma-separated, case-insensitive, no dots).
    attachment_max_bytes: int = 10 * 1024 * 1024  # 10 MiB per file
    attachment_max_per_message: int = 10

    # Max characters accepted in a single chat message (WS `message`/`retry`). Bounds input
    # token cost, DB row size and prompt-cache churn; oversize turns are rejected before the
    # LLM call. Also set the uvicorn WS frame cap (`--ws-max-size`) for a transport-level
    # backstop. ~48k chars ≈ well under typical context limits while allowing pasted logs.
    max_message_chars: int = 48_000
    # Max concurrent WebSocket connections per authenticated user (across all sessions) and,
    # separately, per anonymous share-link token. Bounds socket/memory growth and the O(n)
    # presence fan-out on the single replica. 0 = unlimited.
    max_ws_connections_per_user: int = 20
    max_ws_connections_per_share: int = 30
    attachment_allowed_extensions: str = (
        "png,jpg,jpeg,gif,webp,svg,pdf,txt,md,log,json,yaml,yml,"
        "csv,tsv,toml,ini,conf,xml,html,sh,py,js,ts,go,sql"
    )

    # Artifacts: files the agent writes into /workdir/artifacts/ during a turn, snapshotted
    # at turn end and served back. Extensions outside the fixed content-type map are ignored.
    artifact_max_bytes: int = 10 * 1024 * 1024  # 10 MiB per file
    artifact_max_per_turn: int = 20
    artifact_max_bytes_per_session: int = 200 * 1024 * 1024  # snapshots kept per conversation
    artifact_allowed_extensions: str = (
        "html,htm,svg,png,jpg,jpeg,gif,webp,pdf,csv,tsv,json,md,txt,log,yaml,yml,xml"
    )

    # Per-user preferences + personal skills quotas. Soft caps, server-
    # enforced: they bound the agent's per-turn context (every active personal skill
    # is materialized into the sandbox) and host storage. Tunable per deployment.
    user_skills_max_count: int = 50  # max ACTIVE personal skills per user
    user_skill_max_bytes: int = 64 * 1024  # max SKILL.md size, per personal skill
    user_prefs_doc_max_bytes: int = 256 * 1024  # max serialized preferences document

    # ==========================================================================
    # MCP catalog — the set of MCP servers users may enable per conversation.
    # JSON object {"<key>": "<base64(server-def-json)>"}; each value base64-decodes
    # to the Claude `mcpServers[<key>]` definition (command/args/env/url…). Kept
    # server-side: only keys are exposed to the browser, never the definitions or
    # any secret they embed. Parsed/validated by app.services.mcp_catalog.
    # ==========================================================================
    mcp_catalog: str = ""

    # ==========================================================================
    # OAuth2 MCP catalog — remote MCP servers that authenticate via the MCP
    # Authorization spec (OAuth 2.1). Same outer shape as MCP_CATALOG
    # ({"<key>": "<base64(server-def-json)>"}) but each decoded def is the oauth
    # kind: {"type":"http","url":"https://…/mcp","scopes":[…],"client_id?":…}.
    # Kept separate from MCP_CATALOG so static entries (Coralogix, …) are never
    # entangled with the brokered-OAuth flow. Parsed by app.services.mcp_oauth_catalog.
    # ==========================================================================
    mcp_catalog_oauth2: str = ""
    # Fixed base for the OAuth2 MCP callback (must match what is registered at the
    # AS / sent in DCR). Falls back to frontend_url, mirroring connector_redirect_base.
    mcp_oauth_redirect_base: str | None = None
    # Base URL the sandboxed CLI uses to reach the in-app MCP reverse proxy
    # (app.api.routes.mcp_proxy). MUST be a host the per-conversation squid lets through
    # (backend_hosts, sandbox/conf.d/README.md) and can route to the backend, NOT 127.0.0.1
    # (that is the toolbox itself). Empty disables oauth-entry injection into .claude.json
    # (Increment 2).
    mcp_proxy_base_url: str = ""
    # Explicit allowlist (comma-separated exact hostnames) of OAuth2 MCP servers permitted to
    # resolve to a non-public address — for internal/VPN-hosted MCP servers behind private DNS.
    # The SSRF guard still requires https and still IP-pins the connection; this only waives the
    # public-IP requirement for these exact hosts. Empty = public-only (the safe default). A
    # deliberate, scoped operator decision — not a blanket private-network opener.
    mcp_oauth_allow_hosts: str = ""

    # ==========================================================================
    # LLM auth broker (every sandboxed engine): zero model secret in the sandbox.
    # On: the broker route (app.api.routes.llm_proxy) verifies a short-lived opaque grant
    # minted per turn, swaps it for the backend-held aws_bearer_token_bedrock, and forwards
    # to real Bedrock. The sandbox holds only the grant + the broker base URL, whose host is
    # llm_broker_base_url, else mcp_proxy_base_url; squid lets it through as a backend_hosts
    # entry (sentinels seeded, others via a conf.d fragment). On by default; inert while
    # sandbox_enabled is off. Off: the real bearer rides sandbox_env_file into the sandbox,
    # which an Anthropic API key backend needs (the broker is Bedrock-only). Rollback = flip
    # this off + restore AWS_BEARER_TOKEN_BEDROCK and CLAUDE_CODE_USE_BEDROCK in
    # sandbox_env_file (see docs/llm-auth-broker.md §Rollback).
    # ==========================================================================
    llm_broker_enabled: bool = True
    # Base URL the sandbox uses to reach the broker, when it must differ from
    # mcp_proxy_base_url. Empty = inherit that host (one host for both).
    # Splitting them lets mcp_proxy_base_url stay on an external host (e.g. the ingress) while
    # broker traffic stays pod-local: routing it through the shared load balancer costs a
    # hairpin, ~15x latency, and a 60s idle cut mid-generation. The OAuth2 MCP
    # callback host is mcp_oauth_redirect_base / frontend_url, not this.
    # Set to a self-host sentinel (see sandbox._SELF_HOST_SENTINELS) to reach the backend
    # directly; the sandbox proxy maps it to the backend's own address at provisioning.
    llm_broker_base_url: str = ""

    # At-rest encryption keys for operator secrets (e.g. the OAuth2 MCP catalog client
    # secret). JSON map {"<version>": "<base64 32-byte key>"}; the highest version seals new
    # writes, older versions stay to decrypt existing values (rotation). Empty = sealing
    # disabled (secrets stored as-is). Generate a key with `openssl rand -base64 32`.
    secretbox_keys: str = ""

    # Web Push (VAPID). All three set = browser notifications on; none = off; partial = boot error.
    vapid_public_key: str = ""
    vapid_private_key: SecretStr = SecretStr("")
    vapid_subject: str = ""  # mailto: or https: contact the push services may reach

    # Prometheus metrics exporter on a DEDICATED port (separate from the API). On by default;
    # serves the global registry (process/Python + the inkwest_* app metrics) at /metrics.
    # The endpoint is UNAUTHENTICATED and binds 0.0.0.0 for in-cluster scraping — restrict
    # this port to the scraper via NetworkPolicy/firewall (the port is the isolation
    # boundary). Boot is best-effort: a port clash logs and the app continues. The exporter
    # serves ONE process's registry, so this assumes the documented single-worker /
    # single-replica deployment; with multiple uvicorn workers only one binds the port and
    # counters would reflect that worker alone (move to prometheus_client multiprocess mode
    # before scaling out).
    metrics_enabled: bool = True
    metrics_port: int = 9090

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    @property
    def agent_image(self) -> str:
        """Image to spawn the inkwest-agent worker in: the dedicated image if set,
        else the toolbox image (which bakes the agent in)."""
        return self.sandbox_agent_image or self.sandbox_toolbox_image

    @property
    def agentic_engines_list(self) -> list[str]:
        """Enabled engines, parsed from the CSV (order preserved, deduped)."""
        seen: dict[str, None] = {}
        for raw in self.agentic_engines.split(","):
            engine = raw.strip()
            if engine:
                seen.setdefault(engine, None)
        return list(seen)

    @property
    def cors_origins_list(self) -> list[str]:
        """Origins CORS trusts: the CSV override, else the frontend URL."""
        if self.cors_origins:
            return [o.strip() for o in self.cors_origins.split(",") if o.strip()]
        return [self.frontend_url]

    @property
    def push_enabled(self) -> bool:
        """Web Push is on only when every VAPID setting is present."""
        return bool(
            self.vapid_public_key
            and self.vapid_private_key.get_secret_value()
            and self.vapid_subject
        )

    @field_validator(
        "sandbox_toolbox_image",
        "sandbox_squid_image",
        "sandbox_squid_conf",
        "sandbox_squid_confd",
        "sandbox_squid_errors",
        "sandbox_env_file",
        "aws_bearer_token_bedrock",
        "aws_region",
        "llm_broker_base_url",
        "mcp_proxy_base_url",
        mode="before",
    )
    @classmethod
    def _strip(cls, value: Any) -> Any:
        # Padding from an env file or a YAML block must not make a whitespace-only value look set.
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _stamp_dev_version(self) -> "Settings":
        # "dev" means no build-time VERSION was injected. On a local/dev run, swap it
        # for a startup-stamped version so a backend restart trips the update banner.
        # Gated on app_env: a prod image that forgot to inject VERSION keeps the static
        # "dev" sentinel rather than churning a fresh version (and banner) per restart.
        if self.version == "dev" and self.app_env == "development":
            self.version = _DEV_VERSION
        # CI non-tag image: the build injects COMMIT_HASH but no tag, so VERSION keeps
        # the Dockerfile default "v0.0.0". Append the sha so the build is identifiable
        # and the update banner trips per redeploy (every dev image would otherwise
        # report an identical "v0.0.0"). Skip when no real sha was injected.
        elif self.version == "v0.0.0" and self.commit_hash not in ("", "unknown", "00000000-dirty"):
            self.version = f"{self.version}-{self.commit_hash}"
        return self


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


# The code default, plus the placeholder the root .env.example and docker-compose.yml ship.
_SECRET_KEY_PLACEHOLDERS = frozenset(
    {
        "change-me-in-production",  # pragma: allowlist secret
        "change-this-to-a-random-secret-in-production",  # pragma: allowlist secret
    }
)

# Model credentials the LLM broker keeps out of the sandbox.
SANDBOX_MODEL_CREDENTIALS = frozenset(
    {
        "AWS_BEARER_TOKEN_BEDROCK",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    }
)

_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def validate_sandbox_env_file(path: str, *, broker_on: bool) -> None:
    """Refuse a sandbox env file Docker cannot read or parse, or one that hands the sandbox a
    model credential while the broker is on. Errors name the setting, a line number or a
    credential key, never file content.
    """
    if not path:
        return
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        raise ValueError("SANDBOX_ENV_FILE is missing, unreadable or a directory") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("SANDBOX_ENV_FILE is not valid UTF-8") from None
    found = set()
    # Mirrors docker --env-file: BOM, CRLF and leading whitespace dropped, `#` lines skipped,
    # and a bare KEY copies the backend's own value of KEY into the container.
    for number, line in enumerate(text.removeprefix("\ufeff").split("\n"), start=1):
        line = line.removesuffix("\r").lstrip()
        if not line or line.startswith("#"):
            continue
        key = line.partition("=")[0]
        # Docker rejects these and quotes the whole record in its error: refuse them first.
        if not key or " " in key or "\t" in key:
            raise ValueError(
                f"SANDBOX_ENV_FILE line {number} has an empty key or whitespace in its key"
            )
        if key in SANDBOX_MODEL_CREDENTIALS:
            found.add(key)
    if found and broker_on:
        raise ValueError(
            f"SANDBOX_ENV_FILE sets or names {', '.join(sorted(found))} while LLM_BROKER_ENABLED "
            "is true: the broker keeps model credentials out of the sandbox. Remove them, or set "
            "LLM_BROKER_ENABLED=false"
        )


def _ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _legacy_ipv4(host: str) -> bool:
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


def _base_url_problem(value: str, *, sandbox_on: bool) -> str | None:
    """Why a broker / MCP proxy base URL is refused, or None. The reason never quotes it."""
    if any(c.isspace() or unicodedata.category(c) == "Cc" for c in value):
        return "contains whitespace or a control character"
    if "?" in value or "#" in value:
        return "has a query or fragment"
    scheme, sep, rest = value.partition("://")
    scheme = scheme.lower()
    if not sep or scheme not in ("http", "https"):
        return "must be an http or https URL"
    netloc, slash, path = rest.partition("/")
    path = slash + path
    if "@" in netloc:
        return "must not carry userinfo"
    if netloc.startswith("["):
        inner, bracket, port_part = netloc[1:].partition("]")
        ip = _ip(inner) if bracket else None
        if not isinstance(ip, ipaddress.IPv6Address):
            return "has an invalid IPv6 literal"
        host = inner
        if port_part and not port_part.startswith(":"):
            return "has an invalid host"
        has_port, port = bool(port_part), port_part[1:]
    else:
        host, colon, port = netloc.partition(":")
        has_port = bool(colon)
        ip = _ip(host)  # no ":" left, so only an IPv4 literal can parse here
        if ip is None and _legacy_ipv4(host):
            # Resolvers read 127.1 or 0x7f000001 as IPs, which the loopback check would miss.
            return "has a non-canonical IPv4 host"
        if ip is None:
            labels = host.split(".")
            if (
                len(host) > 253
                or not all(_DNS_LABEL.fullmatch(label) for label in labels)
                or labels[-1].isdigit()
            ):
                return "has an invalid host"
    if has_port:
        if not port:
            return "has an empty port"
        if not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
            return "has a port outside 1-65535"
    if sandbox_on:
        host = host.lower()
        mapped = getattr(ip, "ipv4_mapped", None)
        if (
            host == "localhost"
            or host.endswith(".localhost")
            or any(a is not None and (a.is_loopback or a.is_unspecified) for a in (ip, mapped))
        ):
            return "points at a loopback or unspecified host, which is the sandbox itself"
        if scheme == "http" and path not in ("", "/"):
            return "must have an empty or / path over http"
    return None


def validate_settings() -> None:
    """Validate required settings on startup."""
    settings = get_settings()

    # Check AI provider configuration
    if settings.app_env == "production":
        if not settings.secret_key or not settings.secret_key.strip():
            raise ValueError("SECRET_KEY must not be empty in production")
        if settings.secret_key.strip() in _SECRET_KEY_PLACEHOLDERS:
            raise ValueError(
                "SECRET_KEY must be changed from the shipped placeholder in production"
            )
        # A .env file does not run `$(openssl ...)`: the literal command would be a public key.
        if "$(" in settings.secret_key or "`" in settings.secret_key:
            raise ValueError(
                "SECRET_KEY holds an unexpanded shell command in production; set its output"
            )
        # Security: with OIDC off, get_current_user auto-issues an admin dev user with no
        # credential (dependencies.py). That is a dev-only convenience; in production it means
        # unauthenticated admin access to the whole surface, so refuse to boot.
        if not settings.oidc_enabled:
            raise ValueError(
                "OIDC_ENABLED must be true in production (dev auto-login grants admin without auth)"
            )

    # Engines validated here (local import: app.services.engines reads settings).
    from app.services.engines import (
        CLAUDE_CLI,
        enabled_engines,
        inkwest_agent_enabled,
        validate_engines,
    )

    validate_engines()
    cli_enabled = CLAUDE_CLI in enabled_engines()
    # The agent engines only run in the sandbox: without it a Claude turn silently falls
    # back to an unsandboxed claude-cli the operator never enabled.
    if not settings.sandbox_enabled and not cli_enabled:
        raise ValueError(
            "SANDBOX_ENABLED=false needs 'claude-cli' in AGENTIC_ENGINES: the agent engines run "
            "only in the sandbox"
        )

    for name, url in (
        ("LLM_BROKER_BASE_URL", settings.llm_broker_base_url),
        ("MCP_PROXY_BASE_URL", settings.mcp_proxy_base_url),
    ):
        problem = url and _base_url_problem(url, sandbox_on=settings.sandbox_enabled)
        if problem:
            raise ValueError(f"{name} {problem}")

    # The inkwest-agent engine runs a Bedrock Converse loop, so it needs an AWS region
    # (orchestrator_inkwest_agent passes settings.aws_region to the agent). Credentials
    # are NOT required here in general: with the broker off they ride sandbox_env_file
    # (opaque to the backend). The broker — which swaps in the backend-held bearer and
    # streams to bedrock-runtime.<region> — serves EVERY sandboxed engine (claude-cli's
    # cli_broker_env included, not just the agent engines), so when it is on the bearer +
    # region must exist or every turn dies on an opaque mid-turn broker 4xx/5xx instead
    # of failing at boot. A sandbox-off deployment needs no AWS (the broker is inert there).
    if inkwest_agent_enabled() and not settings.aws_region:
        raise ValueError("AWS_REGION is required when the 'inkwest-agent' engine is enabled")
    # Both defaults are on, so an install that never mentions the sandbox lands here: name the
    # opt-out in the error rather than let every turn die provisioning a container with no image.
    if settings.sandbox_enabled:
        missing = [
            name
            for name, value in (
                ("SANDBOX_TOOLBOX_IMAGE", settings.sandbox_toolbox_image),
                ("SANDBOX_SQUID_IMAGE", settings.sandbox_squid_image),
                # Non-empty only: these are host paths dind resolves, not the backend.
                ("SANDBOX_SQUID_CONF", settings.sandbox_squid_conf),
                ("SANDBOX_SQUID_CONFD", settings.sandbox_squid_confd),
                ("SANDBOX_SQUID_ERRORS", settings.sandbox_squid_errors),
            )
            if not value
        ]
        if missing:
            opt_out = (
                "; or set SANDBOX_ENABLED=false with AGENTIC_ENGINES=claude-cli to run Claude "
                "Code unsandboxed in the backend container"
                if cli_enabled
                else ""
            )
            raise ValueError(
                f"{', '.join(missing)} required when SANDBOX_ENABLED is true (the default){opt_out}"
            )
    if settings.llm_broker_enabled and settings.sandbox_enabled:
        if not settings.aws_bearer_token_bedrock:
            raise ValueError(
                "AWS_BEARER_TOKEN_BEDROCK is required when LLM_BROKER_ENABLED is true (the "
                "default; the broker swaps it in for the per-turn sandbox grant). Set "
                "LLM_BROKER_ENABLED=false to keep the model key in SANDBOX_ENV_FILE instead, "
                "e.g. for an Anthropic API key (the broker is Bedrock-only)"
            )
        if not settings.aws_region:
            raise ValueError(
                "AWS_REGION is required when LLM_BROKER_ENABLED is true (the default; the "
                "broker streams to bedrock-runtime.<region>); set LLM_BROKER_ENABLED=false to "
                "keep the model key in SANDBOX_ENV_FILE instead"
            )
        # Without a host, llm_broker.broker_base_url() injects no grant and the env file may
        # hold no model key (checked below), so every model call would fail. Refuse at boot.
        if not (settings.llm_broker_base_url or settings.mcp_proxy_base_url):
            raise ValueError(
                "LLM_BROKER_BASE_URL or MCP_PROXY_BASE_URL is required when LLM_BROKER_ENABLED "
                "is true (the sandbox reaches the broker through that host); set "
                "LLM_BROKER_ENABLED=false to keep the model key in SANDBOX_ENV_FILE instead"
            )
        # The grant store lives in this process's RAM: a second worker would 401 every model
        # call it did not mint. Checked here so it fails before any startup side effect.
        workers = int(os.environ.get("WEB_CONCURRENCY", "1") or "1")
        if workers > 1:
            raise ValueError(
                f"LLM_BROKER_ENABLED requires a single worker (WEB_CONCURRENCY={workers}); the "
                "per-turn grant store lives in process RAM. Run single-worker with single-replica "
                "deployment (or sticky routing), or disable LLM_BROKER_ENABLED."
            )
    if settings.sandbox_enabled:
        validate_sandbox_env_file(settings.sandbox_env_file, broker_on=settings.llm_broker_enabled)

    # Connectors: validate each enabled connector's required config in production.
    if settings.connectors_enabled and settings.app_env == "production":
        if settings.aws_sso_enabled and not (
            settings.aws_sso_start_url
            and settings.aws_sso_region
            and settings.aws_sso_oidc_client_id
        ):
            raise ValueError(
                "AWS_SSO_START_URL, AWS_SSO_REGION and AWS_SSO_OIDC_CLIENT_ID "
                "are required when AWS_SSO_ENABLED is true"
            )
        if settings.gitlab_enabled and not settings.gitlab_oauth_client_id:
            raise ValueError("GITLAB_OAUTH_CLIENT_ID is required when GITLAB_ENABLED is true")

    # Fail fast on a malformed role filter (any env): a bad regex would otherwise
    # only surface at SSO enumeration time, mid-request.
    if settings.aws_sso_role_filter:
        try:
            re.compile(settings.aws_sso_role_filter)
        except re.error as e:
            raise ValueError(f"AWS_SSO_ROLE_FILTER is not a valid regex: {e}") from e

    # Web Push: a half-configured VAPID set would silently disable notifications.
    vapid = {
        "VAPID_PUBLIC_KEY": settings.vapid_public_key,
        "VAPID_PRIVATE_KEY": settings.vapid_private_key.get_secret_value(),
        "VAPID_SUBJECT": settings.vapid_subject,
    }
    missing = [name for name, value in vapid.items() if not value]
    if 0 < len(missing) < len(vapid):
        raise ValueError(f"Web Push needs all VAPID settings; missing: {', '.join(missing)}")
    if not missing:
        # Checked at boot: a bad key would only surface as every browser subscribe failing.
        if not is_p256_public_key(settings.vapid_public_key):
            raise ValueError(
                "VAPID_PUBLIC_KEY must be the base64url uncompressed P-256 public key "
                "(65 bytes, 0x04 prefix, on the curve): no PEM, whitespace or trailing newline"
            )
        # A key that does not derive the public one signs JWTs every push service rejects.
        load_vapid(settings.vapid_private_key.get_secret_value(), settings.vapid_public_key)
        if not is_vapid_subject(settings.vapid_subject):
            raise ValueError(
                "VAPID_SUBJECT must be 'mailto:<user>@<domain>' or 'https://<domain>' "
                "with nothing after the domain (no path, query, port or second address)"
            )

    # claude-cli provider requires no additional configuration
    # (claude CLI uses its own authentication)
