"""Tests for agent artifacts (spec 008): capture, snapshot read, serve headers, route."""

import errno
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from app.core.config import get_settings
from app.main import install_security_headers
from app.services import artifacts, attachments, sandbox, share_links

NGINX_CONF = Path(__file__).resolve().parents[2] / "frontend" / "nginx.conf"

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


@pytest.fixture
def workdir_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the session layout at a throwaway directory."""
    monkeypatch.setattr(sandbox, "session_dir", lambda sid: str(tmp_path / sid))
    return tmp_path


def _art_dir(root: Path, sid: str) -> Path:
    d = root / sid / "workdir" / "artifacts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(sid: str, aid: str, name: str) -> tuple[bytes, str]:
    f, _size, ctype = artifacts.open_snapshot(sid, aid, name)
    with f:
        return f.read(), ctype


def _capture_with_deadline(sid: str, since_ns: int) -> dict[str, Any] | None:
    """capture() in a thread with a deadline: a regression that blocks on a FIFO fails."""
    outcome: list[dict[str, Any] | None] = []
    t = threading.Thread(
        target=lambda: outcome.append(artifacts.capture(sid, since_ns)), daemon=True
    )
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "capture blocked"
    return outcome[0]


def _skips(logs: list[dict[str, object]]) -> dict[str, str]:
    """Example names of the one aggregated skip log (asserts there is at most one)."""
    lines = [e for e in logs if e["event"] == "artifacts_skipped"]
    assert len(lines) <= 1
    return dict(lines[0]["examples"]) if lines else {}  # type: ignore[call-overload]


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------


def test_capture_snapshots_new_files(workdir_root: Path) -> None:
    sid = "s1"
    (_art_dir(workdir_root, sid) / "report.html").write_text("<h1>hi</h1>")

    got = artifacts.capture(sid, 0)

    assert got is not None
    assert got["files"] == [
        {"name": "report.html", "content_type": "text/html; charset=utf-8", "size": 11}
    ]
    snap = workdir_root / sid / "artifacts" / got["artifact_id"] / "report.html"
    assert snap.read_text() == "<h1>hi</h1>"
    assert snap.stat().st_mode & 0o777 == 0o600
    assert snap.parent.stat().st_mode & 0o777 == 0o700


def test_capture_ignores_files_older_than_turn_start(workdir_root: Path) -> None:
    sid = "s1"
    old = _art_dir(workdir_root, sid) / "old.txt"
    old.write_text("x")

    with capture_logs() as logs:
        assert (
            artifacts.capture(sid, old.stat().st_ctime_ns + artifacts._CTIME_SLACK_NS + 1) is None
        )
    assert _skips(logs) == {}


def test_capture_nothing_creates_nothing(workdir_root: Path) -> None:
    sid = "s1"
    _art_dir(workdir_root, sid)

    assert artifacts.capture(sid, 0) is None
    assert not (workdir_root / sid / "artifacts").exists()


def test_capture_without_artifacts_dir(workdir_root: Path) -> None:
    (workdir_root / "s1" / "workdir").mkdir(parents=True)
    assert artifacts.capture("s1", 0) is None


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        (".hidden.txt", "dotfile"),
        ("sub", "subdirectory"),
        ("big.txt", "too_large"),
        ("tool.exe", "extension"),
        ("my report.txt", "unsafe_name"),
        ("Report.HTML", "extension_case"),
        ("my report.exe", "extension"),
        ("link.txt", "symlink"),
        ("pipe.txt", "not_regular"),
    ],
)
def test_capture_skips_and_logs(
    workdir_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, reason: str
) -> None:
    """008-AC9: each refused entry is skipped and logged; valid siblings still captured."""
    monkeypatch.setattr(get_settings(), "artifact_max_bytes", 10)
    sid = "s1"
    d = _art_dir(workdir_root, sid)
    (d / "ok.txt").write_text("fine")
    target = d / name
    if reason == "subdirectory":
        target.mkdir()
    elif reason == "symlink":
        outside = tmp_path / "secret.txt"
        outside.write_text("SECRET")
        target.symlink_to(outside)
    elif reason == "not_regular":
        os.mkfifo(target)
    else:
        target.write_text("x" * (11 if reason == "too_large" else 1))

    with capture_logs() as logs:
        got = _capture_with_deadline(sid, 0)

    assert got is not None
    assert [f["name"] for f in got["files"]] == ["ok.txt"]
    assert _skips(logs) == {name: reason}


def test_capture_caps_files_per_turn(workdir_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """008-AC9: files beyond artifact_max_per_turn are skipped and logged."""
    monkeypatch.setattr(get_settings(), "artifact_max_per_turn", 2)
    d = _art_dir(workdir_root, "s1")
    for n in ("a.txt", "b.txt", "c.txt", "d.txt"):
        (d / n).write_text(n)

    with capture_logs() as logs:
        got = artifacts.capture("s1", 0)

    assert got is not None
    assert [f["name"] for f in got["files"]] == ["a.txt", "b.txt"]
    assert _skips(logs) == {"c.txt": "over_cap", "d.txt": "over_cap"}


def test_capture_refuses_symlinked_artifacts_dir(workdir_root: Path, tmp_path: Path) -> None:
    """008-AC9: /workdir/artifacts as a symlink to an outside dir captures and reads nothing."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "report.html").write_text("SECRET")
    workdir = workdir_root / "s1" / "workdir"
    workdir.mkdir(parents=True)
    (workdir / "artifacts").symlink_to(outside)

    with capture_logs() as logs, patch.object(artifacts, "_read_workdir_file") as read:
        assert artifacts.capture("s1", 0) is None

    read.assert_not_called()
    assert any(e["event"] == "artifacts_dir_refused" for e in logs)
    assert not (workdir_root / "s1" / "artifacts").exists()


