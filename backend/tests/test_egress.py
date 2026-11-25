"""Tests for the squid egress-log parser used by the live egress WebSocket,
and a contract test that locks the sandbox egress allowlist policy.
"""

import re
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

from app.api.routes.egress import parse_squid_line

# The reference allowlist the backend bind-mounts into every per-conversation proxy.
# Both engines (claude-cli + inkwest-agent) egress only through this — the agent's
# boto3 Converse calls inherit HTTPS_PROXY and the --internal network forbids any other
# route, so this file IS the model-egress boundary.
_SQUID_CONF = Path(__file__).resolve().parents[2] / "sandbox" / "squid.conf"


def _require_squid_conf() -> None:
    """Skip (don't error) when the ACL file isn't in this run context — e.g. a container
    that mounts only ``backend/`` at the repo root, so the sibling ``sandbox/`` is absent.
    The parser tests below don't need it; the allowlist-contract tests do and run in CI /
    a full checkout where ``sandbox/squid.conf`` is present."""
    if not _SQUID_CONF.exists():
        pytest.skip(f"{_SQUID_CONF} not present in this run context")


def test_parse_connect_allowed():
    line = (
        "1719500000.123    142 172.18.0.3 TCP_TUNNEL/200 4096 "
        "CONNECT api.anthropic.com:443 - HIER_DIRECT/1.2.3.4 -"
    )
    event = parse_squid_line(line)
    assert event == {
        "ts": 1719500000.123,
        "decision": "TCP_TUNNEL",
        "status": "200",
        "method": "CONNECT",
        "host": "api.anthropic.com",
        "port": "443",
        "bytes": 4096,
        "client": "172.18.0.3",
    }


def test_parse_denied():
    line = (
        "1719500001.000      0 172.18.0.3 TCP_DENIED/403 3987 "
        "CONNECT evil.example.com:443 - HIER_NONE/- text/html"
    )
    event = parse_squid_line(line)
    assert event is not None
    assert event["decision"] == "TCP_DENIED"
    assert event["status"] == "403"
    assert event["host"] == "evil.example.com"
    assert event["port"] == "443"


def test_parse_malformed_returns_none():
    assert parse_squid_line("garbage") is None
    assert parse_squid_line("") is None
    assert parse_squid_line("1719500000.1 142 only four fields") is None


def test_parse_plain_http_url():
    # GET/POST log the full URL; host/port must come from the authority, not the scheme.
    line = (
        "1719500002.0 5 10.0.0.1 TCP_MISS/200 1234 "
        "GET http://archive.ubuntu.com/x/y - HIER_DIRECT/1.1.1.1 text/html"
    )
    event = parse_squid_line(line)
    assert event is not None
    assert event["host"] == "archive.ubuntu.com"
    assert event["port"] == ""
    assert event["method"] == "GET"


def test_parse_plain_http_url_with_port():
    line = (
        "1719500003.0 5 10.0.0.1 TCP_MISS/200 1234 "
        "GET http://example.com:8080/path - HIER_DIRECT/1.1.1.1 text/html"
    )
    event = parse_squid_line(line)
    assert event is not None
    assert event["host"] == "example.com"
    assert event["port"] == "8080"


def test_parse_non_numeric_fields_are_tolerated():
    # Bad timestamp and bytes shouldn't blow up — they degrade to defaults.
    line = "bad-ts 0 10.0.0.1 TCP_MISS/200 notanumber GET http://x/y - HIER_DIRECT/1.1.1.1 -"
    event = parse_squid_line(line)
    assert event is not None
    assert event["ts"] == 0.0
    assert event["bytes"] == 0
    assert event["host"] == "x"


