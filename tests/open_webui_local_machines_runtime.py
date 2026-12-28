"""Import Open WebUI 0.14.3's machine and runtime modules with patch 0014 applied."""

import asyncio
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

import fastapi

from tests.open_webui_household_source_fixture import (
    FIXTURE_ROOT,
    materialize_exact_open_webui_source,
)
from tests.open_webui_machine_copy_runtime import add_supplement
from tests.open_webui_rag_gate_runtime import PACKAGE_DIR, Config

REFUSE_LOCAL_PATCH = PACKAGE_DIR / "0014-refuse-local-machines.patch"

# Unpatched files from upstream's v0.14.3 tag, at their paths in the source tree.
LOCAL_MACHINES_FIXTURE = (
    FIXTURE_ROOT / "open-webui-0.14.3-pristine-local-machines.tar.gz"
)
LOCAL_MACHINES_FIXTURE_SHA256 = "c2199c471a3b8be2c822d0987e547dc5bcd772112d34b6b739413522da0ba225"
LOCAL_MACHINES_FIXTURE_FILES = frozenset(
    {
        "backend/open_webui/env.py",
        "backend/open_webui/routers/machines.py",
        "backend/open_webui/routers/runtimes.py",
        "backend/open_webui/utils/machines/bootstrap.sh",
        "backend/open_webui/utils/machines/local.py",
        "backend/open_webui/utils/machines/managed.py",
        "backend/open_webui/utils/machines/ssh.py",
        "backend/open_webui/utils/runtimes/__init__.py",
        "backend/open_webui/utils/runtimes/install.sh",
        "backend/open_webui/utils/runtimes/probe.sh",
        "backend/open_webui/utils/runtimes/pull.sh",
        "backend/open_webui/utils/session_pool.py",
        "backend/open_webui/utils/tether.py",
    }
)
LOCAL_MACHINE_MODULES = (
    "open_webui.utils.session_pool",
    "open_webui.utils.tether",
    "open_webui.utils.machines",
    "open_webui.utils.machines.local",
    "open_webui.utils.machines.ssh",
    "open_webui.utils.machines.managed",
    "open_webui.utils.runtimes",
    "open_webui.routers.machines",
    "open_webui.routers.runtimes",
)
STUBBED_PACKAGES = frozenset(
    {
        "aiohttp",
        "asyncssh",
        "bs4",
        "cryptography",
        "dotenv",
        "markdown",
        "multidict",
        "open_webui",
        "yarl",
    }
)


def add_local_machines_fixture(source_root: Path) -> None:
    """Add the local-machine fixture files to a materialized 0.14.3 source tree."""

    digest = hashlib.sha256(LOCAL_MACHINES_FIXTURE.read_bytes()).hexdigest()
    if digest != LOCAL_MACHINES_FIXTURE_SHA256:
        raise RuntimeError(
            f"Open WebUI local-machines fixture digest mismatch: {digest}"
        )
    with tarfile.open(LOCAL_MACHINES_FIXTURE, mode="r:gz") as archive:
        members = archive.getmembers()
        files = frozenset(member.name for member in members if member.isfile())
        if files != LOCAL_MACHINES_FIXTURE_FILES:
            raise RuntimeError("Open WebUI local-machines fixture member set mismatch")
        if any(not (member.isfile() or member.isdir()) for member in members):
            raise RuntimeError(
                "Open WebUI local-machines fixture contains an unsafe member"
            )
        archive.extractall(source_root, filter="data")
    if any(not (source_root / relative).is_file() for relative in files):
        raise RuntimeError("Open WebUI local-machines fixture extraction is incomplete")


class _StubValue:
    def __init__(self, *_args, **fields):
        vars(self).update(fields)

    @classmethod
    def __get_pydantic_core_schema__(cls, _source, _handler):
        from pydantic_core import core_schema

        return core_schema.any_schema()


class _StubConstant(str):
    __slots__ = ()

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _StubConstant(f"{self}.{name}")


class _StubModule(types.ModuleType):
    def __init__(self, name: str, real_names: frozenset[str] = frozenset()):
        super().__init__(name)
        self._real_names = real_names

    def __getattr__(self, name):
        if name.startswith("__") or f"{self.__name__}.{name}" in self._real_names:
            raise AttributeError(name)
        if re.fullmatch(r"[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*", name):
            value = type(name, (_StubValue,), {})
        elif re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            value = _StubConstant(name)
        else:
            value = mock.MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, value)
        return value


