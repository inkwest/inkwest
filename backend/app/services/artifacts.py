"""Artifacts: files the agent writes into ``/workdir/artifacts/`` during a turn.

At turn end, new or modified files are snapshotted into a backend-only directory,
``<session_dir>/artifacts/<artifact_id>/<name>``, outside every bind mount: the sandbox can
rewrite or swap anything in the workdir, and each turn's snapshot must stay as captured.
No database here; ``artifact_response`` is the one HTTP response both artifact routes return.
"""

import asyncio
import contextlib
import itertools
import os
import re
import stat
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any, BinaryIO

from fastapi import HTTPException, status
from fastapi.responses import Response, StreamingResponse

from app.core.config import get_settings
from app.core.logging import get_logger
from app.services import sandbox
from app.services.attachments import format_content_disposition, safe_basename

logger = get_logger(__name__)

# Fixed by extension, never sniffed from the bytes: the sandbox writes the content.
CONTENT_TYPES = {
    "html": "text/html; charset=utf-8",
    "htm": "text/html; charset=utf-8",
    "svg": "image/svg+xml",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "pdf": "application/pdf",
    "csv": "text/csv; charset=utf-8",
    "tsv": "text/tab-separated-values; charset=utf-8",
    "json": "application/json",
    "md": "text/markdown; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "log": "text/plain; charset=utf-8",
    "yaml": "application/yaml",
    "yml": "application/yaml",
    "xml": "application/xml",
}

# Opaque origin, inline scripts only, no network. Navigation away is blocked by the app
# page's frame-src, not by this policy (spec 008, isolation probe).
_SERVE_CSP_BASE = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; "
    "frame-ancestors 'self'"
)
# A CSP source with `;`, a space or a control char would inject a directive.
_ORIGIN_RE = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?")

WORKDIR_DIR = "artifacts"
SNAPSHOT_DIR = "artifacts"

# Bounds the work and the log volume a sandbox can cause with a flood of entries.
_SCAN_CAP = 1000
_LOG_EXAMPLES = 10
_CHUNK = 64 * 1024
# The kernel stamps ctime from a coarse clock that can lag the caller's fine-grained since_ns.
_CTIME_SLACK_NS = 50_000_000

_ID_RE = re.compile(r"[0-9a-f]{32}")
# O_NONBLOCK: a planted FIFO must fail the type check, not wait for a writer.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class ArtifactError(Exception):
    """Unknown, malformed or unreadable artifact. The route maps it to 404."""


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lower().lstrip(".")


def allowed_extensions() -> set[str]:
    """Configured allowlist, restricted to extensions the content-type map knows."""
    raw = get_settings().artifact_allowed_extensions
    configured = {e.strip().lower().lstrip(".") for e in raw.split(",") if e.strip()}
    return configured & CONTENT_TYPES.keys()


def _log_safe(name: str) -> str:
    # A non-UTF-8 name decodes to lone surrogates, which the JSON log renderer rejects
    # along with the whole line.
    return os.fsencode(name).decode("utf-8", "backslashreplace")


def _skip_reason(name: str, st: os.stat_result, allowed: set[str], max_bytes: int) -> str | None:
    if name.startswith("."):
        return "dotfile"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if stat.S_ISDIR(st.st_mode):
        return "subdirectory"
    if not stat.S_ISREG(st.st_mode):
        return "not_regular"
    raw_ext = os.path.splitext(name)[1].lstrip(".")
    if raw_ext.lower() not in allowed:
        return "extension"
    if raw_ext != raw_ext.lower():
        return "extension_case"
    # Keeps the served URL path and Content-Disposition plain.
    if name != safe_basename(name):
        return "unsafe_name"
    if st.st_size > max_bytes:
        return "too_large"
    return None


