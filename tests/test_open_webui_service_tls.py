"""Package TLS policy and real client/server authentication regressions.

The Qdrant wrapper handshake cases require the package's qdrant-client. The
cross-client handshake cases also require redis, python-socketio, and
starsessions. No running services or real credentials are used: disposable
listeners receive a synthetic canary only.
"""

import asyncio
import contextlib
import importlib.util
import json
import os
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages/open-webui"
SPEC = importlib.util.spec_from_file_location("open_webui_service_tls", PACKAGE / "open-webui-service-tls.py")
TLS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TLS)
CANARY = "synthetic-service-credential-canary"


def certificate(root, name, san="IP:127.0.0.1", *, expired=False):
    cert, key = root / f"{name}.pem", root / f"{name}.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", f"/CN=disposable-{name}", "-addext", f"subjectAltName={san}",
         "-keyout", str(key), "-out", str(cert)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if expired:
        # Recent OpenSSL rejects negative -days. Sign with explicit past dates
        # so expiration remains an actual handshake failure on every version.
        with tempfile.TemporaryDirectory(dir=root) as authority:
            authority = Path(authority)
            (authority / "index").touch()
            (authority / "serial").write_text("01\n")
            (authority / "ca.cnf").write_text(
                "[ca]\ndefault_ca = test_ca\n[test_ca]\n"
                "database = index\nserial = serial\nnew_certs_dir = .\n"
                "default_md = sha256\npolicy = test_policy\n"
                "[test_policy]\ncommonName = supplied\n"
                "[test_extensions]\nbasicConstraints = critical,CA:true\n"
                f"subjectAltName = {san}\n"
            )
            subprocess.run([
                "openssl", "x509", "-x509toreq", "-in", str(cert),
                "-signkey", str(key), "-out", str(authority / "request.pem"),
            ], check=True, capture_output=True)
            subprocess.run([
                "openssl", "ca", "-batch", "-selfsign", "-config", "ca.cnf",
                "-cert", str(cert), "-keyfile", str(key), "-in", "request.pem",
                "-startdate", "20000101000000Z", "-enddate", "20000102000000Z",
                "-extensions", "test_extensions", "-out", "expired.pem",
            ], cwd=authority, check=True, capture_output=True)
            cert.write_bytes((authority / "expired.pem").read_bytes())
    return cert, key


def ca_directory(root, name, cert_path):
    directory = root / f"{name}-ca-dir"
    directory.mkdir()
    shutil.copy2(cert_path, directory / cert_path.name)
    subprocess.run(
        ["openssl", "rehash", str(directory)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return directory


def server_context(pair):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(*map(str, pair))
    return context


class Listener(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, tls_context, protocol):
        self.tls_context = tls_context
        self.protocol = protocol
        self.received = []
        self.failures = 0
        self._connections_lock = threading.Lock()
        self._connections = set()
        super().__init__(("127.0.0.1", 0), Handler)

    def register_connection(self, connection):
        with self._connections_lock:
            self._connections.add(connection)

    def unregister_connection(self, connection):
        with self._connections_lock:
            self._connections.discard(connection)

    def drop_connections(self):
        with self._connections_lock:
            connections = list(self._connections)
        for connection in connections:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                connection.close()


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        connection = self.request
        connection.settimeout(2)
        self.server.register_connection(connection)
        try:
            if self.server.tls_context is None:
                self.server.received.append(connection.recv(65536))
                return
            wrapped = self.server.tls_context.wrap_socket(connection, server_side=True)
            self.server.unregister_connection(connection)
            connection = wrapped
            self.server.register_connection(connection)
            stream = connection.makefile("rb")
            if self.server.protocol == "http":
                data = b""
                while not data.endswith(b"\r\n\r\n"):
                    line = stream.readline()
                    if not line:
                        return
                    data += line
                self.server.received.append(data)
                body = json.dumps({"result": {"collections": []}, "status": "ok", "time": 0}).encode()
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                return
            while line := stream.readline():
                if not line.startswith(b"*"):
                    return
                command = []
                for _ in range(int(line[1:])):
                    length = int(stream.readline()[1:])
                    command.append(stream.read(length))
                    stream.read(2)
                self.server.received.append(b" ".join(command))
                verb = command[0].upper()
                if verb == b"HELLO":
                    reply = b"%2\r\n+server\r\n+redis\r\n+proto\r\n:3\r\n"
                elif verb == b"PING":
                    reply = b"+PONG\r\n"
                elif verb == b"GET":
                    reply = b"$-1\r\n"
                elif verb == b"PUBLISH":
                    reply = b":1\r\n"
                else:
                    reply = b"+OK\r\n"
                connection.sendall(reply)
        except (ssl.SSLError, OSError, ValueError):
            self.server.failures += 1
        finally:
            self.server.unregister_connection(connection)
            connection.close()


@contextlib.contextmanager
def listening(tls_context, protocol):
    server = Listener(tls_context, protocol)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@unittest.skipUnless(shutil.which("openssl"), "openssl is required to generate disposable certificates")
class TLSFixtures:
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name)
        cls.legitimate = certificate(cls.root, "legitimate")
        cls.impostor = certificate(cls.root, "impostor")
        cls.other = certificate(cls.root, "other")
        cls.wrong_name = certificate(cls.root, "wrong-name", "IP:127.0.0.2")
        cls.expired = certificate(cls.root, "expired", expired=True)
        cls.legitimate_dir = ca_directory(cls.root, "legitimate", cls.legitimate[0])
        cls.impostor_dir = ca_directory(cls.root, "impostor", cls.impostor[0])
        cls.legitimate_pem = cls.legitimate[0].read_text()
        cls.legitimate_der = ssl.PEM_cert_to_DER_cert(cls.legitimate_pem)
        (cls.root / "invalid.pem").write_text("not a certificate")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def environment(self, cert=None):
        return {
            "QDRANT_URI": "https://127.0.0.1:6333",
            "QDRANT_CA_CERT": str((cert or self.legitimate)[0]),
            "VALKEY_CA_CERT": str((cert or self.legitimate)[0]),
            "REDIS_URL": f"rediss://open-webui:{CANARY}@127.0.0.1:6379/0",
        }


class PolicyTests(TLSFixtures, unittest.TestCase):
    def test_all_redis_consumers_receive_required_verification(self):
        with mock.patch.dict(os.environ, self.environment(), clear=True):
            TLS.configure_environment()
            self.assertEqual(os.environ["REDIS_URL"], os.environ["WEBSOCKET_REDIS_URL"])
            query = parse_qs(urlsplit(os.environ["REDIS_URL"]).query)
            self.assertEqual(query, {"ssl_cert_reqs": ["required"], "ssl_check_hostname": ["true"], "ssl_ca_certs": [str(self.legitimate[0])]})

    def test_qdrant_uri_may_end_with_the_root_slash(self):
        uri = "https://127.0.0.1:6333/"
        with mock.patch.dict(os.environ, self.environment() | {"QDRANT_URI": uri}, clear=True):
            TLS.configure_environment()
            self.assertEqual(TLS.qdrant_client_options(uri)["url"], uri)

    def test_invalid_transport_options_fail_without_printing_credentials(self):
        cases = [
            {"QDRANT_URI": ""},
            {"QDRANT_URI": "http://127.0.0.1:6333"},
            {"QDRANT_URI": "https://localhost:6333"},
            {"QDRANT_URI": f"https://{CANARY}@127.0.0.1:6333"},
            {"QDRANT_URI": "https://127.0.0.1:6333/prefix"},
            {"QDRANT_URI": "https://127.0.0.1:6333?foo=bar"},
            {"QDRANT_URI": "https://127.0.0.1:6333#frag"},
            {"REDIS_URL": f"redis://:{CANARY}@127.0.0.1:6379"},
            {"REDIS_URL": f"rediss://:{CANARY}@localhost:6379"},
            {"QDRANT_CA_CERT": str(self.root / "missing")},
            {"QDRANT_CA_CERT": os.path.relpath(self.legitimate[0])},
            {"VALKEY_CA_CERT": str(self.root / "missing")},
            {"VALKEY_CA_CERT": str(self.root / "invalid.pem")},
            {"QDRANT_CA_CERT": str(self.root / "invalid.pem")},
            {"REDIS_CLUSTER": "true"}, {"WEBSOCKET_REDIS_CLUSTER": "true"},
            {"REDIS_SENTINEL_HOSTS": "127.0.0.1"}, {"WEBSOCKET_SENTINEL_HOSTS": "127.0.0.1"},
            {"WEBSOCKET_REDIS_OPTIONS": '{"ssl":false}'}, {"QDRANT_PREFER_GRPC": "true"},
            {"QDRANT_PREFER_GRPC": "TRUE"}, {"QDRANT_PREFER_GRPC": "1"},
        ]
        for query in ("ssl_cert_reqs=none", "ssl_check_hostname=false", "ssl_ca_certs=/tmp/other", "ssl_ca_data=other", "host=other", "ssl_cert_reqs=required&ssl_cert_reqs=none", "ssl_exclude_verify_flags=32"):
            cases.append({"REDIS_URL": self.environment()["REDIS_URL"] + "?" + query})
        for override in cases:
            with self.subTest(override=list(override)), mock.patch.dict(os.environ, self.environment() | override, clear=True):
                with self.assertRaises(TLS.ServiceTLSConfigurationError) as raised:
                    TLS.configure_environment()
                self.assertNotIn(CANARY, str(raised.exception))

    def test_qdrant_has_an_explicit_verifying_context_and_no_proxy_or_redirects(self):
        with mock.patch.dict(
            os.environ,
            self.environment() | {"SSL_CERT_FILE": str(self.impostor[0]), "SSL_CERT_DIR": str(self.impostor_dir)},
            clear=True,
        ):
            options = TLS.qdrant_client_options(os.environ["QDRANT_URI"])
        self.assertIs(options["verify"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(options["verify"].check_hostname)
        self.assertEqual(options["verify"].cert_store_stats()["x509"], 1)
        self.assertFalse(options["trust_env"])
        self.assertFalse(options["follow_redirects"])
        self.assertTrue(options["https"])
        self.assertFalse(options["prefer_grpc"])
        self.assertFalse(options["check_compatibility"])

    def test_startup_failure_precedes_application_import(self):
        wrapper = (PACKAGE / "open-webui-wrapper").read_text()
        self.assertLess(wrapper.index("configure_or_exit();"), wrapper.index("from open_webui import app"))
        result = subprocess.run(
            [sys.executable, "-c", "import importlib.util; s=importlib.util.spec_from_file_location('tls', " + repr(str(PACKAGE / "open-webui-service-tls.py")) + "); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); m.configure_or_exit(); raise AssertionError('application imported')"],
            env=self.environment() | {"REDIS_URL": f"redis://:{CANARY}@127.0.0.1:6379"}, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 78)
        self.assertNotIn(CANARY, result.stderr)
        self.assertNotIn("application imported", result.stderr)

    def test_both_actual_qdrant_constructors_use_policy(self):
        import hashlib
        import types

        fixture = ROOT / "tools/fixtures/open-webui-household"
        pristine = {
            "qdrant": (
                fixture / "open-webui-0.14.3-pristine-qdrant.py",
                "6470623f4c439b9ade1885f3a889b2bf88855ea4194317c9e14aea73d1b056d5",
            ),
            "qdrant_multitenancy": (
                fixture / "open-webui-0.14.3-pristine-qdrant-multitenancy.py",
                "1f69ef41660a10cef723aef37c40df88dbeb0a2d97bd0316af973f48bae2f1ee",
            ),
        }

        def stub(modname, **attrs):
            module = types.ModuleType(modname)
            for key, value in attrs.items():
                setattr(module, key, value)
            return module

        def load_patched(path, modname, capture, *, prefer_grpc=False):
            stubs = {
                "grpc": stub("grpc"),
                "open_webui_service_tls": TLS,
                "open_webui.config": stub(
                    "open_webui.config",
                    QDRANT_URI="https://127.0.0.1:6333",
                    QDRANT_API_KEY=CANARY,
                    QDRANT_PREFER_GRPC=prefer_grpc,
                    QDRANT_COLLECTION_PREFIX="test",
                    QDRANT_ON_DISK=False,
                    QDRANT_GRPC_PORT=6334,
                    QDRANT_TIMEOUT=7,
                    QDRANT_HNSW_M=16,
                ),
                "open_webui.retrieval.vector.main": stub(
                    "open_webui.retrieval.vector.main",
                    GetResult=object,
                    SearchResult=object,
                    VectorDBBase=object,
                    VectorItem=dict,
                ),
                "open_webui.retrieval.vector.utils": stub(
                    "open_webui.retrieval.vector.utils",
                    iter_filter_conditions=lambda *_a, **_kw: [],
                    process_metadata=lambda metadata: metadata,
                ),
                "qdrant_client": stub("qdrant_client", QdrantClient=capture),
                "qdrant_client.http.exceptions": stub(
                    "qdrant_client.http.exceptions", UnexpectedResponse=Exception
                ),
                "qdrant_client.http.models": stub("qdrant_client.http.models", PointStruct=dict),
                "qdrant_client.models": stub("qdrant_client.models", models=object()),
            }
            spec = importlib.util.spec_from_file_location(modname, path)
            module = importlib.util.module_from_spec(spec)
            with mock.patch.dict(sys.modules, stubs):
                spec.loader.exec_module(module)
            return module

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, (source_file, digest) in pristine.items():
                data = source_file.read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
                target = root / f"backend/open_webui/retrieval/vector/dbs/{name}.py"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            subprocess.run(
                ["patch", "--fuzz=0", "-Np1", "-i", str(PACKAGE / "0008-search-without-creating-indexes.patch")],
                cwd=root, check=True, capture_output=True,
            )
            # Confirm the TLS options come from 0009 rather than the pre-patch source.
            for name in pristine:
                capture = mock.Mock()
                module = load_patched(
                    root / f"backend/open_webui/retrieval/vector/dbs/{name}.py",
                    f"open_webui_unpatched_{name}",
                    capture,
                )
                module.QdrantClient()
                unpatched_kwargs = capture.call_args.kwargs
                for key in ("verify", "trust_env", "follow_redirects", "check_compatibility"):
                    self.assertNotIn(key, unpatched_kwargs)
            subprocess.run(
                ["patch", "--fuzz=0", "-Np1", "-i", str(PACKAGE / "0009-authenticate-service-peers.patch")],
                cwd=root, check=True, capture_output=True,
            )
            for name in pristine:
                path = root / f"backend/open_webui/retrieval/vector/dbs/{name}.py"
                capture = mock.Mock()
                with mock.patch.dict(
                    os.environ,
                    self.environment() | {"SSL_CERT_FILE": str(self.impostor[0])},
                    clear=True,
                ):
                    module = load_patched(path, f"open_webui_patched_{name}", capture, prefer_grpc=False)
                    module.QdrantClient()
                    options = capture.call_args.kwargs
                    self.assertEqual(options["url"], "https://127.0.0.1:6333")
                    self.assertTrue(options["https"])
                    self.assertFalse(options["prefer_grpc"])
                    self.assertIs(options["verify"].verify_mode, ssl.CERT_REQUIRED)
                    self.assertTrue(options["verify"].check_hostname)
                    self.assertEqual(options["verify"].cert_store_stats()["x509"], 1)
                    self.assertFalse(options["trust_env"])
                    self.assertFalse(options["follow_redirects"])
                    self.assertFalse(options["check_compatibility"])
                    self.assertEqual(options["api_key"], CANARY)
                    self.assertEqual(options["timeout"], 7)

                    grpc_module = load_patched(
                        path, f"open_webui_patched_grpc_{name}", capture, prefer_grpc=True
                    )
                    with self.assertRaises(TLS.ServiceTLSConfigurationError):
                        grpc_module.QdrantClient()
                self.assertEqual(capture.call_count, 1)


def ca_and_leaf(root, name, san="IP:127.0.0.1"):
    """Create a disposable CA and a server leaf signed by it."""
    ca_cert, ca_key = root / f"{name}-ca.pem", root / f"{name}-ca.key"
    leaf_cert, leaf_key = root / f"{name}-leaf.pem", root / f"{name}-leaf.key"
    leaf_csr = root / f"{name}-leaf.csr"
    ext = root / f"{name}-leaf.ext"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", f"/CN={name}-ca",
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign",
         "-addext", "subjectKeyIdentifier=hash",
         "-addext", "authorityKeyIdentifier=keyid:always,issuer",
         "-keyout", str(ca_key), "-out", str(ca_cert)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
         "-subj", f"/CN={name}-leaf",
         "-keyout", str(leaf_key), "-out", str(leaf_csr)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n"
        f"subjectAltName={san}\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["openssl", "x509", "-req", "-in", str(leaf_csr),
         "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
         "-days", "1", "-extfile", str(ext), "-out", str(leaf_cert)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return ca_cert, (leaf_cert, leaf_key)


class QdrantHTTPListener(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, tls_context, *, redirect_to=None, trap=False):
        self.tls_context = tls_context
        self.redirect_to = redirect_to
        self.trap = trap
        self.connections = 0
        self.received = []
        self.failures = 0
        super().__init__(("127.0.0.1", 0), QdrantHTTPHandler)


class QdrantHTTPHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.server.connections += 1
        connection = self.request
        connection.settimeout(2)
        try:
            if self.server.trap or self.server.tls_context is None:
                data = connection.recv(65536)
                if data:
                    self.server.received.append(data)
                return
            connection = self.server.tls_context.wrap_socket(connection, server_side=True)
            stream = connection.makefile("rb")
            headers = b""
            while not headers.endswith(b"\r\n\r\n"):
                line = stream.readline()
                if not line:
                    return
                headers += line
            content_length = 0
            for header_line in headers.decode("latin1").splitlines()[1:]:
                if header_line.lower().startswith("content-length:"):
                    content_length = int(header_line.split(":", 1)[1].strip())
            body_in = stream.read(content_length) if content_length else b""
            self.server.received.append(headers + body_in)
            if self.server.redirect_to is not None:
                status, location = self.server.redirect_to
                response = (
                    f"HTTP/1.1 {status}\r\nLocation: {location}\r\n"
                    "Content-Length: 0\r\nConnection: close\r\n\r\n"
                ).encode()
                connection.sendall(response)
                return
            request_line = headers.split(b"\r\n", 1)[0].decode("latin1")
            if " /collections/" in request_line and "/exists" in request_line:
                payload = {"result": {"exists": True}, "status": "ok", "time": 0}
            elif " /collections/" in request_line and "/points/count" in request_line:
                payload = {"result": {"count": 0}, "status": "ok", "time": 0}
            elif request_line.startswith("PUT "):
                payload = {"result": {"operation_id": 0, "status": "completed"}, "status": "ok", "time": 0}
            else:
                payload = {"result": {"collections": []}, "status": "ok", "time": 0}
            body = json.dumps(payload).encode()
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Connection: close\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
        except (ssl.SSLError, OSError, ValueError):
            self.server.failures += 1
        finally:
            connection.close()


@contextlib.contextmanager
def qdrant_listener(tls_context, *, redirect_to=None, trap=False):
    server = QdrantHTTPListener(tls_context, redirect_to=redirect_to, trap=trap)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@unittest.skipUnless(importlib.util.find_spec("qdrant_client") is not None, "requires qdrant-client")
class QdrantClientHandshakeTests(TLSFixtures, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ca_cert, cls.ca_leaf = ca_and_leaf(cls.root, "legit-chain", "IP:127.0.0.1")
        cls.other_ca_cert, cls.other_ca_leaf = ca_and_leaf(cls.root, "other-chain", "IP:127.0.0.1")
        cls.other_ca_dir = ca_directory(cls.root, "other-chain", cls.other_ca_cert)
        cls.wrong_ip_ca, cls.wrong_ip_leaf = ca_and_leaf(cls.root, "wrong-ip", "IP:127.0.0.2")
        cls.dns_only_ca, cls.dns_only_leaf = ca_and_leaf(cls.root, "dns-only", "DNS:localhost")
        cls.patched_root = cls.root / "patched-open-webui"
        fixture = ROOT / "tools/fixtures/open-webui-household"
        for name in ("qdrant", "qdrant_multitenancy"):
            target = cls.patched_root / f"backend/open_webui/retrieval/vector/dbs/{name}.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(
                (fixture / f"open-webui-0.14.3-pristine-{name.replace('_', '-')}.py").read_bytes()
            )
        for patch_name in (
            "0008-search-without-creating-indexes.patch",
            "0009-authenticate-service-peers.patch",
        ):
            subprocess.run(
                ["patch", "--fuzz=0", "-Np1", "-i", str(PACKAGE / patch_name)],
                cwd=cls.patched_root, check=True, capture_output=True,
            )

    def make_wrapper(self, name, uri, *, prefer_grpc=False):
        import types

        def stub(modname, **attrs):
            module = types.ModuleType(modname)
            for key, value in attrs.items():
                setattr(module, key, value)
            return module

        stubs = {
            "open_webui_service_tls": TLS,
            "open_webui.config": stub(
                "open_webui.config",
                QDRANT_URI=uri,
                QDRANT_API_KEY=CANARY,
                QDRANT_PREFER_GRPC=prefer_grpc,
                QDRANT_COLLECTION_PREFIX="open-webui-rag-v1",
                QDRANT_ON_DISK=False,
                QDRANT_GRPC_PORT=6334,
                QDRANT_TIMEOUT=1,
                QDRANT_HNSW_M=16,
            ),
            "open_webui.retrieval.vector.main": stub(
                "open_webui.retrieval.vector.main",
                GetResult=object,
                SearchResult=object,
                VectorDBBase=object,
                VectorItem=dict,
            ),
            "open_webui.retrieval.vector.utils": stub(
                "open_webui.retrieval.vector.utils",
                iter_filter_conditions=lambda *_a, **_kw: [],
                process_metadata=lambda metadata: metadata,
            ),
        }
        if importlib.util.find_spec("grpc") is None:
            stubs["grpc"] = stub("grpc")
        path = self.patched_root / f"backend/open_webui/retrieval/vector/dbs/{name}.py"
        spec = importlib.util.spec_from_file_location(f"open_webui_live_{name}", path)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, stubs):
            spec.loader.exec_module(module)
        # Let any thread that the constructor starts finish, so that a connection
        # it makes is counted before the caller checks its listeners.
        before = set(threading.enumerate())
        wrapper = module.QdrantClient()
        for thread in set(threading.enumerate()) - before:
            thread.join(timeout=5)
        return wrapper

    def test_patched_clients_verify_ca_chain_ip_san_upload_and_reconnects(self):
        import warnings
        from qdrant_client.http.exceptions import ResponseHandlingException
        from qdrant_client.http.models import PointStruct

        sample_point = [PointStruct(
            id="00000000-0000-0000-0000-000000000001",
            vector=[1.0, 0.0],
            payload={"text": "sample"},
        )]

        sample_item = [{
            "id": "00000000-0000-0000-0000-000000000001",
            "text": "sample",
            "vector": [1.0, 0.0],
            "metadata": {"source": "test"},
        }]
        # httpx reads SSL_CERT_DIR only when SSL_CERT_FILE is unset, so one case sets the directory alone.
        ambient_dir = {"SSL_CERT_DIR": str(self.other_ca_dir)}
        ambient = ambient_dir | {"SSL_CERT_FILE": str(self.other_ca_cert)}
        for name in ("qdrant", "qdrant_multitenancy"):
            rejected = (
                ("plaintext", None, self.ca_cert, ambient),
                ("other-ca", self.other_ca_leaf, self.ca_cert, ambient),
                ("other-ca-directory", self.other_ca_leaf, self.ca_cert, ambient_dir),
                ("wrong-ip", self.wrong_ip_leaf, self.wrong_ip_ca, ambient),
                ("dns-only", self.dns_only_leaf, self.dns_only_ca, ambient),
                ("expired", self.expired, self.expired[0], ambient),
            )
            for label, peer, ca_file, ambient_trust in rejected:
                with (
                    self.subTest(client=name, case=label),
                    qdrant_listener(server_context(peer) if peer else None) as server,
                    mock.patch.dict(
                        os.environ,
                        self.environment() | ambient_trust | {"QDRANT_CA_CERT": str(ca_file)},
                        clear=True,
                    ),
                ):
                    uri = f"https://127.0.0.1:{server.server_address[1]}"
                    wrapper = self.make_wrapper(name, uri)
                    try:
                        self.assertEqual(server.connections, 0)
                        with self.assertRaises(ResponseHandlingException):
                            wrapper.list_collections()
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore")
                            with self.assertRaises(ResponseHandlingException):
                                wrapper.client.upload_points("open-webui-rag-v1_files", sample_point, wait=True)
                    finally:
                        wrapper.client.close()
                    self.assertNotIn(CANARY.encode(), b"".join(server.received))

            with (
                self.subTest(client=name, case="legitimate-and-reconnect"),
                qdrant_listener(server_context(self.ca_leaf)) as server,
                mock.patch.dict(
                    os.environ,
                    self.environment() | ambient | {"QDRANT_CA_CERT": str(self.ca_cert)},
                    clear=True,
                ),
            ):
                uri = f"https://127.0.0.1:{server.server_address[1]}"
                wrapper = self.make_wrapper(name, uri)
                try:
                    self.assertEqual(wrapper.list_collections(), [])
                    self.assertIn(CANARY.encode(), b"".join(server.received))
                    server.received.clear()
                    wrapper.insert("file-abc", sample_item)
                    self.assertIn(CANARY.encode(), b"".join(server.received))
                    server.received.clear()
                    server.tls_context = server_context(self.other_ca_leaf)
                    with self.assertRaises(ResponseHandlingException):
                        wrapper.list_collections()
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        with self.assertRaises(ResponseHandlingException):
                            wrapper.client.upload_points("open-webui-rag-v1_files", sample_point, wait=True)
                finally:
                    wrapper.client.close()
                self.assertNotIn(CANARY.encode(), b"".join(server.received))

            with (
                self.subTest(client=name, case="prefer-grpc"),
                mock.patch.dict(
                    os.environ,
                    self.environment() | {"QDRANT_CA_CERT": str(self.ca_cert)},
                    clear=True,
                ),
            ):
                with self.assertRaises(TLS.ServiceTLSConfigurationError):
                    self.make_wrapper(name, "https://127.0.0.1:6333", prefer_grpc=True)

    def test_patched_clients_ignore_environment_proxies_and_redirects(self):
        from qdrant_client.http.exceptions import UnexpectedResponse
        from qdrant_client.http.models import PointStruct

        sample_point = [PointStruct(
            id="00000000-0000-0000-0000-000000000001",
            vector=[1.0, 0.0],
            payload={"text": "sample"},
        )]

        sample_item = [{
            "id": "00000000-0000-0000-0000-000000000001",
            "text": "sample",
            "vector": [1.0, 0.0],
            "metadata": {"source": "test"},
        }]
        for name in ("qdrant", "qdrant_multitenancy"):
            with (
                self.subTest(client=name, case="environment-proxies"),
                qdrant_listener(server_context(self.ca_leaf)) as server,
                qdrant_listener(None, trap=True) as proxy_trap,
            ):
                proxy_url = f"http://127.0.0.1:{proxy_trap.server_address[1]}"
                env = self.environment() | {
                    "QDRANT_CA_CERT": str(self.ca_cert),
                    "HTTP_PROXY": proxy_url,
                    "HTTPS_PROXY": proxy_url,
                    "ALL_PROXY": proxy_url,
                    "http_proxy": proxy_url,
                    "https_proxy": proxy_url,
                    "all_proxy": proxy_url,
                }
                with mock.patch.dict(os.environ, env, clear=True):
                    wrapper = self.make_wrapper(name, f"https://127.0.0.1:{server.server_address[1]}")
                    try:
                        self.assertEqual(wrapper.list_collections(), [])
                        wrapper.insert("file-abc", sample_item)
                    finally:
                        wrapper.client.close()
                self.assertIn(CANARY.encode(), b"".join(server.received))
                self.assertEqual(proxy_trap.connections, 0)
                self.assertEqual(proxy_trap.received, [])

            for status, scheme in (("307 Temporary Redirect", "http"), ("302 Found", "https")):
                with (
                    self.subTest(client=name, case=f"redirect-{scheme}"),
                    qdrant_listener(None, trap=True) as redirect_target,
                    qdrant_listener(
                        server_context(self.ca_leaf),
                        redirect_to=(status, f"{scheme}://127.0.0.1:{redirect_target.server_address[1]}/collections"),
                    ) as server,
                    mock.patch.dict(
                        os.environ,
                        self.environment() | {"QDRANT_CA_CERT": str(self.ca_cert)},
                        clear=True,
                    ),
                ):
                    wrapper = self.make_wrapper(name, f"https://127.0.0.1:{server.server_address[1]}")
                    try:
                        with self.assertRaises(UnexpectedResponse):
                            wrapper.list_collections()
                        with self.assertRaises(UnexpectedResponse):
                            wrapper.client.upload_points("open-webui-rag-v1_files", sample_point, wait=True)
                    finally:
                        wrapper.client.close()
                    self.assertEqual(redirect_target.connections, 0)
                    self.assertEqual(redirect_target.received, [])


CLIENT_DEPENDENCIES = all(importlib.util.find_spec(name) for name in ("redis", "qdrant_client", "socketio", "starsessions"))


@unittest.skipUnless(CLIENT_DEPENDENCIES, "requires qdrant-client, redis, python-socketio, and starsessions")
class ClientHandshakeTests(TLSFixtures, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Exercise the installed package's exact redis-py patch in an isolated
        # copy, leaving the test runner's dependencies unchanged.
        source = Path(importlib.util.find_spec("redis").origin).parent
        cls.redis_site = cls.root / "patched-dependencies"
        shutil.copytree(source, cls.redis_site / "redis")
        subprocess.run(
            ["patch", "--fuzz=0", "-Np1", "-i", str(PACKAGE / "0010-isolate-explicit-redis-trust.patch")],
            cwd=cls.redis_site, check=True, capture_output=True,
        )
        cls.module_prefixes = ("redis", "socketio", "starsessions")
        cls.saved_modules = {name: module for name, module in sys.modules.items()
                             if name.split(".")[0] in cls.module_prefixes}
        for name in cls.saved_modules:
            del sys.modules[name]
        sys.path.insert(0, str(cls.redis_site))

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(cls.redis_site))
        for name in list(sys.modules):
            if name.split(".")[0] in cls.module_prefixes:
                del sys.modules[name]
        sys.modules.update(cls.saved_modules)
        super().tearDownClass()

    def test_qdrant_rejects_plaintext_untrusted_wrong_name_and_reconnect_impostor(self):
        from qdrant_client import QdrantClient
        from qdrant_client.http.exceptions import ResponseHandlingException
        for peer, trusted in ((None, self.legitimate), (self.impostor, self.legitimate), (self.wrong_name, self.wrong_name), (self.expired, self.expired)):
            with self.subTest(peer=peer), listening(server_context(peer) if peer else None, "http") as server, mock.patch.dict(os.environ, self.environment(trusted) | {"SSL_CERT_FILE": str(self.impostor[0])}, clear=True):
                client = QdrantClient(**TLS.qdrant_client_options(f"https://127.0.0.1:{server.server_address[1]}"), api_key=CANARY, timeout=1)
                with self.assertRaises(ResponseHandlingException):
                    client.get_collections()
                client.close()
                self.assertNotIn(CANARY.encode(), b"".join(server.received))
        with listening(server_context(self.legitimate), "http") as server, mock.patch.dict(os.environ, self.environment() | {"SSL_CERT_FILE": str(self.impostor[0])}, clear=True):
            client = QdrantClient(**TLS.qdrant_client_options(f"https://127.0.0.1:{server.server_address[1]}"), api_key=CANARY, timeout=1)
            self.assertEqual(client.get_collections().collections, [])
            self.assertIn(CANARY.encode(), b"".join(server.received))
            server.received.clear()
            server.tls_context = server_context(self.impostor)
            with self.assertRaises(ResponseHandlingException):
                client.get_collections()
            client.close()
            self.assertNotIn(CANARY.encode(), b"".join(server.received))

    def test_sync_async_socketio_and_session_redis_authenticate_every_connection(self):
        import redis
        import redis.asyncio
        from socketio import AsyncRedisManager
        from starsessions.stores.redis import RedisStore
        from redis.backoff import NoBackoff
        from redis.retry import Retry
        from redis.asyncio.retry import Retry as AsyncRetry

        for consumer in ("sync", "async", "socketio", "sessions"):
            for peer, trusted, legitimate in ((None, self.legitimate, False), (self.impostor, self.legitimate, False), (self.wrong_name, self.wrong_name, False), (self.expired, self.expired, False), (self.legitimate, self.legitimate, True)):
                with self.subTest(consumer=consumer, peer=peer), listening(server_context(peer) if peer else None, "redis") as server, mock.patch.dict(os.environ, self.environment(trusted) | {"SSL_CERT_FILE": str(self.impostor[0])}, clear=True):
                    url = TLS.redis_url(f"rediss://open-webui:{CANARY}@127.0.0.1:{server.server_address[1]}/0?socket_timeout=1&socket_connect_timeout=1")
                    if consumer == "sync":
                        client = redis.Redis.from_url(url, retry=Retry(NoBackoff(), 0))
                        try:
                            if legitimate:
                                self.assertTrue(client.ping())
                                self.assertIn(CANARY.encode(), b"".join(server.received))
                                client.connection_pool.disconnect()
                                server.received.clear()
                                server.tls_context = server_context(self.impostor)
                            with self.assertRaises(redis.exceptions.ConnectionError):
                                client.ping()
                        finally:
                            client.close()
                    else:
                        async def attempt():
                            if consumer == "socketio":
                                manager = AsyncRedisManager(url, redis_options={"retry": AsyncRetry(NoBackoff(), 0)})
                                manager._redis_connect()
                                client = manager.redis
                            elif consumer == "sessions":
                                client = RedisStore(url=url)._connection
                                client.connection_pool.connection_kwargs["retry"] = AsyncRetry(NoBackoff(), 0)
                            else:
                                client = redis.asyncio.Redis.from_url(url, retry=AsyncRetry(NoBackoff(), 0))
                            try:
                                if legitimate:
                                    self.assertTrue(await client.ping())
                                    self.assertIn(CANARY.encode(), b"".join(server.received))
                                    await client.connection_pool.disconnect()
                                    server.received.clear()
                                    server.tls_context = server_context(self.impostor)
                                with self.assertRaises(redis.exceptions.ConnectionError):
                                    await client.ping()
                            finally:
                                await client.aclose()
                        asyncio.run(attempt())
                    self.assertNotIn(CANARY.encode(), b"".join(server.received))

    def _explicit_ca_forms(self):
        return (
            ("file", {"ssl_ca_certs": str(self.legitimate[0])}),
            ("folder", {"ssl_ca_path": str(self.legitimate_dir)}),
            ("pem_data", {"ssl_ca_data": self.legitimate_pem}),
            ("der_data", {"ssl_ca_data": self.legitimate_der}),
            ("der_bytearray", {"ssl_ca_data": bytearray(self.legitimate_der)}),
        )

    def _redis_kwargs(self, port, *, retries=0, async_mode=False, **extra):
        import redis.exceptions
        from redis.backoff import NoBackoff
        from redis.retry import Retry
        from redis.asyncio.retry import Retry as AsyncRetry

        retry_cls = AsyncRetry if async_mode else Retry
        return {
            "host": "127.0.0.1",
            "port": port,
            "username": "open-webui",
            "password": CANARY,
            "ssl": True,
            "ssl_cert_reqs": "required",
            "ssl_check_hostname": True,
            "socket_timeout": 1,
            "socket_connect_timeout": 1,
            "retry": retry_cls(
                NoBackoff(),
                retries,
                supported_errors=(redis.exceptions.ConnectionError,),
            ),
            **extra,
        }

    def test_redis_explicit_ca_forms_isolate_trust_on_connect_and_reconnect(self):
        import redis
        import redis.asyncio

        ambient = {
            "SSL_CERT_FILE": str(self.impostor[0]),
            "SSL_CERT_DIR": str(self.impostor_dir),
        }
        for mode in ("sync", "async"):
            for form, ca_kwargs in self._explicit_ca_forms():
                with (
                    self.subTest(mode=mode, form=form),
                    mock.patch.dict(os.environ, ambient, clear=True),
                    listening(server_context(self.impostor), "redis") as impostor_server,
                    listening(server_context(self.legitimate), "redis") as legitimate_server,
                ):
                    if mode == "sync":
                        with self.subTest(phase="first_connect"):
                            rejected = redis.Redis(
                                **self._redis_kwargs(impostor_server.server_address[1], **ca_kwargs)
                            )
                            try:
                                with self.assertRaises(redis.exceptions.ConnectionError):
                                    rejected.ping()
                            finally:
                                rejected.close()
                            self.assertNotIn(CANARY.encode(), b"".join(impostor_server.received))

                        # First connect to legitimate, then explicit disconnect reconnect to impostor.
                        with self.subTest(phase="disconnect_reconnect"):
                            client = redis.Redis(
                                **self._redis_kwargs(legitimate_server.server_address[1], **ca_kwargs)
                            )
                            try:
                                self.assertTrue(client.ping())
                                self.assertIn(CANARY.encode(), b"".join(legitimate_server.received))
                                client.connection_pool.disconnect()
                                legitimate_server.received.clear()
                                legitimate_server.tls_context = server_context(self.impostor)
                                with self.assertRaises(redis.exceptions.ConnectionError):
                                    client.ping()
                            finally:
                                client.close()
                            self.assertNotIn(CANARY.encode(), b"".join(legitimate_server.received))

                        # A reconnect after a server drop also enforces the explicit CA. The sync pool
                        # replaces the dropped connection; the async client reconnects on its one retry.
                        with self.subTest(phase="server_drop_reconnect"):
                            legitimate_server.tls_context = server_context(self.legitimate)
                            legitimate_server.received.clear()
                            retrying = redis.Redis(
                                **self._redis_kwargs(
                                    legitimate_server.server_address[1], retries=1, **ca_kwargs
                                )
                            )
                            try:
                                self.assertTrue(retrying.ping())
                                self.assertIn(CANARY.encode(), b"".join(legitimate_server.received))
                                legitimate_server.tls_context = server_context(self.impostor)
                                legitimate_server.drop_connections()
                                legitimate_server.received.clear()
                                with self.assertRaises(redis.exceptions.ConnectionError):
                                    retrying.ping()
                            finally:
                                retrying.close()
                            self.assertNotIn(CANARY.encode(), b"".join(legitimate_server.received))
                    else:
                        async def check_async():
                            with self.subTest(phase="first_connect"):
                                rejected = redis.asyncio.Redis(
                                    **self._redis_kwargs(
                                        impostor_server.server_address[1], async_mode=True, **ca_kwargs
                                    )
                                )
                                try:
                                    with self.assertRaises(redis.exceptions.ConnectionError):
                                        await rejected.ping()
                                finally:
                                    await rejected.aclose()
                                self.assertNotIn(CANARY.encode(), b"".join(impostor_server.received))

                            with self.subTest(phase="disconnect_reconnect"):
                                client = redis.asyncio.Redis(
                                    **self._redis_kwargs(
                                        legitimate_server.server_address[1], async_mode=True, **ca_kwargs
                                    )
                                )
                                try:
                                    self.assertTrue(await client.ping())
                                    self.assertIn(CANARY.encode(), b"".join(legitimate_server.received))
                                    await client.connection_pool.disconnect()
                                    legitimate_server.received.clear()
                                    legitimate_server.tls_context = server_context(self.impostor)
                                    with self.assertRaises(redis.exceptions.ConnectionError):
                                        await client.ping()
                                finally:
                                    await client.aclose()
                                self.assertNotIn(CANARY.encode(), b"".join(legitimate_server.received))

                            with self.subTest(phase="server_drop_reconnect"):
                                legitimate_server.tls_context = server_context(self.legitimate)
                                legitimate_server.received.clear()
                                retrying = redis.asyncio.Redis(
                                    **self._redis_kwargs(
                                        legitimate_server.server_address[1],
                                        retries=1,
                                        async_mode=True,
                                        **ca_kwargs,
                                    )
                                )
                                try:
                                    self.assertTrue(await retrying.ping())
                                    self.assertIn(CANARY.encode(), b"".join(legitimate_server.received))
                                    legitimate_server.tls_context = server_context(self.impostor)
                                    legitimate_server.drop_connections()
                                    legitimate_server.received.clear()
                                    with self.assertRaises(redis.exceptions.ConnectionError):
                                        await retrying.ping()
                                finally:
                                    await retrying.aclose()
                                self.assertNotIn(CANARY.encode(), b"".join(legitimate_server.received))

                        asyncio.run(check_async())

    def test_redis_shared_ssl_context_keeps_explicit_ca_trust_isolated(self):
        import redis
        import redis.asyncio
        import redis.utils

        prior_cases = (
            (
                "default_ambient_trust",
                {"SSL_CERT_FILE": str(self.impostor[0]), "SSL_CERT_DIR": str(self.impostor_dir)},
                {},
            ),
            (
                "default_with_same_cafile_env",
                {"SSL_CERT_FILE": str(self.legitimate[0]), "SSL_CERT_DIR": str(self.impostor_dir)},
                {},
            ),
            (
                "other_explicit_ca",
                {"SSL_CERT_FILE": str(self.impostor[0]), "SSL_CERT_DIR": str(self.impostor_dir)},
                {"ssl_ca_certs": str(self.impostor[0])},
            ),
            (
                "unverified_same_ca",
                {"SSL_CERT_FILE": str(self.impostor[0]), "SSL_CERT_DIR": str(self.impostor_dir)},
                {"ssl_ca_certs": str(self.legitimate[0]), "ssl_cert_reqs": "none", "ssl_check_hostname": False},
            ),
        )
        explicit_forms = (
            ("file", {"ssl_ca_certs": str(self.legitimate[0])}),
            ("folder", {"ssl_ca_path": str(self.legitimate_dir)}),
            ("pem_data", {"ssl_ca_data": self.legitimate_pem}),
        )

        for mode in ("sync", "async"):
            for prior_name, env, prior_kwargs in prior_cases:
                with (
                    self.subTest(mode=mode, prior=prior_name),
                    mock.patch.dict(os.environ, env, clear=True),
                    listening(server_context(self.impostor), "redis") as impostor_server,
                    listening(server_context(self.legitimate), "redis") as legitimate_server,
                ):
                    if mode == "sync":
                        prior = redis.Redis(
                            **self._redis_kwargs(impostor_server.server_address[1], **prior_kwargs)
                        )
                        try:
                            self.assertTrue(prior.ping())
                            prior_ctx = prior.connection_pool._available_connections[0]._sock.context
                            self.assertIn(prior_ctx, list(redis.utils._SHARED_SSL_CONTEXTS.values()))

                            for form, ca_kwargs in explicit_forms:
                                with self.subTest(form=form):
                                    impostor_server.received.clear()
                                    rejected = redis.Redis(
                                        **self._redis_kwargs(impostor_server.server_address[1], **ca_kwargs)
                                    )
                                    try:
                                        with self.assertRaises(redis.exceptions.ConnectionError):
                                            rejected.ping()
                                    finally:
                                        rejected.close()
                                    self.assertNotIn(CANARY.encode(), b"".join(impostor_server.received))

                                    legitimate_server.tls_context = server_context(self.legitimate)
                                    legitimate_server.received.clear()
                                    isolated = redis.Redis(
                                        **self._redis_kwargs(legitimate_server.server_address[1], **ca_kwargs)
                                    )
                                    try:
                                        self.assertTrue(isolated.ping())
                                        isolated_ctx = isolated.connection_pool._available_connections[0]._sock.context
                                        self.assertIsNot(isolated_ctx, prior_ctx)
                                        self.assertIn(isolated_ctx, list(redis.utils._SHARED_SSL_CONTEXTS.values()))
                                        isolated.connection_pool.disconnect()
                                        legitimate_server.received.clear()
                                        legitimate_server.tls_context = server_context(self.impostor)
                                        with self.assertRaises(redis.exceptions.ConnectionError):
                                            isolated.ping()
                                    finally:
                                        isolated.close()
                                    self.assertNotIn(CANARY.encode(), b"".join(legitimate_server.received))
                        finally:
                            prior.close()
                    else:
                        async def check_async():
                            prior = redis.asyncio.Redis(
                                **self._redis_kwargs(
                                    impostor_server.server_address[1], async_mode=True, **prior_kwargs
                                )
                            )
                            try:
                                self.assertTrue(await prior.ping())
                                prior_ctx = prior.connection_pool._available_connections[0].ssl_context.context
                                self.assertIn(prior_ctx, list(redis.utils._SHARED_SSL_CONTEXTS.values()))

                                for form, ca_kwargs in explicit_forms:
                                    with self.subTest(form=form):
                                        impostor_server.received.clear()
                                        rejected = redis.asyncio.Redis(
                                            **self._redis_kwargs(
                                                impostor_server.server_address[1],
                                                async_mode=True,
                                                **ca_kwargs,
                                            )
                                        )
                                        try:
                                            with self.assertRaises(redis.exceptions.ConnectionError):
                                                await rejected.ping()
                                        finally:
                                            await rejected.aclose()
                                        self.assertNotIn(CANARY.encode(), b"".join(impostor_server.received))

                                        legitimate_server.tls_context = server_context(self.legitimate)
                                        legitimate_server.received.clear()
                                        isolated = redis.asyncio.Redis(
                                            **self._redis_kwargs(
                                                legitimate_server.server_address[1],
                                                async_mode=True,
                                                **ca_kwargs,
                                            )
                                        )
                                        try:
                                            self.assertTrue(await isolated.ping())
                                            isolated_ctx = isolated.connection_pool._available_connections[0].ssl_context.context
                                            self.assertIsNot(isolated_ctx, prior_ctx)
                                            self.assertIn(isolated_ctx, list(redis.utils._SHARED_SSL_CONTEXTS.values()))
                                            await isolated.connection_pool.disconnect()
                                            legitimate_server.received.clear()
                                            legitimate_server.tls_context = server_context(self.impostor)
                                            with self.assertRaises(redis.exceptions.ConnectionError):
                                                await isolated.ping()
                                        finally:
                                            await isolated.aclose()
                                        self.assertNotIn(CANARY.encode(), b"".join(legitimate_server.received))
                            finally:
                                await prior.aclose()

                        asyncio.run(check_async())

    def test_redis_default_trust_remains_available_without_explicit_ca(self):
        import redis
        import redis.asyncio
        import redis.utils

        ambient_cases = (
            ("ssl_cert_file", {"SSL_CERT_FILE": str(self.impostor[0])}),
            ("ssl_cert_dir", {"SSL_CERT_DIR": str(self.impostor_dir)}),
        )
        for mode in ("sync", "async"):
            for source_name, env in ambient_cases:
                with (
                    self.subTest(mode=mode, source=source_name),
                    mock.patch.dict(os.environ, env, clear=True),
                    listening(server_context(self.legitimate), "redis") as legitimate_server,
                    listening(server_context(self.impostor), "redis") as impostor_server,
                    listening(server_context(self.other), "redis") as other_server,
                ):
                    if mode == "sync":
                        explicit = redis.Redis(
                            **self._redis_kwargs(
                                legitimate_server.server_address[1],
                                ssl_ca_certs=str(self.legitimate[0]),
                            )
                        )
                        try:
                            self.assertTrue(explicit.ping())
                            explicit_ctx = explicit.connection_pool._available_connections[0]._sock.context
                            self.assertIn(explicit_ctx, list(redis.utils._SHARED_SSL_CONTEXTS.values()))

                            default_client = redis.Redis(
                                **self._redis_kwargs(impostor_server.server_address[1])
                            )
                            try:
                                self.assertTrue(default_client.ping())
                                default_ctx = default_client.connection_pool._available_connections[0]._sock.context
                                self.assertIsNot(default_ctx, explicit_ctx)
                            finally:
                                default_client.close()

                            untrusted = redis.Redis(
                                **self._redis_kwargs(other_server.server_address[1])
                            )
                            try:
                                with self.assertRaises(redis.exceptions.ConnectionError):
                                    untrusted.ping()
                            finally:
                                untrusted.close()
                            self.assertNotIn(CANARY.encode(), b"".join(other_server.received))
                        finally:
                            explicit.close()
                    else:
                        async def check_async():
                            explicit = redis.asyncio.Redis(
                                **self._redis_kwargs(
                                    legitimate_server.server_address[1],
                                    async_mode=True,
                                    ssl_ca_certs=str(self.legitimate[0]),
                                )
                            )
                            try:
                                self.assertTrue(await explicit.ping())
                                explicit_ctx = explicit.connection_pool._available_connections[0].ssl_context.context
                                self.assertIn(explicit_ctx, list(redis.utils._SHARED_SSL_CONTEXTS.values()))

                                default_client = redis.asyncio.Redis(
                                    **self._redis_kwargs(
                                        impostor_server.server_address[1], async_mode=True
                                    )
                                )
                                try:
                                    self.assertTrue(await default_client.ping())
                                    default_ctx = default_client.connection_pool._available_connections[0].ssl_context.context
                                    self.assertIsNot(default_ctx, explicit_ctx)
                                finally:
                                    await default_client.aclose()

                                untrusted = redis.asyncio.Redis(
                                    **self._redis_kwargs(
                                        other_server.server_address[1], async_mode=True
                                    )
                                )
                                try:
                                    with self.assertRaises(redis.exceptions.ConnectionError):
                                        await untrusted.ping()
                                finally:
                                    await untrusted.aclose()
                                self.assertNotIn(CANARY.encode(), b"".join(other_server.received))
                            finally:
                                await explicit.aclose()

                        asyncio.run(check_async())


if __name__ == "__main__":
    unittest.main()
