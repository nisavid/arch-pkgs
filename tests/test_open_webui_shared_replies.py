"""Tests for patch 0017: turn off replies to shared chats."""

import asyncio
import contextlib
import hashlib
import importlib
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fastapi
from sqlalchemy import JSON, Column, Text, create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, declarative_base
from sqlalchemy.pool import StaticPool

from tests import (
    open_webui_local_machines_runtime as local_rt,
    open_webui_session_epoch_runtime as epoch_rt,
    open_webui_tunnel_endpoints_runtime as tunnel_rt,
)
from tests.open_webui_household_source_fixture import FIXTURE_ROOT
from tests.open_webui_rag_gate_runtime import PACKAGE_DIR, run

HTML_FILE_PATCH = PACKAGE_DIR / "0016-sandbox-html-files.patch"
SHARED_REPLIES_PATCH = PACKAGE_DIR / "0017-turn-off-shared-replies.patch"

# Packed from pristine 0.14.3 with gzip.GzipFile(filename='', mtime=0, compresslevel=6).
FIXTURE_ARCHIVE = FIXTURE_ROOT / "open-webui-0.14.3-pristine-shared-replies.tar.gz"
FIXTURE_SHA256 = "ba56bfc0d730f0ea4eaa4b192da005fd0e3562ada2b697b6c198dba9e3ca5b7f"
FIXTURE_FILES = frozenset({
    "backend/open_webui/models/access_grants.py", "backend/open_webui/models/chat_messages.py",
    "backend/open_webui/models/chats.py", "backend/open_webui/models/folders.py",
    "backend/open_webui/models/shared_chats.py", "backend/open_webui/utils/access_control/folders.py",
    "backend/open_webui/utils/inbox.py", "backend/open_webui/utils/session_records.py",
    "src/lib/components/chat/ShareChatModal.svelte",
    "src/lib/components/layout/Sidebar/Folders/FolderShareModal.svelte",
    "src/lib/components/teams/Team.svelte",
})
PATCHED_FILES = [
    "backend/open_webui/models/chats.py", "backend/open_webui/models/folders.py",
    "backend/open_webui/models/shared_chats.py", "backend/open_webui/routers/search.py",
    "backend/open_webui/utils/inbox.py", "backend/open_webui/utils/machines/__init__.py",
    "src/lib/components/chat/ShareChatModal.svelte",
    "src/lib/components/layout/Sidebar/Folders/FolderShareModal.svelte",
    "src/lib/components/teams/Team.svelte",
]
REAL_MODULES = (
    "open_webui.env", "open_webui.constants", "open_webui.utils.misc", "open_webui.utils.chat_id",
    "open_webui.utils.session_records", "open_webui.models.config", "open_webui.models.users",
    "open_webui.models.access_grants", "open_webui.models.folders", "open_webui.models.shared_chats",
    "open_webui.models.chat_messages", "open_webui.models.chats", "open_webui.utils.access_control",
    "open_webui.utils.access_control.folders", "open_webui.utils.agents.session", "open_webui.utils.machines",
    "open_webui.utils.machines.tunnel", "open_webui.utils.tools", "open_webui.utils.inbox",
    "open_webui.routers.chats", "open_webui.routers.folders", "open_webui.routers.search",
)
STUBBED_PACKAGES = (
    tunnel_rt.ALWAYS_STUBBED | {"itsdangerous", "loguru", "opentelemetry", "requests"}
) - {"cryptography"}
MACHINE_IDS = ("tether:m1", "template:conn-1:tpl-1", "direct-1", "ssh-1")


def _chat_json(title: str, messages: list[dict], **extra) -> dict:
    return {
        "title": title, "messages": list(messages),
        "history": {"messages": {m["id"]: dict(m) for m in messages}, "currentId": messages[-1]["id"]},
        **extra,
    }


def _machine_connection(conn_id: str, url: str, grant_user_id: str, **extra) -> dict:
    grant = {"principal_type": "user", "principal_id": grant_user_id, "permission": "read"}
    return {
        "id": conn_id, "url": url, "enabled": True, "auth_type": "none",
        "config": {"open_webui_access": True, "access_grants": [grant]}, **extra,
    }


