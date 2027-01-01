"""The packaged service does not support local machines. Use Tether, a machine address, or SSH instead."""

import ast
import asyncio
import copy
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fastapi
import fastapi.routing

from tests.open_webui_household_source_fixture import (
    materialize_exact_open_webui_source,
)
from tests.open_webui_local_machines_runtime import (
    REFUSE_LOCAL_PATCH,
    LocalMachinesOpenWebUI,
    add_local_machines_fixture,
    asgi_request,
    load_upstream_env,
)
from tests.open_webui_machine_copy_runtime import COPY_PATCH, add_supplement
from tests.open_webui_rag_gate_runtime import (
    PACKAGE_DIR,
    RAG_GATE,
    RAG_PATCH,
    Config,
    run,
)
from tests.test_open_webui_package import environment_assignments

SETTLED_ERROR = (
    "The packaged service does not support local machines. "
    "Use Tether, a machine address, or SSH instead."
)
LOCAL_ID = "m_11111111"
SSH_ID = "m_22222222"
LOCAL_RUNTIME_ID = "m_33333333"
SSH_RUNTIME_ID = "m_44444444"
LOCAL_RUNTIME_HOST = f"{LOCAL_RUNTIME_ID.replace('_', '-')}.runtime.localhost"
SSH_RUNTIME_HOST = f"{SSH_RUNTIME_ID.replace('_', '-')}.runtime.localhost"
FIXTURE_API_KEY = "fixture_api_key_000000000000000000000000"
SSH_TARGET = {
    "host": "machine.invalid",
    "port": 22,
    "username": "fixture",
    "host_key": (
        "ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAIFixtureHostKeyData000000000000000000000000"
    ),
}
PATCHED_FILES = (
    "backend/open_webui/routers/machines.py",
    "backend/open_webui/routers/runtimes.py",
    "backend/open_webui/utils/machines/local.py",
    "backend/open_webui/utils/machines/managed.py",
)