def _check_entry(
    dir_fd: int, name: str, since_ns: int, allowed: set[str], max_bytes: int
) -> os.stat_result | None:
    """The entry's lstat when it is a candidate, None when untouched since the turn start.

    Raises :class:`ArtifactError` carrying the skip reason otherwise.
    """
    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    # ctime, not mtime: the kernel sets it, while tar, cp -p or utime set any mtime.
    if st.st_ctime_ns < since_ns:
        return None
    reason = _skip_reason(name, st, allowed, max_bytes)
    if reason is not None:
        raise ArtifactError(reason)
    return st


def _read_workdir_file(dir_fd: int, name: str, max_bytes: int) -> bytes:
    # From the descriptor only: the sandbox can swap the name for a symlink at any moment.
    fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ArtifactError("not_regular")
        data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ArtifactError("too_large")
    return data


def _write_snapshot(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except BaseException:
        os.remove(path)
        raise


def _stored_bytes(snap_root: str) -> int:
    total = 0
    for dirpath, _dirs, names in os.walk(snap_root):
        total += sum(os.lstat(os.path.join(dirpath, n)).st_size for n in names)
    return total


def _capture_from(session_id: str, dir_fd: int, since_ns: int) -> dict[str, Any] | None:
    settings = get_settings()
    allowed = allowed_extensions()
    max_bytes = settings.artifact_max_bytes
    quota = settings.artifact_max_bytes_per_session
    snap_root = os.path.join(sandbox.session_dir(session_id), SNAPSHOT_DIR)
    artifact_id = uuid.uuid4().hex
    snap_dir = os.path.join(snap_root, artifact_id)
    snap_created = False
    stored = _stored_bytes(snap_root)
    files: list[dict[str, Any]] = []
    # One aggregated log per capture: the sandbox decides how many entries get refused.
    skipped: Counter[str] = Counter()
    examples: dict[str, str] = {}

    def skip(name: str, reason: str) -> None:
        skipped[reason] += 1
        if len(examples) < _LOG_EXAMPLES:
            examples[_log_safe(name)] = reason

    with os.scandir(dir_fd) as it:
        batch = [e.name for e in itertools.islice(it, _SCAN_CAP + 1)]
    if len(batch) > _SCAN_CAP:
        skipped["scan_cap"] += 1
        batch = batch[:_SCAN_CAP]
    try:
        for name in sorted(batch):
            try:
                st = _check_entry(dir_fd, name, since_ns, allowed, max_bytes)
                if st is None:
                    continue
                if len(files) >= settings.artifact_max_per_turn:
                    raise ArtifactError("over_cap")
                if stored + st.st_size > quota:
                    raise ArtifactError("session_quota")
                data = _read_workdir_file(dir_fd, name, max_bytes)
                if stored + len(data) > quota:
                    raise ArtifactError("session_quota")
            except ArtifactError as exc:
                skip(name, str(exc))
                continue
            except OSError:
                skip(name, "os_error")
                continue
            if not snap_created:
                # Never makedirs: a session deleted mid-capture must not be recreated.
                try:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(snap_root, 0o700)
                    os.mkdir(snap_dir, 0o700)
                except FileNotFoundError:
                    logger.info("artifacts_session_gone", session_id=session_id)
                    return None
                snap_created = True
            try:
                _write_snapshot(os.path.join(snap_dir, name), data)
            except OSError:
                skip(name, "os_error")
                continue
            stored += len(data)
            files.append(
                {"name": name, "content_type": CONTENT_TYPES[_ext(name)], "size": len(data)}
            )
    finally:
        if skipped:
            logger.warning(
                "artifacts_skipped",
                session_id=session_id,
                counts=dict(skipped),
                examples=examples,
            )
    if not files:
        if snap_created:
            os.rmdir(snap_dir)
        return None
    logger.info(
        "artifacts_captured", session_id=session_id, artifact_id=artifact_id, count=len(files)
    )
    return {"artifact_id": artifact_id, "files": files}


def capture(session_id: str, since_ns: int) -> dict[str, Any] | None:
    """Snapshot the files of ``/workdir/artifacts/`` modified since ``since_ns``.

    Returns ``{"artifact_id", "files": [{"name", "content_type", "size"}]}``, or None when
    nothing was captured. Never raises: a failed capture must not break the turn.
    Blocking file I/O: call it off the event loop (``asyncio.to_thread``).
    """
    try:
        dir_fd = sandbox.open_workdir_dir(session_id, [WORKDIR_DIR])
    except FileNotFoundError:
        logger.debug("artifacts_dir_absent", session_id=session_id)
        return None
    except OSError as exc:
        # A symlink or a non-directory at /workdir/artifacts: refuse it whole.
        logger.warning("artifacts_dir_refused", session_id=session_id, error=str(exc))
        return None
    try:
        return _capture_from(session_id, dir_fd, since_ns - _CTIME_SLACK_NS)
    except Exception:
        logger.exception("artifacts_capture_failed", session_id=session_id)
        return None
    finally:
        os.close(dir_fd)


def open_snapshot(session_id: str, artifact_id: str, name: str) -> tuple[BinaryIO, int, str]:
    """Open one captured artifact: ``(file, size, content type)``; the caller closes it.

    Raises :class:`ArtifactError` for an unknown or malformed artifact.
    """
    if (
        not _ID_RE.fullmatch(artifact_id)
        or name != safe_basename(name)
        or _ext(name) not in CONTENT_TYPES
    ):
        raise ArtifactError("Artifact not found")
    path = os.path.join(sandbox.session_dir(session_id), SNAPSHOT_DIR, artifact_id, name)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise ArtifactError("Artifact not found") from e
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise ArtifactError("Artifact not found")
    return os.fdopen(fd, "rb", buffering=0), st.st_size, CONTENT_TYPES[_ext(name)]


async def artifact_response(
    session_id: str, artifact_id: str, name: str, sec_fetch_dest: str | None, download: bool
) -> Response:
    """Stream one captured artifact with its isolation headers, or 404 (both artifact routes)."""
    try:
        f, size, content_type = await asyncio.to_thread(
            open_snapshot, session_id, artifact_id, name
        )
    except ArtifactError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    headers = serve_headers(name, sec_fetch_dest, download)
    headers["Content-Length"] = str(size)
    return StreamingResponse(stream(f), media_type=content_type, headers=headers)


async def stream(f: BinaryIO) -> AsyncIterator[bytes]:
    """Yield ``f`` in chunks read off the event loop; closes it however the stream ends."""
    try:
        while chunk := await asyncio.to_thread(f.read, _CHUNK):
            yield chunk
    finally:
        f.close()


def warn_dropped_frame_origins() -> None:
    """Log each CORS origin serve_csp leaves out: the dev preview then stays blank silently."""
    for origin in get_settings().cors_origins_list:
        if not _ORIGIN_RE.fullmatch(origin):
            logger.warning("artifact_frame_origin_dropped", origin=origin)


def serve_csp() -> str:
    """Artifact CSP; CORS-trusted frontend origins may frame it (the dev SPA is cross-origin)."""
    origins = [o for o in get_settings().cors_origins_list if _ORIGIN_RE.fullmatch(o)]
    return " ".join([_SERVE_CSP_BASE, *origins])


def serve_headers(name: str, sec_fetch_dest: str | None, download: bool) -> dict[str, str]:
    """Isolation headers for an artifact response; inline only inside a frame or an image."""
    inline = sec_fetch_dest in ("iframe", "image") and not download
    return {
        "Content-Security-Policy": serve_csp(),
        "X-Frame-Options": "SAMEORIGIN",
        "X-Content-Type-Options": "nosniff",
        # The disposition depends on Sec-Fetch-Dest: a cached inline copy must never be
        # replayed as a top-level navigation.
        "Cache-Control": "no-store",
        "Content-Disposition": format_content_disposition(
            "inline" if inline else "attachment", name
        ),
    }
