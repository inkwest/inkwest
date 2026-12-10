"""
Tests for the per-conversation Docker sandbox manager.

All Docker interaction is mocked (``sandbox._docker`` / ``_is_running`` /
``_wait_healthy``), so these run without a Docker daemon.
"""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services import sandbox


def _settings(tmp_path):
    return SimpleNamespace(
        sandbox_docker_path="docker",
        sandbox_toolbox_image="toolbox:latest",
        sandbox_home="/home/sandbox",
        sandbox_squid_image="squid:latest",
        sandbox_squid_conf="",
        sandbox_squid_errors="",
        sandbox_squid_confd="",
        sandbox_proxy_dns="",
        mcp_proxy_base_url="",
        llm_broker_base_url="",
        sandbox_env_file="",
        llm_broker_enabled=True,
        sandbox_sessions_root=str(tmp_path),
        sandbox_creds_root="",
        sandbox_idle_ttl=1800,
        sandbox_provision_timeout=5,
        sandbox_cpu_limit="1.0",
        sandbox_memory_limit="1g",
        sandbox_pids_limit=512,
    )


@pytest.fixture(autouse=True)
def _clear_registry():
    sandbox._sandboxes.clear()
    sandbox._locks.clear()
    yield
    sandbox._sandboxes.clear()
    sandbox._locks.clear()


@pytest.mark.asyncio
async def test_list_sandboxes_parses_and_enriches_with_registry():
    # Two running pairs; the daemon emits one conv row each (tab-delimited session/user/status).
    # The first is known to the in-process registry (in_use=2); the second is an orphan the
    # registry forgot → in_use falls back to 0.
    out = "sid-1\tuser-a\tUp 3 minutes\nsid-2\t\tUp About an hour\n"
    sandbox._sandboxes["sid-1"] = sandbox.Sandbox(
        "sid-1", "c", "p", "i", "e", last_used=0.0, in_use=2
    )
    with patch.object(sandbox, "_docker", AsyncMock(return_value=(0, out, ""))):
        result = await sandbox.list_sandboxes()

    assert [s.session_id for s in result] == ["sid-1", "sid-2"]
    assert result[0].user_id == "user-a"
    assert result[0].status == "Up 3 minutes"
    assert result[0].in_use == 2
    assert result[1].user_id is None  # empty label → None
    assert result[1].in_use == 0  # orphan: registry doesn't know it


@pytest.mark.asyncio
async def test_list_sandboxes_skips_blank_and_unlabeled_rows():
    out = "\n\t\t\nsid-3\tuser-c\tUp 1 minute\n"
    with patch.object(sandbox, "_docker", AsyncMock(return_value=(0, out, ""))):
        result = await sandbox.list_sandboxes()
    assert [s.session_id for s in result] == ["sid-3"]


@pytest.mark.asyncio
async def test_list_sandboxes_propagates_daemon_error():
    # check=True: a wedged/unreachable daemon must raise, not be read as "0 sandboxes".
    with patch.object(sandbox, "_docker", AsyncMock(side_effect=RuntimeError("daemon down"))):
        with pytest.raises(RuntimeError):
            await sandbox.list_sandboxes()


@pytest.mark.asyncio
async def test_terminate_registry_member_tears_down_without_probe():
    # Known session: no existence probe, straight to soft teardown (durable dir kept).
    sandbox._sandboxes["known"] = sandbox.Sandbox("known", "c", "p", "i", "e", last_used=0.0)
    td = AsyncMock()
    probe = AsyncMock()
    with (
        patch.object(sandbox, "teardown", td),
        patch.object(sandbox, "_docker", probe),
    ):
        assert await sandbox.terminate("known") is True
    td.assert_awaited_once_with("known", remove_dir=False)
    probe.assert_not_awaited()  # no probe for a registry member


@pytest.mark.asyncio
async def test_terminate_unknown_absent_is_noop_and_skips_teardown():
    # Unknown id with no live container: no-op. Crucially it must NOT materialize a lock
    # entry (else terminating arbitrary ids would grow _locks unboundedly).
    td = AsyncMock()
    with (
        patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "", ""))),
        patch.object(sandbox, "teardown", td),
    ):
        assert await sandbox.terminate("ghost") is False
    td.assert_not_awaited()
    assert "ghost" not in sandbox._locks