def _real_ancestors(real: tuple[str, ...]) -> frozenset[str]:
    names: set[str] = set()
    for module_name in real:
        parts = module_name.split(".")
        for index in range(1, len(parts) + 1):
            names.add(".".join(parts[:index]))
    return frozenset(names)


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, backend: Path, stubbed: frozenset[str], real: tuple[str, ...]):
        self.backend = backend
        self.stubbed = stubbed
        self.real = real
        self.real_names = _real_ancestors(real)

    def find_spec(self, name, _path=None, _target=None):
        if name in self.real:
            source = self.backend / name.replace(".", "/")
            return importlib.util.spec_from_file_location(
                name,
                source / "__init__.py" if source.is_dir() else source.with_suffix(".py"),
            )
        if name.partition(".")[0] in self.stubbed:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        return _StubModule(spec.name, self.real_names)

    def exec_module(self, module):
        pass


class _StubClientError(Exception):
    pass


class _StubClientConnectionError(_StubClientError):
    pass


class _StubClientConnectorError(_StubClientConnectionError):
    pass


class _StubWSServerHandshakeError(_StubClientError):
    def __init__(self, *args, status: int = 500, **_kwargs):
        super().__init__(*args)
        self.status = status


class _StubClientTimeout:
    def __init__(self, total=None, connect=None, sock_read=None, **_kwargs):
        self.total = total
        self.connect = connect
        self.sock_read = sock_read


class _StubUnixConnector:
    def __init__(self, path: str, **kwargs):
        self.path = path
        self.kwargs = kwargs


class _StubTCPConnector:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _StubDummyCookieJar:
    pass


class _StubClientResponse:
    pass


class _StubClientWebSocketResponse:
    pass


class _StubFormData:
    pass


class _StubPayload:
    pass


class _StubResponse:
    def __init__(self, status: int = 200, body=None, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.ok = 200 <= status < 300
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.release()

    async def json(self, **_kwargs):
        return self._body

    async def read(self):
        return json.dumps(self._body).encode() if self._body is not None else b""

    def release(self):
        self.closed = True

    def close(self):
        self.closed = True


class _StubAsyncRequest:
    def __init__(self, coroutine):
        self._coroutine = coroutine
        self._response = None

    def __await__(self):
        return self._coroutine.__await__()

    async def __aenter__(self):
        self._response = await self._coroutine
        return self._response

    async def __aexit__(self, *_):
        if self._response is not None:
            self._response.release()


class _StubClientSession:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.connector = kwargs.get("connector")
        self.closed = False
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def close(self):
        self.closed = True

    def request(self, method: str, url: str, **kwargs):
        async def _send():
            self.requests.append((method, str(url), kwargs))
            return _StubResponse(200, {"ok": True})

        return _StubAsyncRequest(_send())

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)


class _StubAbstractResolver:
    pass


class _StubDefaultResolver(_StubAbstractResolver):
    async def resolve(self, _host: str, _port: int = 0, _family: int = 0):
        return []

    async def close(self):
        pass


class _StubHostKeyNotVerifiable(Exception):
    pass


class _StubPermissionDenied(Exception):
    pass


class _StubChannelOpenError(Exception):
    pass


class _StubKeyEncryptionError(Exception):
    pass


class _StubKeyImportError(Exception):
    pass


class _StubSSHKey:
    pass


class _StubSSHKnownHosts:
    pass


class _StubSSHClientConnection:
    pass


class _StubCIMultiDict(dict):
    def __init__(self, items=()):
        super().__init__()
        if isinstance(items, dict):
            items = items.items()
        for key, value in items:
            self[key] = value

    def add(self, key, value):
        self[key] = value


class _StubURL:
    def __init__(self, value: str = ""):
        self._parts = urlsplit(str(value))

    @property
    def path(self) -> str:
        return self._parts.path