def test_capture_logs_one_line_for_many_refusals(workdir_root: Path) -> None:
    """008-AC9: refusals are aggregated, so a flood of entries cannot flood the logs."""
    d = _art_dir(workdir_root, "s1")
    for i in range(50):
        (d / f"f{i:02}.exe").write_text("x")

    with capture_logs() as logs:
        assert artifacts.capture("s1", 0) is None

    [line] = [e for e in logs if e["event"] == "artifacts_skipped"]
    assert line["counts"] == {"extension": 50}
    assert len(line["examples"]) == 10


def test_capture_log_survives_non_utf8_names(workdir_root: Path) -> None:
    """A non-UTF-8 name must not cost the whole skip line in the JSON logs."""
    d = _art_dir(workdir_root, "s1")
    (d / "ok.txt").write_text("fine")
    open(os.path.join(os.fsencode(d), b"\xff.exe"), "w").close()

    with capture_logs() as logs:
        got = artifacts.capture("s1", 0)

    assert got is not None
    examples = _skips(logs)
    assert examples == {"\\xff.exe": "extension"}
    for name in examples:
        name.encode("utf-8")


def test_capture_log_renders_as_json_with_non_utf8_names(tmp_path: Path) -> None:
    """Same, through the project's real JSON log pipeline (LOG_FORMAT=json)."""
    script = f"""
import os
from app.core.logging import setup_logging
setup_logging()
from app.core.config import get_settings
from app.services import artifacts
get_settings().sandbox_sessions_root = {str(tmp_path)!r}
d = os.path.join({str(tmp_path)!r}, "s1", "workdir", "artifacts")
os.makedirs(d)
open(os.path.join(d.encode(), b"\\xff.exe"), "w").close()
artifacts.capture("s1", 0)
"""
    env = {**os.environ, "LOG_FORMAT": "json"}
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True
    )
    lines = [json.loads(ln) for ln in (out.stdout + out.stderr).splitlines() if ln.startswith("{")]
    [line] = [ln for ln in lines if ln.get("message") == "artifacts_skipped"]
    assert line["examples"] == {"\\xff.exe": "extension"}


class _CountingScan:
    """Wraps a scandir iterator to count the entries actually pulled from it."""

    def __init__(self, it: Any) -> None:
        self.it = it
        self.pulled = 0

    def __enter__(self) -> "_CountingScan":
        return self

    def __exit__(self, *exc: object) -> None:
        self.it.close()

    def __iter__(self) -> "_CountingScan":
        return self

    def __next__(self) -> Any:
        entry = next(self.it)
        self.pulled += 1
        return entry