@pytest.mark.asyncio
async def test_terminate_unknown_orphan_container_tears_down():
    # Unknown to the registry but a live container exists (orphan after a backend restart):
    # the existence probe finds it → teardown runs.
    td = AsyncMock()
    with (
        patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "deadbeef", ""))),
        patch.object(sandbox, "teardown", td),
    ):
        assert await sandbox.terminate("orphan") is True
    td.assert_awaited_once_with("orphan", remove_dir=False)


@pytest.mark.asyncio
async def test_terminate_propagates_daemon_error_on_probe():
    with patch.object(sandbox, "_docker", AsyncMock(side_effect=TimeoutError("wedged"))):
        with pytest.raises(TimeoutError):
            await sandbox.terminate("anything")


def test_names_strip_dashes_and_are_unique():
    names = sandbox._names("550e8400-e29b-41d4-a716-446655440000")
    assert names.conv == "inkwest_conv_550e8400e29b41d4a716446655440000"
    assert names.proxy == "inkwest_proxy_550e8400e29b41d4a716446655440000"
    assert names.int_net.startswith("inkwest_intnet_")
    assert names.ext_net.startswith("inkwest_extnet_")
    assert "-" not in names.conv  # Docker-safe


def test_path_helpers(tmp_path):
    with patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)):
        assert sandbox.session_dir("abc") == str(tmp_path / "abc")
        assert sandbox.squid_log_path("abc") == str(
            tmp_path / "abc" / "logs" / "squid" / "access.log"
        )


@pytest.mark.asyncio
async def test_ensure_provisions_once_under_concurrency(tmp_path):
    fake = sandbox.Sandbox("s1", "inkwest_conv_s1", "inkwest_proxy_s1", "i", "e", 0.0)
    prov = AsyncMock(return_value=fake)
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox, "provision", prov),
        patch.object(sandbox, "_is_running", AsyncMock(return_value=True)),
    ):
        results = await asyncio.gather(*(sandbox.ensure("s1") for _ in range(5)))

    # The per-session lock serializes the racers: one provisions, four reuse.
    assert results == ["inkwest_conv_s1"] * 5
    assert prov.await_count == 1


@pytest.mark.asyncio
async def test_ensure_acquires_lease_and_release_balances_it(tmp_path):
    """ensure() bumps the in-use refcount (what keeps the reaper off a live turn); the
    ensure→release pair must return it to 0 so the sandbox is reclaimable once idle."""
    fake = sandbox.Sandbox("s3", "inkwest_conv_s3", "inkwest_proxy_s3", "i", "e", 0.0)
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox, "provision", AsyncMock(return_value=fake)),
        patch.object(sandbox, "_is_running", AsyncMock(return_value=True)),
    ):
        await sandbox.ensure("s3")
        assert sandbox._sandboxes["s3"].in_use == 1  # lease held for the turn
        await sandbox.release("s3")
        assert sandbox._sandboxes["s3"].in_use == 0  # lease dropped at turn end


@pytest.mark.asyncio
async def test_ensure_rebuilds_when_pair_not_running(tmp_path):
    fake = sandbox.Sandbox("s2", "inkwest_conv_s2", "inkwest_proxy_s2", "i", "e", 0.0)
    sandbox._sandboxes["s2"] = fake
    prov = AsyncMock(return_value=fake)
    td = AsyncMock()
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox, "provision", prov),
        patch.object(sandbox, "_teardown_unlocked", td),
        patch.object(sandbox, "_is_running", AsyncMock(return_value=False)),
    ):
        name = await sandbox.ensure("s2")

    assert name == "inkwest_conv_s2"
    td.assert_awaited_once_with("s2", remove_dir=False)  # soft: keep dir for resume
    prov.assert_awaited_once()


@pytest.mark.asyncio
async def test_teardown_hard_removes_dir(tmp_path):
    (tmp_path / "sid").mkdir()
    sandbox._sandboxes["sid"] = sandbox.Sandbox("sid", "c", "p", "i", "e", 0.0)
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "", ""))),
    ):
        await sandbox.teardown("sid")

    assert not (tmp_path / "sid").exists()
    assert "sid" not in sandbox._sandboxes


@pytest.mark.asyncio
async def test_teardown_soft_keeps_dir(tmp_path):
    (tmp_path / "sid").mkdir()
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "", ""))),
    ):
        await sandbox.teardown("sid", remove_dir=False)

    assert (tmp_path / "sid").exists()


@pytest.mark.asyncio
async def test_teardown_only_if_idle_skips_leased_pair(tmp_path):
    # A finished turn's abnormal cleanup must not kill a container a NEXT turn re-leased.
    sandbox._sandboxes["sid"] = sandbox.Sandbox("sid", "c", "p", "i", "e", 0.0, in_use=1)
    td = AsyncMock()
    with patch.object(sandbox, "_teardown_unlocked", td):
        await sandbox.teardown("sid", remove_dir=False, only_if_idle=True)
    td.assert_not_awaited()
    assert sandbox.in_use("sid") is True

    # Idle pair → proceeds.
    sandbox._sandboxes["sid"].in_use = 0
    with patch.object(sandbox, "_teardown_unlocked", td):
        await sandbox.teardown("sid", remove_dir=False, only_if_idle=True)
    td.assert_awaited_once_with("sid", remove_dir=False)
    del sandbox._sandboxes["sid"]


@pytest.mark.asyncio
async def test_teardown_serializes_on_session_lock(tmp_path):
    """H2: delete-path teardown must take the per-session lock so it can't `docker rm -f`
    a pair while a turn holds the lock provisioning/using the same conversation."""
    settings = _settings(tmp_path)
    sandbox._sandboxes["sid"] = sandbox.Sandbox("sid", "c", "p", "i", "e", 0.0)
    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", AsyncMock(return_value=(0, "", ""))),
    ):
        lock = sandbox._locks["sid"]
        await lock.acquire()  # simulate a turn holding the lock
        try:
            task = asyncio.create_task(sandbox.teardown("sid", remove_dir=False))
            await asyncio.sleep(0.05)
            assert not task.done()  # blocked on the lock
            assert "sid" in sandbox._sandboxes  # teardown hasn't run
        finally:
            lock.release()
        await task
        assert "sid" not in sandbox._sandboxes  # ran once the lock was free


@pytest.mark.asyncio
async def test_provision_fails_fast_when_toolbox_image_missing(tmp_path):
    settings = _settings(tmp_path)
    calls: list[tuple[str, ...]] = []

    async def fake_docker(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return (1, "", "No such image: toolbox:latest")
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
    ):
        with pytest.raises(RuntimeError, match="make sandbox-pull"):
            await sandbox.provision("sid")

    # Failed before creating anything — no containers or networks to roll back.
    assert not [a for a in calls if a[0] in ("run", "network")]


@pytest.mark.asyncio
async def test_provision_rolls_back_on_failure(tmp_path):
    settings = _settings(tmp_path)
    calls: list[tuple[str, ...]] = []

    async def fake_docker(*args, **kwargs):
        calls.append(args)
        # Fail when launching the conversation container (run with the toolbox image).
        if args[0] == "run" and settings.sandbox_toolbox_image in args:
            raise RuntimeError("boom")
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await sandbox.provision("sid")

    # Pre-clean + rollback each remove the pair -> at least two `rm -f` invocations.
    assert sum(1 for a in calls if a[0] == "rm") >= 2


_DOCKER_MARKER = "s3cr3t-marker-91ab"  # pragma: allowlist secret


async def _provision_with_conv_stderr(tmp_path, stderr: str, *, env_file: bool):
    """Provision with a real ``_docker`` whose conversation ``docker run`` exits 125 on
    ``stderr``; return the raised error and the conv run's argv."""
    settings = _settings(tmp_path)
    if env_file:
        path = tmp_path / "sandbox.env"
        path.write_text("CLAUDE_CODE_USE_BEDROCK=1\n")
        settings.sandbox_env_file = str(path)
    conv_args: list[str] = []

    class _Proc:
        def __init__(self, args):
            self.fail = args[0] == "run" and settings.sandbox_toolbox_image in args
            if self.fail:
                conv_args.extend(args)
            self.returncode = 125 if self.fail else 0

        async def communicate(self):
            return b"", (stderr.encode() if self.fail else b"")

    async def fake_exec(_docker, *args, **_kwargs):
        return _Proc(args)

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox.asyncio, "create_subprocess_exec", fake_exec),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
    ):
        with pytest.raises(RuntimeError) as info:
            await sandbox.provision("sid")
    return info.value, conv_args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stderr",
    [
        f"docker: poorly formatted environment: variable 'BAD KEY={_DOCKER_MARKER}' is bad",
        f"docker: Poorly Formatted Environment: {_DOCKER_MARKER}",
        f"docker: invalid env file (/run/sandbox.env): {_DOCKER_MARKER}",
        f"flag --env-file: {_DOCKER_MARKER}",
    ],
)
async def test_provision_withholds_env_file_docker_error(tmp_path, stderr):
    """007-AC6: Docker quotes env-file records in its error; provisioning keeps the return code
    but copies none of that stderr into the raised error or its traceback."""
    import traceback

    exc, _ = await _provision_with_conv_stderr(tmp_path, stderr, env_file=True)
    formatted = "".join(traceback.format_exception(exc))
    assert "rc=125" in str(exc) and "SANDBOX_ENV_FILE" in str(exc)
    assert _DOCKER_MARKER not in formatted
    assert "During handling" not in formatted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stderr", "env_file"),
    [
        ("Unable to find image 'toolbox:latest' locally: No such image", True),
        ("docker: Error response from daemon: Conflict. The container name is in use.", True),
        ("docker: poorly formatted environment: variable 'X Y' contains whitespaces.", False),
    ],
)
async def test_provision_keeps_unrelated_docker_error(tmp_path, stderr, env_file):
    """007-AC6: a docker error that is not about the env file (or with no env file set) is
    raised unchanged."""
    exc, conv_args = await _provision_with_conv_stderr(tmp_path, stderr, env_file=env_file)
    assert str(exc) == f"docker {' '.join(conv_args)} failed (rc=125): {stderr}"


