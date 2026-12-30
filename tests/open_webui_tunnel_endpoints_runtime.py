"""Run Open WebUI 0.14.3's tunnel, auth, config, and app with packaged defaults."""

import asyncio
import contextlib
import enum
import hashlib
import importlib
import importlib.metadata
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fastapi
import starlette.routing
from sqlalchemy import JSON
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool

from tests import (
    open_webui_household_source_fixture as source_fixture,
    open_webui_local_machines_runtime as local_rt,
    open_webui_machine_copy_runtime as copy_rt,
    open_webui_rag_gate_runtime as rag_rt,
    open_webui_session_epoch_runtime as epoch_rt,
)
from tests.test_open_webui_package import environment_assignments

# Exact router mounts from upstream backend/open_webui/main.py.
_MOUNTED_ROUTERS = (
    "ollama", "openai", "pipelines", "system_model", "images", "videos",
    "audio", "retrieval", "configs", "tether", "auths", "mfa", "users",
    "activity", "apps", "channels", "chats", "comments", "notes", "canvases",
    "artifacts", "pins", "search", "models", "notifications", "knowledge",
    "prompts", "tools", "mcp", "skills", "memories", "folders", "groups",
    "teams", "tasks", "files", "functions", "evaluations", "analytics",
    "utils", "machines", "runtimes", "automations", "calendar", "scim", "saml",
)
_PREFIX_OVERRIDES = {
    "ollama": "/ollama", "openai": "/openai", "mfa": "/api/v1/auths/mfa",
    "calendar": "/api/v1/calendars", "scim": "/api/v1/scim/v2", "saml": "/oauth/saml",
}
ROUTER_MOUNTS = tuple(
    (name, _PREFIX_OVERRIDES.get(name, f"/api/v1/{name}")) for name in _MOUNTED_ROUTERS
)

# Unpatched files from upstream's v0.14.3 tag, at their paths in the source tree.
TUNNEL_ENDPOINTS_FIXTURE = (
    source_fixture.FIXTURE_ROOT / "open-webui-0.14.3-pristine-tunnel-endpoints.tar.gz"
)
TUNNEL_ENDPOINTS_FIXTURE_SHA256 = "f6fb3b74bfb35e613644c9af9284e94513be55a0a7f94ddc65638be25617bc71"
_ROUTERS_IN_OTHER_FIXTURES = frozenset(
    {"audio", "auths", "machines", "mcp", "retrieval", "runtimes"}
)
TUNNEL_ENDPOINTS_FIXTURE_FILES = frozenset(
    {
        "backend/open_webui/config.py",
        "backend/open_webui/constants.py",
        "backend/open_webui/models/config.py",
        "backend/open_webui/routers/audio/__init__.py",
        "backend/open_webui/routers/audio/realtime.py",
        "backend/open_webui/routers/sessions.py",
        "backend/open_webui/routers/templates.py",
        "backend/open_webui/utils/access_control/__init__.py",
        "backend/open_webui/utils/agents/__init__.py",
        "backend/open_webui/utils/agents/acp.py",
        "backend/open_webui/utils/agents/claude_code.py",
        "backend/open_webui/utils/agents/codex.py",
        "backend/open_webui/utils/agents/pi.py",
        "backend/open_webui/utils/artifact_page.js",
        "backend/open_webui/utils/artifacts.py",
        "backend/open_webui/utils/asgi_middleware.py",
        "backend/open_webui/utils/browser.py",
        "backend/open_webui/utils/machines/tunnel.py",
        *(
            f"backend/open_webui/routers/{name}.py"
            for name in _MOUNTED_ROUTERS
            if name not in _ROUTERS_IN_OTHER_FIXTURES
        ),
    }
)
REAL_MODULES = tuple(
    dict.fromkeys(
        (
            "open_webui.env", "open_webui.constants", "open_webui.utils.misc",
            "open_webui.models.config", "open_webui.config", "open_webui.utils.chat_id",
            *epoch_rt.REAL_MODULES, "open_webui.utils.access_control",
            "open_webui.utils.asgi_middleware", "open_webui.utils.browser",
            *local_rt.LOCAL_MACHINE_MODULES, "open_webui.utils.machines.tunnel",
            "open_webui.utils.artifacts", *rag_rt.REAL_MODULES,
            "open_webui.utils.agents", "open_webui.utils.agents.codex",
            "open_webui.utils.agents.acp", "open_webui.utils.agents.claude_code",
            "open_webui.utils.agents.pi", *copy_rt.MACHINE_MODULES,
            "open_webui.routers.audio.realtime", "open_webui.routers.mfa",
            "open_webui.routers.sessions", "open_webui.routers.templates",
            *(f"open_webui.routers.{name}" for name, _ in ROUTER_MOUNTS),
            "open_webui.main",
        )
    )
)
ALWAYS_STUBBED = (
    rag_rt.STUBBED_PACKAGES
    | local_rt.STUBBED_PACKAGES
    | {"authlib", "ldap3", "onelogin", "redis", "starlette_compress", "starsessions"}
) - {"cryptography", "yaml"}
OPTIONAL_LIBRARIES = (*epoch_rt.OPTIONAL_LIBRARIES, "itsdangerous")


