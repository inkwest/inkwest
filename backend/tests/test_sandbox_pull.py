"""scripts/sandbox-pull.sh registry handling (spec 007 AC12).

Runs the real script with stub `aws`/`docker` first on PATH. Each stub appends one
tab-separated line per call (tool, AWS_PROFILE, argv) to a log, so order and arguments are
asserted on what the script actually invoked.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "sandbox-pull.sh"
TEMPLATE = REPO / "backend" / ".env.example"
DIND = ["compose", "exec", "-T", "dind", "docker"]

# docker login reads the piped password before logging, so its line always follows aws's.
STUB = """#!/usr/bin/env bash
set -euo pipefail
name="$(basename "$0")"
stdin=""
if [[ "$name" == docker && " $* " == *" --password-stdin "* ]]; then stdin="$(cat)"; fi
printf '%s\\t%s\\t%s\\t%s\\n' "$name" "${AWS_PROFILE-<unset>}" "$stdin" "$*" >> "$STUB_LOG"
if [[ "$name" == aws ]]; then printf 'ecr-password'; fi
if [[ "$name" == docker && " $* " == *" image inspect "* ]]; then exit "${STUB_INSPECT_RC:-0}"; fi
"""


def _env_file(tmp_path: Path, image_line: str | None) -> Path:
    """The template with its enable step applied: image line replaced, sandbox still off."""
    text = TEMPLATE.read_text()
    assert re.search(r"^SANDBOX_TOOLBOX_IMAGE=$", text, re.M)
    assert re.search(r"^SANDBOX_ENABLED=false$", text, re.M)
    lines = [image_line if line == "SANDBOX_TOOLBOX_IMAGE=" else line for line in text.splitlines()]
    path = tmp_path / ".env"
    path.write_text("\n".join(x for x in lines if x is not None) + "\n")
    return path


def _run(
    tmp_path: Path, env_file: Path, **extra: str
) -> tuple[subprocess.CompletedProcess[str], list[tuple[str, str, str, list[str]]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("aws", "docker"):
        stub = bin_dir / name
        stub.write_text(STUB)
        stub.chmod(0o755)
    log = tmp_path / "calls.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env |= {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "SANDBOX_PULL_ENV_FILE": str(env_file),
        **extra,
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )
    calls = []
    if log.exists():
        for line in log.read_text().splitlines():
            tool, profile, stdin, argv = line.split("\t")
            calls.append((tool, profile, stdin, argv.split(" ")))
    return proc, calls


@pytest.mark.parametrize(
    ("registry", "region"),
    [
        ("123456789012.dkr.ecr.us-east-2.amazonaws.com", "us-east-2"),
        ("123456789012.dkr.ecr.ap-southeast-1.amazonaws.com", "ap-southeast-1"),
        ("123456789012.dkr.ecr-fips.us-gov-west-1.amazonaws.com", "us-gov-west-1"),
        ("123456789012.dkr-ecr.eu-north-1.on.aws", "eu-north-1"),
        ("123456789012.dkr.ecr.cn-north-1.amazonaws.com.cn", "cn-north-1"),
    ],
    ids=["standard", "standard-2", "fips", "dual-stack", "china"],
)
def test_private_ecr_logs_in_in_registry_region_before_pull(
    tmp_path: Path, registry: str, region: str
) -> None:
    """007-AC12: private ECR logs in, in the host's region (not AWS_REGION), then pulls."""
    image = f"{registry}/inkwest/agent:1.2.3"
    proc, calls = _run(
        tmp_path, _env_file(tmp_path, f"SANDBOX_TOOLBOX_IMAGE={image}"), AWS_REGION="eu-west-1"
    )
    assert proc.returncode == 0, proc.stderr
    assert calls == [
        ("aws", "<unset>", "", ["ecr", "get-login-password", "--region", region]),
        (
            "docker",
            "<unset>",
            "ecr-password",
            [*DIND, "login", "--username", "AWS", "--password-stdin", registry],
        ),
        ("docker", "<unset>", "", [*DIND, "pull", image]),
    ]


def test_private_ecr_honours_caller_aws_profile(tmp_path: Path) -> None:
    """007-AC12: AWS_PROFILE reaches `aws` only because the caller set it."""
    image = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/x/y:1"
    proc, calls = _run(
        tmp_path, _env_file(tmp_path, f"SANDBOX_TOOLBOX_IMAGE={image}"), AWS_PROFILE="ops.ro"
    )
    assert proc.returncode == 0, proc.stderr
    assert calls[0] == (
        "aws",
        "ops.ro",
        "",
        ["ecr", "get-login-password", "--region", "eu-central-1"],
    )


