"""Boot refusals for the sandbox and LLM broker posture (spec 007, Phase 1).

Every test builds a real ``Settings`` and runs the real ``validate_settings`` on it.
"""

import os
import re
import traceback
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core import config as config_mod
from app.core.config import Settings
from app.services import engines

_REPO = Path(__file__).resolve().parents[2]

_VALID: dict[str, Any] = {
    "agentic_engines": "claude-cli",
    "app_env": "development",
    "oidc_enabled": False,
    "connectors_enabled": False,
    "sandbox_enabled": True,
    "llm_broker_enabled": True,
    "sandbox_toolbox_image": "toolbox:test",
    "sandbox_squid_image": "squid:test",
    "sandbox_squid_conf": "./sandbox/squid.conf",
    "sandbox_squid_confd": "./sandbox/conf.d",
    "sandbox_squid_errors": "./sandbox/errors",
    "sandbox_env_file": "",
    "aws_bearer_token_bedrock": "tok",
    "aws_region": "eu-west-1",
    "mcp_proxy_base_url": "http://host.docker.internal:8000",
    "llm_broker_base_url": "",
}


def _settings(**over: Any) -> Settings:
    return Settings(_env_file=None, **{**_VALID, **over})


def _validate(settings: Settings) -> None:
    with (
        patch.object(config_mod, "get_settings", return_value=settings),
        patch.object(engines, "get_settings", return_value=settings),
    ):
        config_mod.validate_settings()


def _refusal(settings: Settings) -> tuple[str, str]:
    """(message, formatted traceback) of the boot refusal."""
    with pytest.raises(ValueError) as info:
        _validate(settings)
    return str(info.value), "".join(traceback.format_exception(info.value))


def test_valid_baseline_boots():
    _validate(_settings())


# --- 007-AC2: defaults, strip-at-load, required settings ---------------------------------


def test_sandbox_and_broker_load_true_when_absent(monkeypatch):
    """007-AC2: absent from env and env file, both flags load as true."""
    monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
    monkeypatch.delenv("LLM_BROKER_ENABLED", raising=False)
    loaded = Settings(_env_file=None)
    assert loaded.sandbox_enabled is True
    assert loaded.llm_broker_enabled is True


_STRIPPED = [
    "SANDBOX_TOOLBOX_IMAGE",
    "SANDBOX_SQUID_IMAGE",
    "SANDBOX_SQUID_CONF",
    "SANDBOX_SQUID_CONFD",
    "SANDBOX_SQUID_ERRORS",
    "SANDBOX_ENV_FILE",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_REGION",
    "LLM_BROKER_BASE_URL",
    "MCP_PROXY_BASE_URL",
]


@pytest.mark.parametrize("env_name", _STRIPPED)
def test_settings_strip_at_load(monkeypatch, env_name):
    """007-AC2: padded values load stripped, whitespace-only loads as empty, never raising."""
    monkeypatch.setenv(env_name, " \t value-x \n")
    assert getattr(Settings(_env_file=None), env_name.lower()) == "value-x"
    monkeypatch.setenv(env_name, " \t\n ")
    assert getattr(Settings(_env_file=None), env_name.lower()) == ""


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("sandbox_toolbox_image", "SANDBOX_TOOLBOX_IMAGE"),
        ("sandbox_squid_image", "SANDBOX_SQUID_IMAGE"),
        ("sandbox_squid_conf", "SANDBOX_SQUID_CONF"),
        ("sandbox_squid_confd", "SANDBOX_SQUID_CONFD"),
        ("sandbox_squid_errors", "SANDBOX_SQUID_ERRORS"),
        ("aws_bearer_token_bedrock", "AWS_BEARER_TOKEN_BEDROCK"),
        ("aws_region", "AWS_REGION"),
        ("mcp_proxy_base_url", "LLM_BROKER_BASE_URL or MCP_PROXY_BASE_URL"),
    ],
)
@pytest.mark.parametrize("unset", ["", "   "], ids=["empty", "whitespace"])
def test_each_required_setting_alone_fails_boot(field, name, unset):
    """007-AC2: each required input unset (or whitespace-only) alone fails, naming it."""
    message, _ = _refusal(_settings(**{field: unset}))
    assert message.startswith(name)


def test_missing_settings_all_named():
    """007-AC2: the error lists every missing sandbox setting."""
    message, _ = _refusal(_settings(sandbox_squid_image="", sandbox_squid_errors=" "))
    assert message.startswith("SANDBOX_SQUID_IMAGE, SANDBOX_SQUID_ERRORS required")