def add_tunnel_endpoints_fixture(source_root: Path) -> None:
    """Add the tunnel-endpoints fixture files to a materialized 0.14.3 source tree."""
    digest = hashlib.sha256(TUNNEL_ENDPOINTS_FIXTURE.read_bytes()).hexdigest()
    if digest != TUNNEL_ENDPOINTS_FIXTURE_SHA256:
        raise RuntimeError(f"Open WebUI tunnel-endpoints fixture digest mismatch: {digest}")
    with tarfile.open(TUNNEL_ENDPOINTS_FIXTURE, mode="r:gz") as archive:
        members = archive.getmembers()
        files = frozenset(m.name for m in members if m.isfile())
        if files != TUNNEL_ENDPOINTS_FIXTURE_FILES:
            raise RuntimeError("Open WebUI tunnel-endpoints fixture member set mismatch")
        if any(not (m.isfile() or m.isdir()) for m in members):
            raise RuntimeError("Open WebUI tunnel-endpoints fixture contains an unsafe member")
        archive.extractall(source_root, filter="data")
    if any(not (source_root / rel).is_file() for rel in files):
        raise RuntimeError("Open WebUI tunnel-endpoints fixture extraction is incomplete")


def materialize_patched_0_14_3_tree() -> tuple[tempfile.TemporaryDirectory, Path]:
    """Materialize v0.14.3 with patches 0004, 0005 (and gate module), 0006, 0014, and 0015."""
    temporary, source_root = epoch_rt.materialize_source()
    try:
        copy_rt.add_supplement(source_root)
        local_rt.add_local_machines_fixture(source_root)
        add_tunnel_endpoints_fixture(source_root)
        epoch_rt.apply_before_0006(source_root)
        epoch_rt.apply_0006(source_root)
        epoch_rt.apply_patch(copy_rt.COPY_PATCH, source_root)
        epoch_rt.apply_patch(local_rt.REFUSE_LOCAL_PATCH, source_root)
    except BaseException:
        temporary.cleanup()
        raise
    return temporary, source_root


class _StubException(Exception):
    __get_pydantic_core_schema__ = local_rt._StubValue.__dict__["__get_pydantic_core_schema__"]

    def __init__(self, *args, **fields):
        super().__init__(*args)
        vars(self).update(fields)


class _StubModule(local_rt._StubModule):
    def __getattr__(self, name):
        value = super().__getattr__(name)
        if (
            isinstance(value, type)
            and issubclass(value, local_rt._StubValue)
            and name.endswith(("Error", "Exception", "Conflict", "Timeout"))
        ):
            value = type(name, (_StubException,), {})
            setattr(self, name, value)
        return value


