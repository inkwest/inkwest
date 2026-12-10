"""Unit tests for system-prompt resolution/seed helpers."""

import os
import re
import stat
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.prompts import (
    _LEGACY_SEEDED_PROMPTS,
    SYSTEM_PROMPT,
    ensure_default_system_prompt,
    get_system_prompt,
    resolve_session_system_prompt,
)


def test_base_prompt_is_connector_agnostic() -> None:
    # the default prompt must not frame Inkwest as Kubernetes-only and
    # must surface the other connectors generically.
    assert "investigation assistant" in SYSTEM_PROMPT.lower()
    assert "specialized in debugging kubernetes" not in SYSTEM_PROMPT.lower()
    for connector in ("Kubernetes", "AWS", "GitLab", "Coralogix"):
        assert connector in SYSTEM_PROMPT
    # kubectl read-only safety constraints are preserved.
    assert "read-only" in SYSTEM_PROMPT.lower()
    assert "kubectl" in SYSTEM_PROMPT
    # Runtime context tokens still present for get_system_prompt() replacement.
    assert "{cluster_name}" in SYSTEM_PROMPT
    assert "{namespaces}" in SYSTEM_PROMPT


def test_current_prompt_not_treated_as_legacy() -> None:
    # Guard the migration contract: the live SYSTEM_PROMPT must never appear in the
    # legacy set, otherwise ensure_default_system_prompt would consider an already
    # up-to-date Default "refreshable" — and, more importantly, this catches a future
    # edit to SYSTEM_PROMPT that forgot to append the previous body to the set
    # (which would silently strand unmodified Defaults on the old wording).
    assert SYSTEM_PROMPT not in _LEGACY_SEEDED_PROMPTS


def test_get_system_prompt_fills_context_from_base() -> None:
    base = "You are a bot for {cluster_name}, namespaces {namespaces}."
    out = get_system_prompt("prod", ["default", "kube-system"], base_prompt=base)
    assert "prod" in out
    assert "default, kube-system" in out


def test_get_system_prompt_custom_with_stray_braces_does_not_raise() -> None:
    # Admin free-text may contain JSON-like braces; literal replacement must not
    # treat them as format fields.
    base = 'Reply as JSON {"k": "v"} for cluster {cluster_name}.'
    out = get_system_prompt("c1", None, base_prompt=base)
    assert '{"k": "v"}' in out
    assert "c1" in out


def test_get_system_prompt_falls_back_to_hardcoded() -> None:
    out = get_system_prompt("c1", None, base_prompt=None)
    assert "Inkwest" in out  # from the hardcoded SYSTEM_PROMPT
    assert SYSTEM_PROMPT.split("\n", 1)[0].split("{")[0][:20] in out


def _artifacts_settings(extensions: str, *, sandbox: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        sandbox_enabled=sandbox,
        system_prompt_extra="",
        artifact_allowed_extensions=extensions,
        artifact_max_per_turn=7,
        artifact_max_bytes=3 * 1024 * 1024,
        artifact_max_bytes_per_session=50 * 1024 * 1024,
    )


def _prompt(settings: SimpleNamespace) -> str:
    with (
        patch("app.core.config.get_settings", return_value=settings),
        patch("app.services.artifacts.get_settings", return_value=settings),
    ):
        return get_system_prompt("c1", None, base_prompt="base")


@pytest.mark.parametrize("sandbox", [True, False])
def test_artifacts_section_follows_the_sandbox(sandbox: bool) -> None:
    """008-AC13: the artifacts line only with a sandbox, its limits from the settings."""
    # Case, dots and an extension capture would refuse anyway (no content type).
    out = _prompt(_artifacts_settings("CSV, .Html,exe", sandbox=sandbox))
    if not sandbox:
        assert out == "base"
        return
    assert "directly in `/workdir/artifacts/` (no subdirectory)" in out
    assert "ASCII letters (no accents)" in out
    assert "lowercase extension, one of: csv, html.\n" in out
    assert "At most 7 files per turn, 3 MiB each, 50 MiB in total per conversation" in out
    assert "self-contained" in out


def test_no_artifacts_section_when_nothing_is_capturable() -> None:
    assert _prompt(_artifacts_settings("exe")) == "base"


def _skip_reason(name: str, settings: SimpleNamespace) -> str | None:
    from app.services.artifacts import _skip_reason as reason
    from app.services.artifacts import allowed_extensions

    st = os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 10, 0, 0, 0))
    with patch("app.services.artifacts.get_settings", return_value=settings):
        allowed = allowed_extensions()
    return reason(name, st, allowed, 1024)


