"""Shipped templates and operator docs boot as documented (spec 007, AC11)."""

import re
import secrets
from pathlib import Path
from unittest.mock import patch

import pytest

from app.api.routes import mcp
from app.core import config
from app.core.config import Settings
from app.services import engines
from tests.test_compose_env import REPO, _backend_env, _load

BACKEND_EXAMPLE = REPO / "backend" / ".env.example"
SANDBOX_EXAMPLE = REPO / "backend" / "sandbox.env.example"
ROOT_EXAMPLE = REPO / ".env.example"
# Dummy values, not secrets.
DUMMY_BEARER = "dummy-bedrock-bearer"  # pragma: allowlist secret
DUMMY_REGION = "eu-west-3"
DUMMY_IMAGE = "registry.example/claude-toolbox:1"


def _replace_line(text: str, pattern: str, line: str) -> str:
    # Exactly one match: a template that drops or duplicates the line breaks the test.
    new, count = re.subn(pattern, line, text, flags=re.M)
    assert count == 1, f"expected one line matching {pattern!r}, got {count}"
    return new


def _set(text: str, key: str, value: str) -> str:
    return _replace_line(text, rf"^{key}=.*$", f"{key}={value}")


def _uncomment(text: str, key: str, value: str | None = None) -> str:
    match = re.search(rf"^# {key}=(.*)$", text, flags=re.M)
    assert match, f"no commented {key}= line"
    return _replace_line(text, rf"^# {key}=.*$", f"{key}={match[1] if value is None else value}")


def _root_mcp_proxy_url() -> str:
    urls = re.findall(r"^# MCP_PROXY_BASE_URL=(\S+)$", ROOT_EXAMPLE.read_text(), flags=re.M)
    assert len(urls) == 1, urls
    return urls[0]


def _root_dotenv() -> str:
    """Enable step 4: the root .env.example's MCP_PROXY_BASE_URL line, uncommented."""
    return f"MCP_PROXY_BASE_URL={_root_mcp_proxy_url()}\n"


def _boot(
    monkeypatch: pytest.MonkeyPatch,
    file: str,
    shell: dict[str, str],
    tmp_path: Path | None = None,
    dotenv_text: str | None = None,
    sandbox_env_text: str | None = None,
    root_env_text: str | None = None,
) -> Settings:
    """Render `file`, apply the backend env over the given dotenv / sandbox env copies, and run
    the real boot validation on the resulting Settings."""
    root_env = "/dev/null"
    if tmp_path is not None and root_env_text is not None:
        root_env = str(tmp_path / "root.env")
        Path(root_env).write_text(root_env_text)
    env = _backend_env(file, shell, root_env)
    dotenv = None
    if tmp_path is not None and dotenv_text is not None:
        dotenv = tmp_path / ".env"
        dotenv.write_text(dotenv_text)
    if tmp_path is not None and sandbox_env_text is not None:
        sandbox_env = tmp_path / "sandbox.env"
        sandbox_env.write_text(sandbox_env_text)
        env["SANDBOX_ENV_FILE"] = str(sandbox_env)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    s = _load(monkeypatch, env, dotenv)
    with (
        patch.object(config, "get_settings", return_value=s),
        patch.object(engines, "get_settings", return_value=s),
    ):
        config.validate_settings()
    return s


def _enabled_dotenv(*, broker: bool, with_backend_creds: bool) -> str:
    """backend/.env.example with its documented enable steps applied."""
    text = _set(BACKEND_EXAMPLE.read_text(), "SANDBOX_TOOLBOX_IMAGE", DUMMY_IMAGE)
    text = _set(text, "SANDBOX_ENABLED", "true")
    text = _uncomment(text, "LLM_BROKER_ENABLED", "true" if broker else "false")
    if with_backend_creds:
        text = _uncomment(text, "AWS_BEARER_TOKEN_BEDROCK", DUMMY_BEARER)
        text = _uncomment(text, "AWS_REGION", DUMMY_REGION)
    return text