class _Finder(local_rt._Finder):
    def create_module(self, spec):
        return _StubModule(spec.name, self.real_names)


class _AuditLevel(str, enum.Enum):
    NONE = "NONE"
    METADATA = "METADATA"


class _PassthroughMiddleware:
    def __init__(self, app, **_kwargs):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


async def _socket_app(_scope, _receive, send):
    await send({"type": "http.response.start", "status": 404, "headers": []})
    await send({"type": "http.response.body", "body": b""})


class _FakeTunnelSocket:
    """In-process WebSocket receiver for Tunnel.answer() response packets."""

    def __init__(self, decode):
        self._decode = decode
        self.status, self.headers, self.chunks, self.ended, self.error = None, [], [], False, None

    async def send_bytes(self, raw: bytes) -> None:
        header, data = self._decode(raw)
        kind = header.get("type")
        if kind == "http-response":
            self.status = header["status"]
            self.headers = [(k.lower(), v) for k, v in header.get("headers", [])]
        elif kind == "data":
            self.chunks.append(data)
        elif kind == "end":
            self.ended = True
        elif kind == "error":
            self.error = header.get("message")


def packaged_test_environment(
    root: Path, database: Path, credentials: Path
) -> dict[str, str]:
    """Build an isolated environment from packages/open-webui/open-webui.env."""
    values = environment_assignments(
        (rag_rt.PACKAGE_DIR / "open-webui.env").read_text(encoding="utf-8")
    )
    for subdir in ("frontend/static", "frontend/pyodide", "static", "data", "cache"):
        (root / subdir).mkdir(parents=True, exist_ok=True)
    cache = root / "cache"
    values.update({
        "FRONTEND_BUILD_DIR": str(root / "frontend"), "STATIC_DIR": str(root / "static"),
        "DATA_DIR": str(root / "data"), "DATABASE_URL": f"sqlite:///{database}",
        "CACHE_DIR": str(cache), "HF_HOME": str(cache / "huggingface"),
        "SENTENCE_TRANSFORMERS_HOME": str(cache / "embedding/models"),
        "TIKTOKEN_CACHE_DIR": str(cache / "tiktoken"),
        "WHISPER_MODEL_DIR": str(cache / "whisper/models"),
        "ENABLE_DB_MIGRATIONS": "false", "WEBUI_SECRET_KEY": epoch_rt.SIGNING_KEY,
        "CREDENTIALS_DIRECTORY": str(credentials),
    })
    return values


def stored_config_rows(database: Path) -> dict[str, object]:
    """Read raw config rows directly from SQLite, decoding each stored JSON value."""
    with contextlib.closing(sqlite3.connect(database)) as connection:
        rows = connection.execute("SELECT key, value FROM config").fetchall()
    return {
        key: json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        for key, raw in rows
    }


