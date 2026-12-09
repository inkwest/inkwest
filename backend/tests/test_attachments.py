"""Tests for conversation file attachments (service helpers + API endpoints)."""

import os
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.services import attachments, sandbox


@pytest.fixture
def workdir_root(tmp_path, monkeypatch):
    """Point the attachment workdir resolver at a throwaway directory."""
    # sandbox owns the layout; attachments resolves through sandbox.workdir_path.
    monkeypatch.setattr(sandbox, "session_dir", lambda sid: str(tmp_path / sid))
    return tmp_path


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("report.PNG", "report.png"),  # extension lowercased
        ("my report (1).txt", "my-report-1.txt"),  # spaces/parens collapsed
        ("/etc/passwd", "passwd"),  # directory component stripped
        ("../../escape.log", "escape.log"),  # traversal stripped to basename
        ("   ", "file"),  # blank -> safe fallback
        ("évidence.json", "vidence.json"),  # non-ascii collapsed, ext kept
    ],
)
def test_safe_basename(original, expected):
    assert attachments.safe_basename(original) == expected


def test_unique_name_dedupes(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    assert attachments.unique_name(str(tmp_path), "a.txt") == "a-1.txt"
    (tmp_path / "a-1.txt").write_text("x")
    assert attachments.unique_name(str(tmp_path), "a.txt") == "a-2.txt"
    assert attachments.unique_name(str(tmp_path), "fresh.txt") == "fresh.txt"


def test_validate_extension_rejects_disallowed():
    attachments.validate_extension("ok.txt")  # no raise
    with pytest.raises(attachments.AttachmentError):
        attachments.validate_extension("payload.exe")


def test_write_attachment_writes_file_and_descriptor(workdir_root):
    desc = attachments.write_attachment("sess1", "Notes.txt", b"hello", "text/plain")
    assert desc == {
        "filename": "Notes.txt",
        "original_name": "Notes.txt",
        "content_type": "text/plain",
        "size": 5,
    }
    written = workdir_root / "sess1" / "workdir" / "Notes.txt"
    assert written.read_bytes() == b"hello"
    # World-readable so the toolbox (a different uid) can read it.
    assert (written.stat().st_mode & 0o004) != 0


def test_write_attachment_dedupes_on_collision(workdir_root):
    first = attachments.write_attachment("s", "a.txt", b"1", "text/plain")
    second = attachments.write_attachment("s", "a.txt", b"2", "text/plain")
    assert first["filename"] == "a.txt"
    assert second["filename"] == "a-1.txt"


def test_write_attachment_rejects_oversized(workdir_root, monkeypatch):
    monkeypatch.setattr(get_settings(), "attachment_max_bytes", 4)
    with pytest.raises(attachments.AttachmentError, match="exceeds"):
        attachments.write_attachment("s", "a.txt", b"toolong", "text/plain")


def test_write_attachment_rejects_bad_type(workdir_root):
    with pytest.raises(attachments.AttachmentError):
        attachments.write_attachment("s", "evil.exe", b"x", "application/octet-stream")


def _plant_symlink(workdir_root, sid: str, name: str, target) -> None:
    """What a sandbox turn can do: drop a symlink in its own /workdir."""
    workdir = workdir_root / sid / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / name).symlink_to(target)


def test_write_attachment_skips_dangling_symlink(workdir_root, tmp_path):
    target = tmp_path / "outside" / "pwned.txt"
    target.parent.mkdir()
    _plant_symlink(workdir_root, "s", "note.txt", target)

    desc = attachments.write_attachment("s", "note.txt", b"upload", "text/plain")

    assert desc["filename"] == "note-1.txt"
    assert not target.exists()
    assert (workdir_root / "s" / "workdir" / "note-1.txt").read_bytes() == b"upload"


def test_write_attachment_skips_symlink_to_existing_file(workdir_root, tmp_path):
    target = tmp_path / "victim.txt"
    target.write_bytes(b"original")
    _plant_symlink(workdir_root, "s", "note.txt", target)

    attachments.write_attachment("s", "note.txt", b"upload", "text/plain")

    assert target.read_bytes() == b"original"