def _install_http_stubs() -> None:
    aiohttp = importlib.import_module("aiohttp")
    aiohttp_abc = importlib.import_module("aiohttp.abc")
    aiohttp_resolver = importlib.import_module("aiohttp.resolver")
    aiohttp_connector = importlib.import_module("aiohttp.connector")
    aiohttp_payload = importlib.import_module("aiohttp.payload")

    aiohttp.ClientError = _StubClientError
    aiohttp.ClientConnectionError = _StubClientConnectionError
    aiohttp.ClientConnectorError = _StubClientConnectorError
    aiohttp.WSServerHandshakeError = _StubWSServerHandshakeError
    aiohttp.ClientTimeout = _StubClientTimeout
    aiohttp.UnixConnector = _StubUnixConnector
    aiohttp.TCPConnector = _StubTCPConnector
    aiohttp.DummyCookieJar = _StubDummyCookieJar
    aiohttp.ClientResponse = _StubClientResponse
    aiohttp.ClientWebSocketResponse = _StubClientWebSocketResponse
    aiohttp.FormData = _StubFormData
    aiohttp.ClientSession = _StubClientSession
    aiohttp.WSMsgType = SimpleNamespace(
        TEXT="text", BINARY="binary", CLOSE="close", ERROR="error"
    )
    aiohttp_abc.AbstractResolver = _StubAbstractResolver
    aiohttp_resolver.DefaultResolver = _StubDefaultResolver
    aiohttp_resolver.ThreadedResolver = _StubDefaultResolver
    aiohttp_connector.DefaultResolver = _StubDefaultResolver
    aiohttp_payload.Payload = _StubPayload
    aiohttp.abc = aiohttp_abc
    aiohttp.resolver = aiohttp_resolver
    aiohttp.connector = aiohttp_connector
    aiohttp.payload = aiohttp_payload

    importlib.import_module("multidict").CIMultiDict = _StubCIMultiDict
    importlib.import_module("yarl").URL = _StubURL
    importlib.import_module("markdown").markdown = lambda *_args, **_kwargs: ""
    importlib.import_module("bs4").BeautifulSoup = (
        lambda *_args, **_kwargs: SimpleNamespace(find_all=lambda *_a, **_k: [])
    )


def _install_ssh_stubs() -> None:
    asyncssh = importlib.import_module("asyncssh")
    asyncssh.HostKeyNotVerifiable = _StubHostKeyNotVerifiable
    asyncssh.PermissionDenied = _StubPermissionDenied
    asyncssh.ChannelOpenError = _StubChannelOpenError
    asyncssh.KeyEncryptionError = _StubKeyEncryptionError
    asyncssh.KeyImportError = _StubKeyImportError
    asyncssh.SSHKey = _StubSSHKey
    asyncssh.SSHKnownHosts = _StubSSHKnownHosts
    asyncssh.SSHClientConnection = _StubSSHClientConnection
    asyncssh.STDOUT = -2


def load_upstream_env(backend: Path, environment: dict[str, str]) -> tuple[bool, bool]:
    """Import upstream open_webui.env under `environment`; return (OFFLINE_MODE, ENABLE_RUNTIMES)."""

    stubbed = frozenset(
        {"aiohttp", "bs4", "cryptography", "dotenv", "markdown", "open_webui"}
    )
    finder = _Finder(backend, stubbed, ("open_webui.env",))
    saved = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name.partition(".")[0] in stubbed
    }
    sys.meta_path.insert(0, finder)
    writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        _install_http_stubs()
        with mock.patch.dict(os.environ, environment, clear=True):
            env_module = importlib.import_module("open_webui.env")
            return env_module.OFFLINE_MODE, env_module.ENABLE_RUNTIMES
    finally:
        sys.dont_write_bytecode = writes_bytecode
        sys.meta_path.remove(finder)
        for name in list(sys.modules):
            if name.partition(".")[0] in stubbed:
                del sys.modules[name]
        sys.modules.update(saved)