@pytest.mark.parametrize("extensions", ["csv,html", "csv,png", "yaml"])
def test_artifacts_prompt_examples_pass_the_capture(extensions: str) -> None:
    """The name rule the prompt states is the one capture enforces: its examples are kept,
    whatever the allowlist; the HTML rule only shows when HTML can be captured."""
    settings = _artifacts_settings(extensions)
    out = _prompt(settings)
    examples = re.findall(r"`([A-Za-z0-9_-][A-Za-z0-9._-]*\.[a-z]+)`", out)
    assert examples
    assert {name: _skip_reason(name, settings) for name in examples} == dict.fromkeys(examples)
    assert ("self-contained" in out) is ("html" in extensions)


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("report-.html", "unsafe_name"),
        ("-a.csv", "unsafe_name"),
        ("a..csv", "unsafe_name"),
        (".x.html", "dotfile"),
        ("a b.csv", "unsafe_name"),
        ("synthèse.html", "unsafe_name"),
        ("report.HTML", "extension_case"),
    ],
)
def test_artifacts_prompt_rule_matches_refused_names(name: str, reason: str) -> None:
    """Names the stated rule excludes (edge `-`/`.`, dotfile, space, accent, uppercase ext)."""
    assert _skip_reason(name, _artifacts_settings("csv,html")) == reason


@pytest.mark.asyncio
async def test_resolve_prefers_custom() -> None:
    session = MagicMock()
    session.system_prompt_custom = "be terse"
    session.system_prompt_id = uuid.uuid4()
    db = MagicMock()
    db.get = AsyncMock(return_value=session)

    assert await resolve_session_system_prompt(db, uuid.uuid4()) == "be terse"


@pytest.mark.asyncio
async def test_resolve_uses_selected_prompt() -> None:
    session = MagicMock()
    session.system_prompt_custom = None
    session.system_prompt_id = uuid.uuid4()
    selected = MagicMock()
    selected.is_active = True
    selected.content = "selected body"
    db = MagicMock()
    db.get = AsyncMock(side_effect=[session, selected])

    assert await resolve_session_system_prompt(db, uuid.uuid4()) == "selected body"


@pytest.mark.asyncio
async def test_resolve_falls_back_to_default() -> None:
    session = MagicMock()
    session.system_prompt_custom = None
    session.system_prompt_id = None
    default = MagicMock()
    default.content = "default body"
    db = MagicMock()
    db.get = AsyncMock(return_value=session)
    db.scalar = AsyncMock(return_value=default)

    assert await resolve_session_system_prompt(db, uuid.uuid4()) == "default body"


@pytest.mark.asyncio
async def test_resolve_returns_none_when_nothing_found() -> None:
    db = MagicMock()
    db.get = AsyncMock(return_value=None)
    db.scalar = AsyncMock(return_value=None)

    assert await resolve_session_system_prompt(db, uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_ensure_default_seeds_when_empty() -> None:
    db = MagicMock()
    db.scalar = AsyncMock(return_value=0)
    db.add = MagicMock()
    db.commit = AsyncMock()

    await ensure_default_system_prompt(db)

    db.add.assert_called_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_default_no_insert_when_rows_exist() -> None:
    # Non-empty table: never inserts a second Default row.
    existing = MagicMock()
    existing.content = SYSTEM_PROMPT  # already current → nothing to refresh
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[1, existing])
    db.add = MagicMock()
    db.commit = AsyncMock()

    await ensure_default_system_prompt(db)

    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_default_reseeds_unmodified_legacy_default() -> None:
    # Reframe migration: an unmodified, previously-seeded Default gets its body
    # refreshed in place to the new connector-agnostic prompt.
    legacy = next(iter(_LEGACY_SEEDED_PROMPTS))
    row = MagicMock()
    row.content = legacy
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[1, row])
    db.add = MagicMock()
    db.commit = AsyncMock()

    await ensure_default_system_prompt(db)

    assert row.content == SYSTEM_PROMPT
    db.add.assert_not_called()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_default_does_not_clobber_admin_edited_default() -> None:
    # An admin-edited Default body must survive: not in the legacy set → untouched.
    row = MagicMock()
    row.content = "Admin-customised prompt body that must not be overwritten."
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[1, row])
    db.add = MagicMock()
    db.commit = AsyncMock()

    await ensure_default_system_prompt(db)

    assert row.content == "Admin-customised prompt body that must not be overwritten."
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_default_handles_missing_default_row() -> None:
    # Rows exist but none named "Default" (admin renamed it): leave everything be.
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[2, None])
    db.add = MagicMock()
    db.commit = AsyncMock()

    await ensure_default_system_prompt(db)

    db.add.assert_not_called()
    db.commit.assert_not_called()
