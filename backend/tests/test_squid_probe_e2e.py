"""Real-squid probe of the shipped sandbox egress policy (007-AC8).

Covers what the `test_egress.py` emulator cannot: include and seed parsing with any conf.d,
`error_directory`, names mapped to an IP literal by `--add-host`, CONNECT, and the legacy
fragment before and after migration. Each squid mounts `sandbox/squid.conf`, a conf.d and
`sandbox/errors` exactly as `app.services.sandbox` does; an origin stub records every request
that reaches it.

Opt-in, like the DB e2e tests (the CI runner has no Docker daemon):
    INKWEST_TEST_SQUID_IMAGE=ubuntu/squid:<tag> pytest tests/test_squid_probe_e2e.py
"""

import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlparse

import pytest

from app.services.sandbox import _SELF_HOST_SENTINELS

pytestmark = pytest.mark.e2e

_IMAGE = os.environ.get("INKWEST_TEST_SQUID_IMAGE", "").strip()
if not _IMAGE:
    pytest.skip(
        "INKWEST_TEST_SQUID_IMAGE unset: needs Docker and a squid image", allow_module_level=True
    )

_STUB_IMAGE = "python:3.14-alpine"
_SANDBOX = Path(__file__).resolve().parents[2] / "sandbox"
_PREFIX = f"inkwest-squidprobe-{uuid.uuid4().hex[:8]}"

# As in prod, only the sentinels map to the backend stub; these names stand for real DNS and
# map to a second, external stub.
_EXT_NAMES = sorted(
    {
        "backend.example.test",
        "other.example.test",
        "mcp.example.test",
        "api.github.com",
        "bedrock-runtime.eu-west-1.amazonaws.com",
        "ec2.eu-west-1.amazonaws.com",
        "my-bucket.s3.eu-west-1.amazonaws.com",
        "vpn.private.example.test",
    }
)

_STUB = r"""
import socket, sys, threading

STUB_ID = sys.argv[1]
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

lock = threading.Lock()

def record(line):
    with lock, open("/log/hits", "a") as f:
        f.write(f"{STUB_ID} {line}\n")

class H(BaseHTTPRequestHandler):
    def handle_one_request(self):
        self.raw_requestline = self.rfile.readline(65537)
        if not self.raw_requestline or not self.parse_request():
            return
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        record(f"{self.server.server_port} {self.command} {self.path}")
        body = b"stub-hit"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

def tunnel():
    s = socket.create_server(("0.0.0.0", 443))
    while True:
        c, _ = s.accept()
        record("443 TUNNEL -")
        c.sendall(b"stub-443\n")
        c.close()

for port in (80, 8000, 9000):
    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
open("/log/hits", "a").close()
print("stub-ready", flush=True)
tunnel()
"""


def _docker(*args: str, check: bool = True) -> str:
    out = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)
    if check and out.returncode:
        raise AssertionError(f"docker {args[0]} failed: {out.stderr.strip()}")
    return out.stdout.strip()


