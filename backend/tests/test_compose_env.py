"""Compose env forwarding vs Settings precedence (spec 007, AC10)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core.config import Settings

REPO = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ["docker-compose.yml", "docker-compose.prod.yml"]
PROD_REQUIRED = {
    "POSTGRES_USER": "u",
    "POSTGRES_PASSWORD": "p",
    "SECRET_KEY": "s",
    "KUBECONFIG_DIR": "/kubeconfigs",
}

# Dummy values, not secrets.
DOTENV_DB_URL = "postgresql+asyncpg://dotenv:dotenv@dotenv:5432/dotenv"  # pragma: allowlist secret
COMPOSE_DB_URL = "postgresql+asyncpg://inkwest:inkwest@db:5432/inkwest"  # pragma: allowlist secret
SHELL_API_KEY = "sk-shell"  # pragma: allowlist secret


def _settings_env_names() -> set[str]:
    names = set()
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias or field.alias
        assert alias is None or isinstance(alias, str), f"{name}: extend this helper for {alias!r}"
        names.add((alias or name).upper())
    return names


ENV_NAMES = _settings_env_names()


def _compose_config(
    file: str, shell: dict[str, str], env_file: str = "/dev/null"
) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None or (
        subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0
    ):
        (pytest.fail if os.environ.get("CI") else pytest.skip)("docker compose unavailable")
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME") or k.startswith("DOCKER_")}
    env.update(shell)
    return subprocess.run(
        ["docker", "compose", "--env-file", env_file, "-f", str(REPO / file)]
        + ["config", "--format", "json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _backend_env(file: str, shell: dict[str, str], env_file: str = "/dev/null") -> dict[str, str]:
    proc = _compose_config(file, shell, env_file)
    assert proc.returncode == 0, proc.stderr
    environ = json.loads(proc.stdout)["services"]["backend"]["environment"]
    # A bare entry with no value renders as null: the container never sees the key.
    return {k: v for k, v in environ.items() if v is not None}


def _load(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], dotenv: Path | None = None
) -> Settings:
    for key in list(os.environ):
        if key.upper() in ENV_NAMES:
            monkeypatch.delenv(key)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=dotenv)


def _assert_no_empty_settings_key(env: dict[str, str]) -> None:
    empty = sorted(k for k, v in env.items() if k.upper() in ENV_NAMES and v == "")
    assert not empty, f"Settings keys rendered as empty strings: {empty}"


@pytest.mark.parametrize("file", COMPOSE_FILES)
def test_no_empty_compose_default_for_settings_keys(file: str) -> None:
    """007-AC10: a Settings key is forwarded bare (`- VAR`), never as `${VAR:-}`, so an unset
    value does not shadow backend/.env or break typed parsing with ""."""
    text = (REPO / file).read_text()
    bad = sorted({v for v in re.findall(r"\$\{(\w+):?-\}", text) if v.upper() in ENV_NAMES})
    assert not bad, f"{file}: use the bare form for {bad}"


@pytest.mark.e2e
@pytest.mark.parametrize("file", COMPOSE_FILES)
def test_mcp_oauth_redirect_base_not_forwarded(file: str) -> None:
    """007-AC10: neither compose file forwards MCP_OAUTH_REDIRECT_BASE, even set in the shell."""
    shell = {"MCP_OAUTH_REDIRECT_BASE": "https://shell.example"}
    if file == "docker-compose.prod.yml":
        shell |= PROD_REQUIRED
    assert "MCP_OAUTH_REDIRECT_BASE" not in _backend_env(file, shell)


@pytest.mark.e2e
def test_dev_compose_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """007-AC10: docker-compose.yml renders each precedence kind as documented: `=` beats
    backend/.env, a non-empty default stays, a bare entry takes the shell value or falls through
    to backend/.env like an unlisted key; the broker host + toggle are forwarded bare."""
    shell = {
        "MCP_PROXY_BASE_URL": "http://shell-mcp:8000",
        "LLM_BROKER_BASE_URL": "http://shell-llm:8000",
        "LLM_BROKER_ENABLED": "false",
    }
    env = _backend_env("docker-compose.yml", shell)
    _assert_no_empty_settings_key(env)
    assert {k: env.get(k) for k in shell} == shell

    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"DATABASE_URL={DOTENV_DB_URL}\n"
        "MCP_PROXY_BASE_URL=http://dotenv-mcp:8000\n"
        "AWS_REGION=eu-dotenv-1\n"
        "SANDBOX_TOOLBOX_IMAGE=dotenv/toolbox:1\n"
    )
    s = _load(monkeypatch, env, dotenv)
    assert s.database_url == COMPOSE_DB_URL  # `=` entry
    assert s.claude_cli_timeout == 120  # retained non-empty default
    assert s.mcp_proxy_base_url == "http://shell-mcp:8000"  # bare, shell set
    assert s.llm_broker_enabled is False  # bare, shell set
    assert s.aws_region == "eu-dotenv-1"  # bare, shell unset -> dotenv
    assert s.sandbox_toolbox_image == "dotenv/toolbox:1"  # unlisted -> dotenv


@pytest.mark.e2e
def test_prod_compose_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    """007-AC10: docker-compose.prod.yml loads Settings without a ValidationError, pins the
    sandbox and broker off whatever the shell says, and requires KUBECONFIG_DIR."""
    shell = PROD_REQUIRED | {
        "SANDBOX_ENABLED": "true",
        "LLM_BROKER_ENABLED": "true",
        "ANTHROPIC_API_KEY": SHELL_API_KEY,
    }
    env = _backend_env("docker-compose.prod.yml", shell)
    _assert_no_empty_settings_key(env)

    s = _load(monkeypatch, env)
    assert s.sandbox_enabled is False
    assert s.llm_broker_enabled is False
    assert s.app_env == "production"  # `=` entry
    assert s.kubectl_timeout == 30  # retained non-empty default
    assert s.anthropic_api_key == SHELL_API_KEY  # bare, shell set
    assert s.claude_cli_timeout == 120  # bare, shell unset -> code default, not ""

    missing = {k: v for k, v in PROD_REQUIRED.items() if k != "KUBECONFIG_DIR"}
    proc = _compose_config("docker-compose.prod.yml", missing)
    assert proc.returncode != 0
    assert "KUBECONFIG_DIR must be set" in proc.stderr