def test_sandbox_env_example_has_no_model_credential(tmp_path: Path) -> None:
    """007-AC11: the shipped sandbox env template boots with the broker on (the default)."""
    copy = tmp_path / "sandbox.env"
    copy.write_text(SANDBOX_EXAMPLE.read_text())
    config.validate_sandbox_env_file(str(copy), broker_on=True)
    # Not a credential, so the validator allows it; the rollback alone restores it.
    assert not re.search(r"^\s*CLAUDE_CODE_USE_BEDROCK\b", copy.read_text(), flags=re.M)


# Ordered fragments of the numbered steps; the boot cells replay them.
ENABLE_STEPS = [
    "1. set SANDBOX_TOOLBOX_IMAGE",
    "`make sandbox-pull`",
    "2. `cp backend/sandbox.env.example backend/sandbox.env`",
    "3. set SANDBOX_ENABLED=true",
    "4. uncomment MCP_PROXY_BASE_URL in the root .env",
    "5. uncomment the LLM auth broker block",
    "LLM_BROKER_ENABLED=false",
    "6. `docker compose up -d --force-recreate backend`",
]


def test_enable_sequence_is_documented() -> None:
    """007-AC11: the steps the boot cells apply are the ones backend/.env.example names."""
    text = BACKEND_EXAMPLE.read_text()
    position = 0
    for step in ENABLE_STEPS:
        found = text.find(step, position)
        assert found >= 0, f"enable step missing or out of order: {step!r}"
        position = found + len(step)
    assert _root_mcp_proxy_url() == "http://host.docker.internal:8000"
    assert "MCP_OAUTH_REDIRECT_BASE=" not in ROOT_EXAMPLE.read_text()
    assert re.search(r"^# MCP_OAUTH_REDIRECT_BASE=\S+$", text, flags=re.M)


@pytest.mark.e2e
def test_shipped_default_boots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """007-AC11 cell 1: templates as shipped boot with the sandbox off."""
    s = _boot(
        monkeypatch,
        "docker-compose.yml",
        {},
        tmp_path,
        BACKEND_EXAMPLE.read_text(),
        sandbox_env_text=SANDBOX_EXAMPLE.read_text(),
    )
    assert s.sandbox_enabled is False
    assert s.llm_broker_enabled is True  # code default, inert with the sandbox off
    assert s.mcp_proxy_base_url == ""


@pytest.mark.e2e
def test_enable_sequence_broker_on_boots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """007-AC11 cell 2: enable steps applied, broker block uncommented, sandbox.env as shipped."""
    s = _boot(
        monkeypatch,
        "docker-compose.yml",
        {},
        tmp_path,
        _enabled_dotenv(broker=True, with_backend_creds=True),
        sandbox_env_text=SANDBOX_EXAMPLE.read_text(),
        root_env_text=_root_dotenv(),
    )
    assert (s.sandbox_enabled, s.llm_broker_enabled) == (True, True)
    assert s.sandbox_toolbox_image == DUMMY_IMAGE
    assert s.mcp_proxy_base_url == "http://host.docker.internal:8000"
    assert (s.aws_bearer_token_bedrock, s.aws_region) == (DUMMY_BEARER, DUMMY_REGION)
    assert s.sandbox_env_file == str(tmp_path / "sandbox.env")


@pytest.mark.e2e
def test_enable_sequence_broker_off_boots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """007-AC11 cell 3: same with LLM_BROKER_ENABLED=false and the sandbox.env rollback lines
    restored."""
    sandbox_env = _uncomment(SANDBOX_EXAMPLE.read_text(), "CLAUDE_CODE_USE_BEDROCK")
    sandbox_env = _uncomment(sandbox_env, "AWS_BEARER_TOKEN_BEDROCK", DUMMY_BEARER)
    s = _boot(
        monkeypatch,
        "docker-compose.yml",
        {},
        tmp_path,
        _enabled_dotenv(broker=False, with_backend_creds=False),
        sandbox_env_text=sandbox_env,
        root_env_text=_root_dotenv(),
    )
    assert (s.sandbox_enabled, s.llm_broker_enabled) == (True, False)
    assert s.aws_bearer_token_bedrock is None  # broker off: the bearer rides sandbox.env
    assert s.mcp_proxy_base_url == "http://host.docker.internal:8000"


