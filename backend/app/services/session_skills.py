"""
Generate per-conversation Claude skill files from the DB skills.

Each skill's ``content`` IS a full SKILL.md (frontmatter + body, authored in the admin
UI). It is written **verbatim** to ``<CLAUDE_CONFIG_DIR>/skills/<slug>/SKILL.md`` inside
the conversation's sandbox, so the agent can trigger it (``/<slug> <args>``) and the
model can auto-invoke it from the frontmatter ``description``.

Mirrors the per-conversation MCP reconcile in :mod:`app.services.mcp_config`: the skills
dir is owned entirely by Inkwest, reconciled to a desired state (write the active set,
prune the rest), idempotent atomic writes, no-op outside sandbox mode. The orchestrator
regenerates it every turn from the DB.
"""

import contextlib
import logging
import os
import shutil
import stat
import uuid
from collections.abc import Sequence
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.skill_md import legacy_to_skill_md
from app.core.slug import slugify
from app.models.skill import Skill

logger = logging.getLogger(__name__)

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_SKILL_FILE = "SKILL.md"


class MaterializableSkill(Protocol):
    """Structural type a skill must satisfy to be written to the sandbox.

    Both the admin :class:`app.models.skill.Skill` and the personal
    :class:`app.models.user_skill.UserSkill` match it, so the effective-skills
    resolver can feed either to :func:`apply_session_skills` unchanged.
    """

    name: str
    content: str


def skills_dir(session_id: str) -> str | None:
    """Host path of the conversation's Claude skills dir, or None outside sandbox mode.

    Sibling of the conversation's ``.claude.json`` (see ``mcp_config.claude_json_path``):
    both live under the ``claude/`` mount that maps to ``<sandbox_home>/.claude``.
    """
    if not get_settings().sandbox_enabled:
        return None
    # Imported here to avoid a hard import-time dependency on the sandbox module.
    from app.services import sandbox

    return os.path.join(sandbox.session_dir(session_id), "claude", "skills")


def skills_container_root() -> str:
    """In-container path of the skills dir (the inkwest-agent reads SKILL.md from here).

    The host ``claude/skills`` dir is mounted at ``<sandbox_home>/.claude`` in-container
    (see app.services.sandbox), so the agent resolves a skill at
    ``<sandbox_home>/.claude/skills/<slug>/SKILL.md`` — the broker passes this root in the
    turn-spec (claude-cli has no equivalent: it discovers skills from the same files itself).
    """
    return f"{get_settings().sandbox_home.rstrip('/')}/.claude/skills"


def apply_session_skills(session_id: str, skills: Sequence[MaterializableSkill]) -> None:
    """Reconcile the conversation's skills dir to ``skills`` (no-op off-sandbox).

    Each skill's ``content`` is already a full SKILL.md → written verbatim. Idempotent:
    unchanged files are left untouched; folders for skills no longer present are pruned.
    """
    target = skills_dir(session_id)
    if target is None:
        return

    desired: dict[str, str] = {}
    for skill in skills:
        slug = slugify(skill.name)  # name is the normalized slug; slugify is idempotent
        if slug in desired:
            # name is unique, but two distinct names can slugify alike; keep the first
            # deterministically and skip the collision rather than overwrite.
            logger.warning("skill_slug_collision", extra={"slug": slug, "skill_name": skill.name})
            continue
        content = skill.content if skill.content.endswith("\n") else skill.content + "\n"
        desired[slug] = content

    # claude/ is world-writable and bind-mounted into the sandbox, which can swap any entry
    # under it for a symlink: everything below runs relative to O_NOFOLLOW dir fds.
    claude_dir = os.path.dirname(target)
    os.makedirs(claude_dir, exist_ok=True)  # its parent, the session root, is backend-only
    claude_fd = os.open(claude_dir, _DIR_FLAGS)
    try:
        skills_fd = _own_dir(claude_fd, os.path.basename(target))
    finally:
        os.close(claude_fd)
    try:
        for name in set(os.listdir(skills_fd)) - desired.keys():
            _remove(skills_fd, name)
        for slug, content in desired.items():
            slug_fd = _own_dir(skills_fd, slug)
            try:
                current = _read(slug_fd)
                if current is None:  # absent, or not a regular file rename could replace
                    _remove(slug_fd, _SKILL_FILE)
                if current != content:  # idempotent: skip rewrite when unchanged
                    _write_atomic(slug_fd, content)
            finally:
                os.close(slug_fd)
    finally:
        os.close(skills_fd)