def _add_fixture(source_root: Path) -> None:
    digest = hashlib.sha256(FIXTURE_ARCHIVE.read_bytes()).hexdigest()
    if digest != FIXTURE_SHA256:
        raise RuntimeError(f"shared-replies fixture digest mismatch: {digest}")
    with tarfile.open(FIXTURE_ARCHIVE, mode="r:gz") as archive:
        members = archive.getmembers()
        if frozenset(m.name for m in members if m.isfile()) != FIXTURE_FILES:
            raise RuntimeError("shared-replies fixture member set mismatch")
        if any(not (m.isfile() or m.isdir()) for m in members):
            raise RuntimeError("shared-replies fixture contains an unsafe member")
        archive.extractall(source_root, filter="data")


def _materialize_trees() -> tuple[tempfile.TemporaryDirectory, Path, Path]:
    temporary, source_root = tunnel_rt.materialize_patched_0_14_3_tree()
    try:
        _add_fixture(source_root)
        epoch_rt.apply_patch(HTML_FILE_PATCH, source_root)
        before = source_root / "before-0017"
        shutil.copytree(source_root / "backend", before / "backend")
        shutil.copytree(source_root / "src", before / "src")
        epoch_rt.apply_patch(SHARED_REPLIES_PATCH, source_root)
    except BaseException:
        temporary.cleanup()
        raise
    return temporary, before, source_root


class _AsyncSessionAdapter:
    """Async session facade backed by a sync SQLAlchemy SQLite Session."""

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