class Probe:
    """One network, one stub, and the squids started for it; every name is tracked for teardown."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.containers: list[str] = []
        self.network = f"{_PREFIX}-net"
        self.hits = root / "stub" / "hits"
        self.ips: dict[str, str] = {}

    def start(self) -> None:
        _docker("network", "create", self.network)
        (self.root / "stub").mkdir()
        os.chmod(self.root / "stub", 0o777)  # noqa: S103 - the stub runs as another uid
        for stub_id in ("backend", "ext"):
            stub = f"{_PREFIX}-stub-{stub_id}"
            self.containers.append(stub)
            _docker(
                "run", "-d", "--name", stub, "--network", self.network,
                "-v", f"{self.root / 'stub'}:/log", _STUB_IMAGE, "python", "-c", _STUB, stub_id,
            )  # fmt: skip
            _wait(lambda s=stub: "stub-ready" in _docker("logs", s), f"{stub} never became ready")
            self.ips[stub_id] = _docker(
                "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", stub
            )

    def stub_for(self, host: str) -> str:
        """Which stub a request to `host` must reach: the backend for a sentinel or its IP."""
        return "backend" if host in _SELF_HOST_SENTINELS | {self.ips["backend"]} else "ext"

    def squid(self, name: str, confd: dict[str, str]) -> int:
        """Start a squid with `confd` as its /conf.d; return the host port of its 3128."""
        base = self.root / name
        (base / "conf.d").mkdir(parents=True)
        for fname, text in confd.items():
            (base / "conf.d" / fname).write_text(text)
        logs = base / "logs"
        logs.mkdir()
        os.chmod(logs, 0o777)  # noqa: S103 - squid's uid writes here, as in sandbox.py
        (logs / "access.log").touch()
        (logs / "access.log").chmod(0o666)  # noqa: S103 - touch(mode=) is umasked
        cname = f"{_PREFIX}-{name}"
        self.containers.append(cname)
        add_hosts = [
            a
            for names, ip in (
                (_SELF_HOST_SENTINELS, self.ips["backend"]),
                (_EXT_NAMES, self.ips["ext"]),
            )
            for h in sorted(names)
            for a in ("--add-host", f"{h}:{ip}")
        ]
        _docker(
            "run", "-d", "--name", cname, "--network", self.network, "-p", "127.0.0.1::3128",
            "-v", f"{logs}:/var/log/squid",
            "-v", f"{_SANDBOX / 'squid.conf'}:/etc/squid/squid.conf:ro",
            "-v", f"{_SANDBOX / 'errors'}:/etc/squid/errors:ro",
            "-v", f"{base / 'conf.d'}:/conf.d:ro",
            *add_hosts, _IMAGE,
        )  # fmt: skip
        port = int(_docker("port", cname, "3128/tcp").splitlines()[0].rsplit(":", 1)[1])

        def ready() -> bool:
            if _docker("inspect", "-f", "{{.State.Running}}", cname) != "true":
                raise AssertionError(f"{cname} exited:\n{(logs / 'cache.log').read_text()[-2000:]}")
            return (
                _status(
                    _send(
                        port, b"GET http://evil.example.test/ HTTP/1.1\r\nConnection: close\r\n\r\n"
                    )
                )
                > 0
            )

        _wait(ready, f"{cname} never accepted requests")
        return port

    def stop(self) -> None:
        for c in reversed(self.containers):
            _docker("rm", "-f", c, check=False)
        _docker("network", "rm", self.network, check=False)


def _wait(cond: Callable[[], bool], msg: str, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if cond():
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise AssertionError(msg)


def _send(port: int, raw: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=15) as s:
        s.sendall(raw)
        buf = b""
        while chunk := s.recv(65536):
            buf += chunk
            # A CONNECT tunnel stays open; the stub banner or a squid error ends what we need.
            if raw.startswith(b"CONNECT") and (b"stub-443" in buf or b"</html>" in buf):
                break
        return buf


def _status(resp: bytes) -> int:
    parts = resp.split(b" ", 2)
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0


@pytest.fixture(scope="module")
def probe() -> Iterator[Probe]:
    if not shutil.which("docker"):
        pytest.fail("INKWEST_TEST_SQUID_IMAGE is set but docker is not on PATH")
    # Not tmp_path: its 0700 parents keep the containers' own uids out of the mounts.
    root = Path(tempfile.mkdtemp(prefix=f"{_PREFIX}-"))
    root.chmod(0o755)
    p = Probe(root)
    try:
        p.start()
        yield p
    finally:
        p.stop()
        shutil.rmtree(root, ignore_errors=True)


def _hits(p: Probe) -> list[str]:
    return p.hits.read_text().splitlines()


def _request(p: Probe, port: int, method: str, url: str) -> tuple[int, bytes, list[str]]:
    """Send one proxied request; return squid's status, its response and the new stub hits."""
    before = len(_hits(p))
    if method == "CONNECT":
        raw = f"CONNECT {url} HTTP/1.1\r\nHost: {url}\r\n\r\n".encode()
    else:
        body = "Content-Length: 2\r\n\r\n{}" if method == "POST" else "\r\n"
        raw = f"{method} {url} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n{body}".encode()
    resp = _send(port, raw)
    time.sleep(0.1)  # the stub appends after answering
    return _status(resp), resp, _hits(p)[before:]


def allowed(p: Probe, port: int, method: str, url: str, path: str | None = None) -> None:
    status, resp, new = _request(p, port, method, url)
    assert status == 200, f"{method} {url} -> {resp[:300]!r}"
    if method == "CONNECT":
        stub = p.stub_for(url.rsplit(":", 1)[0])
        assert b"stub-443" in resp and new == [f"{stub} 443 TUNNEL -"], new
    else:
        stub = p.stub_for(urlparse(url).hostname or "")
        assert len(new) == 1, new
        got_stub, _, request = new[0].split(" ", 2)
        assert (got_stub, request) == (stub, f"{method} {path}"), new


