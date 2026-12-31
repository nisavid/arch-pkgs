"""Machine tunnel lifecycle, session authentication, cookie forwarding, and app reconnection in the packaged Open WebUI 0.14.3 service.

Exercises the patched 0.14.3 backend modules over a real SQLite database with
packaged defaults from packages/open-webui/open-webui.env and in-process
stand-ins for external machines, Tether devices, tool servers, and apps.
"""

import ast
import asyncio
import contextlib
import datetime
import faulthandler
import hashlib
import importlib
import importlib.metadata
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fastapi
from sqlalchemy import JSON, Column, Text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool

from tests import (
    open_webui_local_machines_runtime as local_rt,
    open_webui_rag_gate_runtime as rag_rt,
    open_webui_session_epoch_runtime as epoch_rt,
    open_webui_tunnel_endpoints_runtime as tunnel_rt,
)
from tests.open_webui_household_source_fixture import FIXTURE_ROOT
from tests.open_webui_rag_gate_runtime import PACKAGE_DIR, run
from tests.open_webui_tunnel_endpoints_runtime import packaged_test_environment

HTML_FILE_PATCH = PACKAGE_DIR / "0016-sandbox-html-files.patch"
SHARED_REPLIES_PATCH = PACKAGE_DIR / "0017-turn-off-shared-replies.patch"
SHARED_REPLIES_ARCHIVE = FIXTURE_ROOT / "open-webui-0.14.3-pristine-shared-replies.tar.gz"
SHARED_REPLIES_SHA256 = "ba56bfc0d730f0ea4eaa4b192da005fd0e3562ada2b697b6c198dba9e3ca5b7f"
# Seconds for one test. Generous, so that a busy machine does not end a sound run.
TEST_TIME_LIMIT = 300

# Every third-party library absent from CI's consistency job is always stubbed,
# never only when missing locally, so local runs match CI.
STUBBED_PACKAGES = tunnel_rt.ALWAYS_STUBBED | {
    "alembic",
    "argon2",
    "azure",
    "chromadb",
    "cryptography",
    "dateutil",
    "httpx2",
    "itsdangerous",
    "jsonschema",
    "loguru",
    "mcp",
    "multidict",
    "opentelemetry",
    "pydantic_monty",
    "pyotp",
    "qrcode",
    "referencing",
    "socketio",
    "torch",
}

REAL_MODULES = (
    "open_webui.env",
    "open_webui.constants",
    "open_webui.utils.misc",
    "open_webui.utils.chat_id",
    "open_webui.utils.headers",
    "open_webui.models.config",
    "open_webui.config",
    "open_webui.utils.session_epoch",
    "open_webui.models.users",
    "open_webui.models.auth_sessions",
    "open_webui.models.auths",
    "open_webui.models.access_grants",
    "open_webui.models.folders",
    "open_webui.models.shared_chats",
    "open_webui.models.chat_messages",
    "open_webui.models.chats",
    "open_webui.models.apps",
    "open_webui.utils.session_records",
    "open_webui.utils.access_control",
    "open_webui.utils.access_control.folders",
    "open_webui.utils.auth",
    "open_webui.utils.sessions",
    "open_webui.utils.mfa",
    "open_webui.utils.asgi_middleware",
    "open_webui.utils.agents.session",
    "open_webui.utils.tether",
    "open_webui.utils.machines",
    "open_webui.utils.machines.local",
    "open_webui.utils.machines.ssh",
    "open_webui.utils.machines.managed",
    "open_webui.utils.machines.tunnel",
    "open_webui.retrieval.rag_gate",
    "open_webui.tools.builtin",
    "open_webui.utils.tools",
    "open_webui.utils.timers",
    "open_webui.utils.subagents",
    "open_webui.utils.agents.runner",
    "open_webui.utils.automations",
    "open_webui.socket.apps",
    "open_webui.routers.mfa",
    "open_webui.routers.sessions",
    "open_webui.routers.auths",
    "open_webui.routers.users",
    "open_webui.routers.configs",
    "open_webui.routers.machines",
    "open_webui.routers.mcp",
    "open_webui.routers.tether",
    "open_webui.routers.files",
)


def _materialize_full_0_14_3_tree() -> tuple[tempfile.TemporaryDirectory, Path]:
    """Materialize v0.14.3 with patches 0004, 0005 (and gate), 0006, 0014, 0015, 0016, and 0017."""
    temporary, source_root = tunnel_rt.materialize_patched_0_14_3_tree()
    try:
        digest = hashlib.sha256(SHARED_REPLIES_ARCHIVE.read_bytes()).hexdigest()
        if digest != SHARED_REPLIES_SHA256:
            raise RuntimeError(f"shared-replies fixture digest mismatch: {digest}")
        with tarfile.open(SHARED_REPLIES_ARCHIVE, mode="r:gz") as archive:
            members = archive.getmembers()
            if any(not (m.isfile() or m.isdir()) for m in members):
                raise RuntimeError("shared-replies fixture contains an unsafe member")
            archive.extractall(source_root, filter="data")
        epoch_rt.apply_patch(HTML_FILE_PATCH, source_root)
        epoch_rt.apply_patch(SHARED_REPLIES_PATCH, source_root)
    except BaseException:
        temporary.cleanup()
        raise
    return temporary, source_root


def _browser_headers(token: str, *, extra_cookies: dict[str, str] | None = None) -> list[tuple[bytes, bytes]]:
    parts = [f"token={token}"]
    for key, value in (extra_cookies or {}).items():
        parts.append(f"{key}={value}")
    return [
        (b"host", b"app.example.invalid"),
        (b"cookie", "; ".join(parts).encode("latin-1")),
        (b"origin", b"http://app.example.invalid"),
    ]


def _bearer_headers(token: str) -> list[tuple[bytes, bytes]]:
    return [
        (b"host", b"app.example.invalid"),
        (b"authorization", f"Bearer {token}".encode("latin-1")),
    ]


def _decode_body(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return raw.decode("utf-8", errors="replace")


def _merge_headers(*header_mappings) -> dict:
    merged = {}
    for mapping in header_mappings:
        if not mapping:
            continue
        items = mapping.items() if hasattr(mapping, "items") else mapping
        for key, value in items:
            merged[key] = value
    return merged


def _fold_cookie_headers(cookies: dict[str, str], *header_mappings) -> dict[str, str]:
    merged = dict(cookies)
    for mapping in header_mappings:
        if not mapping:
            continue
        items = mapping.items() if hasattr(mapping, "items") else mapping
        for raw_key, raw_value in items:
            key = raw_key.decode("latin-1") if isinstance(raw_key, bytes) else str(raw_key)
            if key.lower() != "cookie":
                continue
            value = raw_value.decode("latin-1") if isinstance(raw_value, bytes) else str(raw_value)
            for part in value.split(";"):
                item = part.strip()
                if not item:
                    continue
                if "=" in item:
                    name, cookie_val = item.split("=", 1)
                    merged[name.strip()] = cookie_val.strip()
                else:
                    merged[item] = ""
    return merged


async def _close_stand_in_tunnels(sockets, tunnels) -> None:
    for ws in sockets:
        ws.close_from_machine()
    tasks = [tunnel.task for tunnel in tunnels]
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)


class _StandInTunnelWS:
    """In-process WebSocket endpoint standing in for Open Terminal's /tunnel."""

    def __init__(self, tunnel_mod, *, tunnel_id: str, tunnel_url: str, ws_msg_type):
        self._tunnel_mod = tunnel_mod
        self.tunnel_id = tunnel_id
        self.tunnel_url = tunnel_url
        self._ws_msg_type = ws_msg_type
        self._incoming: asyncio.Queue = asyncio.Queue()
        self.auth_messages: list[dict] = []
        self._responses: dict[str, dict] = {}
        self._done_events: dict[str, asyncio.Event] = {}
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.close_from_machine()

    async def send_str(self, raw: str) -> None:
        message = json.loads(raw)
        self.auth_messages.append(message)
        if message.get("type") == "auth":
            ready = json.dumps({"type": "ready", "id": self.tunnel_id, "url": self.tunnel_url})
            await self._incoming.put(SimpleNamespace(type=self._ws_msg_type.TEXT, data=ready))

    async def send_bytes(self, raw: bytes) -> None:
        header, data = self._tunnel_mod.decode(raw)
        stream = header["stream"]
        slot = self._responses.setdefault(
            stream, {"status": None, "headers": [], "chunks": [], "ended": False, "error": None}
        )
        kind = header.get("type")
        if kind == "http-response":
            slot["status"] = header["status"]
            slot["headers"] = [(k.lower(), v) for k, v in header.get("headers", [])]
        elif kind == "data":
            slot["chunks"].append(data)
        elif kind == "end":
            slot["ended"] = True
            if event := self._done_events.get(stream):
                event.set()
        elif kind == "error":
            slot["error"] = header.get("message")
            if event := self._done_events.get(stream):
                event.set()

    def close_from_machine(self) -> None:
        if not self.closed:
            self.closed = True
            self._incoming.put_nowait(SimpleNamespace(type=self._ws_msg_type.CLOSE, data=None))

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self._incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def request_open_webui(
        self,
        method: str,
        path: str,
        *,
        body=None,
        query: str = "",
    ) -> tuple[int, dict[str, str], object]:
        stream = f"st-{uuid.uuid4().hex[:8]}"
        done = self._done_events[stream] = asyncio.Event()
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        req_headers = [["host", "127.0.0.1"]]
        if body is not None:
            req_headers += [["content-type", "application/json"], ["content-length", str(len(raw))]]
        await self._incoming.put(
            SimpleNamespace(
                type=self._ws_msg_type.BINARY,
                data=self._tunnel_mod.encode(
                    {
                        "type": "http-open",
                        "stream": stream,
                        "method": method,
                        "path": path,
                        "query": query,
                        "headers": req_headers,
                    }
                ),
            )
        )
        if raw:
            await self._incoming.put(
                SimpleNamespace(
                    type=self._ws_msg_type.BINARY,
                    data=self._tunnel_mod.encode({"type": "data", "stream": stream}, raw),
                )
            )
        await self._incoming.put(
            SimpleNamespace(
                type=self._ws_msg_type.BINARY,
                data=self._tunnel_mod.encode({"type": "end", "stream": stream}),
            )
        )
        await asyncio.wait_for(done.wait(), 10)
        slot = self._responses.pop(stream)
        self._done_events.pop(stream, None)
        if slot["error"] is not None:
            raise AssertionError(f"tunnel request failed: {slot['error']}")
        return slot["status"], dict(slot["headers"]), _decode_body(b"".join(slot["chunks"]))


