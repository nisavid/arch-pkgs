"""Machine tunnel endpoint defaults for the packaged Open WebUI 0.14.3 service.

The packaged defaults enable API-key endpoint restrictions and allow only
/api/v1/mcp, which the tunnel branch of get_current_user applies to every
request from a connected computer that goes through get_current_user. Both are
persistent settings: a first start seeds them into a new database, existing
databases keep their stored values until an administrator changes them, and API
keys stay refused regardless.
"""

import ast
import asyncio
import contextlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import fastapi.routing
import starlette.routing
from fastapi import HTTPException

from tests import open_webui_local_machines_runtime as local_rt
from tests.open_webui_rag_gate_runtime import run
from tests.open_webui_tunnel_endpoints_runtime import (
    ROUTER_MOUNTS,
    TunnelEndpointsOpenWebUI,
    materialize_patched_0_14_3_tree,
    stored_config_rows,
)

# Feature switches turned on inside refusal and non-get_current_user tests so
# feature checks do not precede the auth or token check under test.
ALL_FEATURE_SWITCHES = {
    f"{name}.enable": True
    for name in (
        "apps", "artifacts", "automations", "automations.webhooks", "calendar",
        "calendar.publishing", "canvas", "channels", "comments", "folders",
        "memories", "notes", "notifications", "tasks", "teams",
    )
}

# File, knowledge, chat, retrieval-query, artifact-view, and machine
# browser-token routes, direct authenticated main.py routes, and one route on
# every other HTTP router in main.py except MCP and SCIM (plus sub-routers
# sessions and templates). Format: (label, method, path[, tunnel_request kwargs]).
REFUSED_TUNNEL_ROUTES = (
    *(
        (name, "GET", f"/api/v1/{name}/")
        for name in (
            "files", "knowledge", "chats", "auths", "users", "notes", "pins",
            "prompts", "tools", "skills", "memories", "folders", "groups",
            "teams", "tasks", "functions", "runtimes",
        )
    ),
    *((name, "GET", f"/api/v1/{name}/config") for name in ("system_model", "images", "videos", "audio")),
    *((name, "GET", f"/api/v1/{name}/list") for name in ("pipelines", "channels", "models", "automations")),
    ("files", "GET", "/api/v1/files/file-1"),
    ("files", "GET", "/api/v1/files/file-1/content/html"),
    ("files", "GET", "/api/v1/files/file-1/content/notes.txt"),
    ("files", "GET", "/api/v1/files/search?filename=*"),
    ("knowledge", "GET", "/api/v1/knowledge/kb-1"),
    ("knowledge", "GET", "/api/v1/knowledge/kb-1/export"),
    ("knowledge", "GET", "/api/v1/knowledge/search/files"),
    ("retrieval", "POST", "/api/v1/retrieval/query/doc", {"body": {"collection_name": "kb", "query": "private query"}}),
    ("retrieval", "POST", "/api/v1/retrieval/query/collection", {"body": {"collection_names": ["kb"], "query": "private query"}}),
    ("artifacts", "POST", "/api/v1/artifacts/artifact-1/view", {"body": {"origin": "https://app.example.invalid"}}),
    ("machines", "POST", "/api/v1/machines/m_11111111/files/preview"),
    ("machines", "POST", "/api/v1/machines/m_11111111/browser/sessions"),
    ("templates", "GET", "/api/v1/machines/templates/connections"),
    ("ollama", "GET", "/ollama/api/tags"),
    ("openai", "GET", "/openai/config"),
    ("configs", "GET", "/api/v1/configs/export"),
    ("sessions", "POST", "/api/v1/auths/sessions", {"body": {"name": "fixture"}}),
    ("mfa", "GET", "/api/v1/auths/mfa/status"),
    ("activity", "GET", "/api/v1/activity/waiting"),
    ("apps", "GET", "/api/v1/apps"),
    ("comments", "GET", "/api/v1/comments/context?resource_type=note&resource_id=1"),
    ("canvases", "GET", "/api/v1/canvases/search"),
    ("search", "GET", "/api/v1/search"),
    ("notifications", "GET", "/api/v1/notifications/inbox"),
    ("evaluations", "GET", "/api/v1/evaluations/leaderboard"),
    ("analytics", "GET", "/api/v1/analytics/models"),
    ("utils", "GET", "/api/v1/utils/gravatar?email=user@example.invalid"),
    ("calendar", "GET", "/api/v1/calendars/"),
    ("saml", "GET", "/oauth/saml/login"),
    ("main", "GET", "/api/models"),
    ("main", "POST", "/api/chat/completions", {"body": {"model": "fixture", "messages": []}}),
    ("main", "GET", "/cache/fixture.txt"),
)

# Every non-MCP route called by Open Terminal 0.19.4's `owui` CLI.
_OWUI_UPLOAD_BOUNDARY = "owui-fixture-boundary"
_OWUI_UPLOAD_BODY = (
    f"--{_OWUI_UPLOAD_BOUNDARY}\r\n"
    'Content-Disposition: form-data; name="file"; filename="notes.txt"\r\n'
    "Content-Type: text/plain\r\n\r\nfixture upload\r\n"
    f"--{_OWUI_UPLOAD_BOUNDARY}--\r\n"
).encode("utf-8")
OPEN_TERMINAL_OWUI_REFUSED_ROUTES = (
    ("owui files list (chat)", "GET", "/api/v1/chats/chat-1"),
    ("owui files list (folder)", "GET", "/api/v1/folders/folder-1"),
    ("owui files list (kb)", "GET", "/api/v1/knowledge/kb-1/files"),
    ("owui files get --text", "GET", "/api/v1/files/file-1/data/content"),
    ("owui files get", "GET", "/api/v1/files/file-1/content?attachment=true"),
    ("owui files put", "POST", "/api/v1/files/", {
        "raw_body": _OWUI_UPLOAD_BODY,
        "headers": [("content-type", f"multipart/form-data; boundary={_OWUI_UPLOAD_BOUNDARY}")],
    }),
    ("owui skills list", "GET", "/api/v1/skills/"),
    ("owui skills get (listing)", "GET", "/api/v1/skills/id/skill-1/files"),
    ("owui skills get (content)", "GET", "/api/v1/skills/id/skill-1/files/content?path=README.md&version_id=v1"),
    ("owui tasks list", "GET", "/api/v1/tasks/?assigned_to_me=true&status=todo&folder_id=folder-1"),
    ("owui tasks get", "GET", "/api/v1/tasks/id/task-1"),
    ("owui tasks update", "POST", "/api/v1/tasks/id/task-1/update", {"body": {"status": "done"}}),
    ("owui tasks comment", "POST", "/api/v1/comments/", {
        "body": {"resource_type": "task", "resource_id": "task-1", "content": "fixture comment"},
    }),
    ("owui knowledge search", "POST", "/api/v1/retrieval/query/collection", {
        "body": {"collection_names": ["kb-1"], "query": "fixture query"},
    }),
)

# HTTP routes on main.app (outside /api/v1/auths, /oauth/, and unmounted scim)
# that call get_current_user indirectly via get_optional_verified_user rather
# than listing it in their FastAPI dependency tree.
OPTIONAL_GET_CURRENT_USER_ROUTES = {
    "/api/v1/chats/share/{share_id}": frozenset({"GET"}),
}

# HTTP routes on main.app (outside /api/v1/auths, /oauth/, and unmounted scim)
# that do not call get_current_user.
NON_GET_CURRENT_USER_ROUTES = {
    "/ollama/": frozenset({"GET", "HEAD"}),
    "/api/v1/artifacts/view/{token}/{path:path}": frozenset({"GET"}),
    "/api/v1/machines/{server_id}/browser/view/{sid}/{browser_token}/{path:path}": frozenset(
        {"DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"}
    ),
    "/api/v1/channels/webhooks/{webhook_id}/{token}": frozenset({"POST"}),
    "/api/v1/automations/hooks/{id}/{token}": frozenset({"GET", "POST"}),
    "/api/v1/calendars/{calendar_id}/publish/{token}.ics": frozenset({"GET", "HEAD"}),
    "/api/config": frozenset({"GET"}),
    "/api/version": frozenset({"GET"}),
    "/api/changelog": frozenset({"GET"}),
    "/manifest.json": frozenset({"GET"}),
    "/opensearch.xml": frozenset({"GET"}),
    "/health": frozenset({"GET"}),
    "/ready": frozenset({"GET"}),
    "/health/db": frozenset({"GET"}),
}
APP_MOUNTS = frozenset({"/ws", "/static", "/pyodide", "/"})


def _main_router_mounts(main_py: Path) -> tuple[tuple[str, str], ...]:
    tree = ast.parse(main_py.read_text(encoding="utf-8"))
    calls = sorted(
        (
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
        ),
        key=lambda node: node.lineno,
    )
    mounts = []
    for call in calls:
        target = call.args[0]
        if not (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.attr == "router"):
            raise AssertionError(f"unexpected include_router target at line {call.lineno}")
        prefix = next(
            (kw.value.value for kw in call.keywords if kw.arg == "prefix" and isinstance(kw.value, ast.Constant)),
            "",
        )
        mounts.append((target.value.id, prefix))
    return tuple(mounts)


def _iter_http_routes(app):
    iter_contexts = getattr(fastapi.routing, "iter_route_contexts", None)
    if iter_contexts is not None:
        yield from (c for c in iter_contexts(app.routes) if isinstance(c.original_route, starlette.routing.Route))
        return
    yield from (r for r in app.routes if isinstance(r, starlette.routing.Route))


def _depends_on(dependant, target) -> bool:
    return dependant is not None and (
        dependant.call is target or any(_depends_on(sub, target) for sub in dependant.dependencies)
    )


def _browser_headers(token: str) -> list[tuple[bytes, bytes]]:
    return [
        (b"host", b"app.example.invalid"),
        (b"cookie", f"token={token}".encode("latin-1")),
        (b"origin", b"http://app.example.invalid"),
    ]


