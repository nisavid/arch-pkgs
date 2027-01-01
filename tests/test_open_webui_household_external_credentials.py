"""Tests for patch 0007: keep retrieval embedding and reranker API keys external.

The patch keeps rag.openai.api_key, rag.ollama.api_key, rag.azure_openai.api_key,
and rag.external_reranker_api_key out of persistent database storage, out of
configuration and retrieval API responses, and out of the admin Documents form.

These tests run the patched Open WebUI 0.14.3 backend modules against a real
SQLite file and FastAPI ASGI routes, verify upstream environment-variable
precedence and flat canonical-key config.json import, inspect the patched
frontend Documents form and retrieval API types, and verify that removing any
individual hunk of patch 0007 causes its corresponding check to fail.
"""

import asyncio
import contextlib
import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fastapi
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, declarative_base
from sqlalchemy.pool import NullPool

from tests import (
    open_webui_local_machines_runtime as local_rt,
    open_webui_session_epoch_runtime as epoch_rt,
    open_webui_tunnel_endpoints_runtime as tunnel_rt,
)
from tests.open_webui_household_source_fixture import FIXTURE_ROOT
from tests.open_webui_rag_gate_runtime import PACKAGE_DIR

HTML_FILE_PATCH = PACKAGE_DIR / "0016-sandbox-html-files.patch"
SHARED_REPLIES_PATCH = PACKAGE_DIR / "0017-turn-off-shared-replies.patch"
PATCH_0007 = PACKAGE_DIR / "0007-keep-rag-credentials-external.patch"

OPEN_WEBUI_COMMIT = "dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5"
OPEN_WEBUI_SDIST_SHA256 = (
    "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89"
)

# Pristine Open WebUI 0.14.3 frontend files not present in the other 0.14.3
# fixture archives. Packed with GNU tar (sorted entries, mtime/uid/gid 0,
# empty uname/gname, modes 0755/0644) and gzip -n -6.
FRONTEND_FIXTURE = (
    FIXTURE_ROOT / "open-webui-0.14.3-pristine-external-credentials.tar.gz"
)
FRONTEND_FIXTURE_SHA256 = (
    "d441c2f463b3d95a97ff5afc867674b3eb56cf325073f13e5d568a77a0c6d46a"
)
FRONTEND_FIXTURE_FILES = frozenset(
    {
        "src/lib/apis/retrieval/index.ts",
        "src/lib/components/admin/Settings/AdminSettingSaveButton.svelte",
        "src/lib/components/admin/Settings/Documents.svelte",
    }
)
SHARED_REPLIES_FIXTURE = (
    FIXTURE_ROOT / "open-webui-0.14.3-pristine-shared-replies.tar.gz"
)
SHARED_REPLIES_FIXTURE_SHA256 = (
    "ba56bfc0d730f0ea4eaa4b192da005fd0e3562ada2b697b6c198dba9e3ca5b7f"
)

EXTERNAL_KEYS = frozenset(
    {
        "rag.openai.api_key",
        "rag.ollama.api_key",
        "rag.azure_openai.api_key",
        "rag.external_reranker_api_key",
    }
)
PATCHED_FILES = frozenset(
    {
        "backend/open_webui/models/config.py",
        "backend/open_webui/routers/retrieval.py",
        "src/lib/apis/retrieval/index.ts",
        "src/lib/components/admin/Settings/Documents.svelte",
    }
)

# Always stub libraries outside the CI package allowlist so tests pass there
# regardless of what else is installed on the host.
STUBBED_PACKAGES = tunnel_rt.ALWAYS_STUBBED | {
    "chromadb",
    "cryptography",
    "itsdangerous",
    "jwt",
    "loguru",
    "opentelemetry",
    "pyotp",
    "qrcode",
    "regex",
    "sentence_transformers",
    "snowballstemmer",
    "torch",
}
REAL_MODULES = (
    "open_webui.env",
    "open_webui.utils.misc",
    "open_webui.models.config",
    "open_webui.utils.mfa",
    "open_webui.routers.configs",
    "open_webui.retrieval.rag_gate",
    "open_webui.retrieval.utils",
    "open_webui.routers.retrieval",
)


def _extract_verified_archive(
    archive_path: Path,
    expected_sha256: str,
    target_root: Path,
    expected_files: frozenset[str] | None = None,
) -> None:
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if digest != expected_sha256:
        raise RuntimeError(f"{archive_path.name} digest mismatch: {digest}")
    with tarfile.open(archive_path, mode="r:gz") as archive:
        members = archive.getmembers()
        if expected_files is not None:
            files = frozenset(member.name for member in members if member.isfile())
            if files != expected_files:
                raise RuntimeError(f"{archive_path.name} member set mismatch")
        if any(not (member.isfile() or member.isdir()) for member in members):
            raise RuntimeError(f"{archive_path.name} contains an unsafe member")
        archive.extractall(target_root, filter="data")


def _materialize_0_14_3_trees() -> tuple[tempfile.TemporaryDirectory, Path, Path]:
    """Materialize v0.14.3 with patches 0004..0017 applied, before and after 0007."""
    temporary, source_root = tunnel_rt.materialize_patched_0_14_3_tree()
    try:
        _extract_verified_archive(
            SHARED_REPLIES_FIXTURE, SHARED_REPLIES_FIXTURE_SHA256, source_root
        )
        _extract_verified_archive(
            FRONTEND_FIXTURE,
            FRONTEND_FIXTURE_SHA256,
            source_root,
            expected_files=FRONTEND_FIXTURE_FILES,
        )
        epoch_rt.apply_patch(HTML_FILE_PATCH, source_root)
        epoch_rt.apply_patch(SHARED_REPLIES_PATCH, source_root)
        before_root = source_root / "before-0007"
        shutil.copytree(source_root / "backend", before_root / "backend")
        shutil.copytree(source_root / "src", before_root / "src")
        epoch_rt.apply_patch(PATCH_0007, source_root)
    except BaseException:
        temporary.cleanup()
        raise
    return temporary, before_root, source_root