async def raw_asgi_request(
    app: fastapi.FastAPI,
    method: str,
    path: str,
    *,
    body=None,
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Send one HTTP request to a FastAPI ASGI app and return status, headers, and body."""

    sent = []
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    received = False
    response_done = asyncio.Event()

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await response_done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get(
            "more_body", False
        ):
            response_done.set()

    request_headers = []
    if body is not None:
        request_headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode("ascii")),
        ]
    if headers:
        request_headers.extend(headers)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string,
        "headers": request_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }
    try:
        await app(scope, receive, send)
    finally:
        response_done.set()
    start = next(m for m in sent if m["type"] == "http.response.start")
    response_headers = [
        (key.decode("latin-1").lower(), value.decode("latin-1"))
        for key, value in start.get("headers", [])
    ]
    payload = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return start["status"], response_headers, payload


async def asgi_request(
    app: fastapi.FastAPI,
    method: str,
    path: str,
    *,
    body=None,
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, object]:
    """Send one HTTP request to a FastAPI ASGI app without a socket."""

    status, _headers, payload = await raw_asgi_request(
        app,
        method,
        path,
        body=body,
        query_string=query_string,
        headers=headers,
    )
    return status, json.loads(payload) if payload else None


class LocalMachinesOpenWebUI:
    """The 0.14.3 source tree with patch 0014 applied, and its machine and runtime modules."""

    real_modules = LOCAL_MACHINE_MODULES

    def __init__(self):
        self.temporary = None
        self.data_temp = None
        self.modules = {}
        self._saved_proxy_env = {
            key: os.environ.get(key) for key in ("no_proxy", "NO_PROXY")
        }
        try:
            self.data_temp = tempfile.TemporaryDirectory()
            self.data_dir = Path(self.data_temp.name)
            backend = self._patched_backend()
            self._finder = _Finder(backend, STUBBED_PACKAGES, self.real_modules)
            self._replaced = {
                name: sys.modules.pop(name)
                for name in list(sys.modules)
                if name.partition(".")[0] in STUBBED_PACKAGES
            }
            sys.meta_path.insert(0, self._finder)
            writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
            try:
                self._supply_real_values()
                self.modules = {
                    name: importlib.import_module(name) for name in self.real_modules
                }
            except BaseException:
                self._uninstall()
                raise
            finally:
                sys.dont_write_bytecode = writes_bytecode
        except BaseException:
            self._clean_up()
            raise

    def _patched_backend(self) -> Path:
        self.temporary, self.source = materialize_exact_open_webui_source("0.14.3")
        add_supplement(self.source)
        add_local_machines_fixture(self.source)
        subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-Np1", "-i", str(REFUSE_LOCAL_PATCH)],
            cwd=self.source,
            text=True,
            capture_output=True,
            timeout=20,
            check=True,
        )
        return self.source / "backend"

    def _supply_real_values(self):
        _install_http_stubs()
        _install_ssh_stubs()

        env = importlib.import_module("open_webui.env")
        env.DATA_DIR = str(self.data_dir)
        env.DOCKER = False
        env.VERSION = "0.14.3"
        env.WEBUI_SECRET_KEY = "fixture-secret"
        env.ENABLE_TOOL_SERVERS = True
        env.AIOHTTP_CLIENT_SESSION_SSL = True
        env.AIOHTTP_CLIENT_TIMEOUT = 300
        env.AIOHTTP_CLIENT_STREAM_IDLE_TIMEOUT = None
        env.AIOHTTP_CLIENT_TIMEOUT_MACHINE = 60
        env.AIOHTTP_POOL_CONNECTIONS = 100
        env.AIOHTTP_POOL_CONNECTIONS_PER_HOST = 30
        env.AIOHTTP_POOL_DNS_TTL = 300
        env.REDIS_KEY_PREFIX = "open-webui-rag-v1"
        env.UVICORN_WORKERS = 1

        config_module = importlib.import_module("open_webui.config")
        config_module.Config = Config
        config_module.MACHINE_PROXY_HEADERS = {}
        importlib.import_module("open_webui.models.config").Config = Config
        importlib.import_module("open_webui.routers.templates").router = (
            fastapi.APIRouter()
        )
        importlib.import_module("open_webui.routers.ollama").clear_models_cache = (
            mock.AsyncMock()
        )
        importlib.import_module("open_webui.routers.openai").clear_models_cache = (
            mock.AsyncMock()
        )
        importlib.import_module("open_webui.socket.main").emit_to_users = (
            mock.AsyncMock()
        )
        importlib.import_module("open_webui.utils.tools").set_machines = (
            mock.AsyncMock()
        )
        importlib.import_module("open_webui.utils.json_codec").JSONCodec = json

        auth = importlib.import_module("open_webui.utils.auth")

        def get_admin_user():
            return SimpleNamespace(id="fixture-admin", role="admin")

        def get_verified_user():
            return SimpleNamespace(id="fixture-user", role="user")

        async def get_verified_user_by_token(*_args, **_kwargs):
            return SimpleNamespace(id="fixture-user", role="user")

        auth.get_admin_user = get_admin_user
        auth.get_verified_user = get_verified_user
        auth.get_verified_user_by_token = get_verified_user_by_token

    def __getitem__(self, name: str):
        return self.modules[f"open_webui.{name}"]

    def _uninstall(self):
        managed = self.modules.get("open_webui.utils.machines.managed")
        if managed is not None:
            shutil.rmtree(managed.RUN_DIR, ignore_errors=True)
        sys.meta_path.remove(self._finder)
        for name in list(sys.modules):
            if name.partition(".")[0] in STUBBED_PACKAGES:
                del sys.modules[name]
        sys.modules.update(self._replaced)
        for key, value in self._saved_proxy_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _clean_up(self):
        if self.data_temp:
            self.data_temp.cleanup()
        if self.temporary:
            self.temporary.cleanup()

    def close(self):
        self._uninstall()
        self._clean_up()