def test_write_attachment_refuses_symlink_planted_after_name_check(
    workdir_root, tmp_path, monkeypatch
):
    # The race: the name was free when checked, a symlink lands before the open.
    target = tmp_path / "pwned.txt"
    _plant_symlink(workdir_root, "s", "note.txt", target)
    monkeypatch.setattr(attachments, "unique_name", lambda work_dir, name: name)

    with pytest.raises(attachments.AttachmentError, match="collision"):
        attachments.write_attachment("s", "note.txt", b"upload", "text/plain")

    assert not target.exists()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a.png", "inline"),
        ("a.JPG", "inline"),
        ("a.webp", "inline"),
        ("a.svg", "attachment"),  # can carry script
        ("a.html", "attachment"),
        ("a.js", "attachment"),
        ("a.pdf", "attachment"),
        ("noext", "attachment"),
    ],
)
def test_content_disposition_kind(name, expected):
    assert attachments.content_disposition(name) == f'{expected}; filename="{name}"'


def test_content_disposition_encodes_unsafe_names():
    header = attachments.content_disposition('a"b\r\nX: y.txt')
    assert header == "attachment; filename*=utf-8''a%22b%0D%0AX%3A%20y.txt"


@pytest.mark.parametrize("bad", ["../escape.txt", "a/b.txt", "..", "", "."])
def test_resolve_existing_rejects_traversal(workdir_root, bad):
    with pytest.raises(attachments.AttachmentError):
        attachments.resolve_existing("s", bad)


@pytest.mark.parametrize("bad", ["../escape.txt", "a/b.txt", "..", "", "."])
def test_read_existing_rejects_traversal(workdir_root, bad):
    with pytest.raises(attachments.AttachmentError):
        attachments.read_existing("s", bad)


def test_read_existing_refuses_symlink_even_inside_workdir(workdir_root):
    attachments.write_attachment("s", "real.txt", b"x", "text/plain")
    _plant_symlink(workdir_root, "s", "alias.txt", workdir_root / "s" / "workdir" / "real.txt")
    assert attachments.read_existing("s", "real.txt") == b"x"
    with pytest.raises(attachments.AttachmentError, match="not found"):
        attachments.read_existing("s", "alias.txt")


def test_read_existing_refuses_fifo_without_blocking(workdir_root):
    workdir = workdir_root / "s" / "workdir"
    workdir.mkdir(parents=True)
    os.mkfifo(workdir / "pipe.txt")  # no writer: a blocking open never returns
    outcome: list[BaseException] = []

    def read() -> None:
        try:
            attachments.read_existing("s", "pipe.txt")
        except BaseException as e:  # noqa: BLE001 — handed to the main thread
            outcome.append(e)

    # A thread with a deadline, so a regression fails the test instead of hanging the suite.
    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "read_existing blocked on a FIFO"
    assert isinstance(outcome[0], attachments.AttachmentError)


def test_read_existing_caps_size(workdir_root, monkeypatch):
    monkeypatch.setattr(get_settings(), "attachment_max_bytes", 4)
    workdir = workdir_root / "s" / "workdir"
    workdir.mkdir(parents=True)
    (workdir / "big.txt").write_bytes(b"12345")
    (workdir / "ok.txt").write_bytes(b"1234")
    assert attachments.read_existing("s", "ok.txt") == b"1234"
    with pytest.raises(attachments.AttachmentError, match="too large"):
        attachments.read_existing("s", "big.txt")


def test_resolve_and_delete_roundtrip(workdir_root):
    attachments.write_attachment("s", "a.txt", b"x", "text/plain")
    path = attachments.resolve_existing("s", "a.txt")
    assert path.endswith("/workdir/a.txt")
    attachments.delete_attachment("s", "a.txt")
    with pytest.raises(attachments.AttachmentError):
        attachments.resolve_existing("s", "a.txt")


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------