def _stored_config_rows(db_path: Path) -> dict[str, object]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT key, value FROM config").fetchall()
    return {
        key: json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        for key, raw in rows
    }


def _insert_raw_config_rows(db_path: Path, rows: dict[str, object]) -> None:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        for key, value in rows.items():
            conn.execute(
                "INSERT OR REPLACE INTO config (key, value, updated_at) VALUES (?, ?, 1)",
                (key, json.dumps(value)),
            )
        conn.commit()


async def _asgi_request(
    app: fastapi.FastAPI,
    method: str,
    path: str,
    body: dict | None = None,
) -> tuple[int, object]:
    payload = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = []
    if body is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(payload)).encode("ascii")))
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": payload, "more_body": False}

    status_code = None
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
        "root_path": "",
    }
    await app(scope, receive, send)
    raw = b"".join(chunks)
    return status_code, json.loads(raw.decode("utf-8")) if raw else None


class _AsyncSessionAdapter:
    """Async session facade backed by a real sync SQLAlchemy SQLite Session."""

    _SYNC = frozenset({"add", "add_all", "expunge", "expunge_all"})

    def __init__(self, session: Session):
        self._session = session

    def __getattr__(self, name: str):
        attr = getattr(self._session, name)
        if name in self._SYNC or not callable(attr):
            return attr

        async def _call(*args, **kwargs):
            return attr(*args, **kwargs)

        return _call