def _quickstart_prod_exports() -> dict[str, str]:
    text = (REPO / "QUICKSTART.md").read_text()
    section = text.split("\n## Production\n", 1)[1].split("\n## ", 1)[0]
    exports = dict(re.findall(r"^export (\w+)=(\$\([^)]*\)|\S+)", section, flags=re.M))
    assert exports.get("SECRET_KEY") == "$(openssl rand -hex 32)"
    exports["SECRET_KEY"] = secrets.token_hex(32)
    assert "](./docs/AUTHENTICATION.md#oidc-enabling-sso)" in section
    assert "### OIDC (enabling SSO)" in (REPO / "docs" / "AUTHENTICATION.md").read_text()
    return exports


@pytest.mark.e2e
def test_quickstart_production_prerequisites_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """007-AC11: the QUICKSTART production prerequisites plus docker-compose.prod.yml boot."""
    shell = _quickstart_prod_exports()
    assert set(shell) == {
        "SECRET_KEY",
        "OIDC_ENABLED",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "KUBECONFIG_DIR",
    }
    s = _boot(monkeypatch, "docker-compose.prod.yml", shell)
    assert (s.app_env, s.oidc_enabled) == ("production", True)
    assert (s.sandbox_enabled, s.llm_broker_enabled) == (False, False)


@pytest.mark.parametrize("redirect_base", [None, "https://callback.example"])
def test_oauth_callback_ignores_mcp_proxy_host(redirect_base: str | None) -> None:
    """007-AC11: the OAuth2 MCP callback is MCP_OAUTH_REDIRECT_BASE or FRONTEND_URL, never the
    MCP proxy host."""
    s = Settings(
        _env_file=None,
        frontend_url="https://app.example",
        mcp_oauth_redirect_base=redirect_base,
        mcp_proxy_base_url="http://inkwest-backend.internal:8000",
    )
    with patch.object(mcp, "get_settings", return_value=s):
        uri = mcp._redirect_uri()
    assert uri == f"{redirect_base or 'https://app.example'}/api/mcp/oauth/callback"


@pytest.mark.parametrize(
    "command", ["$(openssl rand -hex 32)", "`openssl rand -hex 32`", "x$(openssl rand -hex 32)"]
)
def test_production_refuses_unexpanded_secret_key(command: str) -> None:
    """007-AC3: a SECRET_KEY still holding a shell command (a .env does not run it) fails a
    production boot, and the error names the setting, not the value."""
    s = Settings(_env_file=None, app_env="production", oidc_enabled=True, secret_key=command)
    with patch.object(config, "get_settings", return_value=s):
        with pytest.raises(ValueError, match="SECRET_KEY") as exc:
            config.validate_settings()
    assert "openssl" not in str(exc.value)


@pytest.mark.e2e
@pytest.mark.parametrize("command", ["$(openssl rand -hex 32)", "`openssl rand -hex 32`"])
def test_production_refuses_rendered_dotenv_secret_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    """007-AC3: the QUICKSTART export copied verbatim into a root .env reaches the backend as
    the literal command through docker-compose.prod.yml and fails boot."""
    root_env = tmp_path / ".env"
    exports = _quickstart_prod_exports() | {"SECRET_KEY": command}
    root_env.write_text("".join(f"{k}={v}\n" for k, v in exports.items()))
    env = _backend_env("docker-compose.prod.yml", {}, str(root_env))
    assert "openssl rand -hex 32" in env["SECRET_KEY"]
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    s = _load(monkeypatch, env)
    with (
        patch.object(config, "get_settings", return_value=s),
        patch.object(engines, "get_settings", return_value=s),
        pytest.raises(ValueError, match="SECRET_KEY holds an unexpanded shell command"),
    ):
        config.validate_settings()