# --------------------------------------------------------------------------- #
# Egress allowlist contract: the sandbox proxy must let the model
# endpoints through and keep the exfil channels closed. This emulates squid's
# http_access evaluation against the checked-in squid.conf so a future edit that
# silently opens egress (or breaks Bedrock) fails the build.
# --------------------------------------------------------------------------- #
def _active(text: str) -> list[str]:
    """Non-comment, non-blank directives, whitespace-normalized."""
    return [
        " ".join(line.split())
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _parse_squid_acls(confd: tuple[str, ...] = ()) -> dict[str, list[tuple[str, list[str]]]]:
    """ACL name -> its (type, args) lines from squid.conf plus conf.d fragments (same names
    accumulate, as in squid). `-i` stays in args so urlpath_regex keeps its per-ACL flag."""
    _require_squid_conf()
    acls: dict[str, list[tuple[str, list[str]]]] = {}
    for text in (_SQUID_CONF.read_text(), *confd):
        for line in _active(text):
            if line.startswith("acl "):
                _, name, kind, *args = line.split()
                acls.setdefault(name, []).append((kind, args))
    return acls


def _match_dstdomain(host: str, tokens: list[str]) -> bool:
    # squid: a leading-dot token matches the domain itself and any subdomain; a bare
    # token matches exactly.
    for t in tokens:
        if t.startswith("."):
            if host == t[1:] or host.endswith(t):
                return True
        elif host == t:
            return True
    return False


def _match_acl(
    lines: list[tuple[str, list[str]]], method: str, host: str, port: int, path: str
) -> bool:
    """`path` is the view urlpath_regex sees (squid 6.13 decodes it, see the probe)."""
    hit = False
    for kind, args in lines:
        flags, pats = (re.IGNORECASE, args[1:]) if args[:1] == ["-i"] else (0, args)
        if kind == "src":
            hit = True  # the sandbox client is always on localnet
        elif kind == "dstdomain":
            hit |= _match_dstdomain(host.lower(), args)
        elif kind == "dstdom_regex":
            hit |= any(re.search(a, host, flags) for a in pats)
        elif kind == "urlpath_regex":
            hit |= any(re.search(a, path, flags) for a in pats)
        elif kind == "port":
            hit |= port in {int(a) for a in args}
        elif kind == "method":
            hit |= method in args
        elif kind == "proto":
            hit |= method != "CONNECT" and "HTTP" in args
        else:
            raise AssertionError(f"emulator does not model acl type {kind}")
    return hit


def _decide(
    host: str,
    port: int = 443,
    method: str = "CONNECT",
    path: str = "",
    confd: tuple[str, ...] = (),
    decoded: bool = True,
) -> str:
    """Evaluate squid.conf's active http_access lines in order (first full match wins)."""
    acls = _parse_squid_acls(confd)
    path = unquote(path) if decoded else path
    for line in _active(_SQUID_CONF.read_text()):
        if not line.startswith("http_access "):
            continue
        _, action, *terms = line.split()
        if all(
            term == "all"
            or _match_acl(acls[term.lstrip("!")], method, host, port, path) != term.startswith("!")
            for term in terms
        ):
            return action
    return "deny"  # squid's implicit default when no rule matches


def test_squid_http_access_order_is_what_the_emulator_assumes():
    """007-AC8: lock the active http_access order, the backend allow line included with its
    no-dot-segment term (first match wins, so a later dot-segment deny would be unreachable)."""
    _require_squid_conf()
    active = [line for line in _active(_SQUID_CONF.read_text()) if line.startswith("http_access ")]
    assert active == [
        "http_access deny localnet aws_s3_re",
        "http_access allow localnet HTTP !CONNECT backend_hosts backend_ports backend_paths"
        " !dot_segment",
        "http_access deny backend_hosts",
        "http_access deny !egress_ports",
        "http_access deny CONNECT !SSL_ports",
        "http_access allow localnet allowed_domains",
        "http_access allow localnet allowed_domains_re",
        "http_access allow localnet aws_control_plane_re",
        "http_access deny all",
    ]
    lines = _active(_SQUID_CONF.read_text())
    include = lines.index("include /conf.d/*.conf")
    for acl in ("backend_hosts", "backend_ports", "backend_paths", "dot_segment", "egress_ports"):
        assert any(line.startswith(f"acl {acl} ") for line in lines[:include]), acl


def test_backend_seed_is_the_sandbox_sentinels():
    """007-AC8: the seeded backend hosts are exactly sandbox._SELF_HOST_SENTINELS, on port 8000."""
    from app.services.sandbox import _SELF_HOST_SENTINELS

    acls = _parse_squid_acls()
    assert {h for _, args in acls["backend_hosts"] for h in args} == _SELF_HOST_SENTINELS
    assert [args for _, args in acls["backend_ports"]] == [["8000"]]
    assert [args for _, args in acls["egress_ports"]] == [["80", "443"]]


def test_egress_port_denial_names_the_migration():
    """007-AC8: the generic port denial renders its own page, which names the migration step."""
    lines = _active(_SQUID_CONF.read_text())
    assert "deny_info ERR_EGRESS_PORT egress_ports" in lines
    page = (_SQUID_CONF.parent / "errors" / "ERR_EGRESS_PORT").read_text()
    assert "acl backend_hosts dstdomain" in page and "acl backend_ports port" in page
    assert "Safe_ports" in page and "sandbox/conf.d/README.md" in page


def test_backend_denial_page_names_the_two_routes():
    """007-AC8: backend denials render their own page (not the "add the domain" one), naming the
    two reachable routes and forbidding a backend host in allowed_domains."""
    lines = _active(_SQUID_CONF.read_text())
    assert "deny_info ERR_BACKEND_PATH backend_hosts" in lines
    page = (_SQUID_CONF.parent / "errors" / "ERR_BACKEND_PATH").read_text()
    assert "error: ERR_BACKEND_PATH" in page and "/api/mcp-proxy/" in page
    assert "/api/llm-proxy/" in page and "plain HTTP" in page
    assert "never add a backend host to allowed_domains" in page


@pytest.mark.parametrize("term", ["t", "!t"])
def test_emulator_rejects_unmodelled_acl_types(term, tmp_path, monkeypatch):
    """007-AC8: an ACL type the emulator cannot evaluate fails loudly, negated or not."""
    conf = tmp_path / "squid.conf"
    conf.write_text(f"acl t time MTWHF\nhttp_access deny {term}\nhttp_access deny all\n")
    monkeypatch.setattr(sys.modules[__name__], "_SQUID_CONF", conf)
    with pytest.raises(AssertionError, match="does not model acl type time"):
        _decide("h", 80, "GET", "/")


def test_emulator_regex_case_flag():
    """007-AC8: `-i` applies to every regex ACL type and is never treated as a pattern."""
    ci = [("dstdom_regex", ["-i", "^api\\.example\\.com$"])]
    assert _match_acl(ci, "CONNECT", "API.Example.com", 443, "")
    assert not _match_acl(
        [("dstdom_regex", ["^api\\.example\\.com$"])], "CONNECT", "API.example.com", 443, ""
    )
    # A bare "-i" pattern would match any host containing "-i".
    assert not _match_acl([("dstdom_regex", ["-i", "^x$"])], "CONNECT", "a-i.example", 443, "")
    assert not _match_acl([("urlpath_regex", ["-i", "^/x$"])], "GET", "h", 80, "/a-i")
    assert _match_acl([("urlpath_regex", ["-i", "^/x$"])], "GET", "h", 80, "/X")


_SEED = "host.docker.internal"
_LEGACY = ("acl allowed_domains dstdomain backend.example.test\nacl Safe_ports port 9000\n",)
_MIGRATED = ("acl backend_hosts dstdomain backend.example.test\nacl backend_ports port 9000\n",)
_HTTPS_MCP = ("acl allowed_domains dstdomain mcp.example.test\n",)
_DOTS = [
    f"{dots}{end}"
    for dots in ("..", ".%2e", "%2e.", "%2e%2e", "%2E%2E", ".%2E", "%2E.")
    for end in ("/", "%2f", "%2F", ";", "%3b", "%3B", "?x=1", "")
]


@pytest.mark.parametrize(
    ("method", "host", "port", "path", "confd"),
    [
        *[
            (m, h, 8000, p, ())
            for h in sorted({_SEED, "inkwest-backend.internal"})
            for m, p in [
                ("GET", "/api/mcp-proxy/k/mcp"),
                ("POST", "/api/mcp-proxy/k/mcp"),
                ("DELETE", "/api/mcp-proxy/k/mcp"),
                ("GET", "/api/llm-proxy/model/m/invoke"),
                ("POST", "/api/llm-proxy/model/m/invoke"),
            ]
        ],
        ("GET", _SEED, 8000, "/api/mcp-proxy/a%2eb/x", ()),  # one encoded dot is no segment
        ("GET", _SEED, 8000, "/api/mcp-proxy/a..b/x", ()),
        *[
            (m, "backend.example.test", 9000, "/api/mcp-proxy/k", _MIGRATED)
            for m in ("GET", "POST", "DELETE")
        ],
        ("POST", "backend.example.test", 9000, "/api/llm-proxy/m/invoke", _MIGRATED),
        (
            "GET",
            "backend.example.test",
            8000,
            "/api/llm-proxy/m/invoke",
            _MIGRATED,
        ),  # seed port, by design
        ("GET", _SEED, 9000, "/api/mcp-proxy/k", _MIGRATED),  # hosts and ports are independent
        ("CONNECT", "api.github.com", 443, "", ()),
        ("GET", "api.github.com", 80, "/x", ()),
        ("CONNECT", "mcp.example.test", 443, "", _HTTPS_MCP),
    ],
)
def test_backend_and_generic_allowed(method, host, port, path, confd):
    """007-AC8: allowed matrix: both prefixes on seeded and fragment hosts (a port outside
    80/443 too), an allowed_domains host, CONNECT to an https MCP host in allowed_domains only."""
    assert _decide(host, port, method, path, confd) == "allow"


@pytest.mark.parametrize(
    ("method", "host", "port", "path", "confd"),
    [
        *[
            ("GET", _SEED, 8000, p, ())
            for p in (
                "/api/admin/settings",
                "/",
                "/api/mcp-proxy",
                "/API/mcp-proxy/k",
                "/api/MCP-proxy/k",
                "/api/mcp-proxyx/k",
                "/api/llm-proxy.evil/k",
                "//api/mcp-proxy/k",
                "/x/api/mcp-proxy/k",
            )
        ],
        ("GET", _SEED, 9000, "/api/mcp-proxy/k", ()),  # port in neither seed nor fragment
        ("GET", _SEED, 80, "/api/mcp-proxy/k", ()),
        ("CONNECT", _SEED, 8000, "", ()),
        ("CONNECT", _SEED, 443, "", ()),
        ("CONNECT", "inkwest-backend.internal", 8000, "", ()),
        (
            "GET",
            "other.example.test",
            8000,
            "/api/mcp-proxy/k",
            (),
        ),  # unallowlisted on a backend port
        ("GET", "api.github.com", 8000, "/api/mcp-proxy/k", ()),
        # Legacy fragment: fails closed on its port until migrated.
        ("GET", "backend.example.test", 9000, "/api/mcp-proxy/k", _LEGACY),
        ("GET", "backend.example.test", 9000, "/api/admin", _LEGACY),
        # Migrated fragment: only the two prefixes.
        ("GET", "backend.example.test", 9000, "/api/admin", _MIGRATED),
        ("GET", "backend.example.test", 9000, "/api/mcp-proxy/k/%2e%2e/admin", _MIGRATED),
        ("CONNECT", "backend.example.test", 9000, "", _MIGRATED),
        ("CONNECT", "backend.example.test", 443, "", _MIGRATED + _LEGACY),
        ("GET", "backend.example.test", 80, "/api/admin", _MIGRATED + _LEGACY),
        ("GET", "other.example.test", 9000, "/api/mcp-proxy/k", _MIGRATED),
        ("CONNECT", "api.github.com", 80, "", ()),
    ],
)
def test_backend_and_generic_denied(method, host, port, path, confd):
    """007-AC8: denied matrix: other paths and near-miss prefixes, foreign ports, CONNECT to a
    backend host, dot-segments in every case and encoding, the legacy fragment until migrated."""
    assert _decide(host, port, method, path, confd) == "deny"


@pytest.mark.parametrize("decoded", [True, False], ids=["decoded", "raw"])
@pytest.mark.parametrize(
    "path", [f"/api/{p}/k/{d}" for p in ("mcp-proxy", "llm-proxy") for d in _DOTS]
)
def test_dot_segments_denied(path, decoded):
    """007-AC8: dot-segments in every case and encoding, before `/`, `%2f`, `;`, `%3b`, `?` or
    the path end, are denied whether squid matches the decoded path (6.13) or the raw one."""
    assert _decide(_SEED, 8000, "GET", path, decoded=decoded) == "deny"


def test_fragment_safe_ports_opens_nothing():
    """007-AC8: a fragment widening Safe_ports (legacy) changes no decision on any host."""
    for host in (_SEED, "backend.example.test", "api.github.com", "other.example.test"):
        for path in ("/api/mcp-proxy/k", "/api/admin"):
            assert _decide(host, 9000, "GET", path, ("acl Safe_ports port 9000\n",)) == "deny"


@pytest.mark.parametrize(
    "host",
    [
        "bedrock-runtime.eu-west-1.amazonaws.com",  # Converse (agent), eu-west-1
        "bedrock-runtime.us-east-1.amazonaws.com",  # cross-region inference profile
        "bedrock.eu-west-1.amazonaws.com",
        "bedrock-agent-runtime.eu-west-1.amazonaws.com",
        "api.anthropic.com",  # claude-cli / Anthropic-direct
        "sts.amazonaws.com",  # global STS (creds)
        "iam.amazonaws.com",  # global IAM
        "dynamodb.eu-west-1.amazonaws.com",  # single-label control-plane service, in-region
        "ec2.us-east-1.amazonaws.com",  # global/us-east-1 control plane
        "abc123.gr7.eu-west-1.eks.amazonaws.com",  # EKS API server — region-agnostic, core use case
        "cluster.eu-central-1.eks.amazonaws.com",  # EKS in another region still reachable
        # P1.7: the Coralogix MCP server — both engines reach it through this
        # proxy (claude-cli's in-CLI MCP + the inkwest-agent's in-sandbox MCP client). The
        # endpoint is api.<region>.coralogix.com/mgmt/api/v1/mcp; covered by .coralogix.com.
        "api.eu2.coralogix.com",
        "api.coralogix.com",
        # opencode engine: provider/model catalog fetched from models.dev every run.
        "models.dev",
    ],
)
def test_model_and_aws_control_endpoints_allowed(host):
    assert _decide(host) == "allow"


@pytest.mark.parametrize(
    "host",
    [
        "s3.eu-west-1.amazonaws.com",  # path-style S3 — denied before the broad allow
        "s3.amazonaws.com",
        "s3-accesspoint.eu-west-1.amazonaws.com",
        # Virtual-hosted-style S3 (the default for the AWS CLI/SDKs) — now denied too, in
        # every region and dualstack form (security fix; was the exfil bypass).
        "my-bucket.s3.amazonaws.com",
        "my-bucket.s3.eu-west-1.amazonaws.com",
        "evil.s3.us-east-1.amazonaws.com",
        "my.nested.bucket.s3.dualstack.us-east-1.amazonaws.com",
        "evil.example.com",  # arbitrary host — default deny (fail closed)
        "pastebin.com",
        # A remote MCP server on a non-allowlisted host is denied (P1.7): the in-sandbox MCP
        # client egresses through this proxy, so an MCP server outside the allowlist can't be
        # reached — onboarding a new remote MCP server requires a deliberate squid entry.
        "mcp.evil-server.com",
        # AWS data-exfil vectors closed by dropping the blanket `.amazonaws.com` allow:
        "abc123.execute-api.us-east-1.amazonaws.com",  # API Gateway invoke (2-label, attacker acct)
        "my-queue.sqs.eu-west-1.amazonaws.com",  # SQS with a queue subdomain
        "ec2.us-west-2.amazonaws.com",  # control-plane service in a non-allowlisted region
        "dynamodb.ap-south-1.amazonaws.com",
        "123456789012.dkr.ecr.eu-west-1.amazonaws.com",  # ECR data-plane (multi-label)
    ],
)
def test_exfil_and_unknown_hosts_denied(host):
    assert _decide(host) == "deny"


def test_aws_egress_is_per_service_region_allowlist_not_blanket():
    # The blanket `.amazonaws.com` allow is GONE — it was a cross-account data-exfil channel.
    # AWS egress is now a per-service, per-region allowlist. Locked so a reintroduction of the
    # catch-all is a conscious, test-visible change rather than silent drift.
    assert "acl allowed_domains dstdomain .amazonaws.com" not in _SQUID_CONF.read_text()
    # In-region single-label control-plane service: allowed.
    assert _decide("dynamodb.eu-west-1.amazonaws.com") == "allow"
    # Same service in a non-allowlisted region, and an attacker-usable data-plane endpoint:
    # both denied (would have ridden the old blanket allow).
    assert _decide("dynamodb.us-west-2.amazonaws.com") == "deny"
    assert _decide("abc123.execute-api.us-east-1.amazonaws.com") == "deny"


def test_virtual_hosted_s3_is_denied():
    # Regression for the former exfil bypass: aws_s3_re used to anchor only PATH-style S3
    # (`^s3.<region>...`), so virtual-hosted-style (`<bucket>.s3...`, the AWS CLI/SDK default)
    # slipped past the deny and rode the broad `.amazonaws.com` allow — an anonymous-writable
    # bucket was a clean exfil channel. aws_s3_re now matches the `s3` label after a dot too,
    # so both styles are denied before any allow rule.
    assert _decide("my-bucket.s3.amazonaws.com") == "deny"
    assert _decide("my-bucket.s3.eu-west-1.amazonaws.com") == "deny"
    assert _decide("bucket.s3.dualstack.us-east-1.amazonaws.com") == "deny"
    # Non-S3 AWS services must remain unaffected by the widened deny.
    assert _decide("ec2.eu-west-1.amazonaws.com") == "allow"
    assert _decide("bedrock-runtime.eu-west-1.amazonaws.com") == "allow"
