"""File attachments for conversations.

Files are written into the conversation's host workdir
(``<sandbox_sessions_root>/<sid>/workdir/``) — the same directory bind-mounted at
``/workdir`` in the toolbox — so the claude-cli agent can open them via
``@/workdir/<file>``. Sandbox/claude-cli only; the API providers have no workdir.

Pure helpers (slugify, dedup, validation, confined path resolution) live here so
they can be unit-tested without HTTP or a database.
"""

import os
import re
import stat
from urllib.parse import quote

from app.core.config import get_settings
from app.services.sandbox import workdir_path


class AttachmentError(Exception):
    """Validation failure (size/type/name). The route maps it to a 4xx."""


def allowed_extensions() -> set[str]:
    """Configured allowlist as a set of lowercase, dot-less extensions."""
    raw = get_settings().attachment_allowed_extensions
    return {e.strip().lower().lstrip(".") for e in raw.split(",") if e.strip()}


# Anything outside [A-Za-z0-9._-] is collapsed — keeps names shell- and path-safe.
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_basename(original: str) -> str:
    """Slugify an uploaded filename to a safe workdir basename, preserving extension.

    Strips any directory component, collapses unsafe chars to '-', and never returns
    an empty or dot-only name. Does NOT guarantee uniqueness — see :func:`unique_name`.
    """
    base = os.path.basename(original or "").strip()
    stem, ext = os.path.splitext(base)
    stem = _SLUG_RE.sub("-", stem).strip("-.") or "file"
    ext = _SLUG_RE.sub("", ext.lower())  # ".png" etc.; drop a bare/odd separator
    return f"{stem}{ext}" if ext and ext != "." else stem


def unique_name(work_dir: str, name: str) -> str:
    """Return ``name``, or ``name-1``, ``name-2``… if it already exists in work_dir."""
    # lexists: a dangling symlink planted by the sandbox counts as taken.
    if not os.path.lexists(os.path.join(work_dir, name)):
        return name
    stem, ext = os.path.splitext(name)
    i = 1
    while os.path.lexists(os.path.join(work_dir, f"{stem}-{i}{ext}")):
        i += 1
    return f"{stem}-{i}{ext}"


# Rendered inline by the browser; everything else is served as a download.
_INLINE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "gif", "webp"})

# The workdir is sandbox-writable, so a served file may be agent-authored HTML/SVG/JS:
# render it, if ever, in an opaque origin with no network, never on the app origin.
SERVE_HEADERS = {
    "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self' data:",
    "X-Content-Type-Options": "nosniff",
}


def format_content_disposition(kind: str, filename: str) -> str:
    """``<kind>; filename=…``, RFC 5987-encoded when the name is not a plain token."""
    # Same encoding as Starlette's FileResponse.
    quoted = quote(filename)
    if quoted != filename:
        return f"{kind}; filename*=utf-8''{quoted}"
    return f'{kind}; filename="{filename}"'


def content_disposition(filename: str) -> str:
    """``inline`` for raster images (thumbnails), ``attachment`` for everything else."""
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    kind = "inline" if ext in _INLINE_EXTENSIONS else "attachment"
    return format_content_disposition(kind, filename)


def validate_extension(filename: str) -> None:
    """Raise :class:`AttachmentError` if the extension is not in the allowlist."""
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    if ext not in allowed_extensions():
        raise AttachmentError(f"File type '.{ext or '?'}' is not allowed")


def _check_flat_name(filename: str) -> None:
    # Attachments are flat basenames; reject separators and dot segments outright.
    if filename != os.path.basename(filename) or filename in ("", ".", ".."):
        raise AttachmentError("Invalid attachment name")


def read_existing(session_id: str, filename: str) -> bytes:
    """Read a stored attachment's bytes, capped at ``attachment_max_bytes``.

    Reads from the descriptor it opened, never by name again: the sandbox can swap the
    file for a symlink at any moment, so a check-then-open would serve any host file.
    """
    _check_flat_name(filename)
    limit = get_settings().attachment_max_bytes
    # workdir_path's own components are backend-owned; only the last one is sandbox-writable.
    # O_NONBLOCK: opening a planted FIFO must fail the type check, not wait for a writer.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(os.path.join(workdir_path(session_id), filename), flags)
    except OSError as e:
        raise AttachmentError("Attachment not found") from e
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AttachmentError("Attachment not found")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise AttachmentError("Attachment too large")
    return data


def resolve_existing(session_id: str, filename: str) -> str:
    """Resolve a stored attachment's host path, confined to the workdir.

    Rejects any name carrying a path component and any resolved path that escapes the
    workdir (traversal / symlink). Raises :class:`AttachmentError` if missing.
    """
    _check_flat_name(filename)
    work_dir = workdir_path(session_id)
    root = os.path.realpath(work_dir)
    path = os.path.realpath(os.path.join(work_dir, filename))
    if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
        raise AttachmentError("Attachment not found")
    return path


def write_attachment(
    session_id: str, original_name: str, data: bytes, content_type: str
) -> dict[str, object]:
    """Validate, slugify+dedup, and write one attachment into the workdir.

    Returns the descriptor dict persisted on the message and returned to the client:
    ``{filename, original_name, content_type, size}``.
    """
    settings = get_settings()
    if len(data) > settings.attachment_max_bytes:
        limit_mib = settings.attachment_max_bytes // (1024 * 1024)
        raise AttachmentError(f"File exceeds the {limit_mib} MiB limit")

    name = safe_basename(original_name)
    validate_extension(name)

    work_dir = workdir_path(session_id)
    # Mirror sandbox.provision: world-writable dir so the toolbox (a different uid) can
    # read, and so uploads work even before the first turn provisions the sandbox.
    os.makedirs(work_dir, exist_ok=True)
    os.chmod(work_dir, 0o777)  # noqa: S103 — per-conversation dir, as in sandbox.provision
    name = unique_name(work_dir, name)
    # Security: the sandbox can plant a symlink at this name between the check and the
    # write; O_EXCL|O_NOFOLLOW refuses it instead of writing through it.
    try:
        fd = os.open(
            os.path.join(work_dir, name),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644,
        )
    except FileExistsError as e:
        raise AttachmentError("Attachment name collision, retry the upload") from e
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        os.fchmod(f.fileno(), 0o644)  # world-readable — the toolbox runs as a different uid

    return {
        "filename": name,
        "original_name": os.path.basename(original_name or name),
        "content_type": content_type or "application/octet-stream",
        "size": len(data),
    }


def delete_attachment(session_id: str, filename: str) -> None:
    """Remove a stored attachment (path-confined). Raises if it doesn't exist."""
    os.remove(resolve_existing(session_id, filename))