@pytest.mark.parametrize(
    "image",
    [
        "ghcr.io/x/y:1",
        "registry.example.com:5000/team/toolbox:2",
        "public.ecr.aws/x/y:1",
        "localhost/x:1",
    ],
)
def test_non_ecr_registry_pulls_without_aws_or_login(tmp_path: Path, image: str) -> None:
    """007-AC12: a non-ECR registry pulls with no `aws` call and no `docker login`."""
    proc, calls = _run(tmp_path, _env_file(tmp_path, f"SANDBOX_TOOLBOX_IMAGE={image}"))
    assert proc.returncode == 0, proc.stderr
    assert calls == [("docker", "<unset>", "", [*DIND, "pull", image])]


@pytest.mark.parametrize("image", ["inkwest-agent:dev", "org/toolbox:dev"])
def test_local_image_present_keeps_inspect_path(tmp_path: Path, image: str) -> None:
    """007-AC12: a local image (no registry host) is inspected in dind, never pulled."""
    proc, calls = _run(tmp_path, _env_file(tmp_path, f"SANDBOX_TOOLBOX_IMAGE={image}"))
    assert proc.returncode == 0, proc.stderr
    assert calls == [("docker", "<unset>", "", [*DIND, "image", "inspect", image])]


def test_local_image_missing_points_at_agent_dockerfile(tmp_path: Path) -> None:
    """007-AC12: a missing local image fails, pointing at the tracked agent/Dockerfile."""
    image = "inkwest-agent:dev"
    proc, calls = _run(
        tmp_path, _env_file(tmp_path, f"SANDBOX_TOOLBOX_IMAGE={image}"), STUB_INSPECT_RC="1"
    )
    assert proc.returncode == 1
    assert calls == [("docker", "<unset>", "", [*DIND, "image", "inspect", image])]
    assert "docker build -f agent/Dockerfile" in proc.stderr
    assert (REPO / "agent" / "Dockerfile").is_file()


@pytest.mark.parametrize(
    "line",
    [
        'SANDBOX_TOOLBOX_IMAGE="ghcr.io/x/y:1"',
        "SANDBOX_TOOLBOX_IMAGE='ghcr.io/x/y:1'",
        'SANDBOX_TOOLBOX_IMAGE=  "ghcr.io/x/y:1"  ',
    ],
)
def test_quoted_image_pulls_unquoted_ref(tmp_path: Path, line: str) -> None:
    """007-AC12: a quoted image value pulls the unquoted ref."""
    proc, calls = _run(tmp_path, _env_file(tmp_path, line))
    assert proc.returncode == 0, proc.stderr
    assert calls == [("docker", "<unset>", "", [*DIND, "pull", "ghcr.io/x/y:1"])]


@pytest.mark.parametrize(
    "line",
    [
        "SANDBOX_TOOLBOX_IMAGE=",
        "SANDBOX_TOOLBOX_IMAGE=   \t",
        'SANDBOX_TOOLBOX_IMAGE=""',
        None,
        "# SANDBOX_TOOLBOX_IMAGE=ghcr.io/x/y:1",
        "#SANDBOX_TOOLBOX_IMAGE=ghcr.io/x/y:1",
    ],
    ids=["blank", "whitespace", "empty-quotes", "absent", "commented", "commented-nospace"],
)
def test_no_image_configured_exits_zero_without_calls(tmp_path: Path, line: str | None) -> None:
    """007-AC12: no image configured exits 0 with a notice and zero aws/docker calls."""
    proc, calls = _run(tmp_path, _env_file(tmp_path, line))
    assert proc.returncode == 0, proc.stderr
    assert "SANDBOX_TOOLBOX_IMAGE is not set" in proc.stdout
    assert proc.stderr == ""
    assert calls == []


def test_no_env_file_exits_zero_without_calls(tmp_path: Path) -> None:
    """007-AC12: no backend/.env at all exits 0 with a notice and zero aws/docker calls."""
    proc, calls = _run(tmp_path, tmp_path / "missing.env")
    assert proc.returncode == 0, proc.stderr
    assert "SANDBOX_TOOLBOX_IMAGE is not set" in proc.stdout
    assert proc.stderr == ""
    assert calls == []


def test_no_internal_defaults_in_script() -> None:
    """007-AC12: no default AWS profile, hard-coded region or untracked build-script reference."""
    text = SCRIPT.read_text()
    for needle in (
        "AWSReadOnlyAccess",
        "sandbox-agent-build-local",
        "eu-west-1",
    ):
        assert needle not in text
    assert not re.search(r"AWS_REGION|--region\s+[a-z]{2}-", text)