def test_capture_bounds_the_scan(workdir_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Entries beyond the scan cap are not looked at; the overflow is counted once."""
    monkeypatch.setattr(artifacts, "_SCAN_CAP", 5)
    d = _art_dir(workdir_root, "s1")
    for i in range(8):
        (d / f"f{i}.txt").write_text("x")
    scans: list[_CountingScan] = []
    real_scandir = os.scandir

    def counting_scandir(path: object) -> object:
        it = real_scandir(path)  # type: ignore[call-overload]
        if not isinstance(path, int):  # os.walk over the snapshot root
            return it
        scans.append(_CountingScan(it))
        return scans[-1]

    monkeypatch.setattr(os, "scandir", counting_scandir)

    with capture_logs() as logs:
        got = artifacts.capture("s1", 0)

    assert [s.pulled for s in scans] == [6]  # cap + 1 to detect the overflow, no more
    assert got is not None
    names = [f["name"] for f in got["files"]]
    assert len(names) == 5 and names == sorted(names)
    [line] = [e for e in logs if e["event"] == "artifacts_skipped"]
    assert line["counts"] == {"scan_cap": 1}


def test_capture_takes_a_file_written_with_an_old_mtime(workdir_root: Path) -> None:
    """tar x, cp -p or curl -R set an mtime before the turn: the ctime still says new."""
    since = time.time_ns()
    f = _art_dir(workdir_root, "s1") / "f.txt"
    f.write_text("x")
    os.utime(f, ns=(1, 1))

    got = artifacts.capture("s1", since)

    assert got is not None
    assert [x["name"] for x in got["files"]] == ["f.txt"]


def test_capture_skips_an_old_file_with_a_future_mtime(workdir_root: Path) -> None:
    """A future mtime on a file untouched since the turn start is not captured again."""
    f = _art_dir(workdir_root, "s1") / "f.txt"
    f.write_text("x")
    future = time.time_ns() + 10**18
    os.utime(f, ns=(future, future))

    assert artifacts.capture("s1", f.stat().st_ctime_ns + artifacts._CTIME_SLACK_NS + 1) is None


def test_capture_tolerates_a_ctime_behind_the_turn_start(workdir_root: Path) -> None:
    """The coarse ctime clock can lag since_ns: a file stamped 1 ms early is still taken."""
    f = _art_dir(workdir_root, "s1") / "f.txt"
    f.write_text("x")

    got = artifacts.capture("s1", f.stat().st_ctime_ns + 1_000_000)

    assert got is not None
    assert [x["name"] for x in got["files"]] == ["f.txt"]


def test_capture_enforces_session_quota(
    workdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshots already stored and those of this capture both count toward the quota."""
    monkeypatch.setattr(get_settings(), "artifact_max_bytes_per_session", 10)
    d = _art_dir(workdir_root, "s1")
    (d / "a.txt").write_text("123456")
    (d / "b.txt").write_text("123456")

    with capture_logs() as logs:
        first = artifacts.capture("s1", 0)
    assert first is not None
    assert [f["name"] for f in first["files"]] == ["a.txt"]
    assert _skips(logs) == {"b.txt": "session_quota"}

    (d / "a.txt").unlink()
    (d / "b.txt").unlink()
    (d / "c.txt").write_text("1234")
    (d / "d.txt").write_text("12345")
    with capture_logs() as logs:
        second = artifacts.capture("s1", 0)
    assert second is not None
    assert [f["name"] for f in second["files"]] == ["c.txt"]
    assert _skips(logs) == {"d.txt": "session_quota"}


def _swap_after_check(monkeypatch: pytest.MonkeyPatch, action: object) -> None:
    real_reason = artifacts._skip_reason

    def reason_then_swap(name: str, *args: object) -> str | None:
        out = real_reason(name, *args)  # type: ignore[arg-type]
        action(name)  # type: ignore[operator]
        return out

    monkeypatch.setattr(artifacts, "_skip_reason", reason_then_swap)


def test_capture_refuses_file_grown_after_stat(
    workdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """008-AC9: the size cap holds on the bytes read, not only on the earlier lstat."""
    monkeypatch.setattr(get_settings(), "artifact_max_bytes", 10)
    d = _art_dir(workdir_root, "s1")
    (d / "x.txt").write_text("small")
    _swap_after_check(monkeypatch, lambda name: (d / name).write_text("x" * 20))

    with capture_logs() as logs:
        assert artifacts.capture("s1", 0) is None
    assert _skips(logs) == {"x.txt": "too_large"}


@pytest.mark.parametrize(
    ("setting", "reason"),
    [("artifact_max_bytes", "too_large"), ("artifact_max_bytes_per_session", "session_quota")],
)
def test_capture_refuses_on_the_lstat_size_without_reading(
    workdir_root: Path, monkeypatch: pytest.MonkeyPatch, setting: str, reason: str
) -> None:
    """A file already too big at lstat time is refused before any read."""
    monkeypatch.setattr(get_settings(), setting, 10)
    (_art_dir(workdir_root, "s1") / "x.txt").write_text("x" * 15)
    read = MagicMock(side_effect=AssertionError("read"))
    monkeypatch.setattr(artifacts, "_read_workdir_file", read)

    with capture_logs() as logs:
        assert artifacts.capture("s1", 0) is None

    read.assert_not_called()
    assert _skips(logs) == {"x.txt": reason}


def test_capture_quota_holds_on_the_bytes_read(
    workdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file under the quota at lstat time but over it once read is refused."""
    monkeypatch.setattr(get_settings(), "artifact_max_bytes_per_session", 10)
    d = _art_dir(workdir_root, "s1")
    (d / "x.txt").write_text("small")
    _swap_after_check(monkeypatch, lambda name: (d / name).write_text("x" * 15))

    with capture_logs() as logs:
        assert artifacts.capture("s1", 0) is None
    assert _skips(logs) == {"x.txt": "session_quota"}


class _FullDisk:
    """A snapshot file whose every write fails with ENOSPC."""

    def __init__(self, f: Any) -> None:
        self.f = f

    def __enter__(self) -> "_FullDisk":
        return self

    def __exit__(self, *exc: object) -> None:
        self.f.close()

    def write(self, data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")


def test_capture_cleans_up_when_every_write_fails(
    workdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ENOSPC on the snapshot: no partial file, no empty snapshot dir, os_error logged."""
    d = _art_dir(workdir_root, "s1")
    (d / "a.txt").write_text("a")
    (d / "b.txt").write_text("b")
    real_fdopen = os.fdopen

    def fdopen(fd: int, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        f = real_fdopen(fd, mode, *args, **kwargs)
        return _FullDisk(f) if mode == "wb" else f

    monkeypatch.setattr(os, "fdopen", fdopen)

    with capture_logs() as logs:
        assert artifacts.capture("s1", 0) is None

    assert _skips(logs) == {"a.txt": "os_error", "b.txt": "os_error"}
    assert list((workdir_root / "s1" / "artifacts").iterdir()) == []


def test_capture_refuses_file_swapped_for_fifo_after_stat(
    workdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """008-AC9: the type check runs on the opened descriptor, not only on the lstat."""
    d = _art_dir(workdir_root, "s1")
    (d / "x.txt").write_text("harmless")

    def to_fifo(name: str) -> None:
        os.remove(d / name)
        os.mkfifo(d / name)

    _swap_after_check(monkeypatch, to_fifo)

    with capture_logs() as logs:
        assert _capture_with_deadline("s1", 0) is None
    assert _skips(logs) == {"x.txt": "not_regular"}


def test_capture_never_recreates_a_deleted_session_dir(
    workdir_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conversation deleted mid-capture stays deleted; the capture returns None."""
    (_art_dir(workdir_root, "s1") / "a.txt").write_text("a")
    real_read = artifacts._read_workdir_file

    def read_then_delete(*args: object) -> bytes:
        data = real_read(*args)  # type: ignore[arg-type]
        shutil.rmtree(workdir_root / "s1")
        return data

    monkeypatch.setattr(artifacts, "_read_workdir_file", read_then_delete)

    with capture_logs() as logs:
        assert artifacts.capture("s1", 0) is None
    assert not (workdir_root / "s1").exists()
    events = {e["event"]: e["log_level"] for e in logs}
    assert events.get("artifacts_session_gone") == "info"
    assert "artifacts_capture_failed" not in events


def test_capture_refuses_file_swapped_for_symlink_after_stat(
    workdir_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """008-AC9: a symlink planted between the listing and the open is never followed."""
    secret = tmp_path / "backend.env"
    secret.write_text("SECRET")
    d = _art_dir(workdir_root, "s1")
    (d / "x.txt").write_text("harmless")

    def to_symlink(name: str) -> None:
        os.remove(d / name)
        os.symlink(secret, d / name)

    _swap_after_check(monkeypatch, to_symlink)

    assert artifacts.capture("s1", 0) is None


def test_capture_never_raises(workdir_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (_art_dir(workdir_root, "s1") / "a.txt").write_text("a")
    monkeypatch.setattr(artifacts, "_capture_from", MagicMock(side_effect=RuntimeError("boom")))
    assert artifacts.capture("s1", 0) is None


def test_rewrite_gets_its_own_snapshot(workdir_root: Path) -> None:
    """008-AC4: a rewritten file gets a new artifact id; the older snapshot keeps its bytes."""
    path = _art_dir(workdir_root, "s1") / "report.html"
    path.write_text("turn N")
    first = artifacts.capture("s1", 0)
    path.write_text("turn N+1")
    second = artifacts.capture("s1", 0)

    assert first is not None and second is not None
    assert first["artifact_id"] != second["artifact_id"]
    assert _read("s1", first["artifact_id"], "report.html")[0] == b"turn N"
    assert _read("s1", second["artifact_id"], "report.html")[0] == b"turn N+1"


def test_content_type_comes_from_extension(workdir_root: Path) -> None:
    """008-AC10: PNG bytes in a .html file are still served as text/html."""
    (_art_dir(workdir_root, "s1") / "x.html").write_bytes(PNG_BYTES)
    got = artifacts.capture("s1", 0)
    assert got is not None
    assert got["files"][0]["content_type"] == "text/html; charset=utf-8"
    _, ctype = _read("s1", got["artifact_id"], "x.html")
    assert ctype == "text/html; charset=utf-8"


def test_allowed_extensions_limited_to_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """008-AC10: a configured extension the map does not know is never allowed."""
    monkeypatch.setattr(get_settings(), "artifact_allowed_extensions", "html, .PNG,js")
    assert artifacts.allowed_extensions() == {"html", "png"}


# ---------------------------------------------------------------------------
# open_snapshot / stream / serve_headers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("artifact_id", "name"),
    [
        ("0" * 31, "a.txt"),
        ("A" * 32, "a.txt"),
        ("../" + "0" * 29, "a.txt"),
        ("0" * 32, "../a.txt"),
        ("0" * 32, "a/b.txt"),
        ("0" * 32, ".."),
        ("0" * 32, "a.exe"),
        ("0" * 32, "missing.txt"),
    ],
)
def test_open_snapshot_rejects(workdir_root: Path, artifact_id: str, name: str) -> None:
    with pytest.raises(artifacts.ArtifactError):
        artifacts.open_snapshot("s1", artifact_id, name)


def test_open_snapshot_refuses_symlink(workdir_root: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET")
    d = workdir_root / "s1" / "artifacts" / ("0" * 32)
    d.mkdir(parents=True)
    (d / "a.txt").symlink_to(secret)
    with pytest.raises(artifacts.ArtifactError):
        artifacts.open_snapshot("s1", "0" * 32, "a.txt")


def test_open_snapshot_never_opens_an_unknown_extension(workdir_root: Path) -> None:
    d = workdir_root / "s1" / "artifacts" / ("0" * 32)
    d.mkdir(parents=True)
    (d / "a.exe").write_text("x")
    with patch.object(os, "open", side_effect=AssertionError("opened")) as opened:
        with pytest.raises(artifacts.ArtifactError):
            artifacts.open_snapshot("s1", "0" * 32, "a.exe")
    opened.assert_not_called()


def test_open_snapshot_refuses_non_regular(workdir_root: Path) -> None:
    (workdir_root / "s1" / "artifacts" / ("0" * 32) / "a.txt").mkdir(parents=True)
    with pytest.raises(artifacts.ArtifactError):
        artifacts.open_snapshot("s1", "0" * 32, "a.txt")


@pytest.mark.asyncio
async def test_stream_closes_the_file_when_the_client_goes_away(tmp_path: Path) -> None:
    """A disconnect mid-body closes the generator, which must close the file."""
    path = tmp_path / "big.txt"
    path.write_bytes(b"x" * (3 * 64 * 1024))
    f = path.open("rb", buffering=0)
    gen = artifacts.stream(f)

    assert len(await anext(gen)) == 64 * 1024
    await gen.aclose()
    assert f.closed


@pytest.mark.asyncio
async def test_stream_yields_everything_then_closes(tmp_path: Path) -> None:
    path = tmp_path / "big.txt"
    path.write_bytes(b"y" * (64 * 1024 + 5))
    f = path.open("rb", buffering=0)

    chunks = [c async for c in artifacts.stream(f)]

    assert [len(c) for c in chunks] == [64 * 1024, 5]
    assert f.closed


_BASE_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; "
    "frame-ancestors 'self'"
)


@pytest.mark.parametrize(
    ("dest", "download", "kind"),
    [
        ("iframe", False, "inline"),
        ("image", False, "inline"),
        ("document", False, "attachment"),
        (None, False, "attachment"),
        ("iframe", True, "attachment"),
        ("empty", False, "attachment"),
    ],
)
def test_serve_headers_disposition(dest: str | None, download: bool, kind: str) -> None:
    """008-AC7: inline only for iframe/image without ?download=1."""
    headers = artifacts.serve_headers("r.html", dest, download)
    assert headers["Content-Disposition"] == f'{kind}; filename="r.html"'


@pytest.fixture
def dev_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "cors_origins", "")
    monkeypatch.setattr(get_settings(), "frontend_url", "http://localhost:3000")


def test_dropped_frame_origins_are_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    """A FRONTEND_URL with a trailing slash leaves the dev preview blank: say so at boot."""
    monkeypatch.setattr(get_settings(), "frontend_url", "http://x")
    monkeypatch.setattr(get_settings(), "cors_origins", "http://localhost:3000/,https://ok.example")

    with patch.object(artifacts.logger, "warning") as warn:
        artifacts.warn_dropped_frame_origins()

    warn.assert_called_once_with("artifact_frame_origin_dropped", origin="http://localhost:3000/")


@pytest.mark.parametrize(
    ("frontend_url", "cors_origins", "suffix"),
    [
        ("http://localhost:3000", "", " http://localhost:3000"),
        ("https://app.example", "", " https://app.example"),
        (
            "http://ignored:3000",
            "https://a.example, http://b.example:8080",
            " https://a.example http://b.example:8080",
        ),
        # Malformed values would inject a directive or a source: dropped, the rest kept.
        ("http://x", "https://ok.example,https://a.example; script-src *", " https://ok.example"),
        ("http://x", "https://a.example https://evil.example", ""),
        ("http://x", "https://a.ex\x01ample,https://b.ex\tample", ""),
        ("http://x", "https://a.example/,*,'unsafe-inline',javascript:x", ""),
        ("http://x:3000 ;sandbox", "", ""),
    ],
)
def test_serve_csp_frame_ancestors_follow_cors(
    monkeypatch: pytest.MonkeyPatch, frontend_url: str, cors_origins: str, suffix: str
) -> None:
    """008-AC5: frame-ancestors adds exactly the well-formed CORS-trusted origins."""
    monkeypatch.setattr(get_settings(), "frontend_url", frontend_url)
    monkeypatch.setattr(get_settings(), "cors_origins", cors_origins)

    csp = artifacts.serve_headers("r.html", "iframe", False)["Content-Security-Policy"]

    assert csp == _BASE_CSP + suffix


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


@pytest.fixture
def owned_session(mock_db: AsyncMock, mock_session_obj: MagicMock) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = mock_session_obj
    mock_db.execute = AsyncMock(return_value=result)
    return mock_session_obj


def _captured(root: Path, session: MagicMock, name: str, data: bytes) -> str:
    sid = str(session.id)
    (_art_dir(root, sid) / name).write_bytes(data)
    got = artifacts.capture(sid, 0)
    assert got is not None
    return str(got["artifact_id"])


EXPECTED_CSP = _BASE_CSP + " http://localhost:3000"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data", "ctype"),
    [
        ("r.html", b"<script>1</script>", "text/html; charset=utf-8"),
        ("d.svg", b"<svg/>", "image/svg+xml"),
        ("pods.csv", b"a,b\n", "text/csv; charset=utf-8"),
        ("shot.png", PNG_BYTES, "image/png"),
    ],
)
async def test_route_header_set(
    authenticated_client: AsyncClient,
    owned_session: MagicMock,
    dev_origin: None,
    workdir_root: Path,
    name: str,
    data: bytes,
    ctype: str,
) -> None:
    """008-AC5: the exact isolation header set, whatever the content type."""
    aid = _captured(workdir_root, owned_session, name, data)

    got = await authenticated_client.get(
        f"/api/sessions/{owned_session.id}/artifacts/{aid}/{name}",
        headers={"Sec-Fetch-Dest": "iframe"},
    )

    assert got.status_code == 200
    assert got.content == data
    assert got.headers["content-type"] == ctype
    assert got.headers["content-security-policy"] == EXPECTED_CSP
    assert got.headers["x-frame-options"] == "SAMEORIGIN"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cache-control"] == "no-store"
    assert got.headers["content-disposition"] == f'inline; filename="{name}"'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dest", "query", "kind"),
    [
        ("iframe", "", "inline"),
        ("image", "", "inline"),
        ("document", "", "attachment"),
        (None, "", "attachment"),
        ("iframe", "?download=1", "attachment"),
    ],
)
async def test_route_disposition(
    authenticated_client: AsyncClient,
    owned_session: MagicMock,
    workdir_root: Path,
    dest: str | None,
    query: str,
    kind: str,
) -> None:
    """008-AC7: disposition per Sec-Fetch-Dest and ?download=1."""
    aid = _captured(workdir_root, owned_session, "r.html", b"<p>x</p>")
    headers = {"Sec-Fetch-Dest": dest} if dest else {}

    got = await authenticated_client.get(
        f"/api/sessions/{owned_session.id}/artifacts/{aid}/r.html{query}", headers=headers
    )

    assert got.status_code == 200
    assert got.headers["content-disposition"] == f'{kind}; filename="r.html"'


@pytest.mark.asyncio
async def test_route_401_without_session(mock_db: AsyncMock) -> None:
    """008-AC8: no session cookie in OIDC mode -> 401."""
    from app.api.dependencies import get_db
    from app.main import app

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        transport = ASGITransport(app=app)  # type: ignore[arg-type]
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            with patch(
                "app.api.dependencies.get_settings", return_value=MagicMock(oidc_enabled=True)
            ):
                resp = await client.get(f"/api/sessions/{uuid.uuid4()}/artifacts/{'0' * 32}/a.txt")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_route_403_without_access(
    authenticated_client: AsyncClient, owned_session: MagicMock, mock_db: AsyncMock
) -> None:
    """008-AC8: no share, not owner, not admin -> 403."""
    owned_session.user_id = str(uuid.uuid4())
    mock_db.scalar = AsyncMock(return_value=None)
    got = await authenticated_client.get(
        f"/api/sessions/{owned_session.id}/artifacts/{'0' * 32}/a.txt"
    )
    assert got.status_code == 403


@pytest.mark.asyncio
async def test_route_viewer_participant_reads(
    authenticated_client: AsyncClient,
    owned_session: MagicMock,
    mock_db: AsyncMock,
    workdir_root: Path,
) -> None:
    """008-AC8: an accepted viewer participant reads the artifact."""
    aid = _captured(workdir_root, owned_session, "a.txt", b"hello")
    owned_session.user_id = str(uuid.uuid4())
    mock_db.scalar = AsyncMock(return_value="viewer")

    got = await authenticated_client.get(f"/api/sessions/{owned_session.id}/artifacts/{aid}/a.txt")

    assert got.status_code == 200
    assert got.content == b"hello"


@pytest.mark.asyncio
async def test_route_404_unknown_session(authenticated_client: AsyncClient) -> None:
    """008-AC8: unknown session -> 404 (mock_db finds nothing)."""
    got = await authenticated_client.get(f"/api/sessions/{uuid.uuid4()}/artifacts/{'0' * 32}/a.txt")
    assert got.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail",
    [
        "{bad_id}/a.txt",  # unknown artifact id
        "not-hex/a.txt",  # malformed artifact id
        "{aid}/missing.txt",  # unknown name
        "{aid}/..%2Fa.txt",  # encoded separator + dot segment
        "{aid}/a%2Fb.txt",  # encoded separator
        "{aid}/..",  # dot segment
        "{aid}/a.txt%00.html",  # NUL in name
    ],
)
async def test_route_404_matrix(
    authenticated_client: AsyncClient,
    owned_session: MagicMock,
    workdir_root: Path,
    tail: str,
) -> None:
    """008-AC8: unknown or malformed artifact id or name -> 404."""
    aid = _captured(workdir_root, owned_session, "a.txt", b"hello")
    path = tail.format(aid=aid, bad_id="f" * 32)
    got = await authenticated_client.get(f"/api/sessions/{owned_session.id}/artifacts/{path}")
    assert got.status_code == 404


@pytest.mark.asyncio
async def test_deleted_session_artifacts_are_not_served_even_if_files_remain(
    authenticated_client: AsyncClient,
    owned_session: MagicMock,
    mock_db: AsyncMock,
    workdir_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """008-AC14: a capture racing the delete can rewrite the files; the route still 404s."""
    aid = _captured(workdir_root, owned_session, "a.txt", b"hello")
    sid = str(owned_session.id)
    monkeypatch.setattr(get_settings(), "sandbox_enabled", True)
    monkeypatch.setattr(sandbox, "teardown", AsyncMock())  # leaves the files on disk
    mock_db.execute.return_value.scalars.return_value.all.return_value = []
    mock_db.flush = AsyncMock()

    with patch("app.api.routes.sessions.notify", return_value=None):
        deleted = await authenticated_client.delete(f"/api/sessions/{sid}")
    got = await authenticated_client.get(f"/api/sessions/{sid}/artifacts/{aid}/a.txt")

    assert deleted.status_code == 204
    assert (workdir_root / sid / "artifacts" / aid / "a.txt").is_file()
    assert got.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox_on", [True, False])
async def test_delete_session_removes_artifacts(
    authenticated_client: AsyncClient,
    owned_session: MagicMock,
    mock_db: AsyncMock,
    workdir_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox_on: bool,
) -> None:
    """008-AC14: deleting the conversation removes its artifacts, sandbox flag on or off."""
    aid = _captured(workdir_root, owned_session, "a.txt", b"hello")
    sid = str(owned_session.id)
    sdir = workdir_root / sid
    assert (sdir / "artifacts" / aid / "a.txt").is_file()
    monkeypatch.setattr(get_settings(), "sandbox_enabled", sandbox_on)
    teardown = AsyncMock(side_effect=lambda s, **_: shutil.rmtree(sandbox.session_dir(s)))
    monkeypatch.setattr(sandbox, "teardown", teardown)
    mock_db.execute.return_value.scalars.return_value.all.return_value = []  # no participants
    mock_db.flush = AsyncMock()

    with patch("app.api.routes.sessions.notify", return_value=None):
        deleted = await authenticated_client.delete(f"/api/sessions/{sid}")
    got = await authenticated_client.get(f"/api/sessions/{sid}/artifacts/{aid}/a.txt")

    assert deleted.status_code == 204
    assert teardown.await_count == (1 if sandbox_on else 0)
    assert not sdir.exists()
    assert got.status_code == 404


@pytest.fixture
async def secured_client(mock_user: MagicMock, mock_db: AsyncMock) -> AsyncIterator[AsyncClient]:
    """The sessions router behind the prod security-headers middleware."""
    from app.api.dependencies import get_current_user, get_db
    from app.api.routes import sessions

    app = FastAPI()
    app.include_router(sessions.router, prefix="/api")
    install_security_headers(app)
    app.dependency_overrides[get_current_user] = lambda: mock_user
    app.dependency_overrides[get_db] = lambda: mock_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
async def test_artifact_headers_survive_the_app_middleware(
    secured_client: AsyncClient, owned_session: MagicMock, workdir_root: Path, dev_origin: None
) -> None:
    """008-AC5: in prod the app CSP and X-Frame-Options must not override the artifact's."""
    aid = _captured(workdir_root, owned_session, "r.html", b"<p>x</p>")

    got = await secured_client.get(
        f"/api/sessions/{owned_session.id}/artifacts/{aid}/r.html",
        headers={"Sec-Fetch-Dest": "iframe"},
    )

    assert got.status_code == 200
    assert got.headers["content-security-policy"] == EXPECTED_CSP
    assert got.headers["x-frame-options"] == "SAMEORIGIN"
    assert got.headers["content-length"] == "8"


@pytest.mark.asyncio
async def test_attachment_headers_survive_the_app_middleware(
    secured_client: AsyncClient, owned_session: MagicMock, workdir_root: Path
) -> None:
    """008-AC17: the attachment route's own sandbox CSP survives the app middleware."""
    workdir = workdir_root / str(owned_session.id) / "workdir"
    workdir.mkdir(parents=True)
    (workdir / "x.html").write_text("<script></script>")

    got = await secured_client.get(f"/api/sessions/{owned_session.id}/attachments/x.html")

    assert got.status_code == 200
    assert (
        got.headers["content-security-policy"]
        == attachments.SERVE_HEADERS["Content-Security-Policy"]
    )


# ---------------------------------------------------------------------------
# Share-link route (008-AC19)
# ---------------------------------------------------------------------------


@pytest.fixture
async def anon_client(mock_db: AsyncMock) -> AsyncIterator[AsyncClient]:
    """The full app with OIDC on and no session cookie: only the share token authenticates."""
    from app.api.dependencies import get_db
    from app.main import app

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        with patch("app.api.dependencies.get_settings", return_value=MagicMock(oidc_enabled=True)):
            transport = ASGITransport(app=app)  # type: ignore[arg-type]
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


LINK_ID = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000001")


def _link_for(
    mock_db: AsyncMock, session_id: uuid.UUID | None, archived: bool | None = False
) -> None:
    """mock_db.scalar answers the link lookup, then the session's is_archived."""
    link = None if session_id is None else MagicMock(id=LINK_ID, session_id=session_id)
    mock_db.scalar = AsyncMock(side_effect=[link, archived])


def _signed(aid: str, name: str, link_id: uuid.UUID = LINK_ID, query: str = "") -> str:
    sig = share_links.artifact_signature(link_id, aid)
    return f"/api/shared/l/{link_id}/artifacts/{aid}/{name}?sig={sig}{query}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data", "ctype"),
    [
        ("r.html", b"<script>1</script>", "text/html; charset=utf-8"),
        ("shot.png", PNG_BYTES, "image/png"),
    ],
)
async def test_shared_route_header_set_without_cookie(
    anon_client: AsyncClient,
    mock_db: AsyncMock,
    mock_session_obj: MagicMock,
    dev_origin: None,
    workdir_root: Path,
    name: str,
    data: bytes,
    ctype: str,
) -> None:
    """008-AC19: a cookie-less viewer with the signed URL gets the full AC5 header set."""
    aid = _captured(workdir_root, mock_session_obj, name, data)
    _link_for(mock_db, mock_session_obj.id)

    got = await anon_client.get(_signed(aid, name), headers={"Sec-Fetch-Dest": "iframe"})

    assert got.status_code == 200
    assert got.content == data
    assert got.headers["content-type"] == ctype
    assert got.headers["content-length"] == str(len(data))
    assert got.headers["content-security-policy"] == EXPECTED_CSP
    assert got.headers["x-frame-options"] == "SAMEORIGIN"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cache-control"] == "no-store"
    assert got.headers["content-disposition"] == f'inline; filename="{name}"'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dest", "query", "kind"),
    [
        ("iframe", "", "inline"),
        ("image", "", "inline"),
        ("document", "", "attachment"),
        (None, "", "attachment"),
        ("iframe", "&download=1", "attachment"),
    ],
)
async def test_shared_route_disposition(
    anon_client: AsyncClient,
    mock_db: AsyncMock,
    mock_session_obj: MagicMock,
    workdir_root: Path,
    dest: str | None,
    query: str,
    kind: str,
) -> None:
    """008-AC19 (AC7 rule): disposition per Sec-Fetch-Dest and download=1."""
    aid = _captured(workdir_root, mock_session_obj, "r.html", b"<p>x</p>")
    _link_for(mock_db, mock_session_obj.id)
    headers = {"Sec-Fetch-Dest": dest} if dest else {}

    got = await anon_client.get(_signed(aid, "r.html", query=query), headers=headers)

    assert got.status_code == 200
    assert got.headers["content-disposition"] == f'{kind}; filename="r.html"'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "no_sig",
        "bad_sig",
        "other_artifact_sig",
        "other_link_sig",
        "uppercase_sig",
        "non_uuid_link_valid_sig",
    ],
)
async def test_shared_route_404_for_bad_signatures(
    anon_client: AsyncClient,
    mock_db: AsyncMock,
    mock_session_obj: MagicMock,
    workdir_root: Path,
    case: str,
) -> None:
    """008-AC19: a missing or foreign signature answers like an unknown artifact."""
    aid = _captured(workdir_root, mock_session_obj, "a.txt", b"hello")
    _link_for(mock_db, mock_session_obj.id)
    other_link = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000002")
    url = {
        "no_sig": f"/api/shared/l/{LINK_ID}/artifacts/{aid}/a.txt",
        "bad_sig": f"/api/shared/l/{LINK_ID}/artifacts/{aid}/a.txt?sig={'0' * 64}",
        # A valid signature of another artifact of the same link.
        "other_artifact_sig": _signed("b" * 32, "a.txt").replace("b" * 32, aid),
        # The first link's signature presented under another link id.
        "other_link_sig": _signed(aid, "a.txt").replace(str(LINK_ID), str(other_link)),
        "uppercase_sig": f"/api/shared/l/{LINK_ID}/artifacts/{aid}/a.txt?sig="
        + share_links.artifact_signature(LINK_ID, aid).upper(),
        # Signed, but not a link id: still the same 404, never a 500.
        "non_uuid_link_valid_sig": f"/api/shared/l/not-a-uuid/artifacts/{aid}/a.txt?sig="
        + share_links.artifact_signature("not-a-uuid", aid),
    }[case]

    got = await anon_client.get(url)

    assert got.status_code == 404
    # Rejected before any lookup: a bad signature costs no query.
    assert mock_db.scalar.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("link", "archived"),
    [
        (False, False),  # unknown or revoked link, with a valid signature
        (True, True),  # archived (deleted) conversation
        (True, None),  # the link's session row is gone
    ],
)
async def test_shared_route_404_for_dead_links(
    anon_client: AsyncClient,
    mock_db: AsyncMock,
    mock_session_obj: MagicMock,
    workdir_root: Path,
    link: bool,
    archived: bool | None,
) -> None:
    """008-AC19: unknown, revoked and archived answer 404 even with a good signature."""
    aid = _captured(workdir_root, mock_session_obj, "a.txt", b"hello")
    _link_for(mock_db, mock_session_obj.id if link else None, archived)

    got = await anon_client.get(_signed(aid, "a.txt"))

    assert got.status_code == 404