class _ExternalCredentialsRuntime:
    """Isolated 0.14.3 runtime with real SQLite, FastAPI routers, and Config model."""

    def __init__(
        self,
        source_root: Path,
        *,
        load_full_config: bool = False,
        env_overrides: dict[str, str | None] | None = None,
    ):
        self.source_root = source_root
        self.load_full_config = load_full_config
        self.env_overrides = env_overrides or {}
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.db_path = self.root / "webui.db"
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            poolclass=NullPool,
        )
        self.base = declarative_base()
        self._finder = None
        self._replaced: dict[str, object] = {}
        self._saved_env: dict[str, str | None] = {}
        self.modules: dict[str, types.ModuleType] = {}
        self.admin_user = SimpleNamespace(
            id="admin-1", email="admin@example.invalid", name="Admin", role="admin"
        )
        self.published_events: list[tuple] = []
        self.revoked_sessions = 0
        self.captured_embedding_calls: list[dict] = []
        self.captured_reranker_calls: list[dict] = []

    def __enter__(self):
        real_modules = list(REAL_MODULES)
        if self.load_full_config:
            real_modules = [
                "open_webui.env",
                "open_webui.utils.misc",
                "open_webui.models.config",
                "open_webui.config",
            ]
        self._finder = tunnel_rt._Finder(
            self.source_root / "backend", STUBBED_PACKAGES, real_modules
        )
        self._replaced = {
            name: sys.modules.pop(name)
            for name in list(sys.modules)
            if name.partition(".")[0] in STUBBED_PACKAGES
        }
        sys.meta_path.insert(0, self._finder)
        self._apply_env()
        try:
            self._install_support_stubs()
            writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
            try:
                for name in real_modules:
                    self.modules[name] = importlib.import_module(name)
            finally:
                sys.dont_write_bytecode = writes_bytecode
            self.base.metadata.create_all(self.engine)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_exc):
        try:
            self.engine.dispose()
        finally:
            if self._finder in sys.meta_path:
                sys.meta_path.remove(self._finder)
            for name in list(sys.modules):
                if name.partition(".")[0] in STUBBED_PACKAGES:
                    del sys.modules[name]
            sys.modules.update(self._replaced)
            for key, previous in self._saved_env.items():
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
            self._temp.cleanup()

    def _apply_env(self) -> None:
        frontend_static = self.root / "frontend" / "static"
        frontend_static.mkdir(parents=True, exist_ok=True)
        static_dir = self.root / "static"
        static_dir.mkdir(parents=True, exist_ok=True)
        cache_dir = self.root / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        base_env: dict[str, str | None] = {
            "DATA_DIR": str(self.data_dir),
            "STATIC_DIR": str(static_dir),
            "FRONTEND_BUILD_DIR": str(self.root / "frontend"),
            "CACHE_DIR": str(cache_dir),
            "DATABASE_URL": f"sqlite:///{self.db_path}",
            "CORS_ALLOW_ORIGIN": "https://example.invalid",
            "ENABLE_DB_MIGRATIONS": "false",
            "OFFLINE_MODE": "true",
            "VECTOR_DB": "qdrant",
            "WEBUI_AUTH": "true",
            "WEBUI_SECRET_KEY": "synthetic-test-secret-key-0007-fixture",
            "ENABLE_PERSISTENT_CONFIG": "true",
            "ENABLE_OAUTH_PERSISTENT_CONFIG": "false",
            "ENABLE_TOOL_SERVERS": "true",
            # Clear retrieval key env vars unless explicitly set by the test.
            "EMBEDDING_OPENAI_API_KEY": None,
            "RAG_OPENAI_API_KEY": None,
            "EMBEDDING_OLLAMA_API_KEY": None,
            "RAG_OLLAMA_API_KEY": None,
            "EMBEDDING_AZURE_OPENAI_API_KEY": None,
            "RAG_AZURE_OPENAI_API_KEY": None,
            "EXTERNAL_RERANKER_API_KEY": None,
            "RAG_EXTERNAL_RERANKER_API_KEY": None,
            "OPENAI_API_KEY": None,
            "OPENAI_API_KEYS": None,
            "OPENAI_API_BASE_URL": None,
            "OPENAI_API_BASE_URLS": None,
        }
        merged = {**base_env, **self.env_overrides}
        for key, value in merged.items():
            self._saved_env[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _install_support_stubs(self) -> None:
        local_rt._install_http_stubs()

        @contextlib.asynccontextmanager
        async def get_async_db():
            with Session(self.engine, expire_on_commit=False) as session:
                yield _AsyncSessionAdapter(session)

        @contextlib.asynccontextmanager
        async def get_async_db_context(db=None):
            if db is not None:
                yield db
            else:
                async with get_async_db() as session:
                    yield session

        db_mod = types.ModuleType("open_webui.internal.db")
        db_mod.Base = self.base
        db_mod.get_async_db = get_async_db
        db_mod.get_async_db_context = get_async_db_context
        db_mod.get_async_session = get_async_db
        sys.modules["open_webui.internal.db"] = db_mod

        json_codec = types.ModuleType("open_webui.utils.json_codec")
        json_codec.JSONCodec = SimpleNamespace(
            loads=json.loads,
            dumps=json.dumps,
            JSONDecodeError=json.JSONDecodeError,
        )
        sys.modules["open_webui.utils.json_codec"] = json_codec

        if self.load_full_config:
            return

        config_mod = types.ModuleType("open_webui.config")
        config_mod.Config = importlib.import_module("open_webui.models.config").Config
        config_mod.BannerModel = dict
        config_mod.DEFAULT_LOCALE = "en"
        config_mod.EMBEDDING_MODEL_AUTO_UPDATE = False
        config_mod.EMBEDDING_MODEL_TRUST_REMOTE_CODE = False
        config_mod.EMBEDDING_PREFIX_FIELD_NAME = None
        config_mod.RERANKING_MODEL_AUTO_UPDATE = False
        config_mod.RERANKING_MODEL_TRUST_REMOTE_CODE = False
        config_mod.UPLOAD_DIR = str(self.root / "uploads")
        config_mod.VECTOR_DB = "qdrant"
        sys.modules["open_webui.config"] = config_mod

        constants_mod = types.ModuleType("open_webui.constants")
        constants_mod.ERROR_MESSAGES = SimpleNamespace(
            DEFAULT=lambda err="", msg="": f"{msg or err}"
        )
        sys.modules["open_webui.constants"] = constants_mod

        events_mod = types.ModuleType("open_webui.events")
        events_mod.EVENTS = SimpleNamespace(
            CONFIG_IMPORTED="config.imported",
            CONFIG_UPDATED="config.updated",
            CONFIG_CONNECTIONS_UPDATED="config.connections.updated",
            CONFIG_TOOL_SERVERS_UPDATED="config.tool_servers.updated",
            CONFIG_MACHINES_UPDATED="config.machines.updated",
            CONFIG_CODE_EXECUTION_UPDATED="config.code_execution.updated",
            CONFIG_MODELS_UPDATED="config.models.updated",
            CONFIG_SUGGESTIONS_UPDATED="config.suggestions.updated",
            CONFIG_BANNERS_UPDATED="config.banners.updated",
        )

        async def publish_event(_request, event, **kwargs):
            self.published_events.append((event, kwargs))

        events_mod.publish_event = publish_event
        sys.modules["open_webui.events"] = events_mod

        auth_mod = types.ModuleType("open_webui.utils.auth")
        auth_mod.get_admin_user = lambda: self.admin_user
        auth_mod.get_verified_user = lambda: self.admin_user
        sys.modules["open_webui.utils.auth"] = auth_mod

        async def revoke_all_sessions(*, db=None):
            self.revoked_sessions += 1
            return []

        auths_mod = types.ModuleType("open_webui.models.auths")
        auths_mod.Auth = SimpleNamespace(mfa=SimpleNamespace(is_not=lambda _v: True))
        auths_mod.AuthModel = object
        auths_mod.Auths = SimpleNamespace(revoke_all_sessions=revoke_all_sessions)
        auths_mod.MfaChallenge = object
        auths_mod.MfaData = object
        auths_mod.MfaLimit = object
        auths_mod.MfaResetTicket = object
        sys.modules["open_webui.models.auths"] = auths_mod

        socket_mod = types.ModuleType("open_webui.socket.main")

        async def noop_async(*_args, **_kwargs):
            return None

        socket_mod.disconnect_user_sessions = noop_async
        socket_mod.emit_to_users = noop_async
        sys.modules["open_webui.socket.main"] = socket_mod

        tools_mod = types.ModuleType("open_webui.utils.tools")
        tools_mod.get_tool_server_data = noop_async
        tools_mod.get_tool_server_url = lambda url, path: f"{url}{path}"
        tools_mod.set_machines = noop_async
        tools_mod.set_tool_servers = noop_async
        sys.modules["open_webui.utils.tools"] = tools_mod

        tool_search_mod = types.ModuleType("open_webui.utils.tool_search")
        tool_search_mod.ToolSearchError = ValueError
        tool_search_mod.validate_decisions_config = lambda *_args, **_kwargs: None
        sys.modules["open_webui.utils.tool_search"] = tool_search_mod

        machines_mod = types.ModuleType("open_webui.utils.machines")
        machines_mod.MANAGED_SCHEMES = ("ssh://", "local://")
        sys.modules["open_webui.utils.machines"] = machines_mod

        class FakeExternalReranker:
            def __init__(self, api_key, url="", model="", timeout=None):
                self.api_key = api_key
                self.url = url
                self.model = model
                self.timeout = timeout
                self.rag_identity = None

            def qualify(self):
                self.captured = {
                    "api_key": self.api_key,
                    "url": self.url,
                    "model": self.model,
                    "timeout": self.timeout,
                }
                outer.captured_reranker_calls.append(self.captured)

        outer = self
        ext_reranker_mod = types.ModuleType("open_webui.retrieval.models.external")
        ext_reranker_mod.ExternalReranker = FakeExternalReranker
        sys.modules["open_webui.retrieval.models.external"] = ext_reranker_mod

    def build_app(self) -> fastapi.FastAPI:
        app = fastapi.FastAPI()
        app.state.ef = None
        app.state.rf = None
        app.state.YOUTUBE_LOADER_TRANSLATION = None

        @app.middleware("http")
        async def attach_session_state(request: fastapi.Request, call_next):
            request.state.auth_type = "jwt"
            request.state.claims = {"typ": "session"}
            request.state.user = self.admin_user
            return await call_next(request)

        app.include_router(
            self.modules["open_webui.routers.configs"].router, prefix="/api/v1/configs"
        )
        app.include_router(
            self.modules["open_webui.routers.retrieval"].router,
            prefix="/api/v1/retrieval",
        )
        return app


def _sample_retrieval_defaults(
    *,
    openai_key: str = "env-openai-embed-secret",
    ollama_key: str = "env-ollama-embed-secret",
    azure_key: str = "env-azure-embed-secret",
    reranker_key: str = "env-reranker-secret",
) -> dict[str, object]:
    defaults: dict[str, object] = {
        "ui.theme": "env-theme",
        "oauth.client.secret": "oauth-env-secret",
        "auth.mfa.enable": False,
        "auth.mfa.allow_oauth_bypass": False,
        "auth.mfa.allow_trusted_header_bypass": False,
    }
    return {
        **defaults,
        "rag.embedding_engine": "openai",
        "rag.embedding_model": "zembed",
        "rag.embedding_query_prefix": None,
        "rag.embedding_content_prefix": None,
        "rag.embedding_batch_size": 1,
        "rag.enable_async_embedding": True,
        "rag.embedding_concurrent_requests": 1,
        "rag.openai.api_base_url": "http://embed-openai.invalid/api/v1",
        "rag.openai.api_key": openai_key,
        "rag.ollama.base_url": "http://embed-ollama.invalid",
        "rag.ollama.api_key": ollama_key,
        "rag.azure_openai.base_url": "http://embed-azure.invalid",
        "rag.azure_openai.api_key": azure_key,
        "rag.azure_openai.api_version": "2024-02-01",
        "rag.reranking_engine": "external",
        "rag.reranking_model": "zerank",
        "rag.reranking_batch_size": 3,
        "rag.external_reranker_url": "http://reranker.invalid/api/v1/rerank",
        "rag.external_reranker_api_key": reranker_key,
        "rag.external_reranker_timeout": "30",
        "rag.enable_hybrid_search": True,
        "rag.bypass_embedding_and_retrieval": False,
        "rag.full_context": False,
        "rag.top_k": 4,
    }


def _fill_retrieval_keys(retrieval_mod, base: dict[str, object]) -> dict[str, object]:
    filled = dict(base)
    for storage_key in retrieval_mod.RETRIEVAL_CONFIG_KEYS.values():
        filled.setdefault(storage_key, "")
    return filled


# --- Independent check functions (reused by both main tests and hunk-removal tests) ---


def _check_config_persistence_and_preexisting_purge(source_root: Path) -> None:
    with _ExternalCredentialsRuntime(source_root) as rt:
        Config = rt.modules["open_webui.models.config"].Config
        defaults_a = _sample_retrieval_defaults(
            openai_key="env-openai-a",
            ollama_key="env-ollama-a",
            azure_key="env-azure-a",
            reranker_key="env-rerank-a",
        )
        Config.configure(
            defaults=defaults_a,
            enable_persistent=True,
            enable_oauth_persistent=False,
        )

        # Fresh seed never inserts external keys into SQLite.
        asyncio.run(Config.seed_defaults(defaults_a))
        rows = _stored_config_rows(rt.db_path)
        assert EXTERNAL_KEYS.isdisjoint(rows), f"fresh seed wrote external keys: {rows}"
        assert rows["ui.theme"] == "env-theme"

        # Pre-existing DB holding ALL non-external defaults (so new_rows is empty)
        # plus stale rows for every external key.
        _insert_raw_config_rows(
            rt.db_path,
            {
                "rag.openai.api_key": "stale-openai",
                "rag.ollama.api_key": "stale-ollama",
                "rag.azure_openai.api_key": "stale-azure",
                "rag.external_reranker_api_key": "stale-rerank",
                "ui.theme": "persisted-theme",
            },
        )
        # Even before seed_defaults runs, reads ignore stale DB rows.
        assert asyncio.run(Config.get("rag.openai.api_key")) == "env-openai-a"
        assert asyncio.run(Config.get("rag.ollama.api_key")) == "env-ollama-a"
        assert asyncio.run(Config.get("rag.azure_openai.api_key")) == "env-azure-a"
        assert (
            asyncio.run(Config.get("rag.external_reranker_api_key")) == "env-rerank-a"
        )
        many_before = asyncio.run(Config.get_many(*EXTERNAL_KEYS, "ui.theme"))
        assert many_before["rag.openai.api_key"] == "env-openai-a"
        assert many_before["rag.ollama.api_key"] == "env-ollama-a"
        assert many_before["rag.azure_openai.api_key"] == "env-azure-a"
        assert many_before["rag.external_reranker_api_key"] == "env-rerank-a"
        assert many_before["ui.theme"] == "persisted-theme"

        # Before purge, get_all and get_namespace still omit stale DB rows.
        assert EXTERNAL_KEYS.isdisjoint(asyncio.run(Config.get_all()))
        assert EXTERNAL_KEYS.isdisjoint(asyncio.run(Config.get_namespace("rag")))
        assert EXTERNAL_KEYS.isdisjoint(asyncio.run(Config.get_namespace("rag.openai")))
        assert EXTERNAL_KEYS.isdisjoint(asyncio.run(Config.get_namespace("%")))

        # seed_defaults purges pre-existing rows and commits even when new_rows is empty.
        asyncio.run(Config.seed_defaults(defaults_a))
        rows_after_purge = _stored_config_rows(rt.db_path)
        assert EXTERNAL_KEYS.isdisjoint(
            rows_after_purge
        ), f"stale rows remained after seed_defaults: {rows_after_purge}"
        assert rows_after_purge["ui.theme"] == "persisted-theme"

        # upsert ignores all four keys without writing DB or mutating DEFAULTS.
        asyncio.run(
            Config.upsert(
                {
                    "rag.openai.api_key": "admin-openai",
                    "rag.ollama.api_key": "admin-ollama",
                    "rag.azure_openai.api_key": "admin-azure",
                    "rag.external_reranker_api_key": "admin-rerank",
                    "ui.theme": "updated-theme",
                    "oauth.client.secret": "oauth-updated",
                }
            )
        )
        rows_after_upsert = _stored_config_rows(rt.db_path)
        assert EXTERNAL_KEYS.isdisjoint(rows_after_upsert)
        assert rows_after_upsert["ui.theme"] == "updated-theme"
        assert Config.DEFAULTS["rag.openai.api_key"] == "env-openai-a"
        assert Config.DEFAULTS["rag.ollama.api_key"] == "env-ollama-a"
        assert Config.DEFAULTS["rag.azure_openai.api_key"] == "env-azure-a"
        assert Config.DEFAULTS["rag.external_reranker_api_key"] == "env-rerank-a"
        assert Config.DEFAULTS["oauth.client.secret"] == "oauth-updated"

        # Rotation via restart picks up new env defaults without touching DB.
        defaults_b = _sample_retrieval_defaults(
            openai_key="env-openai-b",
            ollama_key="env-ollama-b",
            azure_key="env-azure-b",
            reranker_key="env-rerank-b",
        )
        Config.configure(
            defaults=defaults_b,
            enable_persistent=True,
            enable_oauth_persistent=False,
        )
        asyncio.run(Config.seed_defaults(defaults_b))
        rotated = asyncio.run(Config.get_many(*EXTERNAL_KEYS, "ui.theme"))
        assert rotated["rag.openai.api_key"] == "env-openai-b"
        assert rotated["rag.ollama.api_key"] == "env-ollama-b"
        assert rotated["rag.azure_openai.api_key"] == "env-azure-b"
        assert rotated["rag.external_reranker_api_key"] == "env-rerank-b"
        assert rotated["ui.theme"] == "updated-theme"
        assert EXTERNAL_KEYS.isdisjoint(_stored_config_rows(rt.db_path))


def _check_config_export_import_and_namespace_routes(source_root: Path) -> None:
    with _ExternalCredentialsRuntime(source_root) as rt:
        Config = rt.modules["open_webui.models.config"].Config
        defaults = _sample_retrieval_defaults()
        Config.configure(
            defaults=defaults,
            enable_persistent=True,
            enable_oauth_persistent=False,
        )
        asyncio.run(Config.seed_defaults(defaults))
        app = rt.build_app()
        secrets = (
            "env-openai-embed-secret",
            "env-ollama-embed-secret",
            "env-azure-embed-secret",
            "env-reranker-secret",
        )

        # GET /api/v1/configs/export and /namespace/{namespace} with persistent enabled
        # and even with stale DB rows present out-of-band.
        _insert_raw_config_rows(
            rt.db_path,
            {key: f"stale-{key}" for key in EXTERNAL_KEYS},
        )
        status_code, exported = asyncio.run(
            _asgi_request(app, "GET", "/api/v1/configs/export")
        )
        assert status_code == 200
        assert EXTERNAL_KEYS.isdisjoint(exported)
        for secret in secrets:
            assert secret not in json.dumps(exported)

        for namespace in ("rag", "rag.openai", "rag.ollama", "rag.azure_openai", "%"):
            status_code, ns_data = asyncio.run(
                _asgi_request(app, "GET", f"/api/v1/configs/namespace/{namespace}")
            )
            assert status_code == 200
            assert EXTERNAL_KEYS.isdisjoint(ns_data), (namespace, ns_data)
            for secret in secrets:
                assert secret not in json.dumps(ns_data)

        # Clean up stale rows before testing import routes.
        asyncio.run(Config.seed_defaults(defaults))

        # POST /api/v1/configs/import without MFA keys (update_mfa_config fast path).
        import_payload = {
            "config": {
                "rag.openai.api_key": "imported-openai",
                "rag.ollama.api_key": "imported-ollama",
                "rag.azure_openai.api_key": "imported-azure",
                "rag.external_reranker_api_key": "imported-rerank",
                "ui.theme": "imported-theme",
            }
        }
        status_code, imported_resp = asyncio.run(
            _asgi_request(app, "POST", "/api/v1/configs/import", import_payload)
        )
        assert status_code == 200
        assert EXTERNAL_KEYS.isdisjoint(imported_resp)
        assert imported_resp["ui.theme"] == "imported-theme"
        assert EXTERNAL_KEYS.isdisjoint(_stored_config_rows(rt.db_path))
        assert Config.DEFAULTS["rag.openai.api_key"] == "env-openai-embed-secret"
        assert Config.DEFAULTS["rag.external_reranker_api_key"] == "env-reranker-secret"

        # POST /api/v1/configs/import WITH an MFA key (update_mfa_config DB transaction path).
        mfa_import_payload = {
            "config": {
                "auth.mfa.enable": False,
                "rag.openai.api_key": "mfa-imported-openai",
                "rag.ollama.api_key": "mfa-imported-ollama",
                "rag.azure_openai.api_key": "mfa-imported-azure",
                "rag.external_reranker_api_key": "mfa-imported-rerank",
                "ui.theme": "mfa-imported-theme",
            }
        }
        status_code, mfa_resp = asyncio.run(
            _asgi_request(app, "POST", "/api/v1/configs/import", mfa_import_payload)
        )
        assert status_code == 200
        assert EXTERNAL_KEYS.isdisjoint(mfa_resp)
        assert mfa_resp["ui.theme"] == "mfa-imported-theme"
        assert EXTERNAL_KEYS.isdisjoint(_stored_config_rows(rt.db_path))
        assert Config.DEFAULTS["rag.ollama.api_key"] == "env-ollama-embed-secret"
        assert Config.DEFAULTS["rag.azure_openai.api_key"] == "env-azure-embed-secret"

        # Non-persistent mode: get_all and get_namespace also omit all four keys.
        Config.configure(
            defaults=defaults,
            enable_persistent=False,
            enable_oauth_persistent=False,
        )
        status_code, non_persist_export = asyncio.run(
            _asgi_request(app, "GET", "/api/v1/configs/export")
        )
        assert status_code == 200
        assert EXTERNAL_KEYS.isdisjoint(non_persist_export)

        status_code, non_persist_ns = asyncio.run(
            _asgi_request(app, "GET", "/api/v1/configs/namespace/rag")
        )
        assert status_code == 200
        assert EXTERNAL_KEYS.isdisjoint(non_persist_ns)


def _check_retrieval_embedding_routes(source_root: Path) -> None:
    with _ExternalCredentialsRuntime(source_root) as rt:
        Config = rt.modules["open_webui.models.config"].Config
        retrieval = rt.modules["open_webui.routers.retrieval"]
        defaults = _fill_retrieval_keys(retrieval, _sample_retrieval_defaults())
        Config.configure(
            defaults=defaults,
            enable_persistent=True,
            enable_oauth_persistent=False,
        )
        asyncio.run(Config.seed_defaults(defaults))

        # Pydantic request forms exclude key fields.
        assert "key" not in retrieval.OpenAIConfigForm.model_fields
        assert "key" not in retrieval.OllamaConfigForm.model_fields
        assert "key" not in retrieval.AzureOpenAIConfigForm.model_fields

        captured_keys: dict[str, str] = {}

        def fake_get_embedding_function(engine, model, ef, url, key, *args, **kwargs):
            captured_keys[engine] = key

            async def _embed(query, prefix=None, user=None):
                return [[0.1]]

            return _embed

        retrieval.get_embedding_function = fake_get_embedding_function
        app = rt.build_app()
        embed_fn = retrieval.get_app_embedding_function(app)

        status_code, before = asyncio.run(
            _asgi_request(app, "GET", "/api/v1/retrieval/embedding")
        )
        assert status_code == 200
        assert "key" not in before["openai_config"]
        assert "key" not in before["ollama_config"]
        assert "key" not in before["azure_openai_config"]
        before_json = json.dumps(before)
        for secret in (
            "env-openai-embed-secret",
            "env-ollama-embed-secret",
            "env-azure-embed-secret",
        ):
            assert secret not in before_json

        cases = (
            (
                "openai",
                {"openai_config": {"url": "http://updated-openai.invalid/v1", "key": "submitted-openai"}},
                "env-openai-embed-secret",
                "rag.openai.api_base_url",
                "http://updated-openai.invalid/v1",
            ),
            (
                "ollama",
                {"ollama_config": {"url": "http://updated-ollama.invalid", "key": "submitted-ollama"}},
                "env-ollama-embed-secret",
                "rag.ollama.base_url",
                "http://updated-ollama.invalid",
            ),
            (
                "azure_openai",
                {
                    "azure_openai_config": {
                        "url": "http://updated-azure.invalid",
                        "key": "submitted-azure",
                        "version": "2024-06-01",
                    }
                },
                "env-azure-embed-secret",
                "rag.azure_openai.base_url",
                "http://updated-azure.invalid",
            ),
        )
        for engine, engine_payload, expected_secret, url_key, expected_url in cases:
            payload = {
                "RAG_EMBEDDING_ENGINE": engine,
                "RAG_EMBEDDING_MODEL": "zembed",
                "RAG_EMBEDDING_BATCH_SIZE": 2,
                "ENABLE_ASYNC_EMBEDDING": True,
                "RAG_EMBEDDING_CONCURRENT_REQUESTS": 2,
                **engine_payload,
            }
            status_code, after = asyncio.run(
                _asgi_request(app, "POST", "/api/v1/retrieval/embedding/update", payload)
            )
            assert status_code == 200, (engine, after)
            assert "key" not in after["openai_config"]
            assert "key" not in after["ollama_config"]
            assert "key" not in after["azure_openai_config"]
            after_json = json.dumps(after)
            for secret in (
                "env-openai-embed-secret",
                "env-ollama-embed-secret",
                "env-azure-embed-secret",
            ):
                assert secret not in after_json
            rows = _stored_config_rows(rt.db_path)
            assert EXTERNAL_KEYS.isdisjoint(rows)
            assert rows[url_key] == expected_url
            asyncio.run(embed_fn("probe"))
            assert captured_keys[engine] == expected_secret


def _check_retrieval_config_routes(source_root: Path) -> None:
    with _ExternalCredentialsRuntime(source_root) as rt:
        Config = rt.modules["open_webui.models.config"].Config
        retrieval = rt.modules["open_webui.routers.retrieval"]
        defaults = _fill_retrieval_keys(retrieval, _sample_retrieval_defaults())
        Config.configure(
            defaults=defaults,
            enable_persistent=True,
            enable_oauth_persistent=False,
        )
        asyncio.run(Config.seed_defaults(defaults))

        assert "RAG_EXTERNAL_RERANKER_API_KEY" not in retrieval.ConfigForm.model_fields

        app = rt.build_app()
        status_code, before = asyncio.run(
            _asgi_request(app, "GET", "/api/v1/retrieval/config")
        )
        assert status_code == 200
        assert "RAG_EXTERNAL_RERANKER_API_KEY" not in before
        assert "env-reranker-secret" not in json.dumps(before)

        status_code, after = asyncio.run(
            _asgi_request(
                app,
                "POST",
                "/api/v1/retrieval/config/update",
                {
                    "RAG_EXTERNAL_RERANKER_API_KEY": "submitted-reranker-secret",
                    "TOP_K": 9,
                },
            )
        )
        assert status_code == 200, after
        assert "RAG_EXTERNAL_RERANKER_API_KEY" not in after
        assert "env-reranker-secret" not in json.dumps(after)
        assert after["TOP_K"] == 9

        rows = _stored_config_rows(rt.db_path)
        assert EXTERNAL_KEYS.isdisjoint(rows)
        assert rows["rag.top_k"] == 9
        assert len(rt.captured_reranker_calls) == 1
        assert rt.captured_reranker_calls[0]["api_key"] == "env-reranker-secret"

        # Runtime reranking helper also receives the environment-delivered key.
        retrieval_utils = rt.modules["open_webui.retrieval.utils"]
        reranker = retrieval_utils.get_external_reranker(
            asyncio.run(Config.get_many(*retrieval_utils.RERANKING_CONFIG_KEYS))
        )
        assert reranker is not None
        assert reranker.api_key == "env-reranker-secret"


def _check_frontend_documents_and_api_contract(source_root: Path) -> None:
    documents = (
        source_root / "src/lib/components/admin/Settings/Documents.svelte"
    ).read_text(encoding="utf-8")

    forbidden_snippets = (
        "let OpenAIKey = ''",
        "let AzureOpenAIKey = ''",
        "let OllamaKey = ''",
        "RAG_OPENAI_API_KEY: OpenAIKey",
        "RAG_OLLAMA_API_KEY: OllamaKey",
        "RAG_AZURE_OPENAI_API_KEY: AzureOpenAIKey",
        "RAG_OPENAI_API_KEY: $i18n.t(",
        "RAG_OLLAMA_API_KEY: $i18n.t(",
        "RAG_AZURE_OPENAI_API_KEY: $i18n.t(",
        "RAG_EXTERNAL_RERANKER_API_KEY: $i18n.t(",
        "'RAG_OPENAI_API_KEY'",
        "'RAG_OLLAMA_API_KEY'",
        "'RAG_AZURE_OPENAI_API_KEY'",
        "'RAG_EXTERNAL_RERANKER_API_KEY'",
        "AzureOpenAIKey === ''",
        "key: OpenAIKey",
        "key: OllamaKey",
        "key: AzureOpenAIKey",
        "embeddingConfig.openai_config.key",
        "embeddingConfig.ollama_config.key",
        "embeddingConfig.azure_openai_config.key",
        "bind:value={OpenAIKey}",
        "bind:value={OllamaKey}",
        "bind:value={AzureOpenAIKey}",
        "bind:value={RAGConfig.RAG_EXTERNAL_RERANKER_API_KEY}",
        "settings.admin.documents.openaikey.description",
        "settings.admin.documents.ollamakey.description",
        "settings.admin.documents.azureopenaikey.description",
        "settings.admin.documents.ragExternalRerankerApiKey.description",
    )
    for snippet in forbidden_snippets:
        assert snippet not in documents, f"forbidden snippet remained: {snippet}"

    notice = (
        "Managed externally by the service. Restart the service after rotating it."
    )
    assert documents.count(notice) == 4, (
        f"expected 4 external-management descriptions, got {documents.count(notice)}"
    )
    assert (
        documents.count("{$i18n.t('Managed externally by the service')}") == 4
    ), "expected 4 external-management status labels"

    submit_scrub = "delete ragConfigUpdate.RAG_EXTERNAL_RERANKER_API_KEY;"
    submit_call = "const res = await updateRAGConfig(getAccessToken(), {"
    assert submit_scrub in documents
    assert documents.index(submit_scrub) < documents.index(submit_call)

    api_contract = (
        source_root / "src/lib/apis/retrieval/index.ts"
    ).read_text(encoding="utf-8")
    openai_type = api_contract.split("type OpenAIConfigForm = {", 1)[1].split("};", 1)[0]
    azure_type = api_contract.split("type AzureOpenAIConfigForm = {", 1)[1].split(
        "};", 1
    )[0]
    assert "key:" not in openai_type
    assert "url: string;" in openai_type
    assert "key:" not in azure_type
    assert "url: string;" in azure_type
    assert "version: string;" in azure_type


class OpenWebUIExternalCredentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir, cls.before_source, cls.patched_source = (
            _materialize_0_14_3_trees()
        )
        cls.addClassCleanup(cls.temp_dir.cleanup)

    def test_patch_header_scope_and_python_compilation(self):
        patch_text = PATCH_0007.read_text(encoding="utf-8")
        self.assertIn(OPEN_WEBUI_COMMIT, patch_text)
        self.assertIn(OPEN_WEBUI_SDIST_SHA256, patch_text)
        hunks = epoch_rt.patch_hunks(patch_text)
        self.assertEqual({path for path, _ in hunks}, PATCHED_FILES)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "py_compile",
                "backend/open_webui/models/config.py",
                "backend/open_webui/routers/retrieval.py",
            ],
            cwd=self.patched_source,
            env={
                **os.environ,
                "PYTHONPYCACHEPREFIX": str(self.patched_source / ".pycache"),
            },
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )

    def test_upstream_env_precedence_and_flat_canonical_key_config_json_import(self):
        # New 0.14.3 env names win over legacy RAG_* fallbacks.
        with _ExternalCredentialsRuntime(
            self.patched_source,
            load_full_config=True,
            env_overrides={
                "EMBEDDING_OPENAI_API_KEY": "new-openai-key",
                "RAG_OPENAI_API_KEY": "old-openai-key",
                "EMBEDDING_OLLAMA_API_KEY": "new-ollama-key",
                "RAG_OLLAMA_API_KEY": "old-ollama-key",
                "EMBEDDING_AZURE_OPENAI_API_KEY": "new-azure-key",
                "RAG_AZURE_OPENAI_API_KEY": "old-azure-key",
                "EXTERNAL_RERANKER_API_KEY": "new-reranker-key",
                "RAG_EXTERNAL_RERANKER_API_KEY": "old-reranker-key",
            },
        ) as rt:
            config_mod = rt.modules["open_webui.config"]
            Config = rt.modules["open_webui.models.config"].Config
            self.assertEqual(config_mod.DEFAULT_CONFIG["rag.openai.api_key"], "new-openai-key")
            self.assertEqual(config_mod.DEFAULT_CONFIG["rag.ollama.api_key"], "new-ollama-key")
            self.assertEqual(config_mod.DEFAULT_CONFIG["rag.azure_openai.api_key"], "new-azure-key")
            self.assertEqual(
                config_mod.DEFAULT_CONFIG["rag.external_reranker_api_key"],
                "new-reranker-key",
            )

            # A flat config.json with the four canonical key names: DB import skips the
            # four keys and stores the others.
            legacy_file = rt.data_dir / "config.json"
            legacy_file.write_text(
                json.dumps(
                    {
                        "rag.openai.api_key": "legacy-json-openai",
                        "rag.ollama.api_key": "legacy-json-ollama",
                        "rag.azure_openai.api_key": "legacy-json-azure",
                        "rag.external_reranker_api_key": "legacy-json-reranker",
                        "ui.watermark": "legacy-watermark",
                    }
                ),
                encoding="utf-8",
            )
            asyncio.run(config_mod.import_legacy_config_json())
            asyncio.run(config_mod.seed_registered_defaults())
            rows = _stored_config_rows(rt.db_path)
            self.assertTrue(EXTERNAL_KEYS.isdisjoint(rows))
            self.assertEqual(rows["ui.watermark"], "legacy-watermark")
            self.assertEqual(Config.DEFAULTS["rag.openai.api_key"], "new-openai-key")
            self.assertEqual(
                Config.DEFAULTS["rag.external_reranker_api_key"], "new-reranker-key"
            )

        # Legacy RAG_* names still work as fallbacks when new names are unset,
        # and stay outside stored configuration.
        with _ExternalCredentialsRuntime(
            self.patched_source,
            load_full_config=True,
            env_overrides={
                "RAG_OPENAI_API_KEY": "fallback-openai-key",
                "RAG_OLLAMA_API_KEY": "fallback-ollama-key",
                "RAG_AZURE_OPENAI_API_KEY": "fallback-azure-key",
                "RAG_EXTERNAL_RERANKER_API_KEY": "fallback-reranker-key",
            },
        ) as rt:
            config_mod = rt.modules["open_webui.config"]
            self.assertEqual(
                config_mod.DEFAULT_CONFIG["rag.openai.api_key"], "fallback-openai-key"
            )
            self.assertEqual(
                config_mod.DEFAULT_CONFIG["rag.ollama.api_key"], "fallback-ollama-key"
            )
            self.assertEqual(
                config_mod.DEFAULT_CONFIG["rag.azure_openai.api_key"],
                "fallback-azure-key",
            )
            self.assertEqual(
                config_mod.DEFAULT_CONFIG["rag.external_reranker_api_key"],
                "fallback-reranker-key",
            )
            asyncio.run(config_mod.seed_registered_defaults())
            self.assertTrue(EXTERNAL_KEYS.isdisjoint(_stored_config_rows(rt.db_path)))

    def test_config_persistence_and_preexisting_purge(self):
        _check_config_persistence_and_preexisting_purge(self.patched_source)

    def test_config_export_import_and_namespace_routes(self):
        _check_config_export_import_and_namespace_routes(self.patched_source)

    def test_retrieval_embedding_routes_keep_all_embedding_keys_external(self):
        _check_retrieval_embedding_routes(self.patched_source)

    def test_retrieval_config_routes_keep_reranker_key_external(self):
        _check_retrieval_config_routes(self.patched_source)

    def test_admin_document_controls_and_api_types_keep_keys_external(self):
        _check_frontend_documents_and_api_contract(self.patched_source)

    def test_unpatched_0_14_3_fails_every_external_credential_check(self):
        for name, check in (
            ("persistence", _check_config_persistence_and_preexisting_purge),
            ("configs-routes", _check_config_export_import_and_namespace_routes),
            ("embedding-routes", _check_retrieval_embedding_routes),
            ("retrieval-config-routes", _check_retrieval_config_routes),
            ("frontend", _check_frontend_documents_and_api_contract),
        ):
            with self.subTest(check=name):
                with self.assertRaises(AssertionError):
                    check(self.before_source)

    def test_every_hunk_of_patch_0007_is_required_by_a_check(self):
        hunks = epoch_rt.patch_hunks(PATCH_0007.read_text(encoding="utf-8"))
        self.assertGreater(len(hunks), 0)

        def check_for_hunk(path: str, lines: list[str]):
            body = "\n".join(lines)
            if path == "backend/open_webui/models/config.py":
                if "get_namespace" in lines[0] or "namespace" in body:
                    return _check_config_export_import_and_namespace_routes
                if "get_all" in body or "dict(Config.DEFAULTS)" in body:
                    return _check_config_export_import_and_namespace_routes
                return _check_config_persistence_and_preexisting_purge
            if path == "backend/open_webui/routers/retrieval.py":
                if "RAG_EXTERNAL_RERANKER_API_KEY" in body:
                    return _check_retrieval_config_routes
                return _check_retrieval_embedding_routes
            return _check_frontend_documents_and_api_contract

        for index, (path, lines) in enumerate(hunks, start=1):
            with self.subTest(hunk=index, path=path, header=lines[0]):
                with tempfile.TemporaryDirectory() as tmp:
                    tree = Path(tmp)
                    shutil.copytree(self.patched_source / "backend", tree / "backend")
                    shutil.copytree(self.patched_source / "src", tree / "src")
                    single = tree / "single.patch"
                    single.write_text(
                        "\n".join([f"--- a/{path}", f"+++ b/{path}", *lines]) + "\n",
                        encoding="utf-8",
                    )
                    result = subprocess.run(
                        ["patch", "--batch", "--fuzz=0", "-R", "-p1", "-i", str(single)],
                        cwd=tree,
                        text=True,
                        capture_output=True,
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode,
                        0,
                        f"failed to reverse hunk {index} ({path}):\n{result.stdout}{result.stderr}",
                    )
                    check = check_for_hunk(path, lines)
                    expected = (
                        NameError
                        if path == "backend/open_webui/models/config.py"
                        and "+EXTERNAL_AUTHORITY_CONFIG_KEYS = frozenset(" in "\n".join(lines)
                        else AssertionError
                    )
                    with mock.patch("logging.Logger.exception"):
                        with self.assertRaises(
                            expected,
                            msg=f"check passed with hunk {index} ({path} {lines[0]}) removed",
                        ):
                            check(tree)


if __name__ == "__main__":
    unittest.main()