class _SharedRepliesHarness:
    """Isolated import of Open WebUI's chat, folder, search, inbox, and machine modules."""

    def __init__(self, source_root: Path):
        self._stack = contextlib.ExitStack()
        self.modules: dict[str, object] = {}
        try:
            self.data_root = Path(self._stack.enter_context(tempfile.TemporaryDirectory()))
            self.engine = create_engine("sqlite://", poolclass=StaticPool)
            self._stack.callback(self.engine.dispose)
            env = {
                "DATA_DIR": str(self.data_root), "ENABLE_TOOL_SERVERS": "true",
                "ENABLE_ADMIN_CHAT_ACCESS": "true", "WEBUI_SECRET_KEY": epoch_rt.SIGNING_KEY,
                "DATABASE_URL": "sqlite://",
            }
            self._stack.enter_context(mock.patch.dict(os.environ, env, clear=False))

            owns = lambda n: n.partition(".")[0] in STUBBED_PACKAGES
            replaced = {n: sys.modules.pop(n) for n in list(sys.modules) if owns(n)}
            finder = tunnel_rt._Finder(source_root / "backend", STUBBED_PACKAGES, REAL_MODULES)
            writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
            sys.meta_path.insert(0, finder)

            def _restore():
                with contextlib.suppress(ValueError):
                    sys.meta_path.remove(finder)
                for name in list(sys.modules):
                    if owns(name):
                        del sys.modules[name]
                sys.modules.update(replaced)
                sys.dont_write_bytecode = writes_bytecode

            self._stack.callback(_restore)
            self._base = declarative_base()
            self._supply_stubs()
            for name in REAL_MODULES:
                self.modules[name] = importlib.import_module(name)
            self._wire_runtime()
            self._base.metadata.create_all(self.engine)
            self.app = fastapi.FastAPI()
            self.app.state.redis = None
            for name in ("chats", "folders", "search"):
                self.app.include_router(self[f"routers.{name}"].router, prefix=f"/api/v1/{name}")
        except BaseException:
            self.close()
            raise

    @contextlib.asynccontextmanager
    async def db_context(self, db=None):
        if db is not None:
            yield db
            return
        with Session(self.engine, autoflush=False, expire_on_commit=False) as session:
            yield _AsyncSessionAdapter(session)

    async def db_dependency(self):
        async with self.db_context() as db:
            yield db

    def _supply_stubs(self) -> None:
        local_rt._install_http_stubs()
        local_rt._install_ssh_stubs()
        stub = lambda name: importlib.import_module(f"open_webui.{name}")

        class _TeamMember(self._base):
            __tablename__ = "team_member"
            id = Column(Text, primary_key=True)
            team_id = Column(Text, nullable=False)
            user_id = Column(Text, nullable=False)
            status = Column(Text, nullable=False, default="active")

        class _FileResource(self._base):
            __tablename__ = "file"
            id = Column(Text, primary_key=True)
            user_id = Column(Text)

        self._file_resource = _FileResource
        self.current_user = None
        self.tokens: dict[str, dict] = {}
        permissions = {
            "workspace": {},
            "sharing": {"public_chats": True, "open_chats": True, "folders": True},
            "access_grants": {"allow_users": True, "allow_groups": True, "allow_teams": True},
            "chat": {"share": True, "import": True, "edit": True},
            "features": {"folders": True, "notes": False, "canvas": False, "channels": False},
        }
        stubs = (
            ("internal.db", {
                "Base": self._base, "JSONField": JSON, "AsyncSession": AsyncSession,
                "get_async_db": self.db_context, "get_async_db_context": self.db_context,
                "get_async_session": self.db_dependency,
            }),
            ("config", {
                "BYPASS_ADMIN_ACCESS_CONTROL": False, "MACHINE_PROXY_HEADERS": {},
                "DEFAULT_USER_PERMISSIONS": permissions,
            }),
            ("models.teams", {"TeamMember": _TeamMember, "JOINED": _TeamMember.status == "active"}),
            ("models.groups", {"Groups": SimpleNamespace(get_groups_by_member_id=mock.AsyncMock(return_value=[]))}),
            ("models.tags", {"Tags": SimpleNamespace(
                get_tags_by_resources=mock.AsyncMock(return_value={}), add_tags_to_resources=mock.AsyncMock(),
            )}),
            ("runs", {
                "list_run_ids_by_item_id": mock.AsyncMock(return_value=[]),
                "get_response_streams_by_chat_id": mock.AsyncMock(return_value=[]),
            }),
            ("socket.main", {"refresh_access": mock.AsyncMock()}),
            ("utils.context_compaction", {"get_chat_context_usage": mock.AsyncMock(return_value=None)}),
            ("utils.json_codec", {"JSONCodec": json}),
            ("utils.response", {"normalize_usage": lambda u: u}),
            ("events", {"publish_event": mock.AsyncMock()}),
            ("utils.access_control.tasks", {"unassign_tasks_without_access": mock.AsyncMock()}),
            ("utils.auth", {
                "bearer_security": lambda: None,
                "get_current_user": mock.AsyncMock(side_effect=lambda *_a, **_kw: self.current_user),
                "get_verified_user": lambda: self.current_user,
                "get_optional_verified_user": lambda: self.current_user,
                "get_admin_user": lambda: self.current_user,
                "decode_token": lambda token: self.tokens.get(token),
            }),
        )
        for mod, attrs in stubs:
            vars(stub(mod)).update(attrs)

    def _wire_runtime(self) -> None:
        importlib.import_module("open_webui.utils.auth").get_verified_user_by_id = (
            self["models.users"].Users.get_user_by_id
        )
        importlib.import_module("open_webui.utils.comments").resource_models = lambda: {
            **dict.fromkeys(("model", "knowledge", "prompt", "skill", "tool"), self._file_resource),
            "chat": self["models.chats"].Chat,
        }
        self["utils.machines.tunnel"].tunnels.clear()

    def __getitem__(self, name: str):
        return self.modules[f"open_webui.{name}"]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        self._stack.close()

    def _model(self, spec: str):
        module, model = spec.split(".", 1)
        return getattr(self[f"models.{module}"], model)

    def seed(self, spec: str, **fields):
        now = int(time.time())
        cls = self._model(spec)
        for col in ("created_at", "updated_at", "last_active_at"):
            if hasattr(cls, col) and col not in fields:
                fields[col] = now
        row = cls(**fields)
        with Session(self.engine, expire_on_commit=False) as session:
            session.add(row)
            session.commit()
        return row

    def raw(self, spec: str, pk: str):
        with Session(self.engine) as session:
            return session.get(self._model(spec), pk)

    def grant(self, resource_type: str, resource_id: str, principal_id: str, *permissions: str) -> None:
        for perm in permissions:
            self.seed(
                "access_grants.AccessGrant", id=f"{resource_type}:{resource_id}:{principal_id}:{perm}",
                resource_type=resource_type, resource_id=resource_id,
                principal_type="user", principal_id=principal_id, permission=perm,
            )

    def add_chat(
        self, chat_id: str, user_id: str, *, title: str = "Chat", content: str = "hello",
        messages: list[dict] | None = None, folder_id: str | None = None,
        share_id: str | None = None, extra_chat: dict | None = None,
    ) -> None:
        now = int(time.time())
        msgs = messages or [{"id": "m1", "role": "user", "content": content, "user_id": user_id}]
        self.seed(
            "chats.Chat", id=chat_id, user_id=user_id, title=title,
            chat=_chat_json(title, msgs, **(extra_chat or {})), folder_id=folder_id, share_id=share_id,
            archived=False, pinned=False, meta={}, current_message_id=msgs[-1]["id"],
            created_at=now, updated_at=now,
        )
        for idx, m in enumerate(msgs):
            self.seed(
                "chat_messages.ChatMessage", id=f"{chat_id}-{m['id']}", chat_id=chat_id,
                user_id=m.get("user_id", user_id), role=m["role"], content=m.get("content", ""),
                parent_id=m.get("parentId"), meta=m.get("meta"), done=True,
                created_at=now + idx, updated_at=now + idx,
            )

    def request(self, user, method: str, path: str, *, body=None, query_string: bytes = b""):
        self.current_user = user
        return run(local_rt.asgi_request(self.app, method, path, body=body, query_string=query_string))


class SharedRepliesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp, cls.unpatched_root, cls.patched_root = _materialize_trees()
        cls.addClassCleanup(cls._temp.cleanup)

    def _seed_stored_continue(self, h: _SharedRepliesHarness):
        UserModel = h["models.users"].UserModel
        alice, bob, admin = (
            UserModel.model_validate(h.seed(
                "users.User", id=uid, email=f"{uid}@example.test", name=uid.title(),
                role=role, profile_image_url="/user.png",
            ))
            for uid, role in (("alice", "user"), ("bob", "user"), ("admin", "admin"))
        )

        # Direct shared chat with stored 'continue' and a later live message.
        snap_msg = {"id": "m1", "role": "user", "content": "snapshot-token", "user_id": alice.id}
        live_msg = {"id": "m2", "role": "user", "content": "live-only-token", "user_id": alice.id, "parentId": "m1"}
        h.add_chat("chat-direct", alice.id, title="Direct Chat", share_id="share-direct", messages=[snap_msg, live_msg])
        h.seed(
            "shared_chats.SharedChat", id="share-direct", chat_id="chat-direct", user_id=alice.id,
            title="Direct Chat", chat=_chat_json("Direct Chat", [snap_msg], share_mode="continue"),
        )
        h.grant("shared_chat", "chat-direct", bob.id, "read")

        # Shared folder with stored 'continue' and read+write grants to Bob.
        h.seed(
            "folders.Folder", id="folder-shared", user_id=alice.id, name="Shared Folder",
            data={"share_mode": "continue"}, meta={}, is_expanded=False,
        )
        h.grant("folder", "folder-shared", bob.id, "read", "write")
        h.add_chat("chat-in-folder", alice.id, title="Alice Folder Chat", folder_id="folder-shared", content="folder-msg")
        h.add_chat("bob-folder-chat", bob.id, title="Bob Folder Chat", folder_id="folder-shared", content="bob-msg")
        return alice, bob, admin

    def _insert_turn(self, h: _SharedRepliesHarness, chat_id: str, user, parent_id: str, model_id: str = "m"):
        return run(
            h["models.chats"].Chats.insert_chat_turn(
                chat_id, user,
                {"id": "u-next", "role": "user", "content": "reply", "parentId": parent_id},
                [{"message_id": "a-next", "model_id": model_id, "modelName": "M", "meta": {}}],
            )
        )

    def _observe_stored_continue(self, root: Path) -> dict:
        with _SharedRepliesHarness(root) as h:
            alice, bob, admin = self._seed_stored_continue(h)
            Chats, machines = h["models.chats"].Chats, h["utils.machines"]

            shared_status, shared = h.request(bob, "GET", "/api/v1/chats/share/share-direct")
            live_get, _ = h.request(bob, "GET", "/api/v1/chats/chat-direct")
            folder_status, folder = h.request(bob, "GET", "/api/v1/folders/folder-shared")
            fchat_status, fchat = h.request(bob, "GET", "/api/v1/chats/chat-in-folder")
            live_s, live_res = h.request(bob, "GET", "/api/v1/search", query_string=b"q=live-only-token&kind=chat")
            snap_s, snap_res = h.request(bob, "GET", "/api/v1/search", query_string=b"q=snapshot-token&kind=chat")
            clone_status, cloned = h.request(bob, "POST", "/api/v1/chats/share-direct/clone/shared")

            queries = h["utils.inbox"].resource_queries(bob, [], {}, admin_access=False)
            with Session(h.engine) as session:
                inbox_ids = set(session.scalars(queries["chat"]).all())

            direct_chat = SimpleNamespace(id="chat-direct", user_id=alice.id, folder_id=None)
            folder_chat = SimpleNamespace(id="chat-in-folder", user_id=alice.id, folder_id="folder-shared")
            check_machine = lambda who, chat: [
                run(machines.can_use_session_machine(who, chat, {"user": alice.id, "machine_id": mid}))
                for mid in MACHINE_IDS
            ]
            # can_use_session_machine is false for an admin when the session is another user's.
            machine_results = {
                "alice": check_machine(alice, direct_chat), "bob_direct": check_machine(bob, direct_chat),
                "bob_folder": check_machine(bob, folder_chat), "admin": check_machine(admin, direct_chat),
            }

            live_post, _ = h.request(bob, "POST", "/api/v1/chats/chat-direct", body={"chat": {"models": ["m"]}})
            fchat_post, _ = h.request(bob, "POST", "/api/v1/chats/chat-in-folder", body={"chat": {"models": ["m"]}})

            def _turn_status(chat_id: str) -> int:
                try:
                    self._insert_turn(h, chat_id, bob, "m1")
                except fastapi.HTTPException as exc:
                    return exc.status_code
                return 200

            return {
                "direct_access": tuple(run(Chats.has_chat_access("chat-direct", bob, permission=p)) for p in ("read", "write")),
                "folder_access": tuple(run(Chats.has_chat_access("chat-in-folder", bob, permission=p)) for p in ("read", "write")),
                "shared_view": (shared_status, shared["id"], shared["write_access"], shared["chat"].get("share_mode"), "m2" in shared["chat"]["history"]["messages"]),
                "live_routes": (live_get, live_post),
                "folder_view": (folder_status, (folder.get("data") or {}).get("share_mode")),
                "folder_chat": (fchat_status, fchat["write_access"], fchat_post),
                "search_live": (live_s, [i["url"] for i in live_res["items"]]),
                "search_snap": (snap_s, [i["url"] for i in snap_res["items"]]),
                "clone": (clone_status, cloned["user_id"], "m2" in cloned["chat"]["history"]["messages"], cloned["chat"].get("share_mode")),
                "inbox": ("chat-direct" in inbox_ids, "chat-in-folder" in inbox_ids),
                "machine": machine_results,
                "insert_turn": {cid: _turn_status(cid) for cid in ("chat-direct", "chat-in-folder")},
            }

    def test_stored_continue_is_clone_only_after_0017(self):
        n = len(MACHINE_IDS)
        self.assertEqual(
            self._observe_stored_continue(self.patched_root),
            {
                "direct_access": (False, False), "folder_access": (True, False),
                "shared_view": (200, "share-direct", False, None, False), "live_routes": (401, 401),
                "folder_view": (200, None), "folder_chat": (200, False, 401),
                "search_live": (200, []), "search_snap": (200, ["/s/share-direct?message=m1"]),
                "clone": (200, "bob", False, None), "inbox": (False, True),
                "machine": {"alice": [True] * n, "bob_direct": [False] * n, "bob_folder": [False] * n, "admin": [False] * n},
                "insert_turn": {"chat-direct": 403, "chat-in-folder": 403},
            },
        )

    def test_stored_continue_allows_replies_without_0017(self):
        n = len(MACHINE_IDS)
        self.assertEqual(
            self._observe_stored_continue(self.unpatched_root),
            {
                "direct_access": (True, True), "folder_access": (True, True),
                "shared_view": (200, "chat-direct", True, "continue", True), "live_routes": (200, 200),
                "folder_view": (200, "continue"), "folder_chat": (200, True, 200),
                "search_live": (200, ["/c/chat-direct?message=m2"]), "search_snap": (200, ["/c/chat-direct?message=m1"]),
                "clone": (200, "bob", True, None), "inbox": (True, True),
                "machine": {"alice": [True] * n, "bob_direct": [True] * n, "bob_folder": [True] * n, "admin": [False] * n},
                "insert_turn": {"chat-direct": 200, "chat-in-folder": 200},
            },
        )

    def test_has_chat_access_denies_write_with_raw_continue_rows(self):
        with _SharedRepliesHarness(self.patched_root) as h:
            _alice, bob, _admin = self._seed_stored_continue(h)
            Chats = h["models.chats"].Chats
            SharedChats, Folders = h["models.shared_chats"].SharedChats, h["models.folders"].Folders
            raw_shared, raw_folder = h.raw("shared_chats.SharedChat", "share-direct"), h.raw("folders.Folder", "folder-shared")
            self.assertEqual((raw_shared.chat.get("share_mode"), raw_folder.data.get("share_mode")), ("continue", "continue"))

            for label, chat_id, shared_row, folder_row in (
                ("shared_chat", "chat-direct", raw_shared, None),
                ("folder", "chat-in-folder", None, raw_folder),
            ):
                with (
                    self.subTest(branch=label),
                    mock.patch.object(SharedChats, "get_by_chat_id", mock.AsyncMock(return_value=shared_row)),
                    mock.patch.object(Folders, "get_folder_by_id", mock.AsyncMock(return_value=folder_row)),
                ):
                    self.assertFalse(run(Chats.has_chat_access(chat_id, bob, permission="write")))

    def test_can_use_session_machine_denies_other_user_with_raw_continue_rows(self):
        with _SharedRepliesHarness(self.patched_root) as h:
            alice, bob, _admin = self._seed_stored_continue(h)
            machines = h["utils.machines"]
            SharedChats, Folders = h["models.shared_chats"].SharedChats, h["models.folders"].Folders
            raw_shared, raw_folder = h.raw("shared_chats.SharedChat", "share-direct"), h.raw("folders.Folder", "folder-shared")
            state = {"user": alice.id, "machine_id": "tether:m1"}

            for label, chat, shared_row, folder_row in (
                ("shared_chat", SimpleNamespace(id="chat-direct", user_id=alice.id, folder_id=None), raw_shared, None),
                ("folder", SimpleNamespace(id="chat-in-folder", user_id=alice.id, folder_id="folder-shared"), None, raw_folder),
            ):
                with (
                    self.subTest(branch=label),
                    mock.patch.object(SharedChats, "get_by_chat_id", mock.AsyncMock(return_value=shared_row)),
                    mock.patch.object(Folders, "get_folder_by_id", mock.AsyncMock(return_value=folder_row)),
                ):
                    self.assertFalse(run(machines.can_use_session_machine(bob, chat, state)))

    def test_new_continue_values_are_not_stored(self):
        with _SharedRepliesHarness(self.patched_root) as h:
            alice, bob, admin = self._seed_stored_continue(h)
            h.add_chat("chat-new", alice.id, title="Fresh Chat")
            bob_read = {"principal_type": "user", "principal_id": bob.id, "permission": "read"}
            bob_write = {"principal_type": "user", "principal_id": bob.id, "permission": "write"}

            cases = (
                (alice, "/api/v1/chats/chat-new/share", {"share_mode": "continue"}),
                (alice, "/api/v1/chats/shared/chat-new/access/update", {"access_grants": [bob_read], "share_mode": "continue"}),
                (alice, "/api/v1/chats/chat-new/share", {"share_mode": "continue"}),
                (alice, "/api/v1/folders/", {"name": "New Folder", "data": {"share_mode": "continue"}}),
                (alice, "/api/v1/folders/{folder}/update", {"data": {"share_mode": "continue"}}),
                (alice, "/api/v1/folders/{folder}/access/update", {"access_grants": [bob_read, bob_write], "share_mode": "continue"}),
                (admin, "/api/v1/folders/{folder}/update", {"data": {"share_mode": "continue"}}),
            )
            ids: dict[str, str] = {}
            for actor, template, body in cases:
                path = template.format(**ids)
                with self.subTest(actor=actor.id, path=path):
                    status, res = h.request(actor, "POST", path, body=body)
                    self.assertEqual(status, 200)
                    if path.startswith("/api/v1/chats/"):
                        if isinstance(res, dict) and "share_id" in res:
                            ids["share"] = res["share_id"]
                        self.assertIsNone(h.raw("shared_chats.SharedChat", ids["share"]).chat.get("share_mode"))
                    else:
                        if path == "/api/v1/folders/":
                            ids["folder"] = res["id"]
                        self.assertIsNone(h.raw("folders.Folder", ids["folder"]).data.get("share_mode"))

    def test_access_update_on_stored_continue_clears_mode_without_copying_live_messages(self):
        with _SharedRepliesHarness(self.patched_root) as h:
            alice, bob, _admin = self._seed_stored_continue(h)
            grant = {"principal_type": "user", "principal_id": bob.id, "permission": "read"}
            status, _ = h.request(
                alice, "POST", "/api/v1/chats/shared/chat-direct/access/update",
                body={"access_grants": [grant], "share_mode": None},
            )
            self.assertEqual(status, 200)
            row = h.raw("shared_chats.SharedChat", "share-direct")
            self.assertIsNone(row.chat.get("share_mode"))
            self.assertNotIn("m2", row.chat["history"]["messages"])

    def test_existing_features_keep_working(self):
        with _SharedRepliesHarness(self.patched_root) as h:
            alice, bob, _admin = self._seed_stored_continue(h)
            Chats = h["models.chats"].Chats
            machines, tunnel_mod, tools_mod = h["utils.machines"], h["utils.machines.tunnel"], h["utils.tools"]

            # Bob's own chat in a folder Bob may write to keeps create, reply, and update.
            self.assertTrue(run(h["utils.access_control.folders"].has_folder_write_access(bob.id, "folder-shared")))
            status, created = h.request(
                bob, "POST", "/api/v1/chats/new",
                body={"chat": _chat_json("Bob New Chat", [{"id": "b1", "role": "user", "content": "hi"}]), "folder_id": "folder-shared"},
            )
            self.assertEqual((status, created["folder_id"]), (200, "folder-shared"))
            self.assertTrue(run(Chats.has_chat_access("bob-folder-chat", bob, permission="write")))
            self._insert_turn(h, "bob-folder-chat", bob, "m1", model_id="m-bob")
            for method, body in (("GET", None), ("POST", {"chat": {"models": ["m-bob"]}})):
                status, view = h.request(bob, method, "/api/v1/chats/bob-folder-chat", body=body)
                self.assertEqual((status, view["write_access"]), (200, True))

            # Alice's coding-agent chat, machine connection, tunnel, and tools keep working; Bob gets 403.
            token = "agent-session-alice"
            h.tokens[token] = {
                "typ": "agent_session", "chat": "chat-agent", "user": alice.id, "instance_user_id": alice.id,
                "machine_id": "tether:alice-box", "provider": "codex", "model": "gpt-5", "cwd": "/work",
            }
            m1 = {"id": "m1", "role": "user", "content": "run", "user_id": alice.id}
            m2 = {"id": "m2", "role": "assistant", "content": "ok", "parentId": "m1", "user_id": alice.id, "meta": {"agent": token}}
            h.add_chat("chat-agent", alice.id, title="Agent Chat", share_id="share-agent", extra_chat={"machine_id": "tether:alice-box"}, messages=[m1, m2])
            h.seed(
                "shared_chats.SharedChat", id="share-agent", chat_id="chat-agent", user_id=alice.id,
                title="Agent Chat", chat=_chat_json("Agent Chat", [m1], share_mode="continue"),
            )
            h.grant("shared_chat", "chat-agent", bob.id, "read")

            alice_tether = _machine_connection("tether:alice-box", "http://127.0.0.1:9100", alice.id, owner_id=alice.id)
            run(h["models.config"].Config.upsert({"machines.connections": [_machine_connection("shared-box", "http://127.0.0.1:9200", bob.id)]}))
            importlib.import_module("open_webui.utils.tether").get_tether_machine_connection = mock.AsyncMock(
                side_effect=lambda uid, mid: alice_tether if (uid, mid) == (alice.id, "tether:alice-box") else None
            )

            self._insert_turn(h, "chat-agent", alice, "m2", model_id="gpt-5")
            self.assertEqual(run(machines.find_machine_connection(alice, "tether:alice-box", {"chat_id": "chat-agent"}))["instance_user_id"], alice.id)
            with self.assertRaises(fastapi.HTTPException) as exc:
                run(machines.find_machine_connection(bob, "tether:alice-box", {"chat_id": "chat-agent"}))
            self.assertEqual(exc.exception.status_code, 403)

            async def _open_tunnel():
                ready = asyncio.get_running_loop().create_future()
                ready.set_result("open-tunnel")
                tunnel_cls.return_value = SimpleNamespace(
                    user_id=alice.id, connection_id="tether:alice-box", ready=ready, run=mock.AsyncMock(return_value=None)
                )
                return await tunnel_mod.get_tunnel(None, alice, {"machine_id": "tether:alice-box", "chat_id": "chat-agent"})

            with mock.patch.object(tunnel_mod, "Tunnel") as tunnel_cls:
                self.assertEqual(run(_open_tunnel()), "open-tunnel")
            tunnel_mod.tunnels.clear()

            # Bob uses an admin-granted machine as himself (instance_user_id absent); tools work for both.
            bob_conn = run(machines.find_machine_connection(bob, "shared-box", {"chat_id": "bob-folder-chat"}))
            self.assertEqual(bob_conn["id"], "shared-box")
            self.assertNotIn("instance_user_id", bob_conn)

            fake_spec = [{"name": "run_cmd", "description": "cmd", "parameters": {"type": "object", "properties": {}}}]
            with (
                mock.patch.object(tunnel_mod, "get_tunnel", mock.AsyncMock(return_value=None)),
                mock.patch.object(tools_mod, "get_tool_server_data", mock.AsyncMock(return_value={"paths": {}})),
                mock.patch.object(tools_mod, "convert_openapi_to_tool_payload", return_value=fake_spec),
                mock.patch.object(
                    tools_mod, "get_machines",
                    mock.AsyncMock(return_value=[{"id": "shared-box", "url": "http://127.0.0.1:9200", "specs": fake_spec}]),
                ),
            ):
                for actor, machine_id, chat_id in ((alice, "tether:alice-box", "chat-agent"), (bob, "shared-box", "bob-folder-chat")):
                    tools, _ = run(tools_mod.get_machine_tools(SimpleNamespace(cookies={}), machine_id, actor, {"__metadata__": {"chat_id": chat_id}}))
                    self.assertIn("run_cmd", tools)

    def test_client_modals_and_team_folder_remove_sharing_mode(self):
        for rel, removed, extra in (
            ("src/lib/components/chat/ShareChatModal.svelte", ("Sharing mode", "Allow replies"), ("shareMode", "share_mode")),
            ("src/lib/components/layout/Sidebar/Folders/FolderShareModal.svelte", ("Sharing mode", "Allow replies"), ("shareMode", "share_mode")),
            ("src/lib/components/teams/Team.svelte", ("'continue'",), ()),
        ):
            before = (self.unpatched_root / rel).read_text(encoding="utf-8")
            after = (self.patched_root / rel).read_text(encoding="utf-8")
            with self.subTest(file=rel):
                for text in removed:
                    self.assertIn(text, before)
                for text in (*removed, *extra):
                    self.assertNotIn(text, after)


class SharedRepliesPatchFileTests(unittest.TestCase):
    def test_patch_header_and_file_list(self):
        text = SHARED_REPLIES_PATCH.read_text(encoding="utf-8")
        header = text.split("\ndiff --git ", 1)[0]
        for expected in (
            "# Turn off replies to shared chats.",
            "Open WebUI commit: dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5",
            "Open WebUI 0.14.3 sdist SHA-256: 2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89",
        ):
            self.assertIn(expected, header)
        self.assertEqual(re.findall(r"^diff --git a/(\S+) b/\1$", text, re.MULTILINE), PATCHED_FILES)


if __name__ == "__main__":
    unittest.main()