@pytest.mark.asyncio
async def test_shared_route_looks_up_active_links_only(
    anon_client: AsyncClient, mock_db: AsyncMock
) -> None:
    """008-AC19: a revoked link (is_active false) is filtered out by the lookup itself."""
    _link_for(mock_db, None)

    await anon_client.get(_signed("0" * 32, "a.txt"))

    stmt = mock_db.scalar.await_args_list[0].args[0]
    where = str(stmt.whereclause.compile(compile_kwargs={"literal_binds": True}))
    assert f"session_share_links.id = '{LINK_ID.hex}'" in where
    assert "session_share_links.is_active = true" in where


@pytest.mark.asyncio
async def test_shared_route_never_serves_another_sessions_artifact(
    anon_client: AsyncClient,
    mock_db: AsyncMock,
    mock_session_obj: MagicMock,
    workdir_root: Path,
) -> None:
    """008-AC19: the session comes from the link; another session's snapshot is out of reach."""
    other = MagicMock(id=uuid.uuid4())
    aid = _captured(workdir_root, other, "a.txt", b"secret")
    _link_for(mock_db, mock_session_obj.id)

    got = await anon_client.get(_signed(aid, "a.txt"))

    assert (workdir_root / str(other.id) / "artifacts" / aid / "a.txt").is_file()
    assert got.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["..%2Fa.txt", "missing.txt", "a%2Fb.txt"])
