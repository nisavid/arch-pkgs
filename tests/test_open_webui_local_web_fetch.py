"""Packaged web-fetch and redirect pins against Open WebUI 0.14.3 checks."""

import ast
import asyncio
import contextlib
import hashlib
import importlib
import ipaddress
import os
import socket
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import open_webui_local_machines_runtime as local_rt
from tests.open_webui_household_source_fixture import (
    FIXTURE_ROOT,
    materialize_exact_open_webui_source,
)
from tests.open_webui_local_machines_runtime import (
    _Finder,
    _install_http_stubs,
    add_local_machines_fixture,
)
from tests.open_webui_rag_gate_runtime import PACKAGE_DIR
from tests.open_webui_tunnel_endpoints_runtime import add_tunnel_endpoints_fixture
from tests.test_open_webui_package import environment_assignments

# Unpatched backend/open_webui/retrieval/web/utils.py from upstream's v0.14.3 tag.
WEB_UTILS_FIXTURE = FIXTURE_ROOT / "open-webui-0.14.3-pristine-web-utils.py"
WEB_UTILS_FIXTURE_SHA256 = "8e5e0436f0a61bc580b5e5d2b57318528848c9dab0c13cdaedd596e63c58946a"
STUBBED_PACKAGES = local_rt.STUBBED_PACKAGES | {"validators"}
REAL_MODULES = (
    "open_webui.env",
    "open_webui.constants",
    "open_webui.utils.misc",
    "open_webui.retrieval.web.utils",
)
NON_PUBLIC_ADDRESSES = (
    ("ipv4-loopback", "127.0.0.1"),
    ("ipv4-resolved-stub", "127.0.0.53"),
    ("ipv6-loopback", "::1"),
    ("tailscale-ipv4", "100.64.0.1"),
    ("tailscale-service", "100.100.100.100"),
    ("tailscale-ipv4-top", "100.127.255.254"),
    ("tailscale-ipv6", "fd7a:115c:a1e0::1"),
    ("tailscale-ipv6-subnet", "fd7a:115c:a1e0:1::42"),
    ("ipv4-mapped-tailscale", "::ffff:100.64.0.1"),
    ("nat64-tailscale", "64:ff9b::100.64.0.1"),
)
PUBLIC_ADDRESSES = (
    ("public-ipv4", "93.184.216.34"),
    ("public-ipv6", "2606:2800:220:1:248:1893:25c8:1946"),
)


def add_web_utils_fixture(source_root: Path) -> None:
    """Add the web-utils fixture file to a materialized 0.14.3 source tree."""

    content = WEB_UTILS_FIXTURE.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest != WEB_UTILS_FIXTURE_SHA256:
        raise RuntimeError(f"Open WebUI web-utils fixture digest mismatch: {digest}")
    target = source_root / "backend/open_webui/retrieval/web/utils.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def _single_name_assignments(tree: ast.Module, name: str) -> list[ast.Assign]:
    return [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == name
    ]


def evaluate_upstream_local_web_fetch(
    config_path: Path, environment: dict[str, str]
) -> tuple[bool, bool]:
    """Execute upstream config.py's exact ENABLE_LOCAL_WEB_FETCH assignments under `environment`."""

    tree = ast.parse(config_path.read_text(encoding="utf-8"), filename=str(config_path))
    primary = _single_name_assignments(tree, "ENABLE_LOCAL_WEB_FETCH")
    alias = _single_name_assignments(tree, "ENABLE_RAG_LOCAL_WEB_FETCH")
    if len(primary) != 1 or len(alias) != 1:
        raise AssertionError("unexpected ENABLE_LOCAL_WEB_FETCH definitions in config.py")

    namespace: dict[str, object] = {"os": os}
    with mock.patch.dict(os.environ, environment, clear=True):
        exec(
            compile(
                ast.Module(body=[primary[0], alias[0]], type_ignores=[]),
                str(config_path),
                "exec",
            ),
            namespace,
        )
    return (
        bool(namespace["ENABLE_LOCAL_WEB_FETCH"]),
        bool(namespace["ENABLE_RAG_LOCAL_WEB_FETCH"]),
    )


class _StubTCPConnector:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.resolved_hosts: list[dict[str, str]] = []

    async def _resolve_host(self, host, port, traces=None):
        return list(self.resolved_hosts)


class _StubValidationError(Exception):
    pass


def _stub_validators_url(value: str, simple_host: bool = False):
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return _StubValidationError(value)
    try:
        ipaddress.ip_address(parsed.hostname)
        return True
    except ValueError:
        pass
    if not simple_host and "." not in parsed.hostname:
        return _StubValidationError(value)
    return True