def denied(p: Probe, port: int, method: str, url: str, error: str) -> None:
    status, resp, new = _request(p, port, method, url)
    assert status == 403, f"{method} {url} -> {resp[:300]!r}"
    assert f"X-Squid-Error: {error}".encode() in resp, resp[:400]
    # error_directory is in effect: the shipped LLM-readable page, not squid's stock one.
    assert b"source: inkwest sandbox egress proxy" in resp
    assert new == [], f"{method} {url} reached the stub: {new}"


_DEFAULTS = {"00-defaults.conf": (_SANDBOX / "conf.d" / "00-defaults.conf").read_text()}
_LEGACY = "acl allowed_domains dstdomain backend.example.test\nacl Safe_ports port 9000\n"
_MIGRATED = (
    "acl backend_hosts dstdomain backend.example.test\n"
    "acl backend_ports port 9000\n"
    "acl allowed_domains dstdomain mcp.example.test\n"
)
_SEED = "http://host.docker.internal:8000"


def test_squid_version_recorded(record_property: Callable[[str, object], None]) -> None:
    """007-AC8: record the squid version the probe ran against."""
    out = _docker("run", "--rm", "--entrypoint", "squid", _IMAGE, "-v")
    version = out.splitlines()[0]
    assert version.startswith("Squid Cache: Version ")
    record_property("squid_version", version)
    print(f"\n{_IMAGE}: {version}")


def test_shipped_defaults(probe: Probe) -> None:
    """007-AC8: conf.d holding only 00-defaults.conf parses (seeded backend ACLs); one allow and
    one deny per rule class; the encoded dot-segment and the --add-host IP literal."""
    port = probe.squid("defaults", _DEFAULTS)
    # Backend allow: both prefixes on both seeded hosts, GET/POST, and DELETE on mcp-proxy.
    allowed(probe, port, "GET", f"{_SEED}/api/mcp-proxy/k/mcp", "/api/mcp-proxy/k/mcp")
    allowed(probe, port, "POST", f"{_SEED}/api/mcp-proxy/k/mcp", "/api/mcp-proxy/k/mcp")
    allowed(probe, port, "DELETE", f"{_SEED}/api/mcp-proxy/k/mcp", "/api/mcp-proxy/k/mcp")
    llm = "/api/llm-proxy/model/m/invoke"
    allowed(probe, port, "GET", f"http://inkwest-backend.internal:8000{llm}", llm)
    allowed(probe, port, "POST", f"http://inkwest-backend.internal:8000{llm}", llm)
    # Squid matches urlpath_regex on the decoded path but forwards the raw one: an encoded
    # prefix passes, and a lone encoded dot is no dot-segment.
    allowed(probe, port, "GET", f"{_SEED}/api/mcp%2dproxy/k", "/api/mcp%2dproxy/k")
    allowed(probe, port, "GET", f"{_SEED}/api/mcp-proxy/a%2eb/x", "/api/mcp-proxy/a%2eb/x")
    # Backend deny: other paths, near-miss prefixes, ports, CONNECT, dot-segments.
    for path in ("/api/admin/settings", "/API/mcp-proxy/k", "/api/mcp-proxyx/k", "/api/mcp-proxy"):
        denied(probe, port, "GET", f"{_SEED}{path}", "ERR_BACKEND_PATH")
    denied(
        probe, port, "GET", "http://host.docker.internal:9000/api/mcp-proxy/k", "ERR_BACKEND_PATH"
    )
    denied(probe, port, "GET", "http://host.docker.internal/api/mcp-proxy/k", "ERR_BACKEND_PATH")
    denied(probe, port, "CONNECT", "host.docker.internal:8000", "ERR_BACKEND_PATH")
    denied(probe, port, "CONNECT", "host.docker.internal:443", "ERR_BACKEND_PATH")
    for dots in ("%2e%2e/admin", ".%2E%2fadmin", "%2e.;/admin", "..%3badmin", "..?x=1", ".."):
        denied(probe, port, "GET", f"{_SEED}/api/mcp-proxy/k/{dots}", "ERR_BACKEND_PATH")
    # The backend IP literal --add-host maps the sentinels to: squid reverse-resolves it through
    # /etc/hosts to a sentinel, so it gets the sentinel policy.
    backend_ip = f"http://{probe.ips['backend']}:8000"
    denied(probe, port, "GET", f"{backend_ip}/api/admin", "ERR_BACKEND_PATH")
    allowed(probe, port, "GET", f"{backend_ip}/api/mcp-proxy/k", "/api/mcp-proxy/k")
    # Generic port deny: an unallowlisted host on a backend port names the migration step.
    status, resp, _ = _request(probe, port, "GET", "http://other.example.test:8000/api/mcp-proxy/k")
    assert status == 403 and b"X-Squid-Error: ERR_EGRESS_PORT" in resp
    assert b"acl backend_hosts dstdomain" in resp and b"sandbox/conf.d/README.md" in resp
    # CONNECT !SSL_ports, S3 deny, deny all.
    denied(probe, port, "CONNECT", "api.github.com:80", "ERR_PORT_BLOCKED")
    denied(probe, port, "CONNECT", "my-bucket.s3.eu-west-1.amazonaws.com:443", "ERR_ACCESS_DENIED")
    denied(probe, port, "CONNECT", "other.example.test:443", "ERR_ACCESS_DENIED")
    # Generic allows: allowed_domains, allowed_domains_re, aws_control_plane_re.
    allowed(probe, port, "CONNECT", "api.github.com:443")
    allowed(probe, port, "CONNECT", "bedrock-runtime.eu-west-1.amazonaws.com:443")
    allowed(probe, port, "CONNECT", "ec2.eu-west-1.amazonaws.com:443")
    allowed(probe, port, "GET", "http://api.github.com/x", "/x")