async def test_shared_route_404_for_bad_names(
    anon_client: AsyncClient,
    mock_db: AsyncMock,
    mock_session_obj: MagicMock,
    workdir_root: Path,
    name: str,
) -> None:
    """008-AC19: the name is not signed; open_snapshot still refuses separators and unknowns."""
    aid = _captured(workdir_root, mock_session_obj, "a.txt", b"hello")
    _link_for(mock_db, mock_session_obj.id)

    got = await anon_client.get(_signed(aid, name))

    assert got.status_code == 404


@pytest.mark.asyncio
async def test_shared_route_compares_signatures_in_constant_time(
    anon_client: AsyncClient,
    mock_db: AsyncMock,
    mock_session_obj: MagicMock,
    workdir_root: Path,
) -> None:
    """008-AC19: the signature check goes through hmac.compare_digest, never ==."""
    aid = _captured(workdir_root, mock_session_obj, "a.txt", b"hello")
    _link_for(mock_db, mock_session_obj.id)
    sig = share_links.artifact_signature(LINK_ID, aid)

    with patch.object(
        share_links.hmac, "compare_digest", wraps=share_links.hmac.compare_digest
    ) as compare:
        got = await anon_client.get(_signed(aid, "a.txt"))

    assert got.status_code == 200
    compare.assert_called_once_with(sig.encode(), sig.encode())