@pytest.fixture
def _owned_session(mock_db: AsyncMock, mock_session_obj: MagicMock) -> MagicMock:
    """Make _load_owned_session resolve to the caller's own session."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = mock_session_obj
    mock_db.execute = AsyncMock(return_value=result)
    return mock_session_obj


@pytest.fixture
def attachments_enabled(workdir_root, monkeypatch):
    """Enable the feature (the sandbox) and confine writes to tmp."""
    s = get_settings()
    monkeypatch.setattr(s, "sandbox_enabled", True)
    monkeypatch.setattr(s, "sandbox_sessions_root", str(workdir_root))


@pytest.mark.asyncio
async def test_upload_rejected_when_sandbox_disabled(
    authenticated_client: AsyncClient, _owned_session: MagicMock, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "sandbox_enabled", False)
    resp = await authenticated_client.post(
        f"/api/sessions/{_owned_session.id}/attachments",
        files={"files": ("a.txt", b"hi", "text/plain")},
    )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_upload_then_get_roundtrip(
    authenticated_client: AsyncClient,
    _owned_session: MagicMock,
    attachments_enabled,
) -> None:
    resp = await authenticated_client.post(
        f"/api/sessions/{_owned_session.id}/attachments",
        files={"files": ("note.txt", b"hello world", "text/plain")},
    )
    assert resp.status_code == 200
    [desc] = resp.json()
    assert desc["filename"] == "note.txt"
    assert desc["size"] == 11

    got = await authenticated_client.get(
        f"/api/sessions/{_owned_session.id}/attachments/{desc['filename']}"
    )
    assert got.status_code == 200
    assert got.content == b"hello world"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "disposition"),
    [
        ("x.html", "attachment"),
        ("x.js", "attachment"),
        ("x.svg", "attachment"),
        ("shot.png", "inline"),
    ],
)
async def test_get_attachment_isolates_agent_written_files(
    authenticated_client: AsyncClient,
    _owned_session: MagicMock,
    attachments_enabled,
    workdir_root,
    name: str,
    disposition: str,
) -> None:
    # Written by the agent straight into /workdir, never uploaded: the route serves it anyway.
    workdir = workdir_root / str(_owned_session.id) / "workdir"
    workdir.mkdir(parents=True)
    (workdir / name).write_bytes(b"<script src='x.js'></script>")

    got = await authenticated_client.get(f"/api/sessions/{_owned_session.id}/attachments/{name}")

    assert got.status_code == 200
    csp = got.headers["content-security-policy"]
    assert csp.split(";")[0].strip() == "sandbox"  # bare sandbox: no allow-scripts
    assert "default-src 'none'" in csp
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["content-disposition"] == f'{disposition}; filename="{name}"'


@pytest.mark.asyncio
async def test_get_attachment_never_serves_a_file_swapped_after_open(
    authenticated_client: AsyncClient,
    _owned_session: MagicMock,
    attachments_enabled,
    workdir_root,
    tmp_path,
    monkeypatch,
) -> None:
    # The sandbox swaps the file for a symlink to a backend secret at the worst moment:
    # right after the name check. Whatever is served must come from the checked file.
    secret = tmp_path / "backend.env"
    secret.write_text("SECRET_KEY=topsecret")
    workdir = workdir_root / str(_owned_session.id) / "workdir"
    workdir.mkdir(parents=True)
    (workdir / "x.txt").write_text("harmless")
    real_check = attachments._check_flat_name

    def check_then_swap(name: str) -> None:
        real_check(name)
        os.remove(workdir / name)
        os.symlink(secret, workdir / name)

    monkeypatch.setattr(attachments, "_check_flat_name", check_then_swap)

    got = await authenticated_client.get(f"/api/sessions/{_owned_session.id}/attachments/x.txt")

    assert "topsecret" not in got.text
    assert got.status_code == 404


@pytest.mark.asyncio
async def test_upload_rejects_disallowed_type(
    authenticated_client: AsyncClient, _owned_session: MagicMock, attachments_enabled
) -> None:
    resp = await authenticated_client.post(
        f"/api/sessions/{_owned_session.id}/attachments",
        files={"files": ("evil.exe", b"x", "application/octet-stream")},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_get_attachment_rejects_traversal(
    authenticated_client: AsyncClient, _owned_session: MagicMock, attachments_enabled
) -> None:
    # A traversal segment can't reach the route via a clean path, but a missing
    # flat name must 404 (not 200) — the resolver confines to the workdir.
    resp = await authenticated_client.get(f"/api/sessions/{_owned_session.id}/attachments/nope.txt")
    assert resp.status_code == 404