async def ensure_skills_frontmatter(db: AsyncSession) -> None:
    """Idempotently migrate legacy skills (``content`` without a frontmatter) to the
    SKILL.md format, rebuilding the frontmatter from the old ``name`` (``(...)`` arg
    signature) + ``description``. No-op once converted; run at startup.
    """
    skills = list((await db.execute(select(Skill))).scalars().all())
    # `name` is UNIQUE: a legacy slug must not collide with a modern row's name or with
    # another legacy slug — else the single commit below raises IntegrityError and crashes
    # startup. The old "(...)" name encoding makes collisions plausible (e.g. two skills
    # sharing a base name), so suffix on collision to keep the migration always safe.
    taken = {s.name for s in skills if s.content.lstrip().startswith("---")}
    converted = 0
    for skill in skills:
        if skill.content.lstrip().startswith("---"):
            continue  # already a SKILL.md
        slug, content = legacy_to_skill_md(skill.name, skill.content, skill.description)
        if slug in taken:
            n = 2
            while f"{slug}-{n}" in taken:
                n += 1
            resolved = f"{slug}-{n}"
            logger.warning(
                "skill_slug_collision_on_migration",
                extra={"skill_name": skill.name, "slug": slug, "resolved": resolved},
            )
            slug, content = legacy_to_skill_md(
                skill.name, skill.content, skill.description, slug=resolved
            )
        taken.add(slug)
        skill.name = slug
        skill.content = content
        converted += 1
    if converted:
        await db.commit()
        logger.info("skills_frontmatter_migrated", extra={"count": converted})


def _remove(dir_fd: int, name: str) -> None:
    """Delete ``name`` under ``dir_fd`` without following it (a symlink loses only itself)."""
    with contextlib.suppress(FileNotFoundError):
        if stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            shutil.rmtree(name, dir_fd=dir_fd)  # fd-based on Linux: never leaves the tree
        else:
            os.unlink(name, dir_fd=dir_fd)


def _own_dir(parent_fd: int, name: str) -> int:
    """Open ``name`` under ``parent_fd`` as a 0755 directory this process owns.

    Anything else there (symlink, file, a directory the sandbox made) is removed first, so
    the sandbox cannot plant entries inside it. Returns an fd the caller must close.
    """
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not (stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()):
            _remove(parent_fd, name)
    except FileNotFoundError:
        pass
    with contextlib.suppress(FileExistsError):
        os.mkdir(name, 0o755, dir_fd=parent_fd)
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        if os.fstat(fd).st_uid != os.geteuid():  # raced in between the check and the open
            raise PermissionError(f"skills directory {name!r} is not owned by the backend")
        os.fchmod(fd, 0o755)  # toolbox (other uid) traverses it; mkdir honours the umask
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(dir_fd: int) -> str | None:
    # O_NONBLOCK: a planted FIFO must fail the type check, not wait for a writer.
    try:
        fd = os.open(_SKILL_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
        return f.read()


def _write_atomic(dir_fd: int, content: str) -> None:
    tmp = f".{_SKILL_FILE}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o644, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o644)  # toolbox (other uid) must read the skill
            f.write(content)
        # rename replaces whatever entry sits at SKILL.md; it never follows it.
        os.replace(tmp, _SKILL_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise
