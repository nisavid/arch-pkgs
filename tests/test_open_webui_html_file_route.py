"""Tests for the HTML file content route and patch 0016."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import open_webui_local_machines_runtime as local_rt
from tests import open_webui_session_epoch_runtime as epoch_rt
from tests.open_webui_household_source_fixture import FIXTURE_ROOT
from tests.open_webui_rag_gate_runtime import PACKAGE_DIR, run
from tests.open_webui_tunnel_endpoints_runtime import TunnelEndpointsOpenWebUI, materialize_patched_0_14_3_tree

HTML_FILE_PATCH = PACKAGE_DIR / "0016-sandbox-html-files.patch"
FILES_ROUTER = "backend/open_webui/routers/files.py"
SECURITY_HEADERS_FIXTURE = FIXTURE_ROOT / "open-webui-0.14.3-pristine-security-headers.py"
SECURITY_HEADERS_FIXTURE_SHA256 = "addeeb07a4fee42b0de57a8bfa6c6428aac6299bd60d0ff43aa9c21905c8a013"
EXPECTED_CSP = "sandbox allow-scripts allow-downloads allow-forms"
EXPECTED_X_CONTENT_TYPE_OPTIONS = "nosniff"


class HtmlFileRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary, source_root = materialize_patched_0_14_3_tree()
        cls.addClassCleanup(temporary.cleanup)
        content = SECURITY_HEADERS_FIXTURE.read_bytes()
        if hashlib.sha256(content).hexdigest() != SECURITY_HEADERS_FIXTURE_SHA256:
            raise RuntimeError("security_headers fixture digest mismatch")
        (source_root / "backend/open_webui/utils/security_headers.py").write_bytes(content)
        cls.unpatched_root = source_root / "before-0016"
        shutil.copytree(source_root / "backend", cls.unpatched_root / "backend")
        epoch_rt.apply_patch(HTML_FILE_PATCH, source_root)
        cls.patched_root = source_root

    @contextlib.contextmanager
    def _service(self, source_root: Path):
        with TunnelEndpointsOpenWebUI(source_root=source_root) as svc:
            users = {
                "admin-1": svc.account(role="admin"), "admin-2": svc.account(role="admin"),
                "user-allowed": svc.account(), "user-denied": svc.account(),
            }
            tokens = {name: svc.sign_in(uid)["token"] for name, uid in users.items()}
            readable = {("admin-html", users["user-allowed"]), ("admin-svg", users["user-allowed"])}
            files_router = svc["routers.files"]
            files_router.Storage = SimpleNamespace(get_file=lambda path: path)
            files_router.has_access_to_file = mock.AsyncMock(
                side_effect=lambda fid, mode, user, **_kw: mode == "read" and (fid, user.id) in readable
            )
            for fid, owner, name, content in (
                ("admin-html", users["admin-1"], "page.html", b"<!doctype html><html><body><p>Hello</p></body></html>"),
                ("admin-svg", users["admin-1"], "graphic.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="10"/></svg>'),
                ("user-html", users["user-denied"], "user-page.html", b"<p>User file</p>"),
                ("orphan-html", "missing-user", "orphan.html", b"<p>No owner</p>"),
                ("admin-no-path", users["admin-1"], "no-path.html", None),
                ("admin-missing-disk", users["admin-1"], "gone.html", False),
            ):
                path = None if content is None else str(svc.data_root / name)
                if isinstance(content, bytes):
                    (svc.data_root / name).write_bytes(content)
                svc.files[fid] = SimpleNamespace(id=fid, user_id=owner, filename=name, path=path, meta={}, data={})

            def get_html(file_id: str, caller: str | None = None, *, via_cookie: bool = True):
                headers = []
                if caller is not None:
                    name, value = (
                        (b"cookie", f"token={tokens[caller]}")
                        if via_cookie
                        else (b"authorization", f"Bearer {tokens[caller]}")
                    )
                    headers.append((name, value.encode("latin-1")))
                return run(local_rt.raw_asgi_request(svc.app, "GET", f"/api/v1/files/{file_id}/content/html", headers=headers))

            yield svc, get_html

    def assert_sandbox_headers(self, headers, *, extra_csp: str | None = None) -> None:
        csp = [v for k, v in headers if k == "content-security-policy"]
        self.assertEqual(csp, [EXPECTED_CSP] if extra_csp is None else [EXPECTED_CSP, extra_csp])
        self.assertTrue(all("allow-same-origin" not in v.casefold() for v in csp), csp)
        self.assertEqual([v for k, v in headers if k == "x-content-type-options"], [EXPECTED_X_CONTENT_TYPE_OPTIONS])
        self.assertEqual({k for k, _ in headers} & {"cache-control", "referrer-policy"}, set())

    def test_html_and_svg_headers(self):
        cases = (
            ("admin-html", "admin-1", True, "text/html"),
            ("admin-html", "user-allowed", True, "text/html"),
            ("admin-html", "admin-2", False, "text/html"),
            ("admin-svg", "admin-1", True, "image/svg+xml"),
            ("admin-svg", "user-allowed", False, "image/svg+xml"),
        )
        with self._service(self.patched_root) as (svc, get_html):
            for file_id, caller, via_cookie, expected_type in cases:
                with self.subTest(file_id=file_id, caller=caller, via_cookie=via_cookie):
                    status, headers, body = get_html(file_id, caller, via_cookie=via_cookie)
                    self.assertEqual(status, 200)
                    self.assertEqual(body, Path(svc.files[file_id].path).read_bytes())
                    content_types = [v for k, v in headers if k == "content-type"]
                    self.assertEqual(len(content_types), 1)
                    self.assertTrue(content_types[0].startswith(expected_type), content_types[0])
                    self.assert_sandbox_headers(headers)

    def test_environment_csp_is_sent_beside_route_policy(self):
        env_csp = "default-src 'self'; frame-ancestors 'self'"
        with self._service(self.patched_root) as (_svc, get_html):
            with mock.patch.dict(os.environ, {"CONTENT_SECURITY_POLICY": env_csp}):
                for file_id in ("admin-html", "admin-svg"):
                    with self.subTest(file_id=file_id):
                        status, headers, _body = get_html(file_id, "admin-1")
                        self.assertEqual(status, 200)
                        self.assert_sandbox_headers(headers, extra_csp=env_csp)

    def test_unauthorized_and_missing_file_answers_are_unchanged(self):
        cases = (
            ("signed-out", "admin-html", None, 401),
            ("non-admin-owner-self", "user-html", "user-denied", 404),
            ("non-admin-owner-as-admin", "user-html", "admin-1", 404),
            ("missing-owner", "orphan-html", "admin-1", 404),
            ("without-access", "admin-html", "user-denied", 404),
            ("missing-file-record", "no-such-file", "admin-1", 404),
            ("missing-on-disk", "admin-missing-disk", "admin-1", 404),
            ("missing-file-path", "admin-no-path", "admin-1", 400),
        )
        answers = {}
        for variant, root in (("unpatched", self.unpatched_root), ("patched", self.patched_root)):
            answers[variant] = {}
            with self._service(root) as (svc, get_html):
                for label, file_id, caller, _expected in cases:
                    ctx = self.assertLogs(svc["routers.files"].log, "ERROR") if label == "missing-file-path" else contextlib.nullcontext()
                    with ctx:
                        status, headers, body = get_html(file_id, caller)
                    answers[variant][label] = (status, [(k, v) for k, v in headers if k != "x-process-time"], json.loads(body))
        self.assertEqual(answers["patched"], answers["unpatched"])
        for label, _file_id, _caller, expected_status in cases:
            with self.subTest(case=label):
                status, headers, _payload = answers["patched"][label]
                self.assertEqual(status, expected_status)
                self.assertEqual({k for k, _ in headers} & {"content-security-policy", "x-content-type-options"}, set())

    def test_unpatched_route_fails_header_check(self):
        with self._service(self.unpatched_root) as (_svc, get_html):
            for file_id in ("admin-html", "admin-svg"):
                with self.subTest(file_id=file_id):
                    status, headers, _body = get_html(file_id, "admin-1")
                    self.assertEqual(status, 200)
                    with self.assertRaises(AssertionError):
                        self.assert_sandbox_headers(headers)


class HtmlFileRoutePatchFileTests(unittest.TestCase):
    def test_patch_header_source_identity_and_single_changed_file(self):
        patch = HTML_FILE_PATCH.read_text(encoding="utf-8")
        header = patch.split("\ndiff --git ", 1)[0]
        self.assertIn("Open WebUI commit: dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5", header)
        self.assertIn("Open WebUI 0.14.3 sdist SHA-256: 2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89", header)
        self.assertIn(EXPECTED_CSP, header)
        self.assertIn(EXPECTED_X_CONTENT_TYPE_OPTIONS, header)
        # Compare whole lines, so a renamed, added, or deleted file fails too.
        self.assertEqual(
            re.findall(r"^(?:diff --git|---|\+\+\+) .*$", patch, re.MULTILINE),
            [f"diff --git a/{FILES_ROUTER} b/{FILES_ROUTER}", f"--- a/{FILES_ROUTER}", f"+++ b/{FILES_ROUTER}"],
        )
        self.assertEqual(len(re.findall(r"^@@ ", patch, re.MULTILINE)), 1)


if __name__ == "__main__":
    unittest.main()
