# sandbox/conf.d — squid ACL drop-in fragments

`sandbox/squid.conf` ends its ACL section with `include /conf.d/*.conf`. The backend
bind-mounts this directory into every proxy at `/conf.d` (read-only, via
`SANDBOX_SQUID_CONFD`), so **local, site-specific** policy can extend the egress allowlist
without editing the checked-in `squid.conf`.

> **Why `/conf.d` and not `/etc/squid/conf.d`?** The stock `ubuntu/squid` image ships its
> own `/etc/squid/conf.d/debian.conf` containing `http_access allow localnet` — including
> that would short-circuit the deny rules and open egress entirely. A dedicated `/conf.d`
> keeps the vendor's file out of scope and fails **closed** (squid FATALs) if unmounted.

## Rules

- One `*.conf` per concern; files load in name order (`00-…`, `10-…`).
- ACLs with the same name **accumulate** — e.g. another `acl allowed_domains dstdomain …`
  line here widens `squid.conf`'s `allowed_domains`.
- The `include` is placed **before** `http_access`, so fragment ACLs are defined when the
  rules evaluate.
- **Fragments must contain ONLY `acl` definitions — never `http_access`.** Because the
  include precedes the access rules, an `http_access allow …` here would be evaluated
  first and could silently bypass the S3-exfil deny and the default-deny. These files are
  git-ignored (unreviewed), so keep them to widening ACLs (`allowed_domains`, `backend_*`).
- **Everything here is git-ignored except `00-defaults.conf`, this README, and `.gitignore`.**
  The mechanism is committed; your fragments stay local.
- `00-defaults.conf` must stay — squid **FATALs** if the include glob matches zero files.

## Inkwest backend on another host or port

`squid.conf` already lets the sandbox reach the backend at `host.docker.internal` and
`inkwest-backend.internal` on port 8000, and only under `/api/mcp-proxy/` and
`/api/llm-proxy/`. Any other request to a backend host is denied. For a plain-HTTP
`MCP_PROXY_BASE_URL` / `LLM_BROKER_BASE_URL` on another host or port, add ACLs only:

```
# 10-backend.conf
acl backend_hosts dstdomain backend.example.internal
acl backend_ports port 9000
```

- Plain-HTTP backend hosts only: squid sees no path inside a CONNECT tunnel. An `https`
  MCP host stays in `allowed_domains`.
- Hosts and ports are independent ACLs: every backend host also gets port 8000, and the seeded
  hosts get your port, at the same two prefixes.
- Never put a backend host in `allowed_domains`: that opens every backend route.
- Generic egress is gated by `egress_ports` (80, 443), defined in `squid.conf` only. A fragment
  line `acl Safe_ports port …` still parses but opens nothing.

### Migrating a legacy backend fragment

The old pattern listed the backend in `allowed_domains` and widened `Safe_ports` to its port.
On a port other than 80/443 it now fails closed: every request gets `ERR_EGRESS_PORT`. To migrate:

1. Replace `acl allowed_domains dstdomain <host>` with `acl backend_hosts dstdomain <host>`.
2. Replace `acl Safe_ports port <port>` with `acl backend_ports port <port>`.

A legacy backend on 80 or 443 keeps working unmigrated, with every route open: migrate it the
same way. A sentinel host on 8000 needs no fragment, so delete one that only lists it.

## Example (local, git-ignored): `10-vpn.conf`

```
# Corporate VPN split-horizon hosts — resolved via SANDBOX_PROXY_DNS, reached via the
# startup.d VPN routing. This only opens the squid allowlist; DNS + L3 are wired elsewhere.
acl allowed_domains dstdomain .private.example.com .private.example.dev
```

Changes apply to **newly created** proxies (per conversation); existing ones keep their
mounted snapshot until rebuilt.