def test_unrelated_fragment_only(probe: Probe) -> None:
    """007-AC8: a conf.d holding only an unrelated fragment still parses: the seed lives in
    squid.conf, so the sentinel prefixes work and the fragment's domain opens."""
    port = probe.squid(
        "unrelated", {"10-vpn.conf": "acl allowed_domains dstdomain .private.example.test\n"}
    )
    allowed(probe, port, "CONNECT", "vpn.private.example.test:443")
    allowed(probe, port, "GET", f"{_SEED}/api/llm-proxy/m", "/api/llm-proxy/m")
    denied(probe, port, "GET", f"{_SEED}/api/admin", "ERR_BACKEND_PATH")


def test_legacy_fragment_fails_closed(probe: Probe) -> None:
    """007-AC8: a legacy fragment (backend host in allowed_domains, Safe_ports widened to its
    port) parses but opens nothing on that port; the sentinel prefix still works."""
    port = probe.squid("legacy", _DEFAULTS | {"10-backend.conf": _LEGACY})
    base = "http://backend.example.test:9000"
    denied(probe, port, "GET", f"{base}/api/mcp-proxy/k", "ERR_EGRESS_PORT")
    denied(probe, port, "GET", f"{base}/api/admin", "ERR_EGRESS_PORT")
    allowed(probe, port, "GET", f"{_SEED}/api/mcp-proxy/k", "/api/mcp-proxy/k")


def test_migrated_fragment_restores_only_the_prefixes(probe: Probe) -> None:
    """007-AC8: the migrated fragment (backend_hosts + backend_ports) restores the two prefixes
    on its host and port, nothing else; its https MCP host stays a CONNECT in allowed_domains."""
    port = probe.squid("migrated", _DEFAULTS | {"10-backend.conf": _MIGRATED})
    base = "http://backend.example.test:9000"
    for method in ("GET", "POST", "DELETE"):
        allowed(probe, port, method, f"{base}/api/mcp-proxy/k", "/api/mcp-proxy/k")
    allowed(probe, port, "POST", f"{base}/api/llm-proxy/m/invoke", "/api/llm-proxy/m/invoke")
    allowed(probe, port, "CONNECT", "mcp.example.test:443")
    denied(probe, port, "GET", f"{base}/api/admin", "ERR_BACKEND_PATH")
    denied(probe, port, "GET", f"{base}/api/mcp-proxy/k/%2E%2E/admin", "ERR_BACKEND_PATH")
    denied(probe, port, "CONNECT", "backend.example.test:9000", "ERR_BACKEND_PATH")
    denied(probe, port, "GET", "http://other.example.test:9000/api/mcp-proxy/k", "ERR_EGRESS_PORT")