def test_unreadable_env_file_fails_without_calls(tmp_path: Path) -> None:
    """007-AC12: an env file path that cannot be read (a directory) fails, no aws/docker calls."""
    proc, calls = _run(tmp_path, tmp_path)
    assert proc.returncode == 1
    assert "is not a readable file" in proc.stderr
    assert calls == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_mode_000_env_file_fails_without_calls(tmp_path: Path) -> None:
    """007-AC12: an env file without read permission fails, no aws/docker calls."""
    env_file = _env_file(tmp_path, "SANDBOX_TOOLBOX_IMAGE=ghcr.io/x/y:1")
    env_file.chmod(0)
    proc, calls = _run(tmp_path, env_file)
    assert proc.returncode == 1
    assert "is not a readable file" in proc.stderr
    assert calls == []


K = "SANDBOX_TOOLBOX_IMAGE"
PARITY = {
    "export": (f"export {K}=ghcr.io/x/y:1", False, True),
    "export-padded": (f"export \t{K}=ghcr.io/x/y:1", False, True),
    "inline-comment": (f"{K}=ghcr.io/x/y:1 # pinned", False, True),
    "inline-comment-tab": (f"{K}=ghcr.io/x/y:1\t# pinned", False, True),
    "inline-comment-non-ascii": (f"{K}=ghcr.io/x/y:1 # caf\u00e9", False, True),
    "hash-no-space-kept": (f"{K}=ghcr.io/x/y:1#c", False, True),
    "dq-comment": (f'{K}="ghcr.io/x/y:1" # pinned', False, True),
    "sq-comment": (f"{K}='ghcr.io/x/y:1' # pinned", False, True),
    "dq-comment-no-space": (f'{K}="ghcr.io/x/y:1"#c', False, True),
    "dq-junk-ignored": (f'{K}="ghcr.io/x/y:1"junk', False, True),
    "sq-junk-keeps-previous": (f"{K}=ghcr.io/a:1\n{K}='ghcr.io/b:2' junk", False, True),
    "duplicate-last-wins": (f"{K}=ghcr.io/a:1\n{K}=ghcr.io/b:2", False, True),
    "duplicate-last-blank": (f"{K}=ghcr.io/a:1\n{K}=", False, True),
    "no-trailing-newline": (f"{K}=ghcr.io/x/y:1", False, False),
    "dq-no-trailing-newline": (f'{K}="ghcr.io/x/y:1"', False, False),
    "crlf": (f"{K}=ghcr.io/x/y:1", True, True),
    "crlf-dq": (f'{K}="ghcr.io/x/y:1"', True, True),
    "crlf-comment": (f"{K}=ghcr.io/x/y:1 # pinned", True, True),
    "padding": (f"  {K}  =  ghcr.io/x/y:1  ", False, True),
    "padding-sq": (f"{K}= 'ghcr.io/x/y:1'", False, True),
    "space-then-hash": (f"{K}= # set me", False, True),
    "tab-then-hash": (f"{K}=\t#c", False, True),
    "hash-value-kept": (f"{K}=#x", False, True),
    "space-hash-then-comment": (f"{K}= #a #b", False, True),
    "lowercase-key": (f"{K.lower()}=ghcr.io/x/y:1", False, True),
    "mixed-case-key": ("Sandbox_Toolbox_Image=ghcr.io/x/y:1", False, True),
    "case-duplicate-last-wins": (f"{K}=ghcr.io/a:1\n{K.lower()}=ghcr.io/b:2", False, True),
    "upper-export-ignored": (f"EXPORT {K}=ghcr.io/x/y:1", False, True),
    "bare-key-clears": (f"{K}=ghcr.io/a:1\n{K}", False, True),
    "bare-key-hash-comment": (f"{K}=ghcr.io/a:1\n{K} # note", False, True),
    "bare-key-hash-nospace": (f"{K}=ghcr.io/a:1\n{K}#note", False, True),
    "sq-key": (f"{K}=ghcr.io/a:1\n'{K}'=ghcr.io/b:1", False, True),
    "dq-inner-spaces": (f'{K}=" ghcr.io/a:1 "', False, True),
    "sq-whitespace-only": (f"{K}='  '", False, True),
}


def _template_with(
    tmp_path: Path, snippet: str, crlf: bool = False, final_newline: bool = True, bom: bool = False
) -> Path:
    """The template minus its image line, with `snippet` last (or first, behind a BOM)."""
    lines = [x for x in TEMPLATE.read_text().splitlines() if x != f"{K}="]
    lines = ["\ufeff" + snippet, *lines] if bom else [*lines, snippet]
    text = "\n".join(lines) + ("\n" if final_newline else "")
    if crlf:
        text = text.replace("\n", "\r\n")
    env_file = tmp_path / ".env"
    env_file.write_bytes(text.encode())
    return env_file