def test_opt_out_offered_only_with_claude_cli():
    """007-AC2: SANDBOX_ENABLED=false is suggested only when claude-cli is enabled."""
    with_cli, _ = _refusal(_settings(sandbox_toolbox_image=""))
    assert "SANDBOX_ENABLED=false with AGENTIC_ENGINES=claude-cli" in with_cli
    without_cli, _ = _refusal(_settings(sandbox_toolbox_image="", agentic_engines="opencode"))
    assert "SANDBOX_ENABLED=false" not in without_cli


@pytest.mark.parametrize("agents", ["inkwest-agent", "opencode", "inkwest-agent,opencode"])
def test_sandbox_off_without_claude_cli_fails_boot(agents):
    """007-AC2: agent engines need the sandbox; off with no claude-cli refuses to boot."""
    message, _ = _refusal(_settings(sandbox_enabled=False, agentic_engines=agents))
    assert "needs 'claude-cli' in AGENTIC_ENGINES" in message


def test_inkwest_agent_needs_region_with_broker_off():
    """007-AC2: inkwest-agent still needs AWS_REGION with the broker off."""
    message, _ = _refusal(
        _settings(
            llm_broker_enabled=False, aws_region="  ", agentic_engines="claude-cli,inkwest-agent"
        )
    )
    assert message.startswith("AWS_REGION is required when the 'inkwest-agent'")


async def test_suggested_cli_only_opt_out_boots_and_routes_claude_to_cli():
    """007-AC2: applying the suggested opt-out to a refused config boots and runs a Claude
    turn on claude-cli."""
    from app.services import ai_client

    refused = {**_VALID, "sandbox_toolbox_image": "", "agentic_engines": "claude-cli,opencode"}
    _refusal(Settings(_env_file=None, **refused))
    opted_out = Settings(
        _env_file=None, **{**refused, "sandbox_enabled": False, "agentic_engines": "claude-cli"}
    )
    _validate(opted_out)

    seen: dict[str, Any] = {}

    async def fake_cli(db, session_id, **kwargs):
        seen["engine"] = kwargs.get("engine")
        return
        yield

    with (
        patch.object(ai_client, "get_settings", return_value=opted_out),
        patch.object(engines, "get_settings", return_value=opted_out),
        patch.object(
            ai_client, "resolve_session_model", AsyncMock(return_value="anthropic.claude-x")
        ),
        patch.object(ai_client, "resolve_session_engine", AsyncMock(return_value=None)),
        patch.object(ai_client, "default_model", return_value="other"),
        patch("app.services.model_registry.get_entry", return_value=None),
        patch("app.services.orchestrator_cli.orchestrate_chat_cli", fake_cli),
    ):
        async for _ in ai_client.get_orchestrator()(db=AsyncMock(), session_id="s"):
            pass
    assert seen == {"engine": "claude-cli"}


# --- 007-AC3: SECRET_KEY placeholders --------------------------------------------------


def _shipped_placeholders() -> dict[str, str]:
    env_example = (_REPO / ".env.example").read_text()
    compose = (_REPO / "docker-compose.yml").read_text()
    env_match = re.search(r"^SECRET_KEY=(.*)$", env_example, re.M)
    compose_match = re.search(r"SECRET_KEY=\$\{SECRET_KEY:-([^}]*)\}", compose)
    assert env_match and compose_match
    return {
        "code-default": Settings.model_fields["secret_key"].default,
        "env-example": env_match.group(1),
        "compose-default": compose_match.group(1),
    }


@pytest.mark.parametrize("source", ["code-default", "env-example", "compose-default"])
@pytest.mark.parametrize("pad", ["", "  "], ids=["exact", "padded"])
def test_shipped_secret_key_placeholder_refused_in_production(source, pad):
    """007-AC3: each shipped placeholder, read from its file, fails a production boot."""
    key = pad + _shipped_placeholders()[source] + pad
    message, _ = _refusal(_settings(app_env="production", oidc_enabled=True, secret_key=key))
    assert message.startswith("SECRET_KEY must be changed")


def test_valid_production_key_and_dev_placeholder_boot():
    """007-AC3: a real production key boots; development keeps its placeholder."""
    _validate(_settings(app_env="production", oidc_enabled=True, secret_key=os.urandom(32).hex()))
    for placeholder in _shipped_placeholders().values():
        _validate(_settings(secret_key=placeholder))


# --- 007-AC4: broker / MCP proxy URL validation ----------------------------------------

_BAD_URLS = [
    "ftp://inkwest.example.com",
    "inkwest.example.com:8000",
    "http://user:pw@inkwest.example.com",  # pragma: allowlist secret
    "http://inkwest.example.com:",
    "http://inkwest.example.com:0",
    "http://inkwest.example.com:65536",
    "http://inkwest.example.com:80a",
    "https://inkwest.example.com/?",
    "https://inkwest.example.com/#",
    "https://inkwest.example.com/x?a=1",
    "https://inkwest.example.com/x#frag",
    "https://inkwest example.com",
    "https://inkwest.example.com/a b",
    "https://inkwest.example.com/\x00",
    "https://inkwest.example.com/\x7f",
    "http://a..b",
    "http://-a",
    "http://a-",
    "http://a_b",
    "http://10.0.0.256",
    "http://1.2.3",
    "http://example.123",
    "http://" + "a" * 64 + ".com",
    "http://" + ("a" * 60 + ".") * 5 + "com",
    "http://",
    "http://[::1",
    "http://[not-ip]:8000",
    "http://[2001:db8::1]x",
    "http://::1",
    "http://0x7f000001",
    "http://0x7f.1:8000",
    "http://0x7f.0x1:8000",
    "http://0xA9FEA9FE",
    "http://017700000001",
    "http://0177.0.0.1",
    "http://127.1",
    "http://2130706433",
    "http://localhost",
    "http://localhost:8000",
    "http://api.localhost:8000",
    "http://LOCALHOST",
    "http://127.0.0.1:8000",
    "http://127.9.9.9",
    "http://[::1]:8000",
    "http://[::ffff:127.0.0.1]",
    "http://0.0.0.0:8000",
    "http://[::]",
    "http://host.docker.internal:8000/api",
]


@pytest.mark.parametrize("setting", ["llm_broker_base_url", "mcp_proxy_base_url"])
@pytest.mark.parametrize("url", _BAD_URLS)
def test_bad_base_url_fails_boot_without_quoting_it(setting, url):
    """007-AC4: every malformed or loopback URL fails boot, and neither the error nor its
    traceback contains the configured value."""
    message, formatted = _refusal(_settings(**{setting: url}))
    assert message.startswith(setting.upper())
    assert url not in formatted
    assert "During handling" not in formatted and "direct cause" not in formatted


@pytest.mark.parametrize("broker", [True, False], ids=["broker-on", "broker-off"])
@pytest.mark.parametrize(
    "url",
    [
        "http://a..b",
        "http://a_b",
        "https://h/?",
        "http://h:",
        "http://0x7f000001",
        "http://0xa.0x1",
    ],
)
def test_malformed_url_fails_with_sandbox_off_too(url, broker):
    """007-AC4: shape errors fail boot whatever the flags."""
    message, _ = _refusal(
        _settings(sandbox_enabled=False, llm_broker_enabled=broker, mcp_proxy_base_url=url)
    )
    assert message.startswith("MCP_PROXY_BASE_URL")


def test_loopback_and_http_path_allowed_with_sandbox_off():
    """007-AC4: the loopback and http-path rules apply only with the sandbox on."""
    _validate(_settings(sandbox_enabled=False, mcp_proxy_base_url="http://localhost:8000/x"))
    _validate(_settings(sandbox_enabled=False, mcp_proxy_base_url="http://127.0.0.1:8000"))


@pytest.mark.parametrize(
    "url",
    [
        "http://host.docker.internal:8000",
        "http://inkwest-backend.internal:8000/",
        "HTTP://Inkwest.Example.COM",
        "https://inkwest.example.com/base/path",
        "https://inkwest.example.com:443",
        "http://10.0.0.5:8000",
        "http://[2001:db8::1]:8000",
        "http://a-b.c1.example",
        "http://" + "a" * 63 + ".com",
    ],
)
def test_good_base_url_boots(url):
    """007-AC4: well-formed hosts pass, broker and MCP setting alike."""
    _validate(_settings(llm_broker_base_url=url, mcp_proxy_base_url=url))


def test_padded_url_is_stripped_then_accepted(monkeypatch):
    """007-AC4: LLM_BROKER_BASE_URL / MCP_PROXY_BASE_URL are stripped at load."""
    monkeypatch.setenv("MCP_PROXY_BASE_URL", "  http://host.docker.internal:8000 \n")
    monkeypatch.setenv("LLM_BROKER_BASE_URL", "\thttp://inkwest-backend.internal:8000 ")
    loaded = Settings(_env_file=None, **{k: v for k, v in _VALID.items() if "base_url" not in k})
    _validate(loaded)
    assert loaded.mcp_proxy_base_url == "http://host.docker.internal:8000"


@pytest.mark.parametrize("sentinel", ["host.docker.internal", "inkwest-backend.internal"])
def test_sentinels_and_external_mcp_pass_through_consumers(monkeypatch, sentinel):
    """007-AC4: each sandbox._SELF_HOST_SENTINELS host, and an external https MCP URL next to
    an in-pod broker URL, boot and reach llm_broker.broker_base_url and the MCP builder."""
    from app.services import llm_broker, mcp_catalog, mcp_config, sandbox

    assert sentinel in sandbox._SELF_HOST_SENTINELS
    catalog = {"cx": {"type": "http", "url": "https://cx.example/mcp"}}
    monkeypatch.setattr(mcp_config, "get_mcp_catalog", lambda: catalog)
    monkeypatch.setattr(mcp_catalog, "get_mcp_catalog", lambda: catalog)
    user, sid = uuid.uuid4(), str(uuid.uuid4())

    def mcp_url(base: str) -> str:
        servers = mcp_config.build_session_static_servers(
            ["cx"], base=base, user_id=user, session_id=sid, existing={}
        )
        return servers["cx"]["url"]

    in_pod = f"http://{sentinel}:8000"
    for broker_url, mcp_base in ((in_pod, "https://inkwest.example.com/app"), ("", in_pod)):
        settings = _settings(llm_broker_base_url=broker_url, mcp_proxy_base_url=mcp_base)
        _validate(settings)
        with patch.object(llm_broker, "get_settings", return_value=settings):
            assert llm_broker.broker_base_url() == f"{in_pod}/api/llm-proxy"
        assert mcp_url(settings.mcp_proxy_base_url) == f"{mcp_base}/api/mcp-proxy/cx/"
    assert sandbox._SELF_HOST_SENTINELS == {"host.docker.internal", "inkwest-backend.internal"}


# --- 007-AC6: model credentials in SANDBOX_ENV_FILE ------------------------------------

# Declared here on purpose: a key dropped from the app's set must turn this test red.
_MODEL_CREDENTIALS = [
    "AWS_BEARER_TOKEN_BEDROCK",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
]
_MARKER = "s3cr3t-marker-7f2c"  # pragma: allowlist secret


def test_credential_set_matches_spec():
    """007-AC6: the app refuses exactly the six model credentials."""
    assert config_mod.SANDBOX_MODEL_CREDENTIALS == set(_MODEL_CREDENTIALS)


# docker --env-file forms: each still sets (or, bare, copies in) the key.
_ASSIGNED_FORMS = {
    "assigned": "{k}=" + _MARKER + "\n",
    "assigned-empty": "{k}=\n",
    "bom": "\ufeff{k}=" + _MARKER + "\n",
    "leading-space": "  \t{k}=" + _MARKER + "\n",
    "crlf": "OTHER=1\r\n{k}=" + _MARKER + "\r\n",
    "last-line-no-eol": "OTHER=1\n{k}=" + _MARKER,
}
_BARE_FORMS = {
    "bare": "{k}\n",
    "bare-crlf": "{k}\r\n",
    "bare-bom": "\ufeff{k}\n",
    "bare-indented": "   {k}\n",
}


def _env_file(tmp_path: Path, content: str | bytes) -> str:
    path = tmp_path / "sandbox.env"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_bytes(content.encode("utf-8"))
    return str(path)


@pytest.mark.parametrize("form", [*_ASSIGNED_FORMS, *_BARE_FORMS])
@pytest.mark.parametrize("key", _MODEL_CREDENTIALS)
def test_broker_on_refuses_model_credential(tmp_path, key, form):
    """007-AC6: broker+sandbox on, each key assigned or bare-named fails boot, naming the key
    and never the value."""
    content = {**_ASSIGNED_FORMS, **_BARE_FORMS}[form].format(k=key)
    message, formatted = _refusal(_settings(sandbox_env_file=_env_file(tmp_path, content)))
    assert message.startswith("SANDBOX_ENV_FILE") and key in message
    assert _MARKER not in formatted


@pytest.mark.parametrize("key", _MODEL_CREDENTIALS)
def test_commented_credential_is_not_a_record(tmp_path, key):
    """007-AC6: a `#` line, indented or not, is not read as a record."""
    content = f"# {key}={_MARKER}\n  #{key}\n#{key}\nCLAUDE_CODE_USE_BEDROCK=1\n"
    _validate(_settings(sandbox_env_file=_env_file(tmp_path, content)))


@pytest.mark.parametrize("key", _MODEL_CREDENTIALS)
def test_broker_off_allows_model_credential(tmp_path, key):
    """007-AC6: with the broker off (sandbox on), the key may ride the env file."""
    content = f"{key}={_MARKER}\n{key}\n"
    _validate(_settings(llm_broker_enabled=False, sandbox_env_file=_env_file(tmp_path, content)))


@pytest.mark.parametrize("broker", [True, False], ids=["broker-on", "broker-off"])
@pytest.mark.parametrize(
    ("content", "line"),
    [
        ("KEY with space=" + _MARKER + "\n", 1),
        ("OK=1\nKEY\t" + _MARKER + "\n", 2),
        ("=" + _MARKER + "\n", 1),
        ("A B" + _MARKER + "\n", 1),
        ("# c\r\nOK=1\r\n  =" + _MARKER + "\r\n", 3),
        ("\ufeffKEY " + _MARKER + "=v\n", 1),
        ("OK=1\nTRAILING\t=" + _MARKER, 2),
    ],
    ids=[
        "space",
        "tab-bare",
        "empty-key",
        "bare-space",
        "crlf-indented-empty",
        "bom-space",
        "tab-eof",
    ],
)
def test_env_file_malformed_key_refused_by_line(tmp_path, content, line, broker):
    """007-AC6: a record Docker would reject (empty key, space or tab in the key) fails boot
    naming its line only, so Docker never gets to quote it."""
    message, formatted = _refusal(
        _settings(llm_broker_enabled=broker, sandbox_env_file=_env_file(tmp_path, content))
    )
    assert message == f"SANDBOX_ENV_FILE line {line} has an empty key or whitespace in its key"
    assert _MARKER not in formatted


def test_env_file_value_whitespace_is_fine(tmp_path):
    """007-AC6: whitespace in a value, or around a comment, is not a key error."""
    content = "A=has space\tand tab\n\t# note with = sign\n  B=1\nC=\n"
    _validate(_settings(sandbox_env_file=_env_file(tmp_path, content)))


def test_padded_env_file_path_still_works(tmp_path):
    """007-AC2: a padded valid SANDBOX_ENV_FILE path loads stripped and validates."""
    path = _env_file(tmp_path, "CLAUDE_CODE_USE_BEDROCK=1\n")
    _validate(_settings(sandbox_env_file=f"  {path}\t"))
    message, _ = _refusal(
        _settings(sandbox_env_file=" " + _env_file(tmp_path, f"ANTHROPIC_API_KEY={_MARKER}\n"))
    )
    assert "ANTHROPIC_API_KEY" in message


def _unreadable(tmp_path: Path) -> str:
    if os.geteuid() == 0:
        pytest.skip("root reads a 000 file")
    path = Path(_env_file(tmp_path, f"X={_MARKER}\n"))
    path.chmod(0)
    return str(path)


_BROKEN_FILES = {
    "missing": lambda tmp: str(tmp / "absent.env"),
    "directory": lambda tmp: str(tmp),
    "unreadable": _unreadable,
    "not-utf8": lambda tmp: _env_file(tmp, b"OK=1\nX=" + _MARKER.encode() + b"\xff\xfe\n"),
}


@pytest.mark.parametrize("broker", [True, False], ids=["broker-on", "broker-off"])
@pytest.mark.parametrize("kind", list(_BROKEN_FILES))
def test_unusable_env_file_fails_closed(tmp_path, kind, broker):
    """007-AC6: with the sandbox on (broker on or off) an env file Docker cannot read fails
    boot, quoting no file byte."""
    path = _BROKEN_FILES[kind](tmp_path)
    message, formatted = _refusal(_settings(llm_broker_enabled=broker, sandbox_env_file=path))
    assert message.startswith("SANDBOX_ENV_FILE")
    assert _MARKER not in formatted and "\\xff" not in formatted
    assert "During handling" not in formatted


def test_env_file_ignored_with_sandbox_off(tmp_path):
    """007-AC6: the file is only read when the sandbox would pass it to Docker."""
    _validate(_settings(sandbox_enabled=False, sandbox_env_file=str(tmp_path / "absent.env")))