def _fake_addrinfo(*addresses: str):
    def _getaddrinfo(_host, port, *_args, **_kwargs):
        results = []
        for address in addresses:
            parsed = ipaddress.ip_address(address)
            if isinstance(parsed, ipaddress.IPv4Address):
                results.append(
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))
                )
            else:
                results.append(
                    (
                        socket.AF_INET6,
                        socket.SOCK_STREAM,
                        6,
                        "",
                        (address, port or 0, 0, 0),
                    )
                )
        return results

    return _getaddrinfo


@contextlib.contextmanager
def load_web_utils(backend: Path, environment: dict[str, str]):
    """Import upstream open_webui.env, constants, utils.misc, and retrieval.web.utils."""

    enable_local, enable_rag_local = evaluate_upstream_local_web_fetch(
        backend / "open_webui" / "config.py", environment
    )
    finder = _Finder(backend, STUBBED_PACKAGES, REAL_MODULES)
    saved = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name.partition(".")[0] in STUBBED_PACKAGES
    }
    sys.meta_path.insert(0, finder)
    writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        _install_http_stubs()
        importlib.import_module("aiohttp").TCPConnector = _StubTCPConnector
        validators = importlib.import_module("validators")
        validators.ValidationError = _StubValidationError
        validators.url = _stub_validators_url

        with mock.patch.dict(os.environ, environment, clear=True):
            env_module = importlib.import_module("open_webui.env")
            config_module = importlib.import_module("open_webui.config")
            config_module.DEFAULT_CONFIG = {}
            config_module.ENABLE_LOCAL_WEB_FETCH = enable_local
            config_module.ENABLE_RAG_LOCAL_WEB_FETCH = enable_rag_local
            config_module.MICROSOFT_WEB_IQ_API_BASE_URL = ""
            config_module.WEB_FETCH_FILTER_LIST = []
            constants_module = importlib.import_module("open_webui.constants")
            web_utils = importlib.import_module("open_webui.retrieval.web.utils")
            yield env_module, constants_module, web_utils
    finally:
        sys.dont_write_bytecode = writes_bytecode
        sys.meta_path.remove(finder)
        for name in list(sys.modules):
            if name.partition(".")[0] in STUBBED_PACKAGES:
                del sys.modules[name]
        sys.modules.update(saved)


class LocalWebFetchPinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary, cls.source_root = materialize_exact_open_webui_source("0.14.3")
        cls.addClassCleanup(cls.temporary.cleanup)
        add_local_machines_fixture(cls.source_root)
        add_tunnel_endpoints_fixture(cls.source_root)
        add_web_utils_fixture(cls.source_root)
        cls.backend = cls.source_root / "backend"
        cls.config_path = cls.backend / "open_webui" / "config.py"

    def runtime_env(
        self,
        directory: str,
        *,
        inherited: dict[str, str] | None = None,
        omit: str | None = None,
        **overrides: str,
    ) -> dict[str, str]:
        packaged = environment_assignments(
            (PACKAGE_DIR / "open-webui.env").read_text(encoding="utf-8")
        )
        if omit is not None:
            del packaged[omit]
        return {
            **(inherited or {}),
            **packaged,
            "FROM_INIT_PY": "false",
            "WEBUI_SECRET_KEY": "fixture-secret",
            "DATA_DIR": directory,
            "STATIC_DIR": directory,
            "FRONTEND_BUILD_DIR": directory,
            "DATABASE_URL": f"sqlite:///{directory}/webui.db",
            **overrides,
        }

    def test_upstream_config_reads_local_web_fetch_from_environment_only(self):
        packaged = environment_assignments(
            (PACKAGE_DIR / "open-webui.env").read_text(encoding="utf-8")
        )

        self.assertEqual(
            evaluate_upstream_local_web_fetch(self.config_path, packaged),
            (False, False),
        )
        # The explicit pin in open-webui.env overrides the legacy variable.
        self.assertEqual(
            evaluate_upstream_local_web_fetch(
                self.config_path, {**packaged, "ENABLE_RAG_LOCAL_WEB_FETCH": "true"}
            ),
            (False, False),
        )
        # Control: removing the pin lets the legacy variable turn local web fetch on.
        without_pin = {
            k: v for k, v in packaged.items() if k != "ENABLE_LOCAL_WEB_FETCH"
        }
        self.assertEqual(
            evaluate_upstream_local_web_fetch(
                self.config_path,
                {**without_pin, "ENABLE_RAG_LOCAL_WEB_FETCH": "true"},
            ),
            (True, True),
        )

        # Neither name is registered in DEFAULT_CONFIG, so persistent database
        # settings cannot override the environment value.
        config_text = self.config_path.read_text(encoding="utf-8")
        tree = ast.parse(config_text, filename=str(self.config_path))
        defaults = _single_name_assignments(tree, "DEFAULT_CONFIG")
        self.assertEqual(len(defaults), 1)
        default_dict = defaults[0].value
        self.assertIsInstance(default_dict, ast.Dict)
        assert isinstance(default_dict, ast.Dict)
        for key_node, value_node in zip(default_dict.keys, default_dict.values):
            if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                self.assertNotIn("local_web_fetch", key_node.value.lower())
            if isinstance(value_node, ast.Name):
                self.assertNotIn(
                    value_node.id,
                    {"ENABLE_LOCAL_WEB_FETCH", "ENABLE_RAG_LOCAL_WEB_FETCH"},
                )

        # config.py never names AIOHTTP_CLIENT_ALLOW_REDIRECTS, so no persistent
        # setting there can override it either.
        self.assertNotIn("AIOHTTP_CLIENT_ALLOW_REDIRECTS", config_text)

    def test_pinned_setting_refuses_loopback_and_tailnet_addresses(self):
        with tempfile.TemporaryDirectory() as directory:
            inherited = {
                "ENABLE_LOCAL_WEB_FETCH": "true",
                "ENABLE_RAG_LOCAL_WEB_FETCH": "true",
            }
            with load_web_utils(
                self.backend, self.runtime_env(directory, inherited=inherited)
            ) as (_env, constants, web_utils):
                self.assertFalse(web_utils.ENABLE_LOCAL_WEB_FETCH)
                for label, address in NON_PUBLIC_ADDRESSES:
                    with self.subTest(address=label):
                        url = (
                            f"http://[{address}]/"
                            if ":" in address
                            else f"http://{address}/"
                        )
                        with mock.patch.object(
                            socket, "getaddrinfo", _fake_addrinfo(address)
                        ):
                            with self.assertRaises(ValueError) as literal_error:
                                web_utils.validate_url(url)
                            self.assertEqual(
                                str(literal_error.exception),
                                str(constants.ERROR_MESSAGES.INVALID_URL),
                            )
                            with self.assertRaises(ValueError) as host_error:
                                web_utils.validate_url("http://peer.tailnet.invalid/")
                            self.assertEqual(
                                str(host_error.exception),
                                str(constants.ERROR_MESSAGES.INVALID_URL),
                            )

                for label, address in PUBLIC_ADDRESSES:
                    with self.subTest(public=label):
                        with mock.patch.object(
                            socket, "getaddrinfo", _fake_addrinfo(address)
                        ):
                            self.assertTrue(
                                web_utils.validate_url("https://public.example.invalid/")
                            )

            # Control: with the setting turned on, upstream accepts the same addresses.
            with load_web_utils(
                self.backend,
                self.runtime_env(directory, ENABLE_LOCAL_WEB_FETCH="true"),
            ) as (_env, _constants, web_utils):
                self.assertTrue(web_utils.ENABLE_LOCAL_WEB_FETCH)
                for label, address in NON_PUBLIC_ADDRESSES:
                    with self.subTest(enabled=label):
                        with mock.patch.object(
                            socket, "getaddrinfo", _fake_addrinfo(address)
                        ):
                            self.assertTrue(
                                web_utils.validate_url("http://peer.tailnet.invalid/")
                            )

    def test_connect_time_guards_refuse_loopback_and_tailnet_addresses(self):
        with tempfile.TemporaryDirectory() as directory:
            inherited = {
                "ENABLE_LOCAL_WEB_FETCH": "true",
                "ENABLE_RAG_LOCAL_WEB_FETCH": "true",
            }
            with load_web_utils(
                self.backend, self.runtime_env(directory, inherited=inherited)
            ) as (_env, constants, web_utils):
                connector = web_utils._SSRFSafeConnector()
                for label, address in NON_PUBLIC_ADDRESSES:
                    with self.subTest(connector=label):
                        connector.resolved_hosts = [{"host": address}]
                        with self.assertRaises(ValueError) as raised:
                            asyncio.run(connector._resolve_host("peer.example.invalid", 80))
                        self.assertEqual(
                            str(raised.exception), str(constants.ERROR_MESSAGES.INVALID_URL)
                        )

                connector.resolved_hosts = [{"host": PUBLIC_ADDRESSES[0][1]}]
                self.assertEqual(
                    asyncio.run(connector._resolve_host("public.example.invalid", 80)),
                    [{"host": PUBLIC_ADDRESSES[0][1]}],
                )

                with mock.patch.object(
                    web_utils.aiohttp, "ClientSession"
                ) as client_session:
                    web_utils.get_ssrf_safe_session()
                client_session.assert_called_once()
                self.assertIsInstance(
                    client_session.call_args.kwargs.get("connector"),
                    web_utils._SSRFSafeConnector,
                )

                # requests / urllib3 connect-time hook rejects the address before opening a socket.
                session = web_utils.get_ssrf_safe_requests_session()
                for scheme, pool_cls in (
                    ("http", web_utils._SafeHTTPPool),
                    ("https", web_utils._SafeHTTPSPool),
                ):
                    adapter = session.get_adapter(f"{scheme}://public.example.invalid")
                    self.assertIsInstance(adapter, web_utils._SSRFSafeAdapter)
                    self.assertIs(adapter.poolmanager.pool_classes_by_scheme[scheme], pool_cls)
                    self.assertIs(
                        pool_cls.ConnectionCls._new_conn, web_utils._ssrf_safe_new_conn
                    )

                for label, address in NON_PUBLIC_ADDRESSES:
                    with self.subTest(urllib3=label):
                        conn = SimpleNamespace(
                            host="peer.example.invalid",
                            port=443,
                            timeout=5,
                            source_address=None,
                            socket_options=(),
                        )
                        with (
                            mock.patch.object(
                                socket, "getaddrinfo", _fake_addrinfo(address)
                            ),
                            mock.patch.object(
                                socket,
                                "socket",
                                side_effect=AssertionError("unexpected socket"),
                            ),
                            self.assertRaises(ValueError) as raised,
                        ):
                            web_utils._ssrf_safe_new_conn(conn)
                        self.assertEqual(
                            str(raised.exception), str(constants.ERROR_MESSAGES.INVALID_URL)
                        )

    def test_pinned_redirects_setting_disables_redirects_in_web_loader(self):
        class _FakeSyncResponse:
            apparent_encoding = "utf-8"
            encoding = "utf-8"
            text = "<html><body>ok</body></html>"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class _FakeAsyncResponse:
            def __init__(self):
                self.headers = SimpleNamespace(getall=lambda _name, default: default)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def text(self) -> str:
                return "<html></html>"

        start_url = "https://public.example.invalid/start"
        with tempfile.TemporaryDirectory() as directory:
            # An inherited true value is overridden by open-webui.env's pin so
            # the upstream web loader keeps redirects off.
            inherited = {"AIOHTTP_CLIENT_ALLOW_REDIRECTS": "true"}
            with load_web_utils(
                self.backend, self.runtime_env(directory, inherited=inherited)
            ) as (env_module, _constants, web_utils):
                self.assertIs(env_module.AIOHTTP_CLIENT_ALLOW_REDIRECTS, False)
                self.assertIs(web_utils.AIOHTTP_CLIENT_ALLOW_REDIRECTS, False)

                loader = web_utils.SafeWebBaseLoader([start_url])
                self.assertIs(loader.requests_kwargs["allow_redirects"], False)

                sync_calls: list[dict[str, object]] = []

                def _fake_sync_get(url: str, **kwargs):
                    sync_calls.append({"url": url, **kwargs})
                    return _FakeSyncResponse()

                def _fake_soup(*_args, **_kwargs):
                    return SimpleNamespace(
                        find_all=lambda *_a, **_k: [],
                        find=lambda *_a, **_k: None,
                        get_text=lambda *_a, **_k: "ok",
                    )

                with (
                    mock.patch.object(loader.session, "get", side_effect=_fake_sync_get),
                    mock.patch.object(
                        importlib.import_module("bs4"), "BeautifulSoup", _fake_soup
                    ),
                ):
                    list(loader.lazy_load())

                self.assertEqual(
                    [call.get("allow_redirects") for call in sync_calls],
                    [False],
                )

                async_calls: list[dict[str, object]] = []
                connectors: list[object] = []

                class _FakeAsyncSession:
                    def __init__(self, *, connector=None, **_kwargs):
                        connectors.append(connector)

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *_args):
                        return False

                    def get(self, url: str, **kwargs):
                        async_calls.append({"url": url, **kwargs})
                        return _FakeAsyncResponse()

                with mock.patch.object(
                    web_utils.aiohttp, "ClientSession", _FakeAsyncSession
                ):
                    asyncio.run(loader._fetch(start_url))

                self.assertEqual(
                    [call.get("allow_redirects") for call in async_calls],
                    [False],
                )

                self.assertEqual(len(connectors), 1)
                self.assertIsInstance(connectors[0], web_utils._SSRFSafeConnector)

            # Control: without the pin, the inherited value turns redirects on.
            with load_web_utils(
                self.backend,
                self.runtime_env(
                    directory,
                    inherited=inherited,
                    omit="AIOHTTP_CLIENT_ALLOW_REDIRECTS",
                ),
            ) as (env_module, _constants, web_utils):
                self.assertIs(env_module.AIOHTTP_CLIENT_ALLOW_REDIRECTS, True)
                self.assertIs(web_utils.AIOHTTP_CLIENT_ALLOW_REDIRECTS, True)


if __name__ == "__main__":
    unittest.main()