@pytest.mark.asyncio
@pytest.mark.parametrize("record", ["AWS_BEARER_TOKEN_BEDROCK=x", "ANTHROPIC_API_KEY"])
async def test_provision_revalidates_env_file_before_any_docker_call(tmp_path, record):
    """007-AC6: the boot validator runs again before each container, before Docker is called."""
    env_file = tmp_path / "sandbox.env"
    env_file.write_text(record + "\n")
    settings = _settings(tmp_path)
    settings.sandbox_env_file = str(env_file)
    docker = AsyncMock(return_value=(0, "", ""))
    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", docker),
    ):
        with pytest.raises(ValueError, match=record.partition("=")[0]):
            await sandbox.provision("sid")
    docker.assert_not_awaited()


@pytest.mark.asyncio
async def test_provision_binds_shared_creds_volume(tmp_path):
    """With a creds volume configured, the conversation container bind-mounts this
    session's `<id>/{.aws,kube}` read-only (instead of an empty tmpfs), and the source
    dirs are pre-created so the daemon binds an existing path before the user grants."""
    settings = _settings(tmp_path)
    settings.sandbox_creds_root = str(tmp_path / "creds")
    conv_run: list[str] = []

    async def fake_docker(*args, **kwargs):
        if args[0] == "run" and settings.sandbox_toolbox_image in args:
            conv_run.extend(args)
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
    ):
        await sandbox.provision("sid")

    aws_src = str(tmp_path / "creds" / "sid" / ".aws")
    kube_src = str(tmp_path / "creds" / "sid" / "kube")
    assert f"{aws_src}:/home/sandbox/.aws:ro" in conv_run
    assert f"{kube_src}:/home/sandbox/.kube:ro" in conv_run
    assert "--tmpfs" not in conv_run  # bind mounts replace the empty tmpfs
    # Source dirs exist and are traversable by the toolbox's (differing) uid.
    assert os.path.isdir(aws_src) and (os.stat(aws_src).st_mode & 0o777) == 0o755
    assert os.path.isdir(kube_src)


@pytest.mark.asyncio
async def test_provision_drops_mknod_from_the_conversation_container(tmp_path):
    """008-AC9: no device node can be planted where the backend reads artifacts."""
    settings = _settings(tmp_path)
    runs: dict[str, list[str]] = {}

    async def fake_docker(*args, **kwargs):
        if args[0] == "run":
            image = settings.sandbox_toolbox_image
            runs["conv" if image in args else "proxy"] = list(args)
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
    ):
        await sandbox.provision("sid")

    assert "--cap-drop=MKNOD" in runs["conv"]
    assert "--cap-drop=MKNOD" not in runs["proxy"]


@pytest.mark.asyncio
async def test_provision_mounts_squid_confd_only_when_set(tmp_path):
    """The proxy bind-mounts the conf.d drop-in dir read-only at /conf.d (so squid.conf's
    `include /conf.d/*.conf` resolves to local ACL fragments) ONLY when sandbox_squid_confd
    is configured — a dedicated path, never the image's /etc/squid/conf.d."""
    settings = _settings(tmp_path)
    proxy_run: list[str] = []

    async def fake_docker(*args, **kwargs):
        # Capture the proxy's `docker run` (identified by the squid image); ignore the
        # conversation container's run.
        if args[0] == "run" and settings.sandbox_squid_image in args:
            proxy_run.clear()
            proxy_run.extend(args)
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
    ):
        settings.sandbox_squid_confd = "/etc/inkwest/conf.d"
        await sandbox.provision("sid")
        assert "/etc/inkwest/conf.d:/conf.d:ro" in proxy_run

        settings.sandbox_squid_confd = ""
        await sandbox.provision("sid2")
        assert not any(a.endswith(":/conf.d:ro") for a in proxy_run)


@pytest.mark.asyncio
async def test_provision_maps_mcp_proxy_sentinel_to_backend_ip(tmp_path):
    """Dev (docker-in-docker): the `host.docker.internal` sentinel is mapped to the backend's
    OWN container IP via --add-host, so the nested squid reaches the backend's MCP proxy via
    dind NAT. Docker's `host-gateway` would point at dind's dead inner bridge under dind."""
    settings = _settings(tmp_path)
    settings.mcp_proxy_base_url = "http://host.docker.internal:8000"
    proxy_run: list[str] = []

    async def fake_docker(*args, **kwargs):
        if args[0] == "run" and settings.sandbox_squid_image in args:
            proxy_run.extend(args)
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
        patch.object(sandbox.socket, "gethostname", return_value="backend-host"),
        patch.object(sandbox.socket, "gethostbyname", return_value="172.19.0.4"),
    ):
        await sandbox.provision("sid")

    assert "--add-host" in proxy_run
    assert "host.docker.internal:172.19.0.4" in proxy_run
    # The dev-only shim must NOT emit the broken host-gateway literal.
    assert not any(a.endswith(":host-gateway") for a in proxy_run)


@pytest.mark.asyncio
async def test_provision_skips_add_host_for_service_dns_mcp_proxy(tmp_path):
    """prod/kube: a resolvable Service DNS proxy host is reached via the squid container's own
    resolver + the allowlist — no --add-host is injected (the dev-only shim never fires)."""
    settings = _settings(tmp_path)
    settings.mcp_proxy_base_url = "http://inkwest-backend.inkwest.svc.cluster.local:8000"
    proxy_run: list[str] = []

    async def fake_docker(*args, **kwargs):
        if args[0] == "run" and settings.sandbox_squid_image in args:
            proxy_run.extend(args)
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
    ):
        await sandbox.provision("sid")

    assert "--add-host" not in proxy_run


@pytest.mark.asyncio
async def test_provision_maps_broker_sentinel_when_split_from_mcp_proxy(tmp_path):
    """The broker can point in-pod while the MCP proxy stays on its externally
    resolvable host. Only the sentinel gets mapped."""
    settings = _settings(tmp_path)
    settings.mcp_proxy_base_url = "https://inkwest.example.private"
    settings.llm_broker_base_url = "http://inkwest-backend.internal:8000"
    proxy_run: list[str] = []

    async def fake_docker(*args, **kwargs):
        if args[0] == "run" and settings.sandbox_squid_image in args:
            proxy_run.extend(args)
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
        patch.object(sandbox.socket, "gethostname", return_value="backend-host"),
        patch.object(sandbox.socket, "gethostbyname", return_value="192.0.2.123"),
    ):
        await sandbox.provision("sid")

    assert "inkwest-backend.internal:192.0.2.123" in proxy_run
    # The externally resolvable MCP host must reach the load balancer, never the pod.
    assert not any(a.startswith("inkwest.example.private:") for a in proxy_run)


@pytest.mark.asyncio
async def test_provision_maps_each_sentinel_once_when_both_settings_share_a_host(tmp_path):
    """Both settings naming the same sentinel must not emit a duplicate --add-host: docker
    rejects a repeated host entry, which would fail provisioning outright."""
    settings = _settings(tmp_path)
    settings.mcp_proxy_base_url = "http://host.docker.internal:8000"
    settings.llm_broker_base_url = "http://host.docker.internal:8000"
    proxy_run: list[str] = []

    async def fake_docker(*args, **kwargs):
        if args[0] == "run" and settings.sandbox_squid_image in args:
            proxy_run.extend(args)
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
        patch.object(sandbox.socket, "gethostname", return_value="backend-host"),
        patch.object(sandbox.socket, "gethostbyname", return_value="172.19.0.4"),
    ):
        await sandbox.provision("sid")

    assert proxy_run.count("host.docker.internal:172.19.0.4") == 1


@pytest.mark.asyncio
async def test_provision_warns_on_internal_host_that_is_not_a_sentinel(tmp_path):
    """A typo'd .internal host can never resolve (.internal has no public DNS) and is not
    mapped by --add-host — without the warning it only surfaces as an opaque squid error
    on the first model call."""
    settings = _settings(tmp_path)
    settings.llm_broker_base_url = "http://inkwest-backend.intenral.internal:8000"
    warned: list[str] = []

    async def fake_docker(*args, **kwargs):
        return (0, "", "")

    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_docker", fake_docker),
        patch.object(sandbox, "_wait_healthy", AsyncMock()),
        patch.object(
            sandbox.logger, "warning", side_effect=lambda event, **kw: warned.append(event)
        ),
    ):
        await sandbox.provision("sid")

    assert "sandbox_backend_host_not_a_sentinel" in warned


@pytest.mark.asyncio
async def test_reap_orphans_removes_labelled_objects(tmp_path):
    docker = AsyncMock(
        side_effect=[
            (0, "c1\nc2", ""),  # ps -aq
            (0, "", ""),  # rm -f c1 c2
            (0, "n1\nn2", ""),  # network ls -q
            (0, "", ""),  # network rm n1
            (0, "", ""),  # network rm n2
        ]
    )
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox, "_docker", docker),
    ):
        await sandbox.reap_orphans()

    rm_calls = [c for c in docker.await_args_list if c.args[0] == "rm"]
    assert rm_calls and "c1" in rm_calls[0].args and "c2" in rm_calls[0].args
    net_rm = [c for c in docker.await_args_list if c.args[:2] == ("network", "rm")]
    assert {c.args[2] for c in net_rm} == {"n1", "n2"}


@pytest.mark.asyncio
async def test_reap_idle_tears_down_idle_sandbox(tmp_path):
    settings = _settings(tmp_path)
    settings.sandbox_idle_ttl = 100
    sandbox._sandboxes["old"] = sandbox.Sandbox("old", "c", "p", "i", "e", last_used=0.0)
    td = AsyncMock()
    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_now", return_value=1000.0),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        await sandbox._reap_idle()
    td.assert_awaited_once_with("old", remove_dir=False)  # soft teardown keeps the dir


@pytest.mark.asyncio
async def test_reap_idle_skips_recently_used(tmp_path):
    settings = _settings(tmp_path)
    settings.sandbox_idle_ttl = 100
    sandbox._sandboxes["fresh"] = sandbox.Sandbox("fresh", "c", "p", "i", "e", last_used=950.0)
    td = AsyncMock()
    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_now", return_value=1000.0),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        await sandbox._reap_idle()
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_reap_idle_skips_in_use_sandbox(tmp_path):
    """A turn that outruns the idle TTL must not be torn down mid-exec: last_used is
    stale (stamped at turn start) but the in-use refcount keeps the reaper off it."""
    settings = _settings(tmp_path)
    settings.sandbox_idle_ttl = 100
    sb = sandbox.Sandbox("busy", "c", "p", "i", "e", last_used=0.0)
    sb.in_use = 1  # a turn is still streaming
    sandbox._sandboxes["busy"] = sb
    td = AsyncMock()
    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_now", return_value=1000.0),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        await sandbox._reap_idle()
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_release_drops_refcount_and_refreshes_clock(tmp_path):
    sb = sandbox.Sandbox("done", "c", "p", "i", "e", last_used=0.0)
    sb.in_use = 1
    sandbox._sandboxes["done"] = sb
    with patch.object(sandbox, "_now", return_value=500.0):
        await sandbox.release("done")
    assert sb.in_use == 0
    assert sb.last_used == 500.0  # idle clock restarts at turn end


@pytest.mark.asyncio
async def test_release_is_noop_when_sandbox_gone(tmp_path):
    # e.g. a session delete hard-tore-down the pair mid-turn; release must not raise.
    sandbox._sandboxes.pop("missing", None)
    await sandbox.release("missing")


@pytest.mark.asyncio
async def test_reap_idle_skips_session_refreshed_under_lock(tmp_path):
    """H1 race: a turn refreshes last_used after the candidate snapshot but before the
    reaper acquires the lock — the under-lock re-check must skip the (now-live) sandbox."""
    settings = _settings(tmp_path)
    settings.sandbox_idle_ttl = 100
    sb = sandbox.Sandbox("racy", "c", "p", "i", "e", last_used=0.0)  # stale at snapshot
    sandbox._sandboxes["racy"] = sb

    class _RefreshingLock:
        async def __aenter__(self) -> "object":
            sb.last_used = 1000.0  # a turn grabbed the lock first and refreshed it
            return self

        async def __aexit__(self, *_: object) -> bool:
            return False

    sandbox._locks["racy"] = _RefreshingLock()  # type: ignore[assignment]
    td = AsyncMock()
    with (
        patch.object(sandbox, "get_settings", return_value=settings),
        patch.object(sandbox, "_now", return_value=1000.0),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        await sandbox._reap_idle()
    td.assert_not_awaited()  # re-check under the lock saw the refresh -> no force-kill


# ---------------------------------------------------------------------------
# Per-user concurrent-sandbox cap (enforce_user_sandbox_cap)
# ---------------------------------------------------------------------------


def _sb(session_id, user, last_used, in_use=0):
    sb = sandbox.Sandbox(session_id, "c", "p", "i", "e", last_used=last_used, user_id=user)
    sb.in_use = in_use
    sandbox._sandboxes[session_id] = sb
    return sb


def _evicted(td: AsyncMock) -> set[str]:
    """Session ids passed to the (mocked) teardown."""
    return {call.args[0] for call in td.await_args_list}


# cap=5 -> hard 5+max(2,1)=7; cap=2 -> hard 2+max(2,0)=4.


@pytest.mark.asyncio
async def test_cap_noop_at_or_below_cap():
    for i in range(4):
        _sb(f"a{i}", "alice", float(i))
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=5),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        # 4 owned + 1 incoming = 5 == cap -> nothing to reclaim.
        await sandbox.enforce_user_sandbox_cap("alice", "a-new")
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_reaps_idle_to_cap_oldest_first():
    for i in range(6):
        _sb(f"a{i}", "alice", float(i * 10))  # a0 oldest .. a5 newest
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=5),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        # 6 owned + 1 incoming = 7; cap 5 -> reap the 2 oldest idle down to 5.
        await sandbox.enforce_user_sandbox_cap("alice", "a-new")
    assert _evicted(td) == {"a0", "a1"}


@pytest.mark.asyncio
async def test_cap_never_reaps_busy():
    for i in range(4):
        _sb(f"a{i}", "alice", float(i), in_use=1)  # all live
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=5),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        # 4 busy + 1 incoming = 5 <= hard 7 -> allowed; nothing idle to reclaim.
        await sandbox.enforce_user_sandbox_cap("alice", "a-new")
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_reaps_idle_and_spares_busy():
    _sb("busy", "alice", 1.0, in_use=1)  # oldest but live -> spared
    _sb("idle1", "alice", 10.0)
    _sb("idle2", "alice", 20.0)
    _sb("idle3", "alice", 30.0)
    _sb("idle4", "alice", 40.0)
    _sb("idle5", "alice", 50.0)
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=5),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        # 6 owned + 1 incoming = 7; cap 5 -> reap 2 oldest IDLE; the live one is spared.
        await sandbox.enforce_user_sandbox_cap("alice", "new")
    assert _evicted(td) == {"idle1", "idle2"}


@pytest.mark.asyncio
async def test_cap_refuses_when_busy_burst_exceeds_hard():
    for i in range(4):
        _sb(f"a{i}", "alice", float(i), in_use=1)  # 4 busy, cap 2 -> hard 4
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=2),
        patch.object(sandbox, "_teardown_unlocked", td),
        pytest.raises(sandbox.SandboxCapExceededError) as exc,
    ):
        # 4 busy + 1 incoming = 5 > hard 4, none reclaimable -> refuse.
        await sandbox.enforce_user_sandbox_cap("alice", "a-new")
    assert exc.value.hard_cap == 4
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_allows_busy_burst_up_to_hard():
    for i in range(3):
        _sb(f"a{i}", "alice", float(i), in_use=1)  # 3 busy, cap 2 -> hard 4
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=2),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        # 3 busy + 1 incoming = 4 == hard -> allowed, nothing to reap.
        await sandbox.enforce_user_sandbox_cap("alice", "a-new")
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_is_per_user():
    for i in range(5):
        _sb(f"a{i}", "alice", float(i))
    for i in range(8):
        _sb(f"b{i}", "bob", float(i))
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=5),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        # Bob's 8 don't count against alice; alice 5 owned, but incoming is one of hers
        # (reuse of a0) -> excluded -> 4 owned + 1 = 5 == cap -> no reap.
        await sandbox.enforce_user_sandbox_cap("alice", "a0")
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_excludes_incoming_session_on_reuse():
    _sb("a1", "alice", 10.0)
    _sb("a2", "alice", 20.0)
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=2),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        # Reusing a1 (cap 2): a1 excluded -> owned 1 (a2) + incoming 1 = 2 == cap -> no reap.
        await sandbox.enforce_user_sandbox_cap("alice", "a1")
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_unlimited_when_zero():
    for i in range(10):
        _sb(f"a{i}", "alice", float(i))
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=0),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        await sandbox.enforce_user_sandbox_cap("alice", "a-new")
    td.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_noop_for_anonymous_user():
    _sb("a1", None, 10.0)
    td = AsyncMock()
    with (
        patch.object(sandbox, "_max_sessions_per_user", return_value=1),
        patch.object(sandbox, "_teardown_unlocked", td),
    ):
        await sandbox.enforce_user_sandbox_cap(None, "a2")
    td.assert_not_awaited()


# --- reset_opencode_store ---------------------------------------------------------


def test_reset_opencode_store_keeps_the_mounted_directory(tmp_path):
    """The store is a bind-mount source: a running container keeps the inode it mounted, so
    a recreated directory is one it can never write its store into again."""
    store = tmp_path / "sid" / "opencode"
    (store / "storage" / "session").mkdir(parents=True)
    (store / "opencode.db").write_text("pre-boundary session")
    (store / "storage" / "session" / "s1.json").write_text("{}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    (store / "link-dir").symlink_to(outside)
    (store / "link-file").symlink_to(outside / "keep.txt")
    inode = store.stat().st_ino

    with patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)):
        sandbox.reset_opencode_store("sid")

    assert store.stat().st_ino == inode
    assert list(store.iterdir()) == []
    assert (outside / "keep.txt").read_text() == "not ours"  # links removed, not followed


def test_reset_opencode_store_without_a_store_is_a_no_op(tmp_path):
    with patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)):
        sandbox.reset_opencode_store("sid")
    assert not (tmp_path / "sid").exists()


def test_reset_opencode_store_raises_when_the_db_survives(tmp_path):
    """A surviving opencode.db is the session `--continue` would resume: never silent."""
    store = tmp_path / "sid" / "opencode"
    store.mkdir(parents=True)
    (store / "opencode.db").write_text("pre-boundary session")
    # Mocked, not chmod: CI runs as root, which ignores directory modes.
    denied = PermissionError(1, "Operation not permitted")
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox, "logger") as log,
        patch.object(sandbox.os, "unlink", side_effect=denied),
        pytest.raises(OSError, match="opencode.db"),
    ):
        sandbox.reset_opencode_store("sid")
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("opencode_store_entry_not_removed",)
    assert log.warning.call_args.kwargs["entry"] == "opencode.db"


def test_reset_opencode_store_raises_on_an_unlistable_store(tmp_path):
    """Unlistable is not empty: an opencode.db behind it is still the session --continue resumes."""
    store = tmp_path / "sid" / "opencode"
    store.mkdir(parents=True)
    (store / "opencode.db").write_text("pre-boundary session")
    with (
        patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)),
        patch.object(sandbox.os, "scandir", side_effect=PermissionError(13, "denied")),
        pytest.raises(OSError, match="opencode.db"),
    ):
        sandbox.reset_opencode_store("sid")


def test_opencode_boundary_sidecar_round_trip(tmp_path):
    """Missing matches only a never-compacted session; a write is atomic and backend-side."""
    (tmp_path / "sid").mkdir()
    with patch.object(sandbox, "get_settings", return_value=_settings(tmp_path)):
        assert sandbox.opencode_store_is_stale("sid", None) is False
        assert sandbox.opencode_store_is_stale("sid", "b1") is True
        sandbox.record_opencode_boundary("sid", "b1")
        assert sandbox.opencode_store_is_stale("sid", "b1") is False
        assert sandbox.opencode_store_is_stale("sid", "b2") is True
        assert sandbox.opencode_store_is_stale("sid", None) is True
        sandbox.record_opencode_boundary("sid", None)
        assert sandbox.opencode_store_is_stale("sid", None) is False
    # Beside the mounts, never inside one of them.
    assert sorted(p.name for p in (tmp_path / "sid").iterdir()) == ["opencode.boundary"]
