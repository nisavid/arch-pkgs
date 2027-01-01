"""Import the 0005-patched Open WebUI 0.14.3 modules with the rest stubbed.

They come from the pristine source plus the patch, or from a built package.

The modules that the gate touches run as they are. Every other Open WebUI
module, and every third-party module that CI does not install, is a stub, so a
test supplies only the settings, records, and stores its case needs.
"""

import asyncio
import contextlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sqlalchemy
import sqlalchemy.orm

from tests.open_webui_household_source_fixture import (
    materialize_exact_open_webui_source,
)

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "packages" / "open-webui"
RAG_GATE = PACKAGE_DIR / "open-webui-rag-gate.py"
RAG_PATCH = PACKAGE_DIR / "0005-require-qualified-reranking.patch"
REAL_MODULES = (
    "open_webui.utils.chat_id",
    "open_webui.utils.misc",
    "open_webui.retrieval.rag_gate",
    "open_webui.retrieval.utils",
    "open_webui.retrieval.external",
    "open_webui.retrieval.models.external",
    "open_webui.routers.retrieval",
    "open_webui.tools.knowledge_fs",
    "open_webui.tools.visualizations",
    "open_webui.tools.builtin",
    "open_webui.utils.tools",
    "open_webui.utils.context_compaction",
    "open_webui.utils.middleware",
    "open_webui.utils.models",
    "open_webui.utils.tool_approval",
    "open_webui.utils.subagents",
    "open_webui.utils.timers",
    "open_webui.routers.mcp",
)
STUBBED_PACKAGES = frozenset(
    {
        "aiocache",
        "aiofiles",
        "aiohttp",
        "bs4",
        "ftfy",
        "langchain_core",
        "markdown",
        "mcp",
        "numpy",
        "open_webui",
        "PIL",
        "re2",
        "tiktoken",
        "validators",
        "yaml",
    }
)
# The packaged retrieval settings, by their stored names.
PACKAGED_CONFIG = {
    "rag.bypass_embedding_and_retrieval": False,
    "rag.enable_hybrid_search": True,
    "rag.enable_hybrid_search_enriched_texts": False,
    "rag.external_reranker_api_key": "fixture-key",
    "rag.external_reranker_timeout": "30",
    "rag.external_reranker_url": "http://127.0.0.1:9000/v1/rerank",
    "rag.full_context": False,
    "rag.hybrid_bm25_weight": 0.5,
    "rag.relevance_threshold": 0.0,
    "rag.reranking_batch_size": 32,
    "rag.reranking_engine": "external",
    "rag.reranking_model": "fixture-reranker",
    "rag.tiktoken_encoding_name": "fixture-encoding",
    "rag.top_k": 3,
    "rag.top_k_reranker": 3,
    "chat.context_compaction.token_threshold": 80000,
}


class _StubValue:
    """Stands in for any class: takes any fields, and any Pydantic model may use it."""

    def __init__(self, *_args, **fields):
        vars(self).update(fields)

    @classmethod
    def __get_pydantic_core_schema__(cls, _source, _handler):
        from pydantic_core import core_schema

        return core_schema.any_schema()


class _StubModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        if re.fullmatch(r"[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*", name):
            value = type(name, (_StubValue,), {})
        elif re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            value = _StubConstant(name)
        else:
            value = mock.MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, value)
        return value


class _StubConstant(str):
    """A setting: usable as text, and open to any attribute."""

    __slots__ = ()

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _StubConstant(f"{self}.{name}")


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, backend: Path, stubbed: frozenset, real: tuple):
        self.backend = backend
        self.stubbed = stubbed
        self.real = real

    def find_spec(self, name, _path=None, _target=None):
        if name in self.real:
            source = self.backend / name.replace(".", "/")
            # A package runs its own __init__; the modules inside it are found here too.
            return importlib.util.spec_from_file_location(
                name,
                source / "__init__.py" if source.is_dir() else source.with_suffix(".py"),
            )
        if name.partition(".")[0] in self.stubbed:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        return _StubModule(spec.name)

    def exec_module(self, module):
        pass


class Config:
    """The stored settings."""

    values: dict = {}

    @classmethod
    async def get(cls, key, default=None):
        return cls.values.get(key, default)

    @classmethod
    async def get_many(cls, *keys):
        return {key: cls.values.get(key) for key in keys}

    @classmethod
    async def upsert(cls, updates):
        cls.values = {**cls.values, **updates}