@pytest.mark.parametrize(("snippet", "crlf", "final_newline"), PARITY.values(), ids=PARITY)
def test_image_parsing_matches_python_dotenv(
    tmp_path: Path, snippet: str, crlf: bool, final_newline: bool
) -> None:
    """007-AC12: the script reads the ref pydantic-settings reads (dotenv_values, any key case)."""
    env_file = _template_with(tmp_path, snippet, crlf, final_newline)
    # Same key folding as pydantic-settings' parse_env_vars with case_sensitive=False.
    loaded = {k.lower(): v for k, v in dotenv_values(env_file).items()}
    expected = loaded.get(K.lower()) or ""
    proc, calls = _run(tmp_path, env_file)
    if re.search(r"\s", expected):
        assert proc.returncode == 1
        assert "contains whitespace" in proc.stderr
        assert calls == []
        return
    assert proc.returncode == 0, proc.stderr
    if expected:
        assert len(calls) == 1 and calls[0][3][-1] == expected, calls
    else:
        assert calls == []


@pytest.mark.parametrize(
    "line",
    [f"{K}=ghcr.io/$ORG/y:1", f"{K}=ghcr.io/${{ORG}}/y:1", f"{K}='ghcr.io/x/y:$TAG'"],
    ids=["bare", "braced", "single-quoted"],
)
def test_dollar_in_image_fails_without_calls(tmp_path: Path, line: str) -> None:
    """007-AC12: any `$` fails with a clear error, no calls (the backend may interpolate ${VAR})."""
    proc, calls = _run(tmp_path, _env_file(tmp_path, line))
    assert proc.returncode == 1
    assert "contains '$'" in proc.stderr
    assert calls == []


@pytest.mark.parametrize(
    "line",
    [f"{K}=ghcr.io/a:1\u00a0#c", f"{K}=ghcr.io/caf\u00e9:1", f"{K}=ghcr.io/a:1\x01"],
    ids=["nbsp-hash", "non-ascii-letter", "control-char"],
)
def test_non_ascii_image_fails_without_calls(tmp_path: Path, line: str) -> None:
    """007-AC12: a non-ASCII or control byte in the ref fails with a clear error, no calls."""
    proc, calls = _run(tmp_path, _env_file(tmp_path, line))
    assert proc.returncode == 1
    assert "non-ASCII or control character" in proc.stderr
    assert calls == []


BAD_KEY_LINES = {
    "nbsp-before-eq": (f"{K}=a:1\n{K}\u00a0=b:1", False, False, {}),
    "nbsp-before-key": (f"\u00a0{K}=b:1", False, False, {}),
    "nbsp-after-export": (f"export\u00a0{K}=b:1", False, False, {}),
    "unit-separator": (f"{K}\x1f=b:1", False, False, {}),
    "bom-before-key": (f"{K}=b:1", True, False, {}),
    "bom-before-key-crlf-dq": (f'{K}="b:1"', True, True, {}),
    "nbsp-hash-utf8-locale": (f"{K}=b:1\u00a0#c", False, False, {"LC_ALL": "C.UTF-8"}),
}


@pytest.mark.parametrize(
    ("snippet", "bom", "crlf", "extra"), BAD_KEY_LINES.values(), ids=BAD_KEY_LINES
)
def test_key_line_with_bad_byte_fails_naming_line(
    tmp_path: Path, snippet: str, bom: bool, crlf: bool, extra: dict[str, str]
) -> None:
    """007-AC12: a key line with a byte outside printable ASCII fails, naming file:line only.

    The backend ignores such a key (BOM, no-break space) or reads it differently; refusing is
    the safer difference. The line is found byte-wise, whatever the caller's locale.
    """
    env_file = _template_with(tmp_path, snippet, crlf=crlf, bom=bom)
    bad = re.compile(r"[^\t\r\x20-\x7e]")
    lines = env_file.read_text().split("\n")
    line_no = next(
        i
        for i, x in enumerate(lines, 1)
        if K in x.upper() and bad.search(x) and not x.lstrip().startswith("#")
    )
    proc, calls = _run(tmp_path, env_file, **extra)
    assert proc.returncode == 1
    assert f"{env_file}:{line_no}: " in proc.stderr
    assert "non-ASCII or control character" in proc.stderr
    assert "b:1" not in proc.stderr
    assert calls == []


@pytest.mark.parametrize(
    "line",
    [f"{K}='ghcr.io/b\\'c:1'", f'{K}="ghcr.io/a\\n:1"'],
    ids=["sq-escaped-quote", "dq-backslash-n"],
)
def test_backslash_in_quoted_image_fails_without_calls(tmp_path: Path, line: str) -> None:
    """007-AC12: a backslash inside a quoted value (an escape for the backend) fails, no calls."""
    proc, calls = _run(tmp_path, _env_file(tmp_path, line))
    assert proc.returncode == 1
    assert "contains a backslash" in proc.stderr
    assert calls == []