class _FakeRelayStream:
    """In-process Tether stream for pass-through tests."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
        self.closed = False
        self.presence = {"connection": "conn-1"}

    def set_timeout(self, timeout):
        self.timeout = timeout

    async def send(self, kind, data=b"", **fields):
        self.sent.append((kind, data, fields))

    async def receive(self):
        return self.responses.pop(0)

    async def consumed(self, _count):
        pass

    async def close(self):
        self.closed = True


class _FakeSSHStdin:
    def __init__(self):
        self.written = []
        self.eof = False

    def write(self, data):
        self.written.append(data)

    def write_eof(self):
        self.eof = True


class _FakeSSHProcess:
    def __init__(self, lines):
        self.stdin = _FakeSSHStdin()
        self._lines = list(lines)
        self.exit_status = 0
        self.closed = False

    @property
    def stdout(self):
        async def _iter():
            for line in self._lines:
                yield line

        return _iter()

    async def wait(self):
        return self.exit_status

    def close(self):
        self.closed = True


class _FakeSSHConnection:
    """In-process SSH connection for pass-through tests."""

    def __init__(self, *, stdout="", bootstrap_root=""):
        self.stdout = stdout
        self.bootstrap_root = bootstrap_root
        self.scripts = []
        self.forwarded = []
        self.processes = []
        self.closed = False

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None

    async def run(self, _command, *, input="", check=False):
        self.scripts.append(input)
        return SimpleNamespace(exit_status=0, stdout=self.stdout, stderr="")

    async def create_process(self, _command, **_kwargs):
        proc = _FakeSSHProcess(
            [
                f"OPEN_WEBUI:root:{self.bootstrap_root}\n",
                "OPEN_WEBUI:version:0.17.21\n",
            ]
        )
        self.processes.append(proc)
        return proc

    async def forward_local_path(self, local_path, remote_path):
        self.forwarded.append((local_path, remote_path))


class LocalMachinesTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.webui = LocalMachinesOpenWebUI()
        cls.addClassCleanup(cls.webui.close)
        cls.session_pool = cls.webui["utils.session_pool"]
        cls.tether = cls.webui["utils.tether"]
        cls.machines = cls.webui["utils.machines"]
        cls.local = cls.webui["utils.machines.local"]
        cls.ssh = cls.webui["utils.machines.ssh"]
        cls.managed = cls.webui["utils.machines.managed"]
        cls.runtimes = cls.webui["utils.runtimes"]
        cls.machines_router = cls.webui["routers.machines"]
        cls.runtimes_router = cls.webui["routers.runtimes"]

    def setUp(self):
        Config.values = {}
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.local_base = Path(self.temp_dir.name) / "local-machines"
        self.replace(self.local, "BASE", self.local_base)
        self.subprocess_exec = mock.AsyncMock(
            side_effect=AssertionError("unexpected subprocess")
        )
        self.replace(asyncio, "create_subprocess_exec", self.subprocess_exec)
        self.admin = SimpleNamespace(id="fixture-admin", role="admin")
        self.addCleanup(self._reset_state)

        self.local_machine = {
            "id": LOCAL_ID,
            "name": "Local Machine",
            "url": f"local://{LOCAL_ID}",
            "auth_type": "bearer",
            "key": FIXTURE_API_KEY,
            "enabled": True,
            "config": {"access_grants": []},
            "local": {
                "root": str(Path(self.temp_dir.name) / "stored-local" / LOCAL_ID),
                "start_dir": str(Path(self.temp_dir.name) / "work"),
                "flags": "",
                "version": "0.17.21",
                "requested_version": "latest",
                "deps": [],
                "packages": [],
                "transport": None,
                "status": "ready",
                "error": None,
                "warning": None,
            },
        }
        self.ssh_machine = {
            "id": SSH_ID,
            "name": "SSH Machine",
            "url": f"ssh://{SSH_ID}",
            "auth_type": "bearer",
            "key": FIXTURE_API_KEY,
            "enabled": True,
            "config": {"access_grants": []},
            "ssh": {
                **SSH_TARGET,
                "root": f"/home/fixture/.open-webui/{SSH_ID}",
                "start_dir": "",
                "flags": "",
                "version": "0.17.21",
                "requested_version": "latest",
                "deps": [],
                "packages": [],
                "transport": "streamlocal",
                "status": "ready",
                "error": None,
                "warning": None,
            },
        }
        self.local_runtime = {
            "id": LOCAL_RUNTIME_ID,
            "local": {},
            "type": "ollama",
            "name": "Local Runtime",
            "port": 11434,
            "root": str(Path(self.temp_dir.name) / "stored-runtime" / LOCAL_RUNTIME_ID),
            "status": "ready",
            "enabled": True,
        }
        self.ssh_runtime = {
            "id": SSH_RUNTIME_ID,
            "ssh": dict(SSH_TARGET),
            "type": "ollama",
            "name": "SSH Runtime",
            "port": 11434,
            "root": f"/home/fixture/.open-webui/runtimes/{SSH_RUNTIME_ID}",
            "status": "ready",
            "enabled": True,
        }

    def _reset_state(self):
        self.managed.tunnels.open.clear()
        self.managed.tunnels.opening.clear()
        self.runtimes.reach.listeners.clear()
        self.runtimes.reach.servers.clear()
        self.runtimes.reach.conns.clear()
        self.runtimes.reach.locks.clear()
        self.machines_router._ssh_tasks.clear()
        self.runtimes_router._tasks.clear()

    def replace(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def make_app(self, *, include_runtimes: bool = False) -> fastapi.FastAPI:
        app = fastapi.FastAPI()
        app.include_router(self.machines_router.router, prefix="/api/v1/machines")
        if include_runtimes:
            app.include_router(self.runtimes_router.router, prefix="/api/v1/runtimes")
        return app


class LocalHostRefusalTests(LocalMachinesTestCase):
    def test_local_host_refuses_context_start_and_shell(self):
        async def enter_context():
            async with self.local.LocalHost():
                pass

        with self.assertRaises(self.machines.MachineError) as context_error:
            run(enter_context())
        self.assertEqual(str(context_error.exception), SETTLED_ERROR)

        with self.assertRaises(self.machines.MachineError) as start_error:
            run(self.local.LocalHost().start("echo test\n"))
        self.assertEqual(str(start_error.exception), SETTLED_ERROR)

        with self.assertRaises(self.machines.MachineError) as shell_error:
            run(self.local.LocalHost().sh("echo test\n"))
        self.assertEqual(str(shell_error.exception), SETTLED_ERROR)

        self.subprocess_exec.assert_not_called()
        self.assertFalse(self.local_base.exists())

    def test_open_host_refuses_local_machine_and_local_runtime(self):
        for target in (self.local_machine, self.local_runtime):
            with self.subTest(target=target["id"]):

                async def open_and_enter(entry=target):
                    async with await self.managed.open_host(entry):
                        pass

                with self.assertRaises(self.machines.MachineError) as error:
                    run(open_and_enter())
                self.assertEqual(str(error.exception), SETTLED_ERROR)

        self.subprocess_exec.assert_not_called()
        self.assertFalse(self.local_base.exists())

    def test_stored_local_machine_is_not_started_when_used_and_stays_stored(self):
        Config.values["machines.connections"] = [copy.deepcopy(self.local_machine)]

        with self.assertRaises(self.machines.MachineError) as tunnel_error:
            run(self.managed.tunnels.socket_for(LOCAL_ID))
        self.assertEqual(str(tunnel_error.exception), SETTLED_ERROR)

        async def use_client():
            async with self.machines.get_machine_client(
                f"local://{LOCAL_ID}"
            ) as client:
                await client.get(f"local://{LOCAL_ID}/files/cwd")

        with self.assertRaises(sys.modules["aiohttp"].ClientConnectionError) as error:
            run(use_client())
        self.assertIn(SETTLED_ERROR, str(error.exception))

        self.subprocess_exec.assert_not_called()
        self.assertFalse(self.local_base.exists())
        self.assertEqual(self.managed.tunnels.open, {})
        self.assertEqual(Config.values["machines.connections"], [self.local_machine])

    def test_stored_local_runtime_is_not_started_when_used_and_stays_stored(self):
        Config.values["runtimes"] = [copy.deepcopy(self.local_runtime)]

        with self.assertRaises(self.machines.MachineError) as reach_error:
            run(self.runtimes.reach.port_for(LOCAL_RUNTIME_HOST))
        self.assertEqual(str(reach_error.exception), SETTLED_ERROR)

        resolver = self.session_pool.RuntimeResolver()
        with self.assertRaises(OSError) as resolver_error:
            run(resolver.resolve(LOCAL_RUNTIME_HOST))
        self.assertIn(SETTLED_ERROR, str(resolver_error.exception))

        self.subprocess_exec.assert_not_called()
        self.assertFalse(self.local_base.exists())
        self.assertEqual(self.runtimes.reach.listeners, {})
        self.assertEqual(Config.values["runtimes"], [self.local_runtime])

    def test_provision_refuses_local_machines_and_leaves_stored_entry_untouched(self):
        Config.values["machines.connections"] = [copy.deepcopy(self.local_machine)]
        default_start_dir = self.replace(
            self.local,
            "default_start_dir",
            mock.MagicMock(side_effect=AssertionError("unexpected default_start_dir")),
        )
        emitted = []

        async def record_step(_admin_id, _machine_id, value, **extra):
            emitted.append((value, extra))

        self.replace(self.managed, "emit_step", record_step)
        drop_tunnel = self.replace(
            self.managed.tunnels,
            "drop",
            mock.AsyncMock(side_effect=AssertionError("unexpected tunnel drop")),
        )

        cases = (
            (
                "stored_local_with_ssh_target",
                LOCAL_ID,
                {
                    "name": "Reprovision Local",
                    "target": dict(SSH_TARGET),
                    "start_dir": "",
                },
            ),
            ("stored_local_upgrade", LOCAL_ID, {}),
            (
                "new_local",
                "m_66666666",
                {"name": "New Local", "is_local": True},
            ),
        )
        for label, machine_id, kwargs in cases:
            with self.subTest(case=label):
                with self.assertRaises(self.machines.MachineError) as error:
                    run(
                        self.managed.provision(
                            SimpleNamespace(), machine_id, self.admin.id, **kwargs
                        )
                    )
                self.assertEqual(str(error.exception), SETTLED_ERROR)
                self.assertEqual(
                    Config.values["machines.connections"], [self.local_machine]
                )

        default_start_dir.assert_not_called()
        drop_tunnel.assert_not_called()
        self.assertEqual(emitted, [])
        self.subprocess_exec.assert_not_called()
        self.assertFalse(self.local_base.exists())


class LocalMachineRoutesTests(LocalMachinesTestCase):
    def test_local_create_and_defaults_routes_refuse_at_once(self):
        app = self.make_app()
        self.replace(self.machines_router, "ENABLE_TOOL_SERVERS", True)
        default_start_dir = self.replace(
            self.local,
            "default_start_dir",
            mock.MagicMock(side_effect=AssertionError("unexpected default_start_dir")),
        )
        ssh_start = self.replace(
            self.machines_router,
            "_ssh_start",
            mock.MagicMock(side_effect=AssertionError("unexpected background task")),
        )

        status, body = run(asgi_request(app, "GET", "/api/v1/machines/local"))
        self.assertEqual(status, 400)
        self.assertEqual(body, {"detail": SETTLED_ERROR})
        default_start_dir.assert_not_called()

        for stored in ([], [copy.deepcopy(self.local_machine)]):
            with self.subTest(stored_count=len(stored)):
                Config.values["machines.connections"] = copy.deepcopy(stored)
                status, body = run(
                    asgi_request(
                        app,
                        "POST",
                        "/api/v1/machines/local",
                        body={"id": LOCAL_ID, "name": "Local"},
                    )
                )
                self.assertEqual(status, 400)
                self.assertEqual(body, {"detail": SETTLED_ERROR})
                self.assertEqual(Config.values["machines.connections"], stored)

        ssh_start.assert_not_called()
        self.assertEqual(self.machines_router._ssh_tasks, set())
        self.subprocess_exec.assert_not_called()

    def test_every_lifecycle_step_on_stored_local_machine_is_refused(self):
        app = self.make_app()
        Config.values["machines.connections"] = [copy.deepcopy(self.local_machine)]
        ssh_start = self.replace(
            self.machines_router,
            "_ssh_start",
            mock.MagicMock(side_effect=AssertionError("unexpected background task")),
        )

        steps = (
            (
                "POST",
                "/api/v1/machines/ssh",
                {**SSH_TARGET, "id": LOCAL_ID, "name": "Reprovision Local"},
            ),
            ("POST", f"/api/v1/machines/managed/{LOCAL_ID}/upgrade", {}),
            (
                "POST",
                f"/api/v1/machines/managed/{LOCAL_ID}/install",
                {"deps": ["browser"], "packages": []},
            ),
            (
                "POST",
                f"/api/v1/machines/managed/{LOCAL_ID}/configure",
                {"start_dir": "", "flags": ""},
            ),
            ("POST", f"/api/v1/machines/managed/{LOCAL_ID}/restart", None),
            ("GET", f"/api/v1/machines/managed/{LOCAL_ID}/logs", None),
            ("DELETE", f"/api/v1/machines/managed/{LOCAL_ID}", None),
        )
        for method, path, payload in steps:
            with self.subTest(method=method, path=path):
                status, body = run(asgi_request(app, method, path, body=payload))
                self.assertEqual(status, 400)
                self.assertEqual(body, {"detail": SETTLED_ERROR})
                self.assertEqual(
                    Config.values["machines.connections"], [self.local_machine]
                )

        # Direct managed.install keeps the exact settled message without appending a hint.
        emitted = []

        async def record_step(_admin_id, _machine_id, value, **extra):
            emitted.append((value, extra))

        self.replace(self.managed, "emit_step", record_step)
        with self.assertLogs(self.managed.log, "ERROR"):
            run(
                self.managed.install(
                    SimpleNamespace(), LOCAL_ID, self.admin.id, ["browser"], []
                )
            )
        self.assertEqual(emitted[-1], ("error", {"message": SETTLED_ERROR}))

        ssh_start.assert_not_called()
        self.assertEqual(self.machines_router._ssh_tasks, set())
        self.subprocess_exec.assert_not_called()

    def test_force_delete_removes_stored_local_machine_without_running_a_script(self):
        app = self.make_app()
        Config.values["machines.connections"] = [copy.deepcopy(self.local_machine)]

        status, body = run(
            asgi_request(
                app,
                "DELETE",
                f"/api/v1/machines/managed/{LOCAL_ID}",
                query_string=b"force=true",
            )
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": True})
        self.assertEqual(Config.values["machines.connections"], [])
        self.subprocess_exec.assert_not_called()

    def test_local_runtime_routes_refuse_when_mounted(self):
        app = self.make_app(include_runtimes=True)
        runtime_start = self.replace(
            self.runtimes_router,
            "_start",
            mock.MagicMock(side_effect=AssertionError("unexpected background task")),
        )

        status, body = run(
            asgi_request(
                app,
                "POST",
                "/api/v1/runtimes/probe",
                body={"id": LOCAL_RUNTIME_ID},
            )
        )
        self.assertEqual(status, 400)
        self.assertEqual(body, {"detail": SETTLED_ERROR})

        status, body = run(
            asgi_request(
                app,
                "POST",
                "/api/v1/runtimes/",
                body={
                    "id": LOCAL_RUNTIME_ID,
                    "type": "ollama",
                    "name": "Local",
                    "port": 11434,
                },
            )
        )
        self.assertEqual(status, 400)
        self.assertEqual(body, {"detail": SETTLED_ERROR})
        self.assertEqual(Config.values.get("runtimes"), None)

        Config.values["runtimes"] = [copy.deepcopy(self.local_runtime)]
        for method, path in (
            ("POST", f"/api/v1/runtimes/{LOCAL_RUNTIME_ID}/update"),
            ("POST", f"/api/v1/runtimes/{LOCAL_RUNTIME_ID}/restart"),
            ("DELETE", f"/api/v1/runtimes/{LOCAL_RUNTIME_ID}"),
        ):
            with self.subTest(method=method, path=path):
                status, body = run(asgi_request(app, method, path))
                self.assertEqual(status, 400)
                self.assertEqual(body, {"detail": SETTLED_ERROR})
                self.assertEqual(Config.values["runtimes"], [self.local_runtime])

        status, body = run(
            asgi_request(
                app,
                "DELETE",
                f"/api/v1/runtimes/{LOCAL_RUNTIME_ID}",
                query_string=b"force=true",
            )
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": True})
        self.assertEqual(Config.values["runtimes"], [])

        runtime_start.assert_not_called()
        self.assertEqual(self.runtimes_router._tasks, set())
        self.subprocess_exec.assert_not_called()


class RuntimesProfileTests(LocalMachinesTestCase):
    def test_packaged_profile_pins_enable_runtimes_false_and_omits_its_routes(self):
        packaged = environment_assignments(
            (PACKAGE_DIR / "open-webui.env").read_text(encoding="utf-8")
        )
        self.assertEqual(packaged.get("ENABLE_RUNTIMES"), "false")

        backend = self.webui.source / "backend"
        base_env = {
            **packaged,
            "FROM_INIT_PY": "false",
            "WEBUI_SECRET_KEY": "fixture-secret",
            "DATA_DIR": self.temp_dir.name,
            "STATIC_DIR": self.temp_dir.name,
            "FRONTEND_BUILD_DIR": self.temp_dir.name,
            "DATABASE_URL": f"sqlite:///{self.temp_dir.name}/webui.db",
        }
        self.assertEqual(load_upstream_env(backend, base_env), (True, False))

        # ENABLE_RUNTIMES=false holds even when OFFLINE_MODE is off.
        offline_false, runtimes_pinned_off = load_upstream_env(
            backend, {**base_env, "OFFLINE_MODE": "false"}
        )
        self.assertFalse(offline_false)
        self.assertFalse(runtimes_pinned_off)

        # Control: without ENABLE_RUNTIMES set and with OFFLINE_MODE off, upstream turns it on.
        without_pin = {k: v for k, v in base_env.items() if k != "ENABLE_RUNTIMES"}
        without_pin["OFFLINE_MODE"] = "false"
        self.assertEqual(load_upstream_env(backend, without_pin), (False, True))

        # Check upstream main.py's exact router mounting statement.
        main_path = backend / "open_webui" / "main.py"
        tree = ast.parse(main_path.read_text(encoding="utf-8"))
        runtime_mounts = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
            and "runtimes" in ast.unparse(node)
        ]
        self.assertEqual(len(runtime_mounts), 1)
        runtimes_ifs = [
            stmt
            for stmt in tree.body
            if isinstance(stmt, ast.If)
            and isinstance(stmt.test, ast.Name)
            and stmt.test.id == "ENABLE_RUNTIMES"
        ]
        self.assertEqual(len(runtimes_ifs), 1)
        runtimes_if = runtimes_ifs[0]
        self.assertEqual(runtimes_if.orelse, [])
        self.assertEqual(len(runtimes_if.body), 1)
        self.assertIn(runtime_mounts[0], list(ast.walk(runtimes_if.body[0])))

        machines_stmt = next(
            stmt
            for stmt in tree.body
            if isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and stmt.value.func.attr == "include_router"
            and "machines.router" in ast.unparse(stmt.value)
        )

        def mount_app(enable_runtimes: bool) -> fastapi.FastAPI:
            app = fastapi.FastAPI()
            exec(
                compile(
                    ast.Module(body=[machines_stmt, runtimes_if], type_ignores=[]),
                    str(main_path),
                    "exec",
                ),
                {
                    "app": app,
                    "ENABLE_RUNTIMES": enable_runtimes,
                    "machines": self.machines_router,
                    "runtimes": self.runtimes_router,
                },
            )
            return app

        def mounted_paths(app: fastapi.FastAPI) -> set[str]:
            iter_contexts = getattr(fastapi.routing, "iter_route_contexts", None)
            if iter_contexts is not None:
                return {
                    context.path
                    for context in iter_contexts(app.routes)
                    if context.path is not None
                }
            paths: set[str] = set()
            for route in app.routes:
                if hasattr(route, "effective_route_contexts"):
                    for context in route.effective_route_contexts():
                        target = getattr(context, "starlette_route", None) or context
                        path = getattr(target, "path", None)
                        if path is not None:
                            paths.add(path)
                else:
                    paths.add(route.path)
            return paths

        packaged_app = mount_app(runtimes_pinned_off)
        packaged_paths = mounted_paths(packaged_app)
        self.assertIn("/api/v1/machines/local", packaged_paths)
        self.assertEqual(
            [path for path in packaged_paths if path.startswith("/api/v1/runtimes")],
            [],
        )
        for method, path, payload in (
            ("GET", "/api/v1/runtimes/", None),
            ("POST", "/api/v1/runtimes/probe", {"id": LOCAL_RUNTIME_ID}),
            (
                "POST",
                "/api/v1/runtimes/",
                {
                    "id": LOCAL_RUNTIME_ID,
                    "type": "ollama",
                    "name": "Local",
                    "port": 11434,
                },
            ),
        ):
            status, _ = run(asgi_request(packaged_app, method, path, body=payload))
            self.assertEqual(status, 404, f"{method} {path}")

        enabled_app = mount_app(True)
        enabled_paths = mounted_paths(enabled_app)
        self.assertIn("/api/v1/runtimes/probe", enabled_paths)
        self.assertIn("/api/v1/runtimes/", enabled_paths)


class OtherMachineKindsPassTests(LocalMachinesTestCase):
    def test_tether_machine_passes_through_get_machine_client(self):
        stream = _FakeRelayStream(
            [
                (
                    {
                        "type": "http-response",
                        "status": 200,
                        "headers": {"Content-Type": "application/json"},
                    },
                    b"",
                ),
                ({"type": "data"}, b'{"cwd":"/workspace"}'),
                ({"type": "end"}, b""),
            ]
        )
        open_stream = self.replace(
            self.tether.hub, "open", mock.AsyncMock(return_value=stream)
        )

        async def call_tether():
            client = self.machines.get_machine_client(
                "tether://device-1", user_id="fixture-user", service="open_terminal"
            )
            self.assertIsInstance(client, self.tether.RelayClient)
            async with client:
                async with client.get("tether://device-1/files/cwd") as response:
                    return response.status, await response.json()

        status, payload = run(call_tether())
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"cwd": "/workspace"})
        open_stream.assert_awaited_once_with("fixture-user", "device-1", "open_terminal")
        self.assertEqual(stream.sent[0][0], "http-open")
        self.assertEqual(stream.sent[0][2]["path"], "/files/cwd")
        self.subprocess_exec.assert_not_called()

    def test_address_machine_passes_through_get_machine_client(self):
        aiohttp = sys.modules["aiohttp"]

        async def call_address():
            client = self.machines.get_machine_client(
                "https://machine.invalid",
                timeout=aiohttp.ClientTimeout(total=10),
            )
            self.assertIsInstance(client, aiohttp.ClientSession)
            async with client:
                async with client.get("https://machine.invalid/files/cwd") as response:
                    return response.status, await response.json(), list(client.requests)

        status, payload, requests = run(call_address())
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(requests[0][:2], ("GET", "https://machine.invalid/files/cwd"))
        self.subprocess_exec.assert_not_called()

    def test_ssh_machine_passes_through_create_open_host_tunnel_and_lifecycle(self):
        app = self.make_app()
        Config.values["machines.connections"] = [copy.deepcopy(self.ssh_machine)]
        self.replace(
            self.ssh, "machine_key", mock.AsyncMock(return_value="fixture-ssh-key")
        )
        self.replace(self.managed, "_wait_healthy", mock.AsyncMock())

        host = run(self.managed.open_host(self.ssh_machine))
        self.assertIsInstance(host, self.ssh.SSHHost)

        conn = _FakeSSHConnection(
            stdout="ssh log line\n",
            bootstrap_root=self.ssh_machine["ssh"]["root"],
        )
        self.replace(self.ssh, "connect", mock.AsyncMock(return_value=conn))

        async def use_ssh_client():
            client = self.machines.get_machine_client(f"ssh://{SSH_ID}")
            self.assertIsInstance(client, self.managed.MachineClient)
            async with client:
                async with client.get(f"ssh://{SSH_ID}/files/cwd") as response:
                    return (
                        response.status,
                        await response.json(),
                        client.session.connector,
                    )

        status, payload, connector = run(use_ssh_client())
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True})
        self.assertIsInstance(connector, sys.modules["aiohttp"].UnixConnector)
        self.assertEqual(len(conn.forwarded), 1)

        # Create, upgrade, and install routes accept SSH machines and schedule work.
        provision_mock = mock.AsyncMock()
        install_mock = mock.AsyncMock()
        with (
            mock.patch.object(self.managed, "provision", provision_mock),
            mock.patch.object(self.managed, "install", install_mock),
        ):

            async def run_async_routes():
                create_res = await asgi_request(
                    app,
                    "POST",
                    "/api/v1/machines/ssh",
                    body={
                        **SSH_TARGET,
                        "id": "m_55555555",
                        "name": "New SSH",
                    },
                )
                recreate_res = await asgi_request(
                    app,
                    "POST",
                    "/api/v1/machines/ssh",
                    body={
                        **SSH_TARGET,
                        "id": SSH_ID,
                        "name": "Existing SSH",
                    },
                )
                upgrade_res = await asgi_request(
                    app,
                    "POST",
                    f"/api/v1/machines/managed/{SSH_ID}/upgrade",
                    body={},
                )
                install_res = await asgi_request(
                    app,
                    "POST",
                    f"/api/v1/machines/managed/{SSH_ID}/install",
                    body={"deps": ["browser"], "packages": []},
                )
                if self.machines_router._ssh_tasks:
                    await asyncio.gather(*list(self.machines_router._ssh_tasks))
                return create_res, recreate_res, upgrade_res, install_res

            create_res, recreate_res, upgrade_res, install_res = run(run_async_routes())

        self.assertEqual(create_res, (200, {"id": "m_55555555", "status": "installing"}))
        self.assertEqual(recreate_res, (200, {"id": SSH_ID, "status": "installing"}))
        self.assertEqual(upgrade_res, (200, {"id": SSH_ID, "status": "installing"}))
        self.assertEqual(install_res, (200, {"id": SSH_ID, "status": "installing"}))
        self.assertEqual(provision_mock.await_count, 3)
        self.assertEqual(install_mock.await_count, 1)

        with mock.patch.object(
            self.ssh, "detect_transport", mock.AsyncMock(return_value="streamlocal")
        ):
            run(self.managed.provision(SimpleNamespace(), SSH_ID, self.admin.id))
        self.assertEqual(
            Config.values["machines.connections"][0]["ssh"]["status"], "ready"
        )
        self.assertIsNone(Config.values["machines.connections"][0]["ssh"]["error"])

        # Configure, restart, logs, and uninstall pass through SSHHost.
        status, body = run(
            asgi_request(
                app,
                "POST",
                f"/api/v1/machines/managed/{SSH_ID}/configure",
                body={"start_dir": "/home/fixture/project", "flags": ""},
            )
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": True})
        self.assertEqual(
            Config.values["machines.connections"][0]["ssh"]["start_dir"],
            "/home/fixture/project",
        )

        status, body = run(
            asgi_request(app, "POST", f"/api/v1/machines/managed/{SSH_ID}/restart")
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": True})

        status, body = run(
            asgi_request(app, "GET", f"/api/v1/machines/managed/{SSH_ID}/logs")
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"logs": "ssh log line\n"})

        status, body = run(
            asgi_request(app, "DELETE", f"/api/v1/machines/managed/{SSH_ID}")
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": True})
        self.assertEqual(Config.values["machines.connections"], [])
        self.subprocess_exec.assert_not_called()

    def test_ssh_runtime_passes_through_when_mounted(self):
        app = self.make_app(include_runtimes=True)
        self.replace(
            self.ssh, "machine_key", mock.AsyncMock(return_value="fixture-ssh-key")
        )
        conn = _FakeSSHConnection(stdout="os=Linux\narch=x86_64\nport=11434\n")
        self.replace(self.ssh, "connect", mock.AsyncMock(return_value=conn))
        self.replace(
            self.runtimes,
            "offers",
            mock.AsyncMock(
                return_value={
                    "ollama": {
                        "type": "ollama",
                        "name": "Ollama",
                        "available": True,
                        "files": [],
                    }
                }
            ),
        )

        status, body = run(
            asgi_request(
                app,
                "POST",
                "/api/v1/runtimes/probe",
                body={"id": SSH_RUNTIME_ID, "ssh": SSH_TARGET},
            )
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["system"], "Linux x86_64")

        install_mock = mock.AsyncMock()
        with mock.patch.object(self.runtimes, "install", install_mock):

            async def post_ssh_runtime():
                response = await asgi_request(
                    app,
                    "POST",
                    "/api/v1/runtimes/",
                    body={
                        "id": SSH_RUNTIME_ID,
                        "ssh": SSH_TARGET,
                        "type": "ollama",
                        "name": "SSH Runtime",
                        "port": 11434,
                    },
                )
                if self.runtimes_router._tasks:
                    await asyncio.gather(*list(self.runtimes_router._tasks))
                return response

            status, body = run(post_ssh_runtime())

        self.assertEqual(status, 200)
        self.assertEqual(body["id"], SSH_RUNTIME_ID)
        self.assertEqual(body["status"], "installing")
        install_mock.assert_awaited_once()

        Config.values["runtimes"] = [copy.deepcopy(self.ssh_runtime)]
        fake_server = SimpleNamespace(
            sockets=[SimpleNamespace(getsockname=lambda: ("127.0.0.1", 43210))],
            close=mock.MagicMock(),
        )
        with mock.patch.object(
            asyncio, "start_server", mock.AsyncMock(return_value=fake_server)
        ):
            port = run(self.runtimes.reach.port_for(SSH_RUNTIME_HOST))
        self.assertEqual(port, 43210)
        run(self.runtimes.reach.drop(SSH_RUNTIME_ID))
        self.subprocess_exec.assert_not_called()


class RefuseLocalMachinesPatchFileTests(unittest.TestCase):
    def test_patch_is_bound_to_exact_source_and_touches_only_local_machine_paths(self):
        patch = REFUSE_LOCAL_PATCH.read_text(encoding="utf-8")
        self.assertIn(
            "Open WebUI commit: dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5", patch
        )
        self.assertIn(
            "Open WebUI 0.14.3 sdist SHA-256: "
            "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89",
            patch,
        )
        self.assertIn(SETTLED_ERROR, patch)
        # Compare whole lines, so a renamed, added, or deleted file fails too.
        for pattern, expected in (
            (r"^diff --git .*$", "diff --git a/{0} b/{0}"),
            (r"^--- .*$", "--- a/{0}"),
            (r"^\+\+\+ .*$", "+++ b/{0}"),
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(
                    sorted(re.findall(pattern, patch, re.MULTILINE)),
                    [expected.format(path) for path in PATCHED_FILES],
                )

    def test_patch_applies_after_0005_and_0015_with_the_recipes_command_and_compiles(
        self,
    ):
        temporary, source_root = materialize_exact_open_webui_source("0.14.3")
        self.addCleanup(temporary.cleanup)
        add_supplement(source_root)
        add_local_machines_fixture(source_root)
        shutil.copyfile(
            RAG_GATE, source_root / "backend/open_webui/retrieval/rag_gate.py"
        )
        for patch in (RAG_PATCH, COPY_PATCH, REFUSE_LOCAL_PATCH):
            applied = subprocess.run(
                ["patch", "--batch", "--fuzz=0", "-Np1", "-i", str(patch)],
                cwd=source_root,
                text=True,
                capture_output=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        for relative in PATCHED_FILES:
            path = source_root / relative
            source = path.read_text(encoding="utf-8")
            compile(source, str(path), "exec")


if __name__ == "__main__":
    unittest.main()