def test_artifact_url_key_is_derived_not_the_jwt_secret() -> None:
    """The HMAC key is derived from secret_key, so no signature is ever a JWT-key MAC."""
    import hashlib
    import hmac

    raw = hmac.new(
        get_settings().secret_key.encode(),
        f"artifact|{LINK_ID}|{'a' * 32}".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert share_links.artifact_signature(LINK_ID, "a" * 32) != raw
    assert share_links.valid_artifact_signature(
        str(LINK_ID), "a" * 32, share_links.artifact_signature(LINK_ID, "a" * 32)
    )


# ---------------------------------------------------------------------------
# App CSP guard
# ---------------------------------------------------------------------------


def _frame_sources_ok(csp: str) -> bool:
    # Directive names are case-insensitive and the first occurrence wins, as in a browser.
    directives: dict[str, list[str]] = {}
    for d in csp.split(";"):
        if parts := d.lower().split():
            directives.setdefault(parts[0], parts[1:])
    narrow = {"'self'", "'none'"}
    for name in ("frame-src", "child-src"):
        if name in directives and not set(directives[name]) <= narrow:
            return False
    # frame-src falls back to child-src, then default-src.
    effective = directives.get("frame-src") or directives.get("child-src")
    if effective is None:
        effective = directives.get("default-src", ["*"])
    return set(effective) <= narrow


@pytest.mark.asyncio
async def test_app_csp_keeps_frame_src_narrow() -> None:
    """008-AC20: the CSP the app emits is what stops a framed artifact from navigating away."""
    app = FastAPI()

    @app.get("/")
    async def index() -> dict[str, str]:
        return {}

    install_security_headers(app)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/")

    assert _frame_sources_ok(resp.headers["content-security-policy"])


def test_nginx_csp_keeps_frame_src_narrow() -> None:
    """008-AC20: the split-image nginx config carries its own copy of the app CSP."""
    found = re.findall(r'add_header\s+Content-Security-Policy\s+"([^"]+)"', NGINX_CONF.read_text())
    assert len(found) == 1
    assert _frame_sources_ok(found[0])


def test_nginx_api_location_does_not_inherit_the_spa_headers() -> None:
    """An add_header in /api stops the SPA CSP and X-Frame-Options from reaching artifacts."""
    block = re.search(r"location /api \{(.*?)\n    \}", NGINX_CONF.read_text(), re.S)
    assert block is not None
    headers = re.findall(r"^\s*add_header\s+(\S+)", block.group(1), re.M)
    assert "Content-Security-Policy" not in headers
    assert "X-Frame-Options" not in headers
    assert {"X-Content-Type-Options", "Referrer-Policy"} <= set(headers)


@pytest.mark.parametrize(
    "csp",
    [
        "default-src *; script-src 'self'",
        "script-src 'self'",
        "default-src 'self'; frame-src https:",
        "default-src 'self'; child-src *",
        "default-src https:; child-src 'self'; frame-src 'self' https://evil.test",
        "default-src 'self'; frame-src *; frame-src 'self'",
        "default-src 'self'; FRAME-SRC *",
        "default-src 'self'; Child-Src https:",
    ],
)
def test_app_csp_guard_catches_widening(csp: str) -> None:
    """008-AC20: the guard goes red on each way of widening frame sources."""
    assert not _frame_sources_ok(csp)