class _StandInResponse:
    def __init__(self, status: int = 200, body=None, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.ok = 200 <= status < 300
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.release()

    async def json(self, **_kwargs):
        return self._body

    async def text(self):
        return json.dumps(self._body) if not isinstance(self._body, str) else self._body

    async def read(self):
        return (await self.text()).encode("utf-8") if self._body is not None else b""

    async def release(self):
        self.closed = True

    async def close(self):
        self.closed = True


class _StandInAsyncRequest:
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
            await self._response.release()


class _StandInMachineServer:
    """In-process HTTP and WebSocket recorder standing in for a machine or tool server."""

    def __init__(self, tunnel_mod, ws_msg_type):
        self._tunnel_mod = tunnel_mod
        self._ws_msg_type = ws_msg_type
        self.http_calls: list[dict] = []
        self.ws_calls: list[dict] = []
        self.sockets: list[_StandInTunnelWS] = []
        self.next_response = (200, {"ok": True}, {"content-type": "application/json"})

    def make_client(self, **session_kwargs):
        server = self

        class _Client:
            def __init__(self):
                self.session_kwargs = dict(session_kwargs)
                self.closed = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                await self.close()

            async def close(self):
                self.closed = True

            def request(self, method: str, url: str, **kwargs):
                async def _send():
                    headers = _merge_headers(self.session_kwargs.get("headers"), kwargs.get("headers"))
                    merged_cookies = _fold_cookie_headers(
                        {**(self.session_kwargs.get("cookies") or {}), **(kwargs.get("cookies") or {})},
                        self.session_kwargs.get("headers"),
                        kwargs.get("headers"),
                    )
                    server.http_calls.append({
                        "method": method.upper(),
                        "url": str(url),
                        "headers": headers,
                        "cookies": merged_cookies,
                        "json": kwargs.get("json"),
                    })
                    status, body, resp_headers = server.next_response
                    return _StandInResponse(status, body, dict(resp_headers))

                return _StandInAsyncRequest(_send())

            def get(self, url: str, **kwargs):
                return self.request("GET", url, **kwargs)

            def post(self, url: str, **kwargs):
                return self.request("POST", url, **kwargs)

            def ws_connect(self, url: str, **kwargs):
                ws = _StandInTunnelWS(
                    server._tunnel_mod,
                    tunnel_id=f"tun-{len(server.sockets) + 1}",
                    tunnel_url=f"http://127.0.0.1:{41000 + len(server.sockets)}",
                    ws_msg_type=server._ws_msg_type,
                )
                server.sockets.append(ws)
                headers = _merge_headers(self.session_kwargs.get("headers"), kwargs.get("headers"))
                merged_cookies = _fold_cookie_headers(
                    {**(self.session_kwargs.get("cookies") or {}), **(kwargs.get("cookies") or {})},
                    self.session_kwargs.get("headers"),
                    kwargs.get("headers"),
                )
                server.ws_calls.append({
                    "url": str(url),
                    "headers": headers,
                    "cookies": merged_cookies,
                    "ws": ws,
                })
                return ws

        return _Client()


class _FakeTetherDeviceWS:
    """In-process WebSocket implementing Tether's side of /api/v1/tether/connect."""

    def __init__(self, tether_mod, tunnel_mod):
        self._tether_mod = tether_mod
        self._tunnel_mod = tunnel_mod
        self._to_server: asyncio.Queue = asyncio.Queue()
        self.accepted = False
        self.closed_code: int | None = None
        self.closed_event = asyncio.Event()
        self.ready_payload: dict | None = None
        self.ready_event = asyncio.Event()
        self.relay_streams: dict[str, dict] = {}
        self.stream_responses: dict[str, dict] = {}
        self._response_done: dict[str, asyncio.Event] = {}

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        item = await self._to_server.get()
        if item["type"] == "websocket.disconnect":
            raise RuntimeError("disconnected")
        return item["text"]

    async def receive(self) -> dict:
        return await self._to_server.get()

    async def send_json(self, payload: dict) -> None:
        if payload.get("type") == "ready":
            self.ready_payload = payload
            self.ready_event.set()

    async def send_bytes(self, raw: bytes) -> None:
        header, data = self._tether_mod.decode(raw)
        stream_id = header["stream"]
        kind = header["type"]
        if kind == "ws-open":
            self.relay_streams[stream_id] = {
                "service": header["service"],
                "path": header["path"],
                "seq": 0,
                "auth_messages": [],
            }
            self._send_relay_frame(stream_id, "ws-ready")
        elif kind == "data":
            info = self.relay_streams.get(stream_id)
            if not info:
                return
            if header.get("kind") == "text":
                msg = json.loads(data.decode("utf-8"))
                info["auth_messages"].append(msg)
                if msg.get("type") == "auth":
                    ready = json.dumps({
                        "type": "ready",
                        "id": f"tether-tun-{info['service']}",
                        "url": "http://127.0.0.1:42000",
                    }).encode("utf-8")
                    self._send_relay_frame(stream_id, "data", ready, kind="text", final=True)
            else:
                tun_header, tun_data = self._tunnel_mod.decode(data)
                req_stream = tun_header["stream"]
                slot = self.stream_responses.setdefault(
                    req_stream, {"status": None, "headers": [], "chunks": [], "ended": False, "error": None}
                )
                tun_kind = tun_header.get("type")
                if tun_kind == "http-response":
                    slot["status"] = tun_header["status"]
                    slot["headers"] = [(k.lower(), v) for k, v in tun_header.get("headers", [])]
                elif tun_kind == "data":
                    slot["chunks"].append(tun_data)
                elif tun_kind == "end":
                    slot["ended"] = True
                    if ev := self._response_done.get(req_stream):
                        ev.set()
                elif tun_kind == "error":
                    slot["error"] = tun_header.get("message")
                    if ev := self._response_done.get(req_stream):
                        ev.set()

    def _send_relay_frame(self, stream_id: str, frame_type: str, data: bytes = b"", **fields) -> None:
        info = self.relay_streams[stream_id]
        seq = info["seq"]
        info["seq"] += 1
        frame = self._tether_mod.encode(dict(fields, type=frame_type, stream=stream_id, sequence=seq), data)
        self._to_server.put_nowait({"type": "websocket.receive", "bytes": frame})

    async def send_hello(self, payload: dict) -> None:
        await self._to_server.put({"type": "websocket.receive", "text": json.dumps(payload)})

    async def disconnect_from_device(self) -> None:
        await self._to_server.put({"type": "websocket.disconnect", "code": 1000})

    async def close(self, code: int = 1000) -> None:
        if self.closed_code is None:
            self.closed_code = code
        self.closed_event.set()
        self._to_server.put_nowait({"type": "websocket.disconnect", "code": code})

    async def request_over_tunnel(
        self, relay_stream_id: str, method: str, path: str, *, body=None
    ) -> tuple[int, dict[str, str], object]:
        req_stream = f"ts-{uuid.uuid4().hex[:8]}"
        done = self._response_done[req_stream] = asyncio.Event()
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        req_headers = [["host", "127.0.0.1"]]
        if body is not None:
            req_headers += [["content-type", "application/json"], ["content-length", str(len(raw))]]
        self._send_relay_frame(
            relay_stream_id,
            "data",
            self._tunnel_mod.encode(
                {"type": "http-open", "stream": req_stream, "method": method, "path": path, "query": "", "headers": req_headers}
            ),
            kind="binary",
            final=True,
        )
        if raw:
            self._send_relay_frame(
                relay_stream_id,
                "data",
                self._tunnel_mod.encode({"type": "data", "stream": req_stream}, raw),
                kind="binary",
                final=True,
            )
        self._send_relay_frame(
            relay_stream_id,
            "data",
            self._tunnel_mod.encode({"type": "end", "stream": req_stream}),
            kind="binary",
            final=True,
        )
        await asyncio.wait_for(done.wait(), 10)
        slot = self.stream_responses.pop(req_stream)
        self._response_done.pop(req_stream, None)
        if slot["error"] is not None:
            raise AssertionError(f"tether tunnel request failed: {slot['error']}")
        return slot["status"], dict(slot["headers"]), _decode_body(b"".join(slot["chunks"]))


class _FakeAgentTransport:
    def __init__(self, user_id: str):
        self.user_id = user_id
        self.start_options: dict = {}

    def raise_if_failed(self):
        return None

    async def start(self, _provider, options):
        self.start_options = dict(options)
        return {}

    async def close(self):
        return None


class _FakeAgentOutput:
    def __init__(self, metadata, *_args):
        self.metadata, self.state, self.items, self.content = metadata, {}, [], ""

    async def flush(self, **_kwargs):
        return None


class PersistentAccessOpenWebUI:
    """One isolated start of Open WebUI 0.14.3 with packaged defaults and real SQLite."""

    _live = None
    run = staticmethod(rag_rt.run)
    account = epoch_rt.Process.account
    stamp = epoch_rt.Process.stamp
    proof = epoch_rt.Process.proof
    sign_in = epoch_rt.Process.sign_in

    def __init__(self, *, source_root: Path, database: Path | None = None, epoch: int = 0):
        if PersistentAccessOpenWebUI._live is not None:
            raise RuntimeError("one PersistentAccessOpenWebUI instance at a time")
        self._stack = contextlib.ExitStack()
        self.modules = {}
        try:
            self.data_root = Path(self._stack.enter_context(tempfile.TemporaryDirectory()))
            self.database = database or (self.data_root / "webui.db")
            self.credentials = epoch_rt.write_credential(
                self.data_root / "credentials", str(epoch).encode("ascii")
            )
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

            owns = lambda n: n.partition(".")[0] in STUBBED_PACKAGES or n.partition(".")[0] == "jwt"
            replaced = {n: sys.modules.pop(n) for n in list(sys.modules) if owns(n)}
            sys.modules["jwt"] = epoch_rt._stand_in_jwt()

            finder = tunnel_rt._Finder(self.backend, STUBBED_PACKAGES, REAL_MODULES)
            writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
            sys.meta_path.insert(0, finder)
            PersistentAccessOpenWebUI._live = self

            def _restore():
                PersistentAccessOpenWebUI._live = None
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
                for name in REAL_MODULES:
                    self.modules[name] = importlib.import_module(name)
            self._wire_app()
            rag_rt.run(self._initialize_database())
        except BaseException:
            self.close()
            raise

    def _supply_pre_import(self) -> None:
        local_rt._install_http_stubs()
        local_rt._install_ssh_stubs()

        mcp_types = importlib.import_module("mcp.types")
        mcp_types.LATEST_PROTOCOL_VERSION = "2025-03-26"
        importlib.import_module("mcp.types.version").SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26",)

        stub = lambda name: importlib.import_module(f"open_webui.{name}")
        stub("utils.json_codec").JSONCodec = json
        stub("utils.validate").validate_image_url = lambda value: value
        stub("utils.oauth").get_system_oauth_token = mock.AsyncMock(return_value=None)
        stub("utils.security_headers").set_security_headers = lambda: {}
        stub("utils.redis").get_sentinels_from_env = lambda *_a, **_kw: []
        stub("utils.plugin").sync_tool_sandbox_engine = mock.AsyncMock()
        stub("retrieval.utils").get_attached_items = mock.AsyncMock(return_value=[])
        stub("events").publish_event = epoch_rt.nothing
        stub("utils.audit").AuditLevel = tunnel_rt._AuditLevel
        stub("utils.session_binding").verify_browser_binding = lambda *_args, **_kwargs: None
        vars(stub("utils.tool_calling")).update(strip_tool_approval_prompt=lambda text: text)
        vars(stub("utils.tool_search")).update(strip_deferred_tools_manifest=lambda text: text)
        vars(stub("utils.prompt_variables")).update(fill_variables=lambda text, *_a, **_kw: text)
        vars(stub("utils.task")).update(prompt_template=mock.AsyncMock(side_effect=lambda text, *_a, **_kw: text))
        vars(stub("utils.tool_approval")).update(pending_tool_calls=lambda *_a, **_kw: [])
        vars(stub("utils.models")).update(
            get_all_models=mock.AsyncMock(return_value=[]),
            get_filtered_models=mock.AsyncMock(return_value=[]),
        )
        stub("routers.templates").router = fastapi.APIRouter()
        vars(stub("routers.openai")).update(
            get_tether_models=SimpleNamespace(cache=SimpleNamespace(clear=mock.AsyncMock()))
        )

        async def _create_run(_redis, coro, *, id, run_id=None):
            rid = run_id or str(uuid.uuid4())
            task = asyncio.create_task(coro)
            return rid, task

        vars(stub("runs")).update(
            create_run=_create_run,
            has_active_runs=mock.AsyncMock(return_value=False),
            list_run_ids_by_item_id=mock.AsyncMock(return_value=[]),
            stop_item_runs=mock.AsyncMock(),
        )
        vars(stub("socket.main")).update(
            sio=SimpleNamespace(emit=mock.AsyncMock()),
            disconnect_user_sessions=epoch_rt.nothing,
            emit_to_users=epoch_rt.nothing,
            get_event_emitter=mock.AsyncMock(return_value=epoch_rt.nothing),
            get_event_call=mock.AsyncMock(return_value=epoch_rt.nothing),
        )

        database = stub("internal.db")
        base = declarative_base()
        vars(database).update(
            AsyncSession=AsyncSession,
            AsyncSessionLocal=async_sessionmaker(
                bind=self._engine, class_=AsyncSession, autoflush=False, expire_on_commit=False
            ),
            Base=base,
            DATABASE_ENABLE_SESSION_SHARING=False,
            JSONField=JSON,
            ScopedSession=SimpleNamespace(registry=SimpleNamespace(has=lambda: False)),
        )
        db_path = self.backend / "open_webui/internal/db.py"
        for fn in ("get_async_db", "get_async_db_context"):
            setattr(
                database,
                fn,
                contextlib.asynccontextmanager(epoch_rt.load_function(db_path, fn, vars(database))),
            )
        epoch_rt.load_function(db_path, "get_async_session", vars(database))
        self._base = base
        self.db_module = database

        # Minimal SQLAlchemy tables referenced by foreign keys or user deletion/archiving.
        class _File(base):
            __tablename__ = "file"
            id = Column(Text, primary_key=True)

        class _OAuthSession(base):
            __tablename__ = "oauth_session"
            id = Column(Text, primary_key=True)
            user_id = Column(Text)

        class _ChatViewState(base):
            __tablename__ = "chat_view_state"
            id = Column(Text, primary_key=True)
            user_id = Column(Text)
            chat_id = Column(Text)

        class _FolderViewState(base):
            __tablename__ = "folder_view_state"
            id = Column(Text, primary_key=True)
            user_id = Column(Text)

        class _ResourcePin(base):
            __tablename__ = "resource_pin"
            id = Column(Text, primary_key=True)
            user_id = Column(Text)

        class _Task(base):
            __tablename__ = "task"
            id = Column(Text, primary_key=True)
            assignee_id = Column(Text)

        class _AutomationRun(base):
            __tablename__ = "automation_run"
            id = Column(Text, primary_key=True)
            chat_id = Column(Text)

        vars(stub("models.oauth_sessions")).update(
            OAuthSession=_OAuthSession,
            OAuthSessions=SimpleNamespace(get_session_by_id=mock.AsyncMock(return_value=None)),
        )
        stub("models.chat_views").ChatViewState = _ChatViewState
        stub("models.folder_views").FolderViewState = _FolderViewState
        stub("models.pins").ResourcePin = _ResourcePin
        stub("models.tasks").Task = _Task
        vars(stub("models.comments")).update(
            cleanup_comments_for_deleted_user=mock.AsyncMock(),
            delete_resource_comments=mock.AsyncMock(return_value=set()),
        )
        stub("models.tags").delete_resource_tags = mock.AsyncMock()
        vars(stub("models.notifications")).update(
            delete_user_notifications=mock.AsyncMock(),
            emit_changes=mock.AsyncMock(),
        )
        vars(stub("models.groups")).update(
            Groups=SimpleNamespace(
                get_groups_by_member_id=mock.AsyncMock(return_value=[]),
                remove_user_from_all_groups=mock.AsyncMock(),
            ),
            resolve_group_default_models=lambda *_a, **_kw: (None, None),
        )
        stub("models.teams").Teams = SimpleNamespace(remove_user_from_all_teams=mock.AsyncMock())
        stub("models.files").Files = SimpleNamespace(
            get_file_by_id=mock.AsyncMock(return_value=None),
            get_file_list=mock.AsyncMock(return_value={"items": [], "total": 0}),
            get_files_by_user_id=mock.AsyncMock(return_value=[]),
            get_file_metadatas_by_ids=mock.AsyncMock(return_value=[]),
            get_owner_ids_by_file_ids=mock.AsyncMock(return_value={}),
        )
        stub("models.knowledge").Knowledges = SimpleNamespace(
            search_knowledge_bases=mock.AsyncMock(return_value=SimpleNamespace(items=[], total=0)),
            get_knowledges_by_file_id=mock.AsyncMock(return_value=[]),
            get_knowledge_by_id=mock.AsyncMock(return_value=None),
        )
        vars(stub("models.automations")).update(
            AutomationRun=_AutomationRun,
            Automations=SimpleNamespace(
                set_target_ref=mock.AsyncMock(),
                clear_folder_ids=mock.AsyncMock(),
                get_by_id=mock.AsyncMock(return_value=None),
            ),
            AutomationRuns=SimpleNamespace(
                get_latest=mock.AsyncMock(return_value=None),
                insert=mock.AsyncMock(return_value=SimpleNamespace(id="run-1")),
                insert_new_run=mock.AsyncMock(return_value=SimpleNamespace(id="run-1")),
            ),
            AutomationModel=SimpleNamespace,
        )

        # Stub utils.middleware tool execution helpers for /api/v1/mcp tools/call.
        async def _execute_tool_call(_body, metadata, _event_call, tool_call):
            tool = metadata["tools"][tool_call["name"]]
            args = json.loads(tool_call["arguments"]) if tool_call["arguments"] else {}
            try:
                result = await tool["callable"](**args)
            except Exception as exc:
                tool_call["status"] = "failed"
                return tool_call["call_id"], str(exc), [], tool.get("type")
            return tool_call["call_id"], result, [], tool.get("type")

        async def _process_tool_result(_req, _name, result, _tool_type, _metadata, _user):
            return result, [], []

        vars(stub("utils.middleware")).update(
            execute_tool_call=_execute_tool_call,
            process_tool_result=_process_tool_result,
        )

    def _wire_app(self) -> None:
        app = fastapi.FastAPI()
        app.add_middleware(self["utils.asgi_middleware"].AppHTTPMiddleware)
        app.state.redis = None
        app.state.MODELS = {}
        app.state.TOOL_SERVERS = []
        app.state.MACHINES = []
        app.state.oauth_client_manager = SimpleNamespace(remove_client=lambda *_: None, add_client=lambda *_: None)
        app.include_router(self["routers.auths"].router, prefix="/api/v1/auths")
        app.include_router(self["routers.users"].router, prefix="/api/v1/users")
        app.include_router(self["routers.configs"].router, prefix="/api/v1/configs")
        app.include_router(self["routers.machines"].router, prefix="/api/v1/machines")
        app.include_router(self["routers.mcp"].router, prefix="/api/v1/mcp")
        app.include_router(self["routers.tether"].router, prefix="/api/v1/tether")
        app.include_router(self["routers.files"].router, prefix="/api/v1/files")
        self.app = app
        importlib.import_module("open_webui.main").app = app

        self.stand_in = _StandInMachineServer(self["utils.machines.tunnel"], importlib.import_module("aiohttp").WSMsgType)
        importlib.import_module("aiohttp").ClientSession = lambda **kwargs: self.stand_in.make_client(**kwargs)

    async def _initialize_database(self) -> None:
        async with self._engine.begin() as connection:
            await connection.run_sync(self._base.metadata.create_all)
        await self["config"].seed_registered_defaults()

    def __getitem__(self, name: str):
        return self.modules[f"open_webui.{name}"]

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def close(self) -> None:
        self._stack.close()

    async def proof_async(self, user_id: str) -> dict:
        auth = await self["utils.mfa"].get_auth(user_id)
        return {
            "auth_method": "password",
            "auth_time": int(time.time()),
            "session_stamp": auth.session_stamp,
            "mfa_verified": False,
        }

    def sign_in_native(self, user_id: str, name: str = "Tether"):
        start = self["utils.sessions"].start_session
        return self.run(
            start(user_id, self.proof(user_id), name=name, browser=False, renewable=True)
        )

    def asgi(self, method: str, path: str, *, body=None, headers=None):
        return self.run(local_rt.asgi_request(self.app, method, path, body=body, headers=headers))


def _machine_entry(
    conn_id: str,
    user_id: str,
    *,
    url: str = "https://machine.example.invalid",
    enabled: bool = True,
    open_webui_access: bool = True,
    auth_type: str = "bearer",
    key: str = "machine-key",
    forward_cookies: bool = False,
) -> dict:
    return {
        "id": conn_id,
        "name": f"Machine {conn_id}",
        "url": url,
        "path": "/openapi.json",
        "enabled": enabled,
        "auth_type": auth_type,
        "key": key,
        "forward_cookies": forward_cookies,
        "config": {
            "open_webui_access": open_webui_access,
            "access_grants": [{"principal_type": "user", "principal_id": user_id, "permission": "read"}],
        },
    }


def _mcp_tools_list_body() -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


class PersistentAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._source_temp, cls.source_root = _materialize_full_0_14_3_tree()
        cls.addClassCleanup(cls._source_temp.cleanup)

    def setUp(self):
        # A wait that also swallows cancellation outlasts asyncio.wait_for. This prints
        # every stack, with the test's name, and ends the process.
        faulthandler.dump_traceback_later(TEST_TIME_LIMIT, exit=True, file=sys.__stderr__)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)

    def start_service(self, *, database: Path | None = None, epoch: int = 0) -> PersistentAccessOpenWebUI:
        service = PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=epoch)
        self.addCleanup(service.close)
        return service

    def test_tunnel_request_succeeds_after_user_signs_out_and_sessions_are_revoked(self):
        service = self.start_service()
        admin_id = service.account(role="admin")
        user_id = service.account()
        user = run(service["models.users"].Users.get_user_by_id(user_id))
        run(service["models.config"].Config.upsert({"machines.connections": [_machine_entry("conn-1", user_id)]}))

        async def _scenario():
            signed_in_1 = await service["utils.sessions"].start_session(
                user_id, await service.proof_async(user_id), name="Browser 1", browser=True, renewable=True
            )
            signed_in_2 = await service["utils.sessions"].start_session(
                user_id, await service.proof_async(user_id), name="Browser 2", browser=True, renewable=True
            )
            admin_signed_in = await service["utils.sessions"].start_session(
                admin_id, await service.proof_async(admin_id), name="Admin", browser=True, renewable=True
            )
            status, _ = await local_rt.asgi_request(
                service.app, "GET", "/api/v1/files/", headers=_browser_headers(signed_in_1["token"])
            )
            self.assertEqual(status, 200)

            tunnel = await service["utils.machines.tunnel"].get_tunnel(
                SimpleNamespace(cookies={}, state=SimpleNamespace(token=None)),
                user,
                {"machine_id": "conn-1"},
            )
            self.assertIsNotNone(tunnel)
            ws = service.stand_in.sockets[-1]
            status, _hdrs, payload = await ws.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body())
            self.assertEqual(status, 200)
            self.assertIn("get_current_timestamp", {t["name"] for t in payload["result"]["tools"]})

            # Sign out the first session and revoke all sessions (rotating session_stamp).
            status, _ = await local_rt.asgi_request(
                service.app, "POST", "/api/v1/auths/signout", headers=_browser_headers(signed_in_1["token"])
            )
            self.assertEqual(status, 200)
            status, _ = await local_rt.asgi_request(
                service.app,
                "POST",
                f"/api/v1/users/{user_id}/sessions/revoke",
                headers=_browser_headers(admin_signed_in["token"]),
            )
            self.assertEqual(status, 200)
            self.assertEqual(await service["models.auth_sessions"].AuthSessions.list(user_id), [])

            for revoked_token in (signed_in_1["token"], signed_in_2["token"]):
                status, _ = await local_rt.asgi_request(
                    service.app, "GET", "/api/v1/files/", headers=_browser_headers(revoked_token)
                )
                self.assertEqual(status, 401)

            # The open tunnel still answers /api/v1/mcp after every session is gone.
            status, _hdrs, payload = await ws.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body())
            self.assertEqual(status, 200)
            self.assertIn("get_current_timestamp", {t["name"] for t in payload["result"]["tools"]})

            status, _hdrs, call_payload = await ws.request_open_webui(
                "POST",
                "/api/v1/mcp",
                body={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_current_timestamp", "arguments": {}},
                },
            )
            self.assertEqual(status, 200)
            self.assertFalse(call_payload["result"]["isError"])
            await _close_stand_in_tunnels([ws], [tunnel])

        run(_scenario())

    def test_mcp_request_through_tunnel_gets_401_while_account_is_archived_or_once_it_is_removed(self):
        service = self.start_service()
        admin_id = service.account(role="admin")
        user_a_id = service.account()
        user_b_id = service.account()
        admin_headers = _browser_headers(service.sign_in(admin_id)["token"])
        run(service["models.config"].Config.upsert({
            "machines.connections": [{
                **_machine_entry("conn-1", user_a_id),
                "config": {
                    "open_webui_access": True,
                    "access_grants": [
                        {"principal_type": "user", "principal_id": user_a_id, "permission": "read"},
                        {"principal_type": "user", "principal_id": user_b_id, "permission": "read"},
                    ],
                },
            }]
        }))
        errors = service["constants"].ERROR_MESSAGES

        async def _scenario():
            user_a = await service["models.users"].Users.get_user_by_id(user_a_id)
            user_b = await service["models.users"].Users.get_user_by_id(user_b_id)
            tunnel_mod = service["utils.machines.tunnel"]
            req = SimpleNamespace(cookies={}, state=SimpleNamespace(token=None))

            tun_a = await tunnel_mod.get_tunnel(req, user_a, {"machine_id": "conn-1"})
            ws_a = service.stand_in.sockets[-1]
            self.assertEqual((await ws_a.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body()))[0], 200)

            status, _ = await local_rt.asgi_request(
                service.app, "POST", f"/api/v1/users/{user_a_id}/archive", headers=admin_headers
            )
            self.assertEqual(status, 200)
            status, _hdrs, payload = await ws_a.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body())
            self.assertEqual((status, payload), (401, {"detail": errors.INVALID_TOKEN}))
            self.assertIsNone(await tunnel_mod.get_tunnel(req, user_a, {"machine_id": "conn-1"}))

            tun_b = await tunnel_mod.get_tunnel(req, user_b, {"machine_id": "conn-1"})
            ws_b = service.stand_in.sockets[-1]
            self.assertEqual((await ws_b.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body()))[0], 200)

            status, deleted = await local_rt.asgi_request(
                service.app, "DELETE", f"/api/v1/users/{user_b_id}", headers=admin_headers
            )
            self.assertEqual((status, deleted), (200, True))
            status, _hdrs, payload = await ws_b.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body())
            self.assertEqual((status, payload), (401, {"detail": errors.INVALID_TOKEN}))
            self.assertIsNone(await tunnel_mod.get_tunnel(req, user_b, {"machine_id": "conn-1"}))

            await _close_stand_in_tunnels([ws_a, ws_b], [tun_a, tun_b])

        run(_scenario())

    def test_stored_machine_tunnel_state_when_connection_changes(self):
        service = self.start_service()
        admin_id = service.account(role="admin")
        user_id = service.account()
        admin_headers = _browser_headers(service.sign_in(admin_id)["token"])
        user = run(service["models.users"].Users.get_user_by_id(user_id))
        tunnel_mod = service["utils.machines.tunnel"]
        req = SimpleNamespace(cookies={}, state=SimpleNamespace(token=None))

        async def _set_machines(entries: list[dict]):
            status, payload = await local_rt.asgi_request(
                service.app,
                "POST",
                "/api/v1/configs/machines",
                body={"MACHINE_CONNECTIONS": entries},
                headers=admin_headers,
            )
            self.assertEqual(status, 200, payload)

        async def _scenario():
            await _set_machines([_machine_entry("conn-1", user_id, enabled=True, open_webui_access=True)])
            tun = await tunnel_mod.get_tunnel(req, user, {"machine_id": "conn-1"})
            ws = service.stand_in.sockets[-1]
            self.assertEqual((await ws.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body()))[0], 200)

            # Machine closing the WebSocket ends the tunnel and clears tunnel.tunnels.
            await _close_stand_in_tunnels([ws], [tun])
            self.assertEqual(tunnel_mod.tunnels, {})

            # Open a new tunnel, switch open_webui_access off for conn-1, then send the same request and call get_tunnel again.
            await _set_machines([_machine_entry("conn-1", user_id, enabled=True, open_webui_access=True)])
            tun2 = await tunnel_mod.get_tunnel(req, user, {"machine_id": "conn-1"})
            ws2 = service.stand_in.sockets[-1]
            self.assertEqual((await ws2.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body()))[0], 200)

            await _set_machines([_machine_entry("conn-1", user_id, enabled=True, open_webui_access=False)])
            status, _hdrs, payload = await ws2.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body())
            self.assertEqual((status, payload), (403, None))
            self.assertIsNone(await tunnel_mod.get_tunnel(req, user, {"machine_id": "conn-1"}))
            await asyncio.wait_for(asyncio.gather(tun2.task, return_exceptions=True), 5)
            self.assertEqual(tunnel_mod.tunnels, {})

        run(_scenario())

    # Covers unlink, session revoke, Tether off, and permission removal.
    def test_tether_tunnel_lifecycle_for_builtin_and_added_terminals(self):
        service = self.start_service()
        admin_id = service.account(role="admin")
        user_id = service.account(role="user")
        admin_headers = _browser_headers(service.sign_in(admin_id)["token"])
        tether_router = service["routers.tether"]
        tether_utils = service["utils.tether"]
        tunnel_mod = service["utils.machines.tunnel"]
        req = SimpleNamespace(cookies={}, state=SimpleNamespace(token=None))

        async def _connect_device(token: str, connection_id: str):
            ws = _FakeTetherDeviceWS(tether_utils, tunnel_mod)
            await ws.send_hello({
                "type": "hello",
                "version": 2,
                "token": token,
                "connection_id": connection_id,
                "name": "Laptop",
                "services": ["open_terminal", "custom_term"],
                "connections": [{"type": "terminal", "name": "Added Terminal", "service": "custom_term"}],
            })
            task = asyncio.create_task(tether_router.connect(ws))
            await asyncio.wait_for(ws.ready_event.wait(), 5)
            return ws, task

        async def _scenario():
            user = await service["models.users"].Users.get_user_by_id(user_id)
            admin = await service["models.users"].Users.get_user_by_id(admin_id)
            waiters: list[asyncio.Event] = []
            real_sleep = asyncio.sleep

            async def _controlled_sleep(delay):
                if delay == 15:
                    ev = asyncio.Event()
                    waiters.append(ev)
                    await ev.wait()
                    return
                await real_sleep(delay)

            async def _tick_watch(expected: int):
                deadline = asyncio.get_running_loop().time() + 5
                while len(waiters) < expected:
                    if asyncio.get_running_loop().time() > deadline:
                        raise AssertionError(f"only {len(waiters)}/{expected} Tether watch tasks entered sleep(15)")
                    await real_sleep(0.01)
                current = list(waiters)
                waiters.clear()
                for ev in current:
                    ev.set()

            with mock.patch.object(tether_router.asyncio, "sleep", side_effect=_controlled_sleep):
                # 1. Built-in (open_terminal) and user-added (custom_term) terminals each open a tunnel
                #    with open_webui_access on; disconnecting Tether closes both open tunnels and blocks new ones.
                #    Use separate connection_ids so each terminal opens its own relay stream.
                cid_b, cid_a = str(uuid.uuid4()), str(uuid.uuid4())
                native = await service["utils.sessions"].start_session(
                    user_id, await service.proof_async(user_id), name="Tether", browser=False, renewable=True
                )
                ws_b, task_b = await _connect_device(native["token"], cid_b)
                ws_a_dev, task_a_dev = await _connect_device(native["token"], cid_a)
                builtin_id = f"tether:{cid_b}"
                added_id = f"tether:{cid_a}:custom_term"

                tun_builtin = await tunnel_mod.get_tunnel(req, user, {"machine_id": builtin_id})
                tun_added = await tunnel_mod.get_tunnel(req, user, {"machine_id": added_id})
                self.assertIsNotNone(tun_builtin)
                self.assertIsNotNone(tun_added)
                self.assertEqual([s["service"] for s in ws_b.relay_streams.values()], ["open_terminal"])
                self.assertEqual([s["service"] for s in ws_a_dev.relay_streams.values()], ["custom_term"])
                for ws_dev in (ws_b, ws_a_dev):
                    stream_id = next(iter(ws_dev.relay_streams))
                    status, _hdrs, payload = await ws_dev.request_over_tunnel(
                        stream_id, "POST", "/api/v1/mcp", body=_mcp_tools_list_body()
                    )
                    self.assertEqual(status, 200)
                    self.assertIn("get_current_timestamp", {t["name"] for t in payload["result"]["tools"]})

                await ws_b.disconnect_from_device()
                await ws_a_dev.disconnect_from_device()
                await asyncio.wait_for(asyncio.gather(task_b, task_a_dev), 5)
                await asyncio.wait_for(asyncio.gather(tun_builtin.task, tun_added.task, return_exceptions=True), 5)
                self.assertTrue(tun_builtin.task.done() and tun_added.task.done())
                self.assertIsNone(await tunnel_mod.get_tunnel(req, user, {"machine_id": builtin_id}))
                self.assertIsNone(await tunnel_mod.get_tunnel(req, user, {"machine_id": added_id}))

                # 2. Revoking Tether's AuthSession blocks new tunnels for both terminal kinds
                #    and closes open tunnels on the next watch() check.
                cid2_b, cid2_a = str(uuid.uuid4()), str(uuid.uuid4())
                native2 = await service["utils.sessions"].start_session(
                    user_id, await service.proof_async(user_id), name="Tether 2", browser=False, renewable=True
                )
                ws2_b, task2_b = await _connect_device(native2["token"], cid2_b)
                ws2_a, task2_a = await _connect_device(native2["token"], cid2_a)
                builtin_id2, added_id2 = f"tether:{cid2_b}", f"tether:{cid2_a}:custom_term"
                tun_b2 = await tunnel_mod.get_tunnel(req, user, {"machine_id": builtin_id2})
                tun_a2 = await tunnel_mod.get_tunnel(req, user, {"machine_id": added_id2})
                self.assertIsNotNone(tun_b2)
                self.assertIsNotNone(tun_a2)
                self.assertEqual([s["service"] for s in ws2_b.relay_streams.values()], ["open_terminal"])
                self.assertEqual([s["service"] for s in ws2_a.relay_streams.values()], ["custom_term"])

                status, _ = await local_rt.asgi_request(
                    service.app,
                    "DELETE",
                    f"/api/v1/auths/sessions/{native2['session_id']}",
                    headers=_bearer_headers(native2["token"]),
                )
                self.assertEqual(status, 200)
                # Before the 15s watch tick:
                self.assertFalse(tun_b2.task.done())
                self.assertFalse(tun_a2.task.done())
                self.assertIsNone(await tether_utils.get_tether_machine_connection(user_id, builtin_id2))
                self.assertIsNotNone(await tether_utils.get_tether_machine_connection(user_id, added_id2))
                # Clear cached tunnels to test opening a new tunnel before watch() ticks:
                saved_tunnels = dict(tunnel_mod.tunnels)
                tunnel_mod.tunnels.clear()
                self.assertIsNone(await tunnel_mod.get_tunnel(req, user, {"machine_id": builtin_id2}))
                self.assertIsNone(await tunnel_mod.get_tunnel(req, user, {"machine_id": added_id2}))
                tunnel_mod.tunnels.update(saved_tunnels)
                # Confirm open tunnels are active before advancing the watch() check:
                for ws_dev in (ws2_b, ws2_a):
                    stream_id = next(iter(ws_dev.relay_streams))
                    status, _, _ = await ws_dev.request_over_tunnel(
                        stream_id, "POST", "/api/v1/mcp", body=_mcp_tools_list_body()
                    )
                    self.assertEqual(status, 200)

                await _tick_watch(2)
                await asyncio.wait_for(asyncio.gather(task2_b, task2_a), 5)
                self.assertEqual((ws2_b.closed_code, ws2_a.closed_code), (4001, 4001))
                await asyncio.wait_for(asyncio.gather(tun_b2.task, tun_a2.task, return_exceptions=True), 5)
                self.assertTrue(tun_b2.task.done() and tun_a2.task.done())

                # Reconnect with revoked token is refused.
                ws_retry = _FakeTetherDeviceWS(tether_utils, tunnel_mod)
                await ws_retry.send_hello({
                    "type": "hello", "version": 2, "token": native2["token"],
                    "connection_id": cid2_b, "name": "Laptop", "services": ["open_terminal"], "connections": [],
                })
                await asyncio.wait_for(tether_router.connect(ws_retry), 5)
                self.assertEqual(ws_retry.closed_code, 4001)

                # 3. Admin removes features.tether permission:
                #    ends both kinds for an ordinary user on watch() tick, while an admin account keeps access.
                cid_ub, cid_ua = str(uuid.uuid4()), str(uuid.uuid4())
                cid_ab, cid_aa = str(uuid.uuid4()), str(uuid.uuid4())
                nat_u = await service["utils.sessions"].start_session(
                    user_id, await service.proof_async(user_id), name="User Tether", browser=False, renewable=True
                )
                nat_a = await service["utils.sessions"].start_session(
                    admin_id, await service.proof_async(admin_id), name="Admin Tether", browser=False, renewable=True
                )
                ws_ub, task_ub = await _connect_device(nat_u["token"], cid_ub)
                ws_ua, task_ua = await _connect_device(nat_u["token"], cid_ua)
                ws_ab, task_ab = await _connect_device(nat_a["token"], cid_ab)
                ws_aa, task_aa = await _connect_device(nat_a["token"], cid_aa)
                tun_u_b = await tunnel_mod.get_tunnel(req, user, {"machine_id": f"tether:{cid_ub}"})
                tun_u_a = await tunnel_mod.get_tunnel(req, user, {"machine_id": f"tether:{cid_ua}:custom_term"})
                tun_a_b = await tunnel_mod.get_tunnel(req, admin, {"machine_id": f"tether:{cid_ab}"})
                tun_a_a = await tunnel_mod.get_tunnel(req, admin, {"machine_id": f"tether:{cid_aa}:custom_term"})

                status, perms = await local_rt.asgi_request(
                    service.app, "GET", "/api/v1/users/default/permissions", headers=admin_headers
                )
                self.assertEqual(status, 200)
                perms["features"]["tether"] = False
                status, _ = await local_rt.asgi_request(
                    service.app, "POST", "/api/v1/users/default/permissions", body=perms, headers=admin_headers
                )
                self.assertEqual(status, 200)

                # Confirm ordinary user's open tunnels are active before advancing the watch() check:
                for ws_dev in (ws_ub, ws_ua):
                    stream_id = next(iter(ws_dev.relay_streams))
                    status, _, _ = await ws_dev.request_over_tunnel(
                        stream_id, "POST", "/api/v1/mcp", body=_mcp_tools_list_body()
                    )
                    self.assertEqual(status, 200)

                # Trigger watch() ticks for all four connections.
                await _tick_watch(4)
                await asyncio.wait_for(asyncio.gather(task_ub, task_ua), 5)
                self.assertEqual((ws_ub.closed_code, ws_ua.closed_code), (4001, 4001))
                await asyncio.wait_for(asyncio.gather(tun_u_b.task, tun_u_a.task, return_exceptions=True), 5)
                self.assertIsNone(await tunnel_mod.get_tunnel(req, user, {"machine_id": f"tether:{cid_ub}"}))
                self.assertIsNone(await tunnel_mod.get_tunnel(req, user, {"machine_id": f"tether:{cid_ua}:custom_term"}))

                # Ordinary user cannot reconnect while features.tether is False.
                ws_u_retry = _FakeTetherDeviceWS(tether_utils, tunnel_mod)
                await ws_u_retry.send_hello({
                    "type": "hello", "version": 2, "token": nat_u["token"],
                    "connection_id": cid_ub, "name": "Laptop", "services": ["open_terminal"], "connections": [],
                })
                await asyncio.wait_for(tether_router.connect(ws_u_retry), 5)
                self.assertEqual(ws_u_retry.closed_code, 4001)

                # Admin's Tether connections and both tunnel kinds stay open after watch() ticks.
                await _tick_watch(2)
                await real_sleep(0.05)
                self.assertFalse(task_ab.done() or task_aa.done())
                self.assertFalse(tun_a_b.task.done() or tun_a_a.task.done())
                for ws_dev in (ws_ab, ws_aa):
                    stream_id = next(iter(ws_dev.relay_streams))
                    status, _, _ = await ws_dev.request_over_tunnel(
                        stream_id, "POST", "/api/v1/mcp", body=_mcp_tools_list_body()
                    )
                    self.assertEqual(status, 200)

                # 4. Admin turns Tether off (ENABLE_TETHER=False): ends even an admin's Tether connections
                #    and both kinds of tunnels on watch() tick, and blocks reconnects.
                status, admin_cfg = await local_rt.asgi_request(
                    service.app, "GET", "/api/v1/auths/admin/config", headers=admin_headers
                )
                self.assertEqual(status, 200)
                status, _ = await local_rt.asgi_request(
                    service.app,
                    "POST",
                    "/api/v1/auths/admin/config",
                    body={**admin_cfg, "ENABLE_TETHER": False},
                    headers=admin_headers,
                )
                self.assertEqual(status, 200)

                # Confirm admin's open tunnels are active before advancing the watch() check:
                for ws_dev in (ws_ab, ws_aa):
                    stream_id = next(iter(ws_dev.relay_streams))
                    status, _, _ = await ws_dev.request_over_tunnel(
                        stream_id, "POST", "/api/v1/mcp", body=_mcp_tools_list_body()
                    )
                    self.assertEqual(status, 200)

                await _tick_watch(2)
                await asyncio.wait_for(asyncio.gather(task_ab, task_aa), 5)
                self.assertEqual((ws_ab.closed_code, ws_aa.closed_code), (4001, 4001))
                await asyncio.wait_for(asyncio.gather(tun_a_b.task, tun_a_a.task, return_exceptions=True), 5)
                self.assertIsNone(await tunnel_mod.get_tunnel(req, admin, {"machine_id": f"tether:{cid_ab}"}))
                self.assertIsNone(await tunnel_mod.get_tunnel(req, admin, {"machine_id": f"tether:{cid_aa}:custom_term"}))

                ws_a_retry = _FakeTetherDeviceWS(tether_utils, tunnel_mod)
                await ws_a_retry.send_hello({
                    "type": "hello", "version": 2, "token": nat_a["token"],
                    "connection_id": cid_ab, "name": "Laptop", "services": ["open_terminal"], "connections": [],
                })
                await asyncio.wait_for(tether_router.connect(ws_a_retry), 5)
                self.assertEqual(ws_a_retry.closed_code, 4001)

        run(_scenario())

    def test_timer_and_helper_agent_open_tunnel_without_signed_in_session(self):
        service = self.start_service()
        user_id = service.account()
        run(service["models.config"].Config.upsert({"machines.connections": [_machine_entry("conn-1", user_id)]}))
        chats_mod = service["models.chats"]
        timers_mod = service["utils.timers"]
        subagents_mod = service["utils.subagents"]
        tools_mod = service["utils.tools"]
        runner_mod = service["utils.agents.runner"]
        tunnel_mod = service["utils.machines.tunnel"]

        async def _scenario():
            self.assertEqual(await service["models.auth_sessions"].AuthSessions.list(user_id), [])
            user = await service["models.users"].Users.get_user_by_id(user_id)

            parent_id = str(uuid.uuid4())
            u_msg_id = str(uuid.uuid4())
            await chats_mod.Chats.insert_new_chat(
                parent_id,
                user_id,
                chats_mod.ChatForm(chat={
                    "id": parent_id,
                    "title": "Parent",
                    "models": ["fixture-model"],
                    "history": {
                        "currentId": u_msg_id,
                        "messages": {
                            u_msg_id: {
                                "id": u_msg_id, "parentId": None, "childrenIds": [],
                                "role": "user", "content": "start", "timestamp": int(time.time()),
                            }
                        },
                    },
                    "messages": [{"role": "user", "content": "start"}],
                }),
            )

            # Helper to create a claimed running timer row.
            async def _make_running_timer(model_id: str) -> tuple[str, str]:
                tid, claim_id, prompt_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
                await chats_mod.Chats.insert_new_chat(
                    tid,
                    user_id,
                    chats_mod.ChatForm(chat={
                        "id": tid,
                        "title": "Timer",
                        "models": [model_id],
                        "history": {
                            "currentId": prompt_id,
                            "messages": {
                                prompt_id: {
                                    "id": prompt_id, "parentId": None, "childrenIds": [],
                                    "role": "user", "content": "check machine", "timestamp": int(time.time()),
                                }
                            },
                        },
                        "messages": [{"role": "user", "content": "check machine"}],
                    }),
                    internal_meta={
                        "internal": True,
                        "type": "timer",
                        "parent_chat_id": parent_id,
                        "parent_message_id": u_msg_id,
                        "status": "running",
                        "timer_claim_id": claim_id,
                        "timer_model_id": model_id,
                        "timer_task_message_id": prompt_id,
                        "run": {"model_id": model_id, "machine_id": "conn-1"},
                    },
                    timer_at=time.time_ns(),
                )
                return tid, claim_id

            cached_machine = [{
                "id": "conn-1",
                "url": "https://machine.example.invalid",
                "openapi": {"paths": {"/ping": {"get": {"operationId": "ping"}}}},
                "specs": [{"name": "ping", "description": "ping", "parameters": {"type": "object", "properties": {}}}],
            }]

            # 1a. Timer run through utils/tools.py:get_machine_tools opens the tunnel with request.state.token is None.
            observed_timer_tokens = []
            observed_timer_cookies = []

            async def _timer_tools_handler(request, form_data, user):
                observed_timer_tokens.append(request.state.token)
                observed_timer_cookies.append(dict(request.cookies))
                with (
                    mock.patch.object(tools_mod, "get_machines", mock.AsyncMock(return_value=cached_machine)),
                    mock.patch.object(tools_mod, "get_machine_cwd", mock.AsyncMock(return_value="/workspace")),
                    mock.patch.object(tools_mod, "get_machine_system_prompt", mock.AsyncMock(return_value=None)),
                ):
                    await tools_mod.get_machine_tools(
                        request,
                        form_data["machine_id"],
                        user,
                        {"__metadata__": {"chat_id": form_data["chat_id"]}},
                    )

            service.app.state.CHAT_COMPLETION_HANDLER = _timer_tools_handler
            tid1, claim1 = await _make_running_timer("fixture-model")
            await timers_mod.execute_due_timer(service.app, tid1, claim1)
            self.assertEqual(observed_timer_tokens, [None])
            self.assertEqual(observed_timer_cookies, [{}])
            self.assertEqual(len(tunnel_mod.tunnels), 1)
            ws1 = service.stand_in.sockets[-1]
            self.assertEqual((await ws1.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body()))[0], 200)
            await _close_stand_in_tunnels([ws1], list(tunnel_mod.tunnels.values()))

            # 1b. Timer run through utils/agents/runner.py:run opens the tunnel with nobody signed in.
            transport = _FakeAgentTransport(user_id)

            async def _timer_agent_handler(request, form_data, user):
                metadata = {
                    "chat_id": form_data["chat_id"],
                    "message_id": form_data["id"],
                    "machine_id": form_data["machine_id"],
                    "user_message": form_data["user_message"],
                }
                model = {"agent": {"provider": "codex", "machine_id": "conn-1", "model": "fixture-agent"}}
                with mock.patch.multiple(
                    runner_mod,
                    MachineTransport=SimpleNamespace(resolve=mock.AsyncMock(return_value=transport)),
                    Output=_FakeAgentOutput,
                    get_resume_point=mock.AsyncMock(return_value=(None, False, False)),
                    convert_url_images_to_base64=mock.AsyncMock(),
                    steer_queued_messages=mock.AsyncMock(),
                    publish_chat_finished_event=mock.AsyncMock(),
                    get_machine_json=mock.AsyncMock(return_value={"cwd": "/workspace"}),
                    PROVIDERS={"codex": mock.AsyncMock()},
                ):
                    await runner_mod.run(request, form_data, user, metadata, model)

            service.app.state.CHAT_COMPLETION_HANDLER = _timer_agent_handler
            tid2, claim2 = await _make_running_timer("agent:conn-1:codex:fixture-agent")
            await timers_mod.execute_due_timer(service.app, tid2, claim2)
            self.assertEqual(len(tunnel_mod.tunnels), 1)
            opened_tunnel = next(iter(tunnel_mod.tunnels.values()))
            self.assertEqual(transport.start_options.get("tunnel"), opened_tunnel.id)
            ws2 = service.stand_in.sockets[-1]
            self.assertEqual((await ws2.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body()))[0], 200)
            await _close_stand_in_tunnels([ws2], [opened_tunnel])

            # 2. Helper-agent run (utils/subagents.py:delegate) opens the tunnel with nobody signed in.
            observed_subagent_tokens = []

            async def _subagent_handler(request, form_data, user):
                observed_subagent_tokens.append(request.state.token.credentials)
                with (
                    mock.patch.object(tools_mod, "get_machines", mock.AsyncMock(return_value=cached_machine)),
                    mock.patch.object(tools_mod, "get_machine_cwd", mock.AsyncMock(return_value="/workspace")),
                    mock.patch.object(tools_mod, "get_machine_system_prompt", mock.AsyncMock(return_value=None)),
                ):
                    await tools_mod.get_machine_tools(
                        request,
                        form_data["machine_id"],
                        user,
                        {"__metadata__": {"chat_id": form_data["chat_id"], "internal": True}},
                    )
                await chats_mod.Chats.upsert_message_to_chat_by_id_and_message_id(
                    form_data["chat_id"], form_data["id"], {"content": "done", "done": True}
                )

            service.app.state.CHAT_COMPLETION_HANDLER = _subagent_handler
            source_req = SimpleNamespace(app=service.app, headers={}, base_url="http://app.example.invalid/")
            summary = await subagents_mod.delegate(
                "run check",
                "",
                background=False,
                request=source_req,
                user_data=user.model_dump(),
                metadata={"model_id": "fixture-model", "machine_id": "conn-1"},
                parent_chat_id=parent_id,
                parent_message_id=u_msg_id,
            )
            self.assertIn("done", summary)
            self.assertEqual(len(observed_subagent_tokens), 1)
            self.assertEqual(service["utils.auth"].decode_token(observed_subagent_tokens[0])["typ"], "subagent")
            self.assertEqual(len(tunnel_mod.tunnels), 1)
            ws3 = service.stand_in.sockets[-1]
            self.assertEqual((await ws3.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body()))[0], 200)
            await _close_stand_in_tunnels([ws3], list(tunnel_mod.tunnels.values()))

        run(_scenario())

    # What Session auth and cookie forwarding send across browser, helper-agent,
    # automation, timer, and tunnel calls (including OpenAPI, MCP, machine proxy/tools, and machine tunnels).
    def test_session_auth_and_cookie_forwarding_across_call_types(self):
        service = self.start_service()
        user_id = service.account()
        signed_in = service.sign_in(user_id)
        browser_jwt = signed_in["token"]
        user = run(service["models.users"].Users.get_user_by_id(user_id))
        auth_mod = service["utils.auth"]
        tools_mod = service["utils.tools"]
        tunnel_mod = service["utils.machines.tunnel"]
        subagents_mod = service["utils.subagents"]
        automations_mod = service["utils.automations"]
        mcp_router = service["routers.mcp"]

        # Configure OpenAPI tool servers, MCP connectors, and machines:
        # one set to auth_type="session", one set to forward_cookies=True (auth_type="none"),
        # and a normal bearer/no-cookie machine.
        user_grant = [{"principal_type": "user", "principal_id": user_id, "permission": "read"}]
        tool_connections = [
            {
                "type": "openapi", "url": "https://openapi-session.example.invalid", "path": "openapi.json",
                "auth_type": "session", "forward_cookies": False,
                "info": {"id": "oa-session", "name": "OpenAPI Session"},
                "config": {"enable": True, "access_grants": user_grant},
            },
            {
                "type": "openapi", "url": "https://openapi-cookies.example.invalid", "path": "openapi.json",
                "auth_type": "none", "forward_cookies": True,
                "info": {"id": "oa-cookies", "name": "OpenAPI Cookies"},
                "config": {"enable": True, "access_grants": user_grant},
            },
            {
                "type": "mcp", "url": "https://mcp-session.example.invalid/mcp", "path": "",
                "auth_type": "session", "forward_cookies": False,
                "info": {"id": "mcp-session", "name": "MCP Session"},
                "config": {"enable": True, "access_grants": user_grant},
            },
            {
                "type": "mcp", "url": "https://mcp-cookies.example.invalid/mcp", "path": "",
                "auth_type": "none", "forward_cookies": True,
                "info": {"id": "mcp-cookies", "name": "MCP Cookies"},
                "config": {"enable": True, "access_grants": user_grant},
            },
        ]
        machine_connections = [
            _machine_entry(
                "m-session", user_id, url="https://m-session.example.invalid",
                auth_type="session", key="", forward_cookies=False, open_webui_access=True,
            ),
            _machine_entry(
                "m-cookies", user_id, url="https://m-cookies.example.invalid",
                auth_type="none", key="", forward_cookies=True, open_webui_access=True,
            ),
            _machine_entry(
                "m-plain", user_id, url="https://m-plain.example.invalid",
                auth_type="bearer", key="static-machine-key", forward_cookies=False, open_webui_access=True,
            ),
        ]
        run(service["models.config"].Config.upsert({
            "tool_server.connections": tool_connections,
            "machines.connections": machine_connections,
            "automations.enable": True,
        }))

        openapi_spec = {"paths": {"/ping": {"get": {"operationId": "ping"}}}}
        cached_openapi = [
            {
                "id": conn["info"]["id"], "idx": idx, "url": conn["url"],
                "openapi": openapi_spec,
                "specs": [{"name": "ping", "description": "ping", "parameters": {"type": "object", "properties": {}}}],
            }
            for idx, conn in enumerate(tool_connections[:2])
        ]
        cached_machines = [
            {
                "id": conn["id"], "url": conn["url"], "openapi": openapi_spec,
                "specs": [{"name": "ping", "description": "ping", "parameters": {"type": "object", "properties": {}}}],
            }
            for conn in machine_connections
        ]
        mcp_connect_calls: list[dict] = []

        class _RecordingMCPClient:
            def __init__(self, *, event_caller=None, server_name=""):
                self.server_name = server_name
                self.tool_definitions = {
                    "ping": {"name": "ping", "description": "ping", "inputSchema": {"type": "object", "properties": {}}}
                }

            async def connect(self, *, url="", headers=None, auth=None, **kwargs):
                mcp_connect_calls.append({
                    "server": self.server_name,
                    "url": url,
                    "headers": dict(headers or {}),
                    "auth": auth,
                    "kwargs": dict(kwargs),
                })

            async def list_tool_specs(self):
                return [{"name": "ping", "description": "ping", "parameters": {}}]

            async def disconnect(self):
                return None

        async def _scenario():
            def _assert_absent_outside(
                call: dict,
                value: str,
                *,
                allow_authorization: bool = False,
                allow_cookies: bool = False,
                allow_first_auth_token: bool = False,
            ) -> None:
                self.assertNotIn(value, call["url"])
                for header_name, header_value in call["headers"].items():
                    self.assertNotIn(value, str(header_name))
                    if allow_authorization and header_name == "Authorization":
                        continue
                    self.assertNotIn(value, str(header_value))
                if not allow_cookies:
                    self.assertNotIn(value, json.dumps(call["cookies"], default=str))
                if "json" in call and call["json"] is not None:
                    self.assertNotIn(value, json.dumps(call["json"], default=str))
                if "ws" in call:
                    for idx, message in enumerate(call["ws"].auth_messages):
                        if idx == 0 and allow_first_auth_token and isinstance(message, dict):
                            other_fields = {k: v for k, v in message.items() if k != "token"}
                            self.assertNotIn(value, json.dumps(other_fields, default=str))
                        else:
                            self.assertNotIn(value, json.dumps(message, default=str))

            # Build requests matching each of the five call types:
            # 1. Browser request: run through real AppHTTPMiddleware via proxy_machine and capture Request.
            browser_req_holder = []

            async def _capture_browser_request():
                # Proxy call to /api/v1/machines/m-session/ping and m-cookies/ping proves real AppHTTPMiddleware behavior.
                headers = _browser_headers(browser_jwt, extra_cookies={"owui-session": "browser-sess"})
                service.stand_in.http_calls.clear()
                status, _ = await local_rt.asgi_request(service.app, "GET", "/api/v1/machines/m-session/ping", headers=headers)
                self.assertEqual(status, 200)
                self.assertEqual(service.stand_in.http_calls[-1]["headers"].get("Authorization"), f"Bearer {browser_jwt}")
                self.assertEqual(service.stand_in.http_calls[-1]["cookies"], {})
                _assert_absent_outside(service.stand_in.http_calls[-1], browser_jwt, allow_authorization=True)
                _assert_absent_outside(service.stand_in.http_calls[-1], "browser-sess")

                service.stand_in.http_calls.clear()
                status, _ = await local_rt.asgi_request(service.app, "GET", "/api/v1/machines/m-cookies/ping", headers=headers)
                self.assertEqual(status, 200)
                self.assertNotIn("Authorization", service.stand_in.http_calls[-1]["headers"])
                self.assertEqual(
                    service.stand_in.http_calls[-1]["cookies"],
                    {"token": browser_jwt, "owui-session": "browser-sess"},
                )
                for value in (browser_jwt, "browser-sess"):
                    _assert_absent_outside(service.stand_in.http_calls[-1], value, allow_cookies=True)

                # Plain machine never gets a user token or browser cookies.
                service.stand_in.http_calls.clear()
                status, _ = await local_rt.asgi_request(service.app, "GET", "/api/v1/machines/m-plain/ping", headers=headers)
                self.assertEqual(status, 200)
                self.assertEqual(service.stand_in.http_calls[-1]["headers"].get("Authorization"), "Bearer static-machine-key")
                self.assertEqual(service.stand_in.http_calls[-1]["cookies"], {})
                for value in (browser_jwt, "browser-sess"):
                    _assert_absent_outside(service.stand_in.http_calls[-1], value)

                # Also construct a Starlette Request processed by AppHTTPMiddleware._set_token for tool-server checks.
                req = fastapi.Request({
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "POST", "scheme": "http", "path": "/api/chat/completions", "query_string": b"",
                    "headers": headers, "app": service.app,
                })
                service["utils.asgi_middleware"].AppHTTPMiddleware(service.app)._set_token(req)
                browser_req_holder.append(req)

            await _capture_browser_request()
            browser_req = browser_req_holder[0]

            # 2. Helper-agent request (real subagents._build_request).
            subagent_req = await subagents_mod._build_request(browser_req, user_id, internal=True)
            subagent_jwt = subagent_req.state.token.credentials
            subagent_claims = auth_mod.decode_token(subagent_jwt)
            self.assertEqual(subagent_claims["typ"], "subagent")
            self.assertNotIn("sid", subagent_claims)
            self.assertEqual(subagent_claims["exp"] - subagent_claims["iat"], 3600)

            # 3. Automation request (captured from real _execute_automation).
            auto_reqs = []

            async def _auto_handler(request, _form_data, user):
                auto_reqs.append(request)
                await service["models.chats"].Chats.upsert_message_to_chat_by_id_and_message_id(
                    _form_data["chat_id"], _form_data["id"], {"content": "ok", "done": True}
                )

            service.app.state.CHAT_COMPLETION_HANDLER = _auto_handler
            service.app.state.MODELS = {"fixture-model": {"id": "fixture-model", "info": {"meta": {}}}}
            perms = await service["models.config"].Config.get("user.permissions")
            perms = {**(perms or {}), "features": {**((perms or {}).get("features") or {}), "automations": True}}
            await service["models.config"].Config.upsert({"user.permissions": perms})
            automation = SimpleNamespace(
                id="auto-1", user_id=user_id, name="Auto", folder_id=None, state=None,
                data={"action": {"type": "prompt", "model_id": "fixture-model", "prompt": "hi", "target": {"new_chat": True}}},
            )
            await automations_mod._execute_automation(service.app, automation, trigger="schedule")
            self.assertEqual(len(auto_reqs), 1)
            automation_req = auto_reqs[0]
            automation_jwt = automation_req.state.token.credentials
            automation_claims = auth_mod.decode_token(automation_jwt)
            self.assertEqual(automation_claims["typ"], "automation")
            self.assertNotIn("sid", automation_claims)
            self.assertEqual(automation_claims["exp"] - automation_claims["iat"], 3600)

            # 4. Timer request (matches utils/timers.py:399-400).
            timer_req = await subagents_mod.build_internal_request(service.app, "/api/v1/timers/internal")
            timer_req.state.token = None
            timer_req.state.enable_api_keys = False

            with (
                mock.patch.object(tools_mod, "MCPClient", _RecordingMCPClient),
                mock.patch.object(tools_mod, "get_tool_servers", mock.AsyncMock(return_value=cached_openapi)),
                mock.patch.object(tools_mod, "get_machines", mock.AsyncMock(return_value=cached_machines)),
                mock.patch.object(tools_mod, "get_machine_cwd", mock.AsyncMock(return_value="/workspace")),
                mock.patch.object(tools_mod, "get_machine_system_prompt", mock.AsyncMock(return_value=None)),
            ):
                # Cases 1, 2, 3: browser, helper-agent, automation against OpenAPI, MCP, machine tools, and machine tunnel.
                for label, req_obj, expected_token, expected_cookies in (
                    ("browser", browser_req, browser_jwt, {"token": browser_jwt, "owui-session": "browser-sess"}),
                    ("helper", subagent_req, subagent_jwt, {}),
                    ("automation", automation_req, automation_jwt, {}),
                ):
                    with self.subTest(call_kind=label):
                        # OpenAPI session & cookies
                        service.stand_in.http_calls.clear()
                        oa_sess = await tools_mod.get_tools(req_obj, ["server:oa-session"], user, {"__metadata__": {}})
                        await oa_sess["ping"]["callable"]()
                        self.assertEqual(service.stand_in.http_calls[-1]["headers"].get("Authorization"), f"Bearer {expected_token}")
                        self.assertEqual(service.stand_in.http_calls[-1]["cookies"], {})
                        _assert_absent_outside(service.stand_in.http_calls[-1], expected_token, allow_authorization=True)
                        _assert_absent_outside(service.stand_in.http_calls[-1], "browser-sess")

                        service.stand_in.http_calls.clear()
                        oa_cook = await tools_mod.get_tools(req_obj, ["server:oa-cookies"], user, {"__metadata__": {}})
                        await oa_cook["ping"]["callable"]()
                        self.assertNotIn("Authorization", service.stand_in.http_calls[-1]["headers"])
                        self.assertEqual(service.stand_in.http_calls[-1]["cookies"], expected_cookies)
                        for value in (expected_token, "browser-sess"):
                            _assert_absent_outside(
                                service.stand_in.http_calls[-1], value, allow_cookies=bool(expected_cookies)
                            )

                        # MCP session & cookies (connect_mcp_server forwards Authorization, discards cookies)
                        mcp_connect_calls.clear()
                        client, _ = await tools_mod.connect_mcp_server(req_obj, "mcp-session", user, {})
                        await client.disconnect()
                        self.assertEqual(len(mcp_connect_calls), 1)
                        self.assertEqual(mcp_connect_calls[-1]["url"], "https://mcp-session.example.invalid/mcp")
                        self.assertEqual(mcp_connect_calls[-1]["headers"], {"Authorization": f"Bearer {expected_token}"})
                        self.assertIsNone(mcp_connect_calls[-1]["auth"])
                        self.assertEqual(mcp_connect_calls[-1]["kwargs"], {})

                        mcp_connect_calls.clear()
                        client, _ = await tools_mod.connect_mcp_server(req_obj, "mcp-cookies", user, {})
                        await client.disconnect()
                        self.assertEqual(len(mcp_connect_calls), 1)
                        self.assertEqual(mcp_connect_calls[-1]["url"], "https://mcp-cookies.example.invalid/mcp")
                        self.assertEqual(mcp_connect_calls[-1]["headers"], {})
                        self.assertIsNone(mcp_connect_calls[-1]["auth"])
                        self.assertEqual(mcp_connect_calls[-1]["kwargs"], {})

                        # Machine tools (m-session, m-cookies, m-plain)
                        for machine_id, base_url, expected_auth, expected_tunnel_token, expected_machine_cookies in (
                            ("m-session", "https://m-session.example.invalid", f"Bearer {expected_token}", expected_token, {}),
                            ("m-cookies", "https://m-cookies.example.invalid", None, "", expected_cookies),
                            ("m-plain", "https://m-plain.example.invalid", "Bearer static-machine-key", "static-machine-key", {}),
                        ):
                            service.stand_in.ws_calls.clear()
                            machine_tools, _ = await tools_mod.get_machine_tools(
                                req_obj, machine_id, user, {"__metadata__": {}}
                            )
                            opened_tunnels = list(tunnel_mod.tunnels.values())
                            try:
                                # Tunnel handshake opened by get_machine_tools.
                                self.assertEqual(len(service.stand_in.ws_calls), 1)
                                ws_call = service.stand_in.ws_calls[-1]
                                self.assertEqual(ws_call["url"], f"{base_url}/tunnel")
                                if expected_auth is None:
                                    self.assertNotIn("authorization", {k.lower() for k in ws_call["headers"]})
                                else:
                                    self.assertEqual(ws_call["headers"].get("Authorization"), expected_auth)
                                self.assertEqual(ws_call["cookies"], expected_machine_cookies)
                                if not expected_machine_cookies:
                                    self.assertNotIn("cookie", {k.lower() for k in ws_call["headers"]})
                                self.assertEqual(len(ws_call["ws"].auth_messages), 1)
                                self.assertEqual(ws_call["ws"].auth_messages[0]["token"], expected_tunnel_token)
                                _assert_absent_outside(
                                    ws_call,
                                    expected_token,
                                    allow_authorization=(machine_id == "m-session"),
                                    allow_cookies=(machine_id == "m-cookies" and bool(expected_machine_cookies)),
                                    allow_first_auth_token=(machine_id == "m-session"),
                                )
                                if label == "browser":
                                    _assert_absent_outside(
                                        ws_call,
                                        "browser-sess",
                                        allow_cookies=(machine_id == "m-cookies"),
                                    )

                                service.stand_in.http_calls.clear()
                                await machine_tools["ping"]["callable"]()
                                self.assertEqual(len(service.stand_in.http_calls), 1)
                                ping_call = service.stand_in.http_calls[-1]
                                self.assertEqual(ping_call["url"], f"{base_url}/ping")
                                if expected_auth is None:
                                    self.assertNotIn("authorization", {k.lower() for k in ping_call["headers"]})
                                else:
                                    self.assertEqual(ping_call["headers"].get("Authorization"), expected_auth)
                                self.assertEqual(ping_call["cookies"], expected_machine_cookies)
                                if not expected_machine_cookies:
                                    self.assertNotIn("cookie", {k.lower() for k in ping_call["headers"]})
                                _assert_absent_outside(
                                    ping_call,
                                    expected_token,
                                    allow_authorization=(machine_id == "m-session"),
                                    allow_cookies=(machine_id == "m-cookies" and bool(expected_machine_cookies)),
                                )
                                if label == "browser":
                                    _assert_absent_outside(
                                        ping_call,
                                        "browser-sess",
                                        allow_cookies=(machine_id == "m-cookies"),
                                    )
                            finally:
                                await _close_stand_in_tunnels(
                                    [ws_call["ws"] for ws_call in service.stand_in.ws_calls],
                                    opened_tunnels,
                                )
                            self.assertEqual(tunnel_mod.tunnels, {})

                        # Machine tunnel handshake (session & cookies)
                        service.stand_in.ws_calls.clear()
                        tun_s = await tunnel_mod.get_tunnel(req_obj, user, {"machine_id": "m-session"})
                        self.assertIsNotNone(tun_s)
                        self.assertEqual(service.stand_in.ws_calls[-1]["headers"].get("Authorization"), f"Bearer {expected_token}")
                        self.assertEqual(service.stand_in.ws_calls[-1]["ws"].auth_messages[0]["token"], expected_token)
                        self.assertEqual(service.stand_in.ws_calls[-1]["cookies"], {})
                        await _close_stand_in_tunnels([service.stand_in.ws_calls[-1]["ws"]], [tun_s])

                        service.stand_in.ws_calls.clear()
                        tun_c = await tunnel_mod.get_tunnel(req_obj, user, {"machine_id": "m-cookies"})
                        self.assertIsNotNone(tun_c)
                        self.assertNotIn("Authorization", service.stand_in.ws_calls[-1]["headers"])
                        self.assertEqual(service.stand_in.ws_calls[-1]["cookies"], expected_cookies)
                        await _close_stand_in_tunnels([service.stand_in.ws_calls[-1]["ws"]], [tun_c])

                # Case 4: Timer run (request.state.token is None)
                # Session auth fails with AttributeError before sending any request; cookie forwarding sends {}.
                service.stand_in.http_calls.clear()
                oa_sess_timer = await tools_mod.get_tools(timer_req, ["server:oa-session"], user, {"__metadata__": {}})
                with self.assertRaises(AttributeError):
                    await oa_sess_timer["ping"]["callable"]()
                self.assertEqual(service.stand_in.http_calls, [])

                mcp_connect_calls.clear()
                with self.assertRaises(AttributeError):
                    await tools_mod.connect_mcp_server(timer_req, "mcp-session", user, {})
                self.assertEqual(mcp_connect_calls, [])

                service.stand_in.http_calls.clear()
                service.stand_in.ws_calls.clear()
                with self.assertRaises(AttributeError):
                    await tools_mod.get_machine_tools(timer_req, "m-session", user, {"__metadata__": {}})
                self.assertEqual(service.stand_in.http_calls, [])
                self.assertEqual(service.stand_in.ws_calls, [])

                self.assertIsNone(await tunnel_mod.get_tunnel(timer_req, user, {"machine_id": "m-session"}))
                self.assertEqual(service.stand_in.ws_calls, [])

                service.stand_in.http_calls.clear()
                oa_cook_timer = await tools_mod.get_tools(timer_req, ["server:oa-cookies"], user, {"__metadata__": {}})
                await oa_cook_timer["ping"]["callable"]()
                self.assertEqual(service.stand_in.http_calls[-1]["cookies"], {})

                service.stand_in.ws_calls.clear()
                tun_timer = await tunnel_mod.get_tunnel(timer_req, user, {"machine_id": "m-cookies"})
                self.assertIsNotNone(tun_timer)
                self.assertEqual(service.stand_in.ws_calls[-1]["cookies"], {})
                await _close_stand_in_tunnels([service.stand_in.ws_calls[-1]["ws"]], [tun_timer])

                # Case 5: Connected computer through its tunnel on /api/v1/mcp
                tun_plain = await tunnel_mod.get_tunnel(
                    SimpleNamespace(cookies={}, state=SimpleNamespace(token=None)), user, {"machine_id": "m-plain"}
                )
                ws_plain = service.stand_in.sockets[-1]
                # Confirm m-plain's tunnel auth message carries its static key.
                self.assertEqual(ws_plain.auth_messages[0]["token"], "static-machine-key")

                # Session MCP connector over tunnel fails without making any outbound call.
                mcp_connect_calls.clear()
                status, _hdrs, payload = await ws_plain.request_open_webui(
                    "POST", "/api/v1/mcp/mcp-session", body=_mcp_tools_list_body()
                )
                self.assertEqual((status, payload["error"]["code"]), (200, -32001))
                self.assertEqual(mcp_connect_calls, [])

                # Session OpenAPI tool server over tunnel (during an active turn) fails without sending any request.
                mcp_router.turns["turn-sess"] = {
                    "user_id": user_id,
                    "metadata": {"tool_ids": ["server:oa-session", "server:oa-cookies"]},
                    "model": {},
                }
                try:
                    service.stand_in.http_calls.clear()
                    status, _hdrs, payload = await ws_plain.request_open_webui(
                        "POST",
                        "/api/v1/mcp",
                        query="turn=turn-sess",
                        body={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ping", "arguments": {}}},
                    )
                    self.assertEqual(status, 200)
                    self.assertTrue(payload["result"]["isError"])
                    self.assertEqual(service.stand_in.http_calls, [])

                    # Cookie-forwarding OpenAPI tool server over tunnel receives empty cookies.
                    mcp_router.turns["turn-cook"] = {
                        "user_id": user_id,
                        "metadata": {"tool_ids": ["server:oa-cookies"]},
                        "model": {},
                    }
                    service.stand_in.http_calls.clear()
                    status, _hdrs, payload = await ws_plain.request_open_webui(
                        "POST",
                        "/api/v1/mcp",
                        query="turn=turn-cook",
                        body={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ping", "arguments": {}}},
                    )
                    self.assertEqual(status, 200)
                    self.assertFalse(payload["result"]["isError"])
                    self.assertEqual(service.stand_in.http_calls[-1]["cookies"], {})
                    self.assertNotIn("Authorization", service.stand_in.http_calls[-1]["headers"])
                    for value in (browser_jwt, subagent_jwt, automation_jwt, "browser-sess"):
                        _assert_absent_outside(service.stand_in.http_calls[-1], value)
                finally:
                    mcp_router.turns.pop("turn-sess", None)
                    mcp_router.turns.pop("turn-cook", None)

                await _close_stand_in_tunnels([ws_plain], [tun_plain])

        run(_scenario())

    # Token acceptance outside /api/v1/mcp and get_human_user refusal.
    def test_forwarded_tokens_access_scope_and_what_ends_them(self):
        with tempfile.TemporaryDirectory() as db_dir:
            database = Path(db_dir) / "webui.db"
            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=0) as first:
                # Confirm packaged endpoint restrictions are active.
                cfg = run(first["models.config"].Config.get_many(
                    "auth.api_key.endpoint_restrictions", "auth.api_key.allowed_endpoints"
                ))
                self.assertEqual(cfg, {
                    "auth.api_key.endpoint_restrictions": True,
                    "auth.api_key.allowed_endpoints": "/api/v1/mcp",
                })
                admin_id = first.account(role="admin")
                user_id = first.account()
                admin_headers = _browser_headers(first.sign_in(admin_id)["token"])
                auth_mod = first["utils.auth"]

                signed_in = first.sign_in(user_id)
                session_token = signed_in["token"]
                stamp = first.stamp(user_id)
                subagent_token = auth_mod.create_token(
                    {"id": user_id, "typ": "subagent", "session_stamp": stamp}, datetime.timedelta(hours=1)
                )
                automation_token = auth_mod.create_token(
                    {"id": user_id, "typ": "automation", "session_stamp": stamp}, datetime.timedelta(hours=1)
                )

                # All three are accepted outside /api/v1/mcp even with endpoint restrictions on.
                for kind, token in (
                    ("session", session_token),
                    ("subagent", subagent_token),
                    ("automation", automation_token),
                ):
                    with self.subTest(scope="outside_mcp", kind=kind):
                        status, _ = first.asgi("GET", "/api/v1/files/", headers=_bearer_headers(token))
                        self.assertEqual(status, 200)
                status, _ = first.asgi("GET", "/api/v1/files/", headers=_browser_headers(session_token))
                self.assertEqual(status, 200)

                # Only the human session token passes get_human_user (GET /api/v1/auths/sessions).
                self.assertEqual(first.asgi("GET", "/api/v1/auths/sessions", headers=_bearer_headers(session_token))[0], 200)
                for kind, token in (("subagent", subagent_token), ("automation", automation_token)):
                    with self.subTest(scope="human_only", kind=kind):
                        status, payload = first.asgi("GET", "/api/v1/auths/sessions", headers=_bearer_headers(token))
                        self.assertEqual((status, payload), (403, {"detail": "A human session is required."}))

                # 1. Own expiry ends all three.
                expired_tokens = {
                    "session": auth_mod.create_token(
                        {"id": user_id, "sid": signed_in["session_id"], "typ": "session", **first.proof(user_id)},
                        datetime.timedelta(seconds=-5),
                    ),
                    "subagent": auth_mod.create_token(
                        {"id": user_id, "typ": "subagent", "session_stamp": stamp},
                        datetime.timedelta(seconds=-5),
                    ),
                    "automation": auth_mod.create_token(
                        {"id": user_id, "typ": "automation", "session_stamp": stamp},
                        datetime.timedelta(seconds=-5),
                    ),
                }
                for kind, token in expired_tokens.items():
                    with self.subTest(ends="expiry", kind=kind):
                        self.assertEqual(first.asgi("GET", "/api/v1/files/", headers=_bearer_headers(token))[0], 401)

                # 2. Ending the session.
                status, _ = first.asgi(
                    "DELETE",
                    f"/api/v1/auths/sessions/{signed_in['session_id']}",
                    headers=_bearer_headers(session_token),
                )
                self.assertEqual(status, 200)
                self.assertEqual(first.asgi("GET", "/api/v1/files/", headers=_bearer_headers(session_token))[0], 401)
                self.assertEqual(first.asgi("GET", "/api/v1/files/", headers=_bearer_headers(subagent_token))[0], 200)
                self.assertEqual(first.asgi("GET", "/api/v1/files/", headers=_bearer_headers(automation_token))[0], 200)

                # 3. Changing session_stamp ends all three.
                signed_in_2 = first.sign_in(user_id)
                status, _ = first.asgi(
                    "POST", f"/api/v1/users/{user_id}/sessions/revoke", headers=admin_headers
                )
                self.assertEqual(status, 200)
                for kind, token in (
                    ("session", signed_in_2["token"]),
                    ("subagent", subagent_token),
                    ("automation", automation_token),
                ):
                    with self.subTest(ends="session_stamp", kind=kind):
                        self.assertEqual(first.asgi("GET", "/api/v1/files/", headers=_bearer_headers(token))[0], 401)

                # Mint fresh tokens at epoch 0 to test a new epoch.
                fresh_signed_in = first.sign_in(user_id)
                fresh_stamp = first.stamp(user_id)
                epoch_0_tokens = {
                    "session": fresh_signed_in["token"],
                    "subagent": auth_mod.create_token(
                        {"id": user_id, "typ": "subagent", "session_stamp": fresh_stamp},
                        datetime.timedelta(hours=1),
                    ),
                    "automation": auth_mod.create_token(
                        {"id": user_id, "typ": "automation", "session_stamp": fresh_stamp},
                        datetime.timedelta(hours=1),
                    ),
                }
                for kind, token in epoch_0_tokens.items():
                    self.assertEqual(first.asgi("GET", "/api/v1/files/", headers=_bearer_headers(token))[0], 200)

            # 4. Same epoch accepts all three; new epoch refuses all three.
            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=0) as same_epoch:
                for kind, token in epoch_0_tokens.items():
                    self.assertEqual(same_epoch.asgi("GET", "/api/v1/files/", headers=_bearer_headers(token))[0], 200)

            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=1) as next_epoch:
                for kind, token in epoch_0_tokens.items():
                    with self.subTest(ends="new_epoch", kind=kind):
                        self.assertEqual(next_epoch.asgi("GET", "/api/v1/files/", headers=_bearer_headers(token))[0], 401)

    def test_session_auth_and_cookie_forwarding_are_admin_only_and_off_by_default(self):
        service = self.start_service()
        admin_id = service.account(role="admin")
        user_id = service.account(role="user")
        user_headers = _browser_headers(service.sign_in(user_id)["token"])
        admin_headers = _browser_headers(service.sign_in(admin_id)["token"])
        errors = service["constants"].ERROR_MESSAGES

        session_connector = {
            "url": "https://tool.example.invalid", "path": "openapi.json", "type": "openapi",
            "auth_type": "session", "forward_cookies": True, "key": "", "config": {"enable": True},
        }
        session_machine = _machine_entry(
            "m-1", user_id, auth_type="session", key="", forward_cookies=True
        )
        for path, body in (
            ("/api/v1/configs/connectors", {"TOOL_SERVER_CONNECTIONS": [session_connector]}),
            ("/api/v1/configs/tool_servers", {"TOOL_SERVER_CONNECTIONS": [session_connector]}),
            ("/api/v1/configs/machines", {"MACHINE_CONNECTIONS": [session_machine]}),
            ("/api/v1/configs/import", {"config": {"machines.connections": [session_machine]}}),
        ):
            with self.subTest(non_admin_route=path):
                status, payload = service.asgi("POST", path, body=body, headers=user_headers)
                self.assertEqual((status, payload), (401, {"detail": errors.ACCESS_PROHIBITED}))
        self.assertEqual(run(service["models.config"].Config.get("tool_server.connections")), [])
        self.assertEqual(run(service["models.config"].Config.get("machines.connections")), [])

        # Admin can set them.
        status, _ = service.asgi(
            "POST", "/api/v1/configs/connectors",
            body={"TOOL_SERVER_CONNECTIONS": [session_connector]}, headers=admin_headers,
        )
        self.assertEqual(status, 200)
        status, _ = service.asgi(
            "POST", "/api/v1/configs/machines",
            body={"MACHINE_CONNECTIONS": [session_machine]}, headers=admin_headers,
        )
        self.assertEqual(status, 200)

        # Creation defaults for every kind of machine and tool server:
        configs_mod = service["routers.configs"]
        # 1. Address machine schema default
        addr_default = configs_mod.MachineConnection(url="https://addr.example.invalid")
        self.assertEqual(addr_default.auth_type, "bearer")
        self.assertIs(addr_default.forward_cookies, False)
        self.assertIsNone(addr_default.config)

        # 2. Tool server schema default
        tool_default = configs_mod.ToolServerConnection(
            url="https://tool.example.invalid", path="openapi.json", auth_type="bearer", key="", config={}
        )
        self.assertIs(tool_default.forward_cookies, False)

        # 3. Tether machine (built-in and user-added)
        tether_utils = service["utils.tether"]
        presence = {"connection_id": "dev-1", "name": "Laptop"}
        tether_builtin = tether_utils._build_tether_machine_connection(user_id, presence)
        tether_added = tether_utils._build_tether_machine_connection(
            user_id, presence, {"service": "custom_term", "name": "Added"}
        )
        for conn in (tether_builtin, tether_added):
            self.assertEqual(conn["auth_type"], "none")
            self.assertFalse(conn.get("forward_cookies", False))
            self.assertIs(conn["config"]["open_webui_access"], True)

        # 4. SSH-managed machine (real managed.provision with stand-in SSHHost)
        managed = service["utils.machines.managed"]
        run(service["models.config"].Config.upsert({"machines.connections": []}))

        class _FakeSSHHost:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def transport(self, _root):
                return "streamlocal"

        async def _provision_ssh():
            with (
                mock.patch.object(managed, "open_host", mock.AsyncMock(return_value=_FakeSSHHost())),
                mock.patch.object(
                    managed, "run_bootstrap",
                    mock.AsyncMock(return_value=("/home/alice/.open-webui/m_abcdef01", "0.19.4", None)),
                ),
                mock.patch.object(managed.ssh, "attach_secret", mock.AsyncMock()),
                mock.patch.object(managed.tunnels, "socket_for", mock.AsyncMock(return_value="/tmp/fake.sock")),
                mock.patch.object(service["utils.tools"], "set_machines", mock.AsyncMock()),
            ):
                await managed.provision(
                    SimpleNamespace(app=service.app),
                    "m_abcdef01",
                    admin_id,
                    name="SSH Machine",
                    target={"host": "ssh.example.invalid", "port": 22, "username": "alice", "host_key": "ssh-ed25519 AAAA"},
                )
            entries = await service["models.config"].Config.get("machines.connections")
            self.assertEqual(len(entries), 1)
            entry = entries[0]
            self.assertEqual(entry["auth_type"], "bearer")
            self.assertFalse(entry.get("forward_cookies", False))
            self.assertFalse((entry.get("config") or {}).get("open_webui_access", False))
            self.assertEqual((entry.get("config") or {}).get("access_grants"), [])

        run(_provision_ssh())

        # 5. Orchestrator template machine forces auth_type="bearer"
        async def _check_template():
            await service["models.config"].Config.upsert({
                "machines.connections": [{
                    "id": "orch-1", "name": "Orch", "url": "https://orch.example.invalid",
                    "server_type": "orchestrator", "auth_type": "session", "key": "orch-key",
                    "enabled": True, "config": {"access_grants": []},
                }]
            })
            admin = await service["models.users"].Users.get_user_by_id(admin_id)
            with mock.patch.object(
                service["utils.machines"], "server_request",
                mock.AsyncMock(return_value={"id": "tpl-1", "data": {"name": "Template", "scope": "user"}}),
            ):
                resolved = await service["utils.machines"].find_machine_connection(
                    admin, "template:orch-1:tpl-1", {}
                )
            self.assertEqual(resolved["auth_type"], "bearer")

        run(_check_template())

    def test_apps_reconnect_only_when_apps_are_enabled(self):
        # Verify main.py's lifespan starts app_connections at startup.
        main_tree = ast.parse((self.source_root / "backend/open_webui/main.py").read_text(encoding="utf-8"))
        lifespan = next(
            node for node in main_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"
        )
        start_calls = [
            node for node in ast.walk(lifespan)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "start"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "app_connections"
        ]
        self.assertEqual(len(start_calls), 1)

        async def _run_one_reconcile(service: PersistentAccessOpenWebUI) -> list[str]:
            apps_sock = service["socket.apps"]
            opened: list[str] = []
            hold = asyncio.Event()

            class _FakeSio:
                async def wait(self):
                    await hold.wait()

                async def disconnect(self):
                    hold.set()

            async def _fake_open(self_peer, *, enroll=False):
                opened.append(self_peer.app.id)
                self_peer.sio = _FakeSio()
                self_peer.ready = True
                self_peer.connected.set()

            real_sleep = asyncio.sleep

            async def _one_pass_sleep(delay):
                if delay == 5:
                    await real_sleep(0.05)
                    raise asyncio.CancelledError
                await real_sleep(delay)

            manager = apps_sock.AppConnections()
            with (
                mock.patch.object(apps_sock.AppConnection, "open", _fake_open),
                mock.patch.object(apps_sock.asyncio, "sleep", side_effect=_one_pass_sleep),
            ):
                await manager.start(None)
                try:
                    await asyncio.wait_for(asyncio.gather(manager.loop, return_exceptions=True), 5)
                    await real_sleep(0.05)
                finally:
                    await asyncio.wait_for(manager.close(), 5)
            return sorted(opened)

        with tempfile.TemporaryDirectory() as db_dir:
            database = Path(db_dir) / "webui.db"
            backup = Path(db_dir) / "backup.db"
            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=0) as first:
                # Default packaged config has apps off.
                self.assertIs(run(first["models.config"].Config.get("apps.enable")), False)

                # Seed two active enrolled apps, one inactive app, and one active app without connection_token.
                async def _seed_apps():
                    app_cls = first["models.apps"].App
                    async with first.db_module.get_async_db() as db:
                        now = int(time.time())
                        rows = [
                            app_cls(
                                id="app-active-1", slug="app-one", name="App One", is_active=True,
                                api_key="enc-k1",
                                data={"url": "https://a1.example.invalid", "connection_token": "enc-t1", "manifest": {"id": "m1", "public_key": "pk1"}},
                                created_at=now, updated_at=now,
                            ),
                            app_cls(
                                id="app-active-2", slug="app-two", name="App Two", is_active=True,
                                api_key="enc-k2",
                                data={"url": "https://a2.example.invalid", "connection_token": "enc-t2", "manifest": {"id": "m2", "public_key": "pk2"}},
                                created_at=now, updated_at=now,
                            ),
                            app_cls(
                                id="app-inactive", slug="app-off", name="App Off", is_active=False,
                                api_key="enc-k3",
                                data={"url": "https://a3.example.invalid", "connection_token": "enc-t3", "manifest": {"id": "m3", "public_key": "pk3"}},
                                created_at=now, updated_at=now,
                            ),
                            app_cls(
                                id="app-no-token", slug="app-legacy", name="App Legacy", is_active=True,
                                api_key="enc-k4",
                                data={"url": "https://a4.example.invalid", "manifest": {"id": "m4", "public_key": "pk4"}},
                                created_at=now, updated_at=now,
                            ),
                        ]
                        db.add_all(rows)
                        await db.commit()

                run(_seed_apps())
                # With apps off: connects to no app.
                self.assertEqual(run(_run_one_reconcile(first)), [])

                # With apps on: connects to every active enrolled app, skips inactive and tokenless apps.
                run(first["models.config"].Config.upsert({"apps.enable": True}))
                self.assertEqual(run(_run_one_reconcile(first)), ["app-active-1", "app-active-2"])
                shutil.copy2(database, backup)

            # After a restore at a new session epoch with apps on: reconnects to every active app from the backup.
            shutil.copy2(backup, database)
            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=1) as restored:
                self.assertEqual(run(_run_one_reconcile(restored)), ["app-active-1", "app-active-2"])

    def test_tunnel_reopens_after_restart_and_restore_at_new_epoch_without_sign_in(self):
        with tempfile.TemporaryDirectory() as db_dir:
            database = Path(db_dir) / "webui.db"
            backup = Path(db_dir) / "backup.db"

            # Start 1 (epoch 0): sign in, open tunnel, verify /api/v1/mcp, back up database, stop service.
            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=0) as start1:
                user_id = start1.account()
                signed_in = start1.sign_in(user_id)
                tether_native = start1.sign_in_native(user_id)
                user = run(start1["models.users"].Users.get_user_by_id(user_id))
                run(start1["models.config"].Config.upsert({"machines.connections": [_machine_entry("conn-1", user_id)]}))

                async def _open_and_check(svc):
                    tun = await svc["utils.machines.tunnel"].get_tunnel(
                        SimpleNamespace(cookies={}, state=SimpleNamespace(token=None)),
                        await svc["models.users"].Users.get_user_by_id(user_id),
                        {"machine_id": "conn-1"},
                    )
                    self.assertIsNotNone(tun)
                    ws = svc.stand_in.sockets[-1]
                    status, _hdrs, payload = await ws.request_open_webui("POST", "/api/v1/mcp", body=_mcp_tools_list_body())
                    self.assertEqual(status, 200)
                    self.assertIn("get_current_timestamp", {t["name"] for t in payload["result"]["tools"]})
                    await _close_stand_in_tunnels([ws], [tun])

                run(_open_and_check(start1))
                shutil.copy2(database, backup)

            # Start 2 (ordinary restart, same epoch 0): tunnels dict starts empty; reopens on next use with no sign-in.
            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=0) as start2:
                self.assertEqual(start2["utils.machines.tunnel"].tunnels, {})
                status, _ = start2.asgi(
                    "POST", "/api/v1/auths/signout", headers=_browser_headers(signed_in["token"])
                )
                self.assertEqual(status, 200)
                run(_open_and_check(start2))

            # Start 3 (restore at new epoch 1): prior sign-in & refresh tokens are rejected,
            # yet the stored machine tunnel opens again on next use with no new sign-in.
            shutil.copy2(backup, database)
            with PersistentAccessOpenWebUI(source_root=self.source_root, database=database, epoch=1) as start3:
                self.assertEqual(start3["utils.machines.tunnel"].tunnels, {})
                self.assertEqual(
                    start3.asgi("GET", "/api/v1/files/", headers=_browser_headers(signed_in["token"]))[0],
                    401,
                )
                with self.assertRaises(fastapi.HTTPException) as exc_ctx:
                    run(start3["utils.sessions"].rotate_session(signed_in["refresh_token"], uuid.uuid4(), browser=True))
                self.assertEqual(exc_ctx.exception.status_code, 401)

                # A Tether device carrying its pre-restore session token cannot reconnect at epoch 1.
                async def _tether_rejected():
                    ws_t = _FakeTetherDeviceWS(start3["utils.tether"], start3["utils.machines.tunnel"])
                    await ws_t.send_hello({
                        "type": "hello", "version": 2, "token": tether_native["token"],
                        "connection_id": str(uuid.uuid4()), "name": "Laptop",
                        "services": ["open_terminal"], "connections": [],
                    })
                    await asyncio.wait_for(start3["routers.tether"].connect(ws_t), 5)
                    self.assertIsNone(ws_t.ready_payload)
                    self.assertFalse(ws_t.ready_event.is_set())
                    self.assertEqual(ws_t.closed_code, 4001)

                run(_tether_rejected())

                # Stored address machine opens a new tunnel with no sign-in and answers /api/v1/mcp.
                run(_open_and_check(start3))


if __name__ == "__main__":
    unittest.main()