def _decode_body(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return raw.decode("utf-8", errors="replace")


class TunnelEndpointsOpenWebUI:
    """One isolated start of Open WebUI 0.14.3 with packaged defaults and real SQLite."""

    _live = None
    run = staticmethod(rag_rt.run)
    account = epoch_rt.Process.account
    stamp = epoch_rt.Process.stamp
    proof = epoch_rt.Process.proof
    sign_in = epoch_rt.Process.sign_in

    def __init__(self, *, source_root: Path, database: Path | None = None):
        if TunnelEndpointsOpenWebUI._live is not None:
            raise RuntimeError("one TunnelEndpointsOpenWebUI instance at a time")
        self._stack = contextlib.ExitStack()
        self.modules = {}
        try:
            self.data_root = Path(self._stack.enter_context(tempfile.TemporaryDirectory()))
            self.database = database or (self.data_root / "webui.db")
            self.credentials = epoch_rt.write_credential(self.data_root / "credentials", b"0")
            self.source = Path(source_root)
            self.backend = self.source / "backend"

            env = packaged_test_environment(self.data_root, self.database, self.credentials)
            self._stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            real_version = importlib.metadata.version
            self._stack.enter_context(
                mock.patch.object(
                    importlib.metadata,
                    "version",
                    side_effect=lambda n: "0.14.3" if n == "open-webui" else real_version(n),
                )
            )
            self._engine = create_async_engine(
                f"sqlite+aiosqlite:///{self.database}", poolclass=NullPool
            )
            self._stack.callback(lambda engine=self._engine: rag_rt.run(engine.dispose()))

            missing = {
                n for n in OPTIONAL_LIBRARIES if importlib.util.find_spec(n) is None
            }
            stand_in_jwt = "jwt" in missing
            stubbed = ALWAYS_STUBBED | (missing - {"jwt"})
            owns = lambda n: (
                n.partition(".")[0] in stubbed
                or (stand_in_jwt and n.partition(".")[0] == "jwt")
            )
            replaced = {n: sys.modules.pop(n) for n in list(sys.modules) if owns(n)}
            if stand_in_jwt:
                sys.modules["jwt"] = epoch_rt._stand_in_jwt()
            real_modules = REAL_MODULES
            if (self.backend / "open_webui/utils/security_headers.py").is_file():
                real_modules = ("open_webui.utils.security_headers", *real_modules)
            finder = _Finder(self.backend, stubbed, real_modules)
            writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
            saved_swagger = fastapi.applications.get_swagger_ui_html
            sys.meta_path.insert(0, finder)
            TunnelEndpointsOpenWebUI._live = self

            def _restore():
                TunnelEndpointsOpenWebUI._live = None
                fastapi.applications.get_swagger_ui_html = saved_swagger
                managed = self.modules.get("open_webui.utils.machines.managed")
                if managed is not None:
                    shutil.rmtree(managed.RUN_DIR, ignore_errors=True)
                with contextlib.suppress(ValueError):
                    sys.meta_path.remove(finder)
                for name in list(sys.modules):
                    if owns(name):
                        del sys.modules[name]
                sys.modules.update(replaced)
                sys.dont_write_bytecode = writes_bytecode

            self._stack.callback(_restore)
            self._supply_pre_import()
            with contextlib.redirect_stdout(io.StringIO()):
                for name in real_modules:
                    self.modules[name] = importlib.import_module(name)
            middleware = self["utils.middleware"]
            middleware.prepare_tool_call = lambda *_args, **_kwargs: None
            middleware.requires_tool_approval = mock.AsyncMock(return_value=False)
            rag_rt.run(self._initialize_database())
            self.app = self["main"].app
            self.app.state.rf = None
            self.app.state.EMBEDDING_FUNCTION = mock.AsyncMock(return_value=[0.1])
        except BaseException:
            self.close()
            raise

    def _supply_pre_import(self) -> None:
        local_rt._install_http_stubs()
        local_rt._install_ssh_stubs()
        importlib.import_module("starlette_compress").CompressMiddleware = _PassthroughMiddleware
        vars(importlib.import_module("starsessions")).update(
            SessionAutoloadMiddleware=_PassthroughMiddleware,
            SessionMiddleware=_PassthroughMiddleware,
        )
        stub = lambda name: importlib.import_module(f"open_webui.{name}")
        stub("utils.json_codec").JSONCodec = json
        stub("utils.validate").validate_image_url = lambda value: value
        stub("utils.oauth").get_system_oauth_token = mock.AsyncMock(return_value=None)
        stub("utils.audit").AuditLevel = _AuditLevel
        vars(stub("socket.main")).update(
            MODELS={}, OLLAMA_MODELS={}, OPENAI_MODELS={}, app=_socket_app,
            disconnect_user_sessions=epoch_rt.nothing, emit_to_users=epoch_rt.nothing,
            get_event_emitter=mock.AsyncMock(return_value=epoch_rt.nothing),
            get_event_call=mock.AsyncMock(return_value=epoch_rt.nothing),
        )

        database = stub("internal.db")
        vars(database).update(
            AsyncSession=AsyncSession,
            AsyncSessionLocal=async_sessionmaker(
                bind=self._engine, class_=AsyncSession, autoflush=False, expire_on_commit=False
            ),
            Base=declarative_base(), DATABASE_ENABLE_SESSION_SHARING=False, JSONField=JSON,
            ScopedSession=SimpleNamespace(registry=SimpleNamespace(has=lambda: False)),
        )
        db_path = self.backend / "open_webui/internal/db.py"
        for fn in ("get_async_db", "get_async_db_context"):
            setattr(
                database, fn,
                contextlib.asynccontextmanager(epoch_rt.load_function(db_path, fn, vars(database))),
            )
        epoch_rt.load_function(db_path, "get_async_session", vars(database))
        self._base = database.Base

        self.files: dict[str, SimpleNamespace] = {}
        self.file_records = SimpleNamespace(
            get_file_by_id=mock.AsyncMock(side_effect=lambda fid, **_kw: self.files.get(fid)),
            get_file_list=mock.AsyncMock(return_value={"items": [], "total": 0}),
            get_file_metadatas_by_ids=mock.AsyncMock(return_value=[]),
            get_owner_ids_by_file_ids=mock.AsyncMock(return_value={}),
        )
        stub("models.files").Files = self.file_records
        stub("models.knowledge").Knowledges = SimpleNamespace(
            search_knowledge_bases=mock.AsyncMock(return_value=SimpleNamespace(items=[], total=0)),
            get_knowledges_by_file_id=mock.AsyncMock(return_value=[]),
            get_knowledge_by_id=mock.AsyncMock(return_value=None),
        )
        vars(stub("models.groups")).update(
            Groups=SimpleNamespace(get_groups_by_member_id=mock.AsyncMock(return_value=[])),
            resolve_group_default_models=lambda *_args, **_kwargs: (None, None),
        )
        self.access_grants = SimpleNamespace(
            get_accessible_resource_ids=mock.AsyncMock(return_value=[]),
            has_anyone_access=mock.AsyncMock(return_value=False),
        )
        stub("models.access_grants").AccessGrants = self.access_grants
        self.chat_records = SimpleNamespace(
            get_chat_title_id_list_by_user_id=mock.AsyncMock(return_value=[]),
            get_chat_title_by_id=mock.AsyncMock(return_value="Fixture chat"),
            get_accessible_chat_by_id=mock.AsyncMock(return_value=None),
        )
        vars(stub("models.chats")).update(ChatFile=rag_rt.ChatFile, Chats=self.chat_records)
        vars(stub("models.chat_messages")).update(
            ChatMessage=rag_rt.ChatMessage,
            ChatMessages=SimpleNamespace(get_in_progress_chats=mock.AsyncMock(return_value={})),
        )
        self.shared_chats = SimpleNamespace(get_by_id=mock.AsyncMock(return_value=None))
        stub("models.shared_chats").SharedChats = self.shared_chats

    async def _initialize_database(self) -> None:
        async with self._engine.begin() as connection:
            await connection.run_sync(self._base.metadata.create_all)
        await self["config"].seed_registered_defaults()

    def mount_router(self, router, prefix: str) -> None:
        """Mount an optional router ahead of the trailing SPA catch-all mount."""
        tail = [
            route for route in self.app.router.routes
            if isinstance(route, starlette.routing.Mount) and route.name == "spa-static-files"
        ]
        for route in tail:
            self.app.router.routes.remove(route)
        self.app.include_router(router, prefix=prefix)
        self.app.router.routes.extend(tail)

    def __getitem__(self, name: str):
        return self.modules[f"open_webui.{name}"]

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def close(self) -> None:
        self._stack.close()

    def enable_tunnel_connection(self, connection_id: str = "conn-1") -> None:
        rag_rt.run(self["models.config"].Config.upsert({
            "machines.connections": [
                {"id": connection_id, "enabled": True, "config": {"open_webui_access": True}}
            ]
        }))

    def close_gate(self) -> None:
        self["retrieval.rag_gate"].close_required_reranker()
        self.app.state.rf = None

    def qualify_gate(self) -> None:
        gate, retrieval_utils = self["retrieval.rag_gate"], self["retrieval.utils"]

        def _rerank(_url, *, json, **_kwargs):
            docs = json["documents"]
            scores = [0.9, 0.1] if tuple(docs) == tuple(gate.RAG_QUALIFICATION_DOCUMENTS) else [0.8] * len(docs)
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"results": [{"index": i, "relevance_score": s} for i, s in enumerate(scores)]},
            )

        self["retrieval.models.external"].requests = SimpleNamespace(post=mock.Mock(side_effect=_rerank))
        chunk = SimpleNamespace(
            ids=[["kb/0"]], documents=[["text"]], metadatas=[[{"name": "kb"}]], distances=[[0.0]],
        )
        retrieval_utils.ASYNC_VECTOR_DB_CLIENT = SimpleNamespace(
            get=mock.AsyncMock(return_value=chunk), search=mock.AsyncMock(return_value=chunk),
            supports_hybrid_search=False,
        )
        self["routers.retrieval"]._validate_collection_access = mock.AsyncMock()
        rag_rt.run(self["models.config"].Config.upsert({
            "rag.reranking_model": "fixture-reranker",
            "rag.external_reranker_url": "http://127.0.0.1:9000/v1/rerank",
            "rag.external_reranker_api_key": "fixture-key",
        }))
        rag_rt.run(self["routers.retrieval"].load_reranking_model(self.app))

    async def tunnel_request_async(
        self, user_id: str, method: str, path: str, *, body=None,
        raw_body: bytes | None = None, query: str = "",
        headers: list[tuple[str, str]] | None = None, connection_id: str = "conn-1",
    ) -> tuple[int, dict[str, str], object]:
        """Send one HTTP request through Tunnel.answer() and return (status, headers, body)."""
        if not query and "?" in path:
            path, query = path.split("?", 1)
        tunnel_mod = self["utils.machines.tunnel"]
        tunnel = tunnel_mod.Tunnel(user_id, connection_id)
        socket = _FakeTunnelSocket(tunnel_mod.decode)
        tunnel.ws = socket

        request_headers = [["host", "127.0.0.1"]]
        if raw_body is not None:
            raw = raw_body
            if not any(k.lower() == "content-length" for k, _ in headers or ()):
                request_headers.append(["content-length", str(len(raw))])
        elif body is not None:
            raw = json.dumps(body).encode("utf-8")
            request_headers += [["content-type", "application/json"], ["content-length", str(len(raw))]]
        else:
            raw = b""
        request_headers.extend([k, v] for k, v in headers or ())

        stream = f"s-{uuid.uuid4().hex[:8]}"
        queue: asyncio.Queue = asyncio.Queue()
        if raw:
            await queue.put(({"type": "data", "stream": stream}, raw))
        await queue.put(({"type": "end", "stream": stream}, b""))
        await tunnel.answer(
            {"type": "http-open", "stream": stream, "method": method, "path": path, "query": query, "headers": request_headers},
            queue,
        )
        if socket.error is not None:
            raise AssertionError(f"tunnel request failed: {socket.error}")
        if socket.status is None or not socket.ended:
            raise AssertionError("tunnel response did not finish")
        return socket.status, dict(socket.headers), _decode_body(b"".join(socket.chunks))

    def tunnel_request(self, *args, **kwargs) -> tuple[int, dict[str, str], object]:
        return rag_rt.run(self.tunnel_request_async(*args, **kwargs))