Base = sqlalchemy.orm.declarative_base()


class ChatFile(Base):
    """The columns of upstream's record of a chat's files that the gate reads."""

    __tablename__ = "chat_file"

    id = sqlalchemy.Column(sqlalchemy.Text, primary_key=True)
    chat_id = sqlalchemy.Column(sqlalchemy.Text, nullable=False)
    file_id = sqlalchemy.Column(sqlalchemy.Text, nullable=False)


class ChatMessage(Base):
    """The columns of upstream's stored messages that the gate reads."""

    __tablename__ = "chat_message"

    id = sqlalchemy.Column(sqlalchemy.Integer, primary_key=True)
    chat_id = sqlalchemy.Column(sqlalchemy.Text, nullable=False)
    role = sqlalchemy.Column(sqlalchemy.Text, nullable=False)
    files = sqlalchemy.Column(sqlalchemy.JSON, nullable=True)


class ChatRecord:
    """Real chat_file and chat_message tables behind upstream's session."""

    def __init__(self):
        self.engine = sqlalchemy.create_engine(
            "sqlite://", poolclass=sqlalchemy.pool.StaticPool
        )
        Base.metadata.create_all(self.engine)

    def insert(self, chat_id, *file_ids):
        with sqlalchemy.orm.Session(self.engine) as session:
            session.add_all(
                ChatFile(id=f"{chat_id}/{file_id}", chat_id=chat_id, file_id=file_id)
                for file_id in file_ids
            )
            session.commit()

    def insert_message(self, chat_id, role, files):
        with sqlalchemy.orm.Session(self.engine) as session:
            session.add(ChatMessage(chat_id=chat_id, role=role, files=files))
            session.commit()

    @contextlib.asynccontextmanager
    async def get_async_db_context(self, _db=None):
        with sqlalchemy.orm.Session(self.engine) as session:

            async def execute(statement):
                return session.execute(statement)

            yield SimpleNamespace(execute=execute)


class PatchedOpenWebUI:
    """The patched source tree, and its gated modules imported from it.

    With private_site, the modules come from that built package instead, and so
    does the real tiktoken.
    """

    # The modules that run as they are. A subclass may name more.
    real_modules = REAL_MODULES

    def __init__(self, private_site: Path | None = None):
        self.temporary = None
        self.stubbed = STUBBED_PACKAGES - ({"tiktoken"} if private_site else set())
        try:
            backend = private_site or self._patched_backend()
            self._finder = _Finder(backend, self.stubbed, self.real_modules)
            self._replaced = {
                name: sys.modules.pop(name)
                for name in list(sys.modules)
                if name.partition(".")[0] in self.stubbed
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
        subprocess.run(
            ["git", "apply", str(RAG_PATCH)],
            cwd=self.source,
            text=True,
            capture_output=True,
            timeout=20,
            check=True,
        )
        backend = self.source / "backend"
        shutil.copyfile(RAG_GATE, backend / "open_webui/retrieval/rag_gate.py")
        return backend

    def _clean_up(self):
        if self.temporary:
            self.temporary.cleanup()

    def __getitem__(self, name):
        return self.modules[f"open_webui.{name}"]

    def _supply_real_values(self):
        env = importlib.import_module("open_webui.env")
        env.GLOBAL_LOG_LEVEL = "CRITICAL"
        env.ENABLE_FORWARD_USER_INFO_HEADERS = False
        env.BYPASS_RETRIEVAL_ACCESS_CONTROL = False
        env.ENABLE_KB_EXEC = False
        env.VIEW_FILE_DEFAULT_MAX_CHARS = 10_000
        env.VIEW_FILE_MAX_CHARS = 100_000
        for name in ("open_webui.config", "open_webui.models.config"):
            importlib.import_module(name).Config = Config
        # Upstream's codec is stdlib json unless ENABLE_ORJSON is set.
        importlib.import_module("open_webui.utils.json_codec").JSONCodec = json
        importlib.import_module("open_webui.models.chats").ChatFile = ChatFile
        messages = importlib.import_module("open_webui.models.chat_messages")
        messages.ChatMessage = ChatMessage

    def _uninstall(self):
        sys.meta_path.remove(self._finder)
        for name in list(sys.modules):
            if name.partition(".")[0] in self.stubbed:
                del sys.modules[name]
        sys.modules.update(self._replaced)

    def close(self):
        self._uninstall()
        self._clean_up()


def run(awaitable):
    return asyncio.run(awaitable)