def _mcp_rpc(service, user_id: str, path: str, method: str, params=None, *, query: str = ""):
    status_code, _headers, payload = service.tunnel_request(
        user_id, "POST", path, query=query,
        body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    return status_code, payload


def _strings_matching(value, needle: str) -> list[str]:
    if isinstance(value, str):
        return [value] if needle in value else []
    if isinstance(value, dict):
        return [item for v in value.values() for item in _strings_matching(v, needle)]
    if isinstance(value, list):
        return [item for v in value for item in _strings_matching(v, needle)]
    return []


class _AgentOutput:
    def __init__(self, metadata, *_args):
        self.metadata, self.state, self.items, self.content = metadata, {}, [], ""

    async def flush(self, **_kwargs):
        return None


class _AgentTransport:
    def __init__(self, user_id: str, on_turn=None):
        self.user_id, self._on_turn = user_id, on_turn
        self._incoming: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.start_options: dict = {}

    def raise_if_failed(self):
        return None

    async def start(self, _provider, options):
        self.start_options = dict(options)
        return {}

    async def close(self):
        return None

    async def read_messages(self):
        while True:
            yield await self._incoming.get()

    async def write(self, line: str):
        msg = json.loads(line)
        self.sent.append(msg)
        method, kind, req_id = msg.get("method"), msg.get("type"), msg.get("id")
        if method == "initialize":
            await self._incoming.put({
                "id": req_id,
                "result": {"protocolVersion": 1, "agentCapabilities": {"mcpCapabilities": {"http": True}}},
            })
        elif method == "thread/start":
            await self._incoming.put({"id": req_id, "result": {"thread": {"id": "th-1"}}})
        elif method == "turn/start":
            if self._on_turn is not None:
                await self._on_turn(self.start_options)
            await self._incoming.put({"id": req_id, "result": {"turn": {"id": "tu-1"}}})
            await self._incoming.put({"method": "turn/completed", "params": {"turn": {"id": "tu-1", "status": "completed"}}})
        elif method == "session/new":
            await self._incoming.put({"id": req_id, "result": {"sessionId": "ses-1", "models": ["fixture-model"]}})
        elif method == "session/set_model":
            await self._incoming.put({"id": req_id, "result": {}})
        elif method == "session/prompt":
            await self._incoming.put({"id": req_id, "result": {"stopReason": "end_turn"}})
        elif kind == "control_request":
            await self._incoming.put({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": msg["request_id"]},
            })
        elif kind == "user":
            await self._incoming.put({"type": "result", "session_id": "cc-1", "is_error": False})
        elif kind == "set_model":
            await self._incoming.put({"type": "response", "id": req_id, "success": True, "data": {}})
        elif kind == "get_state":
            await self._incoming.put({"type": "response", "id": req_id, "success": True, "data": {"sessionId": "pi-1"}})
        elif kind == "prompt":
            await self._incoming.put({"type": "response", "id": req_id, "success": True, "data": {}})
            await self._incoming.put({"type": "agent_settled"})


class TunnelEndpointRestrictionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._source_temp, cls.source_root = materialize_patched_0_14_3_tree()
        cls.addClassCleanup(cls._source_temp.cleanup)

    def start_service(self, *, database: Path | None = None):
        service = TunnelEndpointsOpenWebUI(source_root=self.source_root, database=database)
        self.addCleanup(service.close)
        return service

    def test_first_start_seeds_defaults_and_stored_values_win_afterward(self):
        with tempfile.TemporaryDirectory() as db_dir:
            database = Path(db_dir) / "webui.db"
            with TunnelEndpointsOpenWebUI(source_root=self.source_root, database=database) as first:
                rows = stored_config_rows(database)
                self.assertIs(rows["auth.api_key.endpoint_restrictions"], True)
                self.assertEqual(rows["auth.api_key.allowed_endpoints"], "/api/v1/mcp")
                run(first["models.config"].Config.upsert({
                    "auth.api_key.endpoint_restrictions": False,
                    "auth.api_key.allowed_endpoints": "/api/v1/mcp,/api/v1/files",
                }))

            with TunnelEndpointsOpenWebUI(source_root=self.source_root, database=database) as second:
                rows = stored_config_rows(database)
                self.assertIs(rows["auth.api_key.endpoint_restrictions"], False)
                self.assertEqual(rows["auth.api_key.allowed_endpoints"], "/api/v1/mcp,/api/v1/files")
                second.enable_tunnel_connection()
                user_id = second.account()
                self.assertEqual(second.tunnel_request(user_id, "GET", "/api/v1/chats/")[0], 200)
                run(second["models.config"].Config.upsert({"auth.api_key.endpoint_restrictions": True}))
                self.assertEqual(second.tunnel_request(user_id, "GET", "/api/v1/files/")[0], 200)
                self.assertEqual(second.tunnel_request(user_id, "GET", "/api/v1/chats/")[0], 403)

    def test_existing_database_keeps_stored_values_until_admin_enables_limit(self):
        with tempfile.TemporaryDirectory() as db_dir:
            database = Path(db_dir) / "webui.db"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.execute(
                    "CREATE TABLE config (key TEXT PRIMARY KEY, value JSON NOT NULL, updated_at BIGINT)"
                )
                connection.executemany(
                    "INSERT INTO config (key, value, updated_at) VALUES (?, ?, 1)",
                    [
                        ("auth.api_key.endpoint_restrictions", json.dumps(False)),
                        ("auth.api_key.allowed_endpoints", json.dumps("")),
                    ],
                )
                connection.commit()

            service = self.start_service(database=database)
            rows = stored_config_rows(database)
            self.assertIs(rows["auth.api_key.endpoint_restrictions"], False)
            self.assertEqual(rows["auth.api_key.allowed_endpoints"], "")

            service.enable_tunnel_connection()
            user_id, admin_id = service.account(), service.account(role="admin")
            self.assertEqual(service.tunnel_request(user_id, "GET", "/api/v1/chats/")[0], 200)

            headers = _browser_headers(service.sign_in(admin_id)["token"])
            status_code, admin_config = run(
                local_rt.asgi_request(service.app, "GET", "/api/v1/auths/admin/config", headers=headers)
            )
            self.assertEqual(status_code, 200)
            self.assertIs(admin_config["ENABLE_API_KEYS"], False)
            self.assertIs(admin_config["ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS"], False)
            self.assertEqual(admin_config["API_KEYS_ALLOWED_ENDPOINTS"], "")

            updated = {
                **admin_config,
                "ENABLE_API_KEYS": False,
                "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS": True,
                "API_KEYS_ALLOWED_ENDPOINTS": "/api/v1/mcp",
            }
            status_code, saved = run(
                local_rt.asgi_request(service.app, "POST", "/api/v1/auths/admin/config", body=updated, headers=headers)
            )
            self.assertEqual(status_code, 200, saved)
            self.assertIs(saved["ENABLE_API_KEYS"], False)
            self.assertIs(saved["ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS"], True)
            self.assertEqual(saved["API_KEYS_ALLOWED_ENDPOINTS"], "/api/v1/mcp")

            errors = service["constants"].ERROR_MESSAGES
            status_code, _headers, payload = service.tunnel_request(user_id, "GET", "/api/v1/chats/")
            self.assertEqual((status_code, payload), (403, {"detail": errors.ACCESS_PROHIBITED}))
            self.assertEqual(_mcp_rpc(service, user_id, "/api/v1/mcp", "tools/list")[0], 200)

            api_key_headers = [(b"authorization", b"Bearer sk-fixture")]
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            for enable_api_keys in (False, True):
                if enable_api_keys:
                    status_code, saved = run(
                        local_rt.asgi_request(
                            service.app, "POST", "/api/v1/auths/admin/config",
                            body={**updated, "ENABLE_API_KEYS": True}, headers=headers,
                        )
                    )
                    self.assertEqual(status_code, 200, saved)
                    self.assertIs(stored_config_rows(database)["auth.enable_api_keys"], True)
                status_code, payload = run(
                    local_rt.asgi_request(service.app, "POST", "/api/v1/mcp", body=rpc, headers=api_key_headers)
                )
                self.assertEqual((status_code, payload), (403, {"detail": errors.API_KEY_NOT_ALLOWED}))

    def test_tunnel_refuses_disallowed_routes_in_both_gate_states(self):
        self.assertEqual(_main_router_mounts(self.source_root / "backend/open_webui/main.py"), ROUTER_MOUNTS)
        expected_routers = {name for name, _ in ROUTER_MOUNTS if name not in {"mcp", "tether", "scim"}}
        self.assertTrue(expected_routers <= {entry[0] for entry in REFUSED_TUNNEL_ROUTES})

        service = self.start_service()
        service.enable_tunnel_connection()
        run(service["models.config"].Config.upsert(ALL_FEATURE_SWITCHES))
        admin_id = service.account(role="admin")
        expected_detail = service["constants"].ERROR_MESSAGES.ACCESS_PROHIBITED

        self.assertFalse(service["env"].ENABLE_RUNTIMES)
        self.assertFalse(service["env"].ENABLE_SCIM)
        self.assertEqual(service.tunnel_request(admin_id, "GET", "/api/v1/runtimes/")[0], 404)
        self.assertEqual(service.tunnel_request(admin_id, "GET", "/api/v1/scim/v2/Users")[0], 404)
        service.mount_router(service["routers.runtimes"].router, "/api/v1/runtimes")

        for gate_state in ("closed", "qualified"):
            service.close_gate() if gate_state == "closed" else service.qualify_gate()
            for label, method, path, *rest in (*REFUSED_TUNNEL_ROUTES, *OPEN_TERMINAL_OWUI_REFUSED_ROUTES):
                with self.subTest(gate=gate_state, target=label, route=f"{method} {path}"):
                    status_code, _headers, payload = service.tunnel_request(
                        admin_id, method, path, **(rest[0] if rest else {})
                    )
                    self.assertEqual(status_code, 403)
                    expected = None if path.startswith(("/api/v1/auths", "/oauth/")) else {"detail": expected_detail}
                    self.assertEqual(payload, expected)
            with self.subTest(gate=gate_state, target="tether"):
                self.assertEqual(service.tunnel_request(admin_id, "GET", "/api/v1/tether/connect")[0], 404)

    def test_mcp_routes_answer_and_document_tool_follows_the_gate(self):
        service = self.start_service()
        service.enable_tunnel_connection()
        user_id = service.account()
        gate, builtin, mcp_router, tools_mod = (
            service["retrieval.rag_gate"], service["tools.builtin"],
            service["routers.mcp"], service["utils.tools"],
        )
        service.files["file-1"] = SimpleNamespace(
            id="file-1", filename="notes.txt", user_id=user_id,
            data={"content": "stored document text"}, meta={}, created_at=1, updated_at=1,
        )
        run(service["models.config"].Config.upsert({
            "tool_server.connections": [
                {
                    "type": "mcp", "url": "https://mcp.example.invalid/mcp", "auth_type": "none",
                    "info": {"id": "connector-1", "name": "Connector 1"},
                    "config": {
                        "enable": True,
                        "access_grants": [{"principal_type": "user", "principal_id": user_id, "permission": "read"}],
                    },
                },
                {
                    "type": "mcp", "url": "https://private.example.invalid/mcp", "auth_type": "none",
                    "info": {"id": "connector-private", "name": "Private Connector"},
                    "config": {"enable": True, "access_grants": []},
                },
                {
                    "type": "openapi", "url": "https://openapi.example.invalid", "path": "openapi.json",
                    "auth_type": "none", "info": {"id": "openapi-1", "name": "OpenAPI 1"},
                    "config": {
                        "enable": True,
                        "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}],
                    },
                },
            ]
        }))
        connected: list[tuple[str, str]] = []

        class _FakeMCPClient:
            def __init__(self, *, event_caller=None, server_name=""):
                self.server_name = server_name
                self.tool_definitions = {
                    "ping_tool": {
                        "name": "ping_tool", "description": "fixture tool",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                }

            async def connect(self, *, url="", **_kwargs):
                connected.append((self.server_name, url))

            async def list_tool_specs(self):
                return [{"name": "ping_tool", "description": "fixture tool", "parameters": {}}]

            async def call_tool_raw(self, _name, _args=None):
                return {"content": [{"type": "text", "text": "connector ok"}], "isError": False}

            async def disconnect(self):
                return None

        with (
            mock.patch.object(tools_mod, "MCPClient", _FakeMCPClient),
            mock.patch.object(mcp_router, "get_tools", mock.AsyncMock(return_value={})) as get_tools_mock,
            mock.patch.object(builtin, "_has_read_access_to_file", mock.AsyncMock(return_value=True)),
        ):
            status_code, payload = _mcp_rpc(service, user_id, "/api/v1/mcp", "tools/list")
            self.assertEqual(status_code, 200)
            tool_names = {tool["name"] for tool in payload["result"]["tools"]}
            self.assertTrue({"view_file", "get_current_timestamp", "connector-1_ping_tool"} <= tool_names)
            self.assertNotIn("connector-private_ping_tool", tool_names)
            self.assertEqual(connected, [("connector-1", "https://mcp.example.invalid/mcp")])
            get_tools_mock.assert_not_awaited()

            view_args = {"name": "view_file", "arguments": {"file_id": "file-1"}}
            service.close_gate()
            service.file_records.get_file_by_id.reset_mock()
            status_code, payload = _mcp_rpc(service, user_id, "/api/v1/mcp", "tools/call", view_args)
            self.assertEqual(status_code, 200)
            self.assertEqual(
                json.loads(payload["result"]["content"][0]["text"]),
                {"error": gate.RAG_UNAVAILABLE_DETAIL, "status": 503},
            )
            service.file_records.get_file_by_id.assert_not_awaited()

            service.qualify_gate()
            status_code, payload = _mcp_rpc(service, user_id, "/api/v1/mcp", "tools/call", view_args)
            self.assertEqual(status_code, 200)
            tool_result = json.loads(payload["result"]["content"][0]["text"])
            self.assertEqual((tool_result["id"], tool_result["content"]), ("file-1", "stored document text"))
            service.file_records.get_file_by_id.assert_awaited_once()

            status_code, payload = _mcp_rpc(service, user_id, "/api/v1/mcp/connector-1", "tools/list")
            self.assertEqual((status_code, [t["name"] for t in payload["result"]["tools"]]), (200, ["ping_tool"]))
            status_code, payload = _mcp_rpc(
                service, user_id, "/api/v1/mcp/connector-1", "tools/call", {"name": "ping_tool", "arguments": {}}
            )
            self.assertEqual((status_code, payload["result"]["content"][0]["text"]), (200, "connector ok"))

            for denied in ("connector-private", "openapi-1"):
                status_code, payload = _mcp_rpc(service, user_id, f"/api/v1/mcp/{denied}", "tools/list")
                self.assertEqual((status_code, payload["error"]["code"]), (200, -32001))
            self.assertEqual({name for name, _url in connected}, {"connector-1"})

    def test_open_terminal_owui_tools_work_over_tunnel(self):
        service = self.start_service()
        service.enable_tunnel_connection()
        user_id = service.account()

        status_code, payload = _mcp_rpc(service, user_id, "/api/v1/mcp", "tools/list")
        self.assertEqual(status_code, 200)
        self.assertIn("get_current_timestamp", {t["name"] for t in payload["result"]["tools"]})
        status_code, payload = _mcp_rpc(
            service, user_id, "/api/v1/mcp", "tools/call", {"name": "get_current_timestamp", "arguments": {}}
        )
        self.assertEqual(status_code, 200)
        self.assertFalse(payload["result"]["isError"])
        self.assertIsInstance(json.loads(payload["result"]["content"][0]["text"])["current_timestamp"], int)

    def test_browser_requests_are_unaffected_by_endpoint_restrictions(self):
        service = self.start_service()
        service.qualify_gate()
        headers = _browser_headers(service.sign_in(service.account())["token"])
        for method, path, body in (
            ("GET", "/api/v1/files/", None),
            ("GET", "/api/v1/chats/", None),
            ("GET", "/api/v1/knowledge/", None),
            ("POST", "/api/v1/retrieval/query/doc", {"collection_name": "kb", "query": "private query"}),
        ):
            with self.subTest(route=f"{method} {path}"):
                status_code, payload = run(
                    local_rt.asgi_request(service.app, method, path, body=body, headers=headers)
                )
                self.assertEqual(status_code, 200, payload)
                if path == "/api/v1/retrieval/query/doc":
                    self.assertEqual(payload["documents"], [["text"]])

    def test_coding_agent_uses_only_mcp_turn_route(self):
        service = self.start_service()
        service.enable_tunnel_connection()
        user_id = service.account()
        user = run(service["models.users"].Users.get_user_by_id(user_id))
        runner, mcp_router = service["utils.agents.runner"], service["routers.mcp"]
        fake_tunnel = SimpleNamespace(id="tunnel-1", url="https://tunnel.example.invalid", token="fixture-token")
        metadata = {
            "chat_id": "chat-1", "message_id": "reply-1", "tool_ids": ["server:openapi-1"],
            "user_message": {"id": "question-1", "role": "user", "content": "hello", "parentId": None},
        }
        openapi_tools = {
            "openapi_ping": {
                "spec": {"name": "openapi_ping", "description": "fixture", "parameters": {"type": "object", "properties": {}}},
                "callable": mock.AsyncMock(return_value="ok"), "type": "external",
            }
        }
        turn_answers, plain_answers = [], []

        async def _check_live_turn(options):
            (server,) = options["mcp_servers"]
            parsed = urlsplit(server["path"])
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            turn_answers.append(
                await service.tunnel_request_async(user_id, "POST", parsed.path, query=parsed.query, body=rpc)
            )
            plain_answers.append(await service.tunnel_request_async(user_id, "POST", "/api/v1/mcp", body=rpc))

        get_tools_mock = mock.AsyncMock(return_value=openapi_tools)
        for provider, model_name, expects_url in (
            ("codex", "fixture-model", True),
            ("gemini", "fixture-model", True),
            ("claude-code", "fixture-model", False),
            ("pi", "fixture/model", False),
        ):
            transport = _AgentTransport(user_id, on_turn=_check_live_turn if provider == "codex" else None)
            model = {"agent": {"provider": provider, "machine_id": "stand-in", "model": model_name}}
            with (
                self.subTest(provider=provider),
                mock.patch.multiple(
                    runner,
                    MachineTransport=SimpleNamespace(resolve=mock.AsyncMock(return_value=transport)),
                    Output=_AgentOutput,
                    get_resume_point=mock.AsyncMock(return_value=(None, False, False)),
                    get_tunnel=mock.AsyncMock(return_value=fake_tunnel),
                    convert_url_images_to_base64=mock.AsyncMock(),
                    steer_queued_messages=mock.AsyncMock(),
                    publish_chat_finished_event=mock.AsyncMock(),
                    get_machine_json=mock.AsyncMock(return_value={"cwd": "/workspace"}),
                ),
                mock.patch.object(
                    service.chat_records, "get_accessible_chat_by_id",
                    mock.AsyncMock(return_value=SimpleNamespace(id="chat-1", user_id=user_id, title="Chat", chat={})),
                ),
                mock.patch.object(mcp_router, "get_tools", get_tools_mock),
            ):
                run(runner.run(
                    SimpleNamespace(app=service.app, state=SimpleNamespace()),
                    {"files": None, "messages": []}, user, metadata, model,
                ))
                (server,) = transport.start_options["mcp_servers"]
                self.assertEqual(server["name"], "open-webui")
                parsed = urlsplit(server["path"])
                query_params = parse_qs(parsed.query)
                self.assertEqual((parsed.path, set(query_params)), ("/api/v1/mcp", {"turn"}))
                self.assertTrue(query_params["turn"][0])
                expected_urls = [fake_tunnel.url + server["path"]] if expects_url else []
                self.assertEqual(_strings_matching(transport.sent, fake_tunnel.url), expected_urls)
                status_code, payload = _mcp_rpc(service, user_id, parsed.path, "tools/list", query=parsed.query)
                self.assertEqual((status_code, payload["error"]["code"]), (200, -32001))

        self.assertEqual(turn_answers[0][0], 200)
        self.assertIn("openapi_ping", {t["name"] for t in turn_answers[0][2]["result"]["tools"]})
        self.assertEqual(plain_answers[0][0], 200)
        self.assertNotIn("openapi_ping", {t["name"] for t in plain_answers[0][2]["result"]["tools"]})
        get_tools_mock.assert_awaited_once()
        self.assertEqual(get_tools_mock.await_args.args[1], ["server:openapi-1"])

    def test_path_matching_boundaries_reach_no_other_route(self):
        service = self.start_service()
        service.enable_tunnel_connection()
        user_id = service.account()
        auth = service["utils.auth"]
        settings = run(
            service["models.config"].Config.get_many(
                "auth.api_key.endpoint_restrictions", "auth.api_key.allowed_endpoints"
            )
        )

        for allowed in ("/api/v1/mcp", "/api/v1/mcp/connector-1"):
            auth.check_api_key_endpoint(SimpleNamespace(scope={"path": allowed}), settings)
        for refused in ("/api/v1/mcp2", "/api/v1/mcp-other", "//api/v1/mcp", "/api/v1/files/", "/api/v1/MCP"):
            with self.subTest(path=refused), self.assertRaises(HTTPException) as raised:
                auth.check_api_key_endpoint(SimpleNamespace(scope={"path": refused}), settings)
            self.assertEqual(raised.exception.status_code, 403)

        service.file_records.get_file_list.reset_mock()
        status_code, _headers, payload = service.tunnel_request(user_id, "GET", "/api/v1/files/")
        self.assertEqual((status_code, payload), (403, {"detail": service["constants"].ERROR_MESSAGES.ACCESS_PROHIBITED}))

        # Trailing-slash /api/v1/mcp/ matches neither /api/v1/mcp nor
        # /api/v1/mcp/{server_id}, so the root SPAStaticFiles mount catches it
        # before redirect_slashes runs and rejects POST with 405 (Allow: GET, HEAD).
        status_code, headers, payload = service.tunnel_request(
            user_id, "POST", "/api/v1/mcp/",
            body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        self.assertEqual((status_code, payload), (405, {"detail": "Method Not Allowed"}))
        self.assertEqual(headers.get("allow"), "GET, HEAD")
        self.assertNotIn("location", headers)

        # Single-segment ".." stays inside the MCP router and reaches no other route.
        status_code, payload = _mcp_rpc(service, user_id, "/api/v1/mcp/..", "tools/list")
        self.assertEqual((status_code, payload["error"]["code"]), (200, -32001))

        # Unmatched paths fall through to the root SPAStaticFiles mount: GET returns
        # 404 without index.html, and POST returns 405 from StaticFiles.
        for method, path, expected_status in (
            ("POST", "/api/v1/mcp/a/b", 405),
            ("GET", "/api/v1/mcp/", 404),
            ("GET", "/api/v1/mcp2", 404),
            ("GET", "//api/v1/mcp", 404),
            ("GET", "//api/v1/files/", 404),
            ("GET", "/api/v1/mcp/../files/", 404),
            ("GET", "/api/v1/mcp/%2e%2e/files/", 404),
            ("GET", "/api/v1/mcp/..%2ffiles%2f", 404),
        ):
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(service.tunnel_request(user_id, method, path)[0], expected_status)
        service.file_records.get_file_list.assert_not_awaited()

    def test_non_get_current_user_routes_ignore_tunnel_and_optional_auth_is_restricted(self):
        service = self.start_service()
        service.enable_tunnel_connection()
        run(service["models.config"].Config.upsert(ALL_FEATURE_SWITCHES))
        auth = service["utils.auth"]
        chats = service["routers.chats"]
        admin_id = service.account(role="admin")

        seen_paths: set[str] = set()
        observed: dict[str, set[str]] = {}
        optional_auth: dict[str, set[str]] = {}
        for route in _iter_http_routes(service.app):
            seen_paths.add(route.path)
            dependant = getattr(route, "dependant", None)
            if route.path.startswith(("/api/v1/auths", "/oauth/")) or _depends_on(
                dependant, auth.get_current_user
            ):
                continue
            if _depends_on(dependant, chats.get_optional_verified_user):
                optional_auth.setdefault(route.path, set()).update(route.methods or ())
                continue
            observed.setdefault(route.path, set()).update(route.methods or ())

        self.assertTrue({"/api/v1/files/", "/api/v1/mcp", "/api/models", "/api/chat/completions", "/api/config"} <= seen_paths)
        self.assertEqual(
            {path: frozenset(methods) for path, methods in optional_auth.items()},
            OPTIONAL_GET_CURRENT_USER_ROUTES,
        )
        self.assertEqual({path: frozenset(methods) for path, methods in observed.items()}, NON_GET_CURRENT_USER_ROUTES)
        self.assertEqual(
            {route.path or "/" for route in service.app.routes if isinstance(route, starlette.routing.Mount)},
            APP_MOUNTS,
        )
        self.assertTrue(all(
            _depends_on(getattr(route, "dependant", None), auth.get_current_user)
            for route in service["routers.runtimes"].router.routes
            if isinstance(route, starlette.routing.Route)
        ))

        # GET /api/v1/chats/share/{share_id} depends on get_optional_verified_user,
        # which calls get_current_user and maps its 403 under the active endpoint
        # restriction to an unauthenticated 401.
        service.shared_chats.get_by_id = mock.AsyncMock(
            return_value=SimpleNamespace(id="share-1", chat_id="chat-1", user_id=admin_id, chat={"share_mode": "view"})
        )
        service.access_grants.has_anyone_access = mock.AsyncMock(return_value=False)
        tunnel_status, _headers, tunnel_body = service.tunnel_request(admin_id, "GET", "/api/v1/chats/share/share-1")
        anon_status, anon_body = run(local_rt.asgi_request(service.app, "GET", "/api/v1/chats/share/share-1"))
        self.assertEqual(tunnel_status, 401)
        self.assertEqual((tunnel_status, tunnel_body), (anon_status, anon_body))

        # Disable endpoint restrictions before probing routes that do not call
        # get_current_user, so each check proves the route ignores tunnel identity
        # independently of the endpoint restriction.
        run(service["models.config"].Config.upsert({"auth.api_key.endpoint_restrictions": False}))

        # GET /api/config answers with the unauthenticated config over the tunnel.
        tunnel_status, _headers, tunnel_config = service.tunnel_request(admin_id, "GET", "/api/config")
        anon_status, anon_config = run(local_rt.asgi_request(service.app, "GET", "/api/config"))
        self.assertEqual((tunnel_status, tunnel_config), (200, anon_config))
        self.assertEqual(anon_status, 200)
        self.assertNotIn("user_count", tunnel_config)
        self.assertNotIn("permissions", tunnel_config)
        browser_status, browser_config = run(
            local_rt.asgi_request(service.app, "GET", "/api/config", headers=_browser_headers(service.sign_in(admin_id)["token"]))
        )
        self.assertEqual(browser_status, 200)
        self.assertIn("user_count", browser_config)
        self.assertIn("permissions", browser_config)

        # Every one of the six mounted-router routes outside get_current_user
        # answers identically over the tunnel and without signing in, even for an
        # admin user and with endpoint restrictions disabled.
        with (
            mock.patch.object(
                service["routers.channels"], "Channels",
                SimpleNamespace(get_webhook_by_id_and_token=mock.AsyncMock(return_value=None)),
            ),
            mock.patch.object(
                service["routers.automations"], "Automations",
                SimpleNamespace(get_by_id=mock.AsyncMock(return_value=SimpleNamespace(
                    user_id=admin_id, data={"triggers": [{"type": "webhook", "token": "fixture-hook-secret"}]},
                ))),
            ),
            mock.patch.object(
                service["routers.calendar"], "Calendars",
                SimpleNamespace(get_calendar_by_id=mock.AsyncMock(return_value=SimpleNamespace(
                    user_id=admin_id, data={"publish": {"token": "fixture-cal-secret"}},
                ))),
            ),
        ):
            for method, path, body, expected_status in (
                ("GET", "/ollama/", None, 200),
                ("GET", "/api/v1/artifacts/view/bogus/index.html", None, 401),
                ("GET", "/api/v1/machines/m_11111111/browser/view/s1/bogus/index.html", None, 401),
                ("POST", "/api/v1/channels/webhooks/wh-1/bogus", {"content": "fixture"}, 401),
                ("POST", "/api/v1/automations/hooks/auto-1/bogus", None, 404),
                ("GET", "/api/v1/calendars/cal-1/publish/bogus.ics", None, 404),
            ):
                with self.subTest(route=f"{method} {path}"):
                    tunnel_status, _headers, tunnel_body = service.tunnel_request(admin_id, method, path, body=body)
                    anon_status, anon_body = run(local_rt.asgi_request(service.app, method, path, body=body))
                    self.assertEqual(tunnel_status, expected_status)
                    self.assertEqual((tunnel_status, tunnel_body), (anon_status, anon_body))

        # When SCIM is enabled, its /Users* and /Groups* routes require the SCIM
        # bearer token and ignore the tunnel; its three discovery routes serve
        # static metadata without authentication.
        scim = service["routers.scim"]
        scim_unauthenticated: dict[str, set[str]] = {}
        for route in scim.router.routes:
            if isinstance(route, starlette.routing.Route) and not _depends_on(
                getattr(route, "dependant", None), scim.get_scim_auth
            ):
                scim_unauthenticated.setdefault(route.path, set()).update(route.methods or ())
        self.assertEqual(
            {path: frozenset(methods) for path, methods in scim_unauthenticated.items()},
            {
                "/ServiceProviderConfig": frozenset({"GET"}),
                "/ResourceTypes": frozenset({"GET"}),
                "/Schemas": frozenset({"GET"}),
            },
        )
        service.app.state.ENABLE_SCIM = True
        service.app.state.SCIM_TOKEN = "fixture-scim-token"
        service.mount_router(scim.router, "/api/v1/scim/v2")
        tunnel_status, _headers, tunnel_body = service.tunnel_request(admin_id, "GET", "/api/v1/scim/v2/Users")
        anon_status, anon_body = run(local_rt.asgi_request(service.app, "GET", "/api/v1/scim/v2/Users"))
        self.assertEqual((tunnel_status, tunnel_body), (401, anon_body))
        self.assertEqual(anon_status, 401)


if __name__ == "__main__":
    unittest.main()
