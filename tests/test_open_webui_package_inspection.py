import gzip
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSPECTOR = REPO_ROOT / "packages" / "open-webui" / "inspect-open-webui-package.py"
HISTORICAL_INSPECTOR = (
    REPO_ROOT
    / "docs/maintainers/evidence/source-snapshots"
    / "5f21b1cb3870867401721acddeef7e919adfe656"
    / "packages/open-webui/inspect-open-webui-package.py.txt"
)
HISTORICAL_V2_INSPECTOR = (
    REPO_ROOT
    / "docs/maintainers/evidence/source-snapshots"
    / "688169205cda161c7c8880e6ef9feddeaeba3551"
    / "packages/open-webui/inspect-open-webui-package.py.txt"
)
SITE = "opt/open-webui/lib/python3.14/site-packages"
TOKENIZER_DATA = "usr/share/open-webui/cl100k_base.tiktoken"
CRITICAL_FILES = {
    "etc/open-webui/open-webui.env": (0o600, b"env\n"),
    "usr/bin/open-webui": (0o755, b"#!/bin/sh\n"),
    "usr/lib/systemd/system/open-webui.service": (0o644, b"[Service]\n"),
    "usr/lib/sysusers.d/open-webui.conf": (0o644, b"u open-webui\n"),
    "usr/lib/tmpfiles.d/open-webui.conf": (0o644, b"d /var/lib/open-webui\n"),
    "usr/lib/open-webui/open-webui-commission-admin": (
        0o755,
        b"#!/usr/bin/python -IS\n",
    ),
    "usr/lib/open-webui/open-webui-session-epoch-ledger": (
        0o755,
        b"#!/usr/bin/python -IS\n",
    ),
    f"{SITE}/open_webui_service_tls.py": (0o644, b"def configure_environment(): pass\n"),
    f"{SITE}/sitecustomize.py": (0o644, b"import sys\n"),
    f"{SITE}/open_webui/retrieval/rag_gate.py": (0o644, b"class Gate: pass\n"),
    f"{SITE}/open_webui/utils/session_epoch.py": (0o644, b"EPOCH = 1\n"),
    "usr/share/licenses/open-webui/LICENSE": (0o644, b"license\n"),
    "usr/share/licenses/open-webui/LICENSE_HISTORY": (0o644, b"history\n"),
    "usr/share/licenses/open-webui/LICENSE_NOTICE": (0o644, b"notice\n"),
    TOKENIZER_DATA: (0o644, b"data\n"),
}


def file_info(
    name: str, body: bytes, mode: int = 0o644
) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(body)
    info.mode = mode
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    info.mtime = 0
    return info, body


def valid_members() -> list[tuple[tarfile.TarInfo, bytes]]:
    buildinfo = (
        b"pkgver = 0.11.0-3\n"
        b"pkgarch = x86_64\n"
        b"pkgbuild_sha256sum = aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b"builddir = /var/tmp\n"
        b"startdir = /var/tmp\n"
    )
    pkginfo = (
        b"pkgname = open-webui\n"
        b"pkgbase = open-webui\n"
        b"pkgver = 0.11.0-3\n"
        b"arch = x86_64\n"
        b"size = 216\n"
        b"builddate = 1787172442\n"
    )
    members = [
        file_info(".BUILDINFO", buildinfo),
        file_info(".PKGINFO", pkginfo),
        file_info(".MTREE", gzip.compress(b"mtree\n", mtime=0)),
    ]
    members.extend(
        file_info(path, body, mode) for path, (mode, body) in CRITICAL_FILES.items()
    )
    members.append(
        file_info(
            f"{SITE}/open_webui/frontend/pyodide/numpy-2.4.3-py3-none-any.whl",
            b"browser wheel",
        )
    )
    return members


def write_archive(
    path: Path,
    members: list[tuple[tarfile.TarInfo, bytes | None]],
) -> None:
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as archive:
        for info, body in members:
            archive.addfile(info, None if body is None else io.BytesIO(body))


def run_inspector(archive: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(INSPECTOR), str(archive), *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


class OpenWebUIPackageInspectionTests(unittest.TestCase):
    def test_cli_emits_a_deterministic_canonical_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "open-webui.pkg.tar"
            write_archive(archive, valid_members())
            expected_archive_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()

            first = run_inspector(archive)
            second = run_inspector(archive)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(
            first.stdout,
            json.dumps(json.loads(first.stdout), sort_keys=True, indent=2) + "\n",
        )
        receipt = json.loads(first.stdout)
        self.assertEqual(
            receipt["schema"], "arch-pkgs.open-webui.package-inspection.v3"
        )
        self.assertEqual(receipt["archive"]["sha256"], expected_archive_sha256)
        self.assertEqual(receipt["archive"]["duplicate_path_count"], 0)
        self.assertEqual(receipt["archive"]["unsafe_path_count"], 0)
        self.assertEqual(receipt["archive"]["non_root_member_count"], 0)
        self.assertEqual(receipt["archive"]["unsafe_mode_member_count"], 0)
        self.assertEqual(receipt["archive"]["link_member_count"], 0)
        self.assertTrue(receipt["metadata"]["build_paths_public_safe"])
        self.assertEqual(
            receipt["metadata"][".PKGINFO"]["fields"],
            {
                "architecture": "x86_64",
                "build_timestamp": 1787172442,
                "installed_size_bytes": 216,
                "package_base": "open-webui",
                "package_name": "open-webui",
                "package_version": "0.11.0-3",
            },
        )
        self.assertEqual(
            receipt["metadata"][".BUILDINFO"]["fields"],
            {
                "architecture": "x86_64",
                "package_version": "0.11.0-3",
                "pkgbuild_sha256": "a" * 64,
            },
        )
        self.assertEqual(receipt["metadata"][".MTREE"]["decoded_line_count"], 1)
        self.assertEqual(
            receipt["metadata"][".MTREE"]["decoded_sha256"],
            "af12c3edbb8c0eb0f1a230bb0eb1f3b8f5cf64c669d7311410154e5f79e9f395",
        )
        self.assertEqual(
            receipt["payload"]["server_provider_boundary"]["providers_absent"],
            (INSPECTOR.parent / "open-webui-system-providers.txt")
            .read_text(encoding="utf-8")
            .splitlines(),
        )
        self.assertTrue(receipt["payload"]["server_provider_boundary"]["passed"])
        self.assertEqual(receipt["payload"]["pyodide_wheels"]["count"], 1)
        self.assertEqual(
            receipt["payload"]["pyodide_wheels"]["provider_exceptions"][0]["provider"],
            "numpy",
        )
        self.assertTrue(receipt["payload"]["installer_metadata_absent"])
        self.assertEqual(receipt["payload"]["frontend_entry_count"], 1)
        self.assertEqual(receipt["payload"]["directory_count"], 0)
        self.assertEqual(receipt["payload"]["regular_file_count"], 16)
        self.assertEqual(receipt["payload"]["regular_file_bytes"], 216)
        self.assertTrue(receipt["payload"]["installed_size_matches_pkginfo"])
        self.assertEqual(receipt["payload"]["private_distribution_count"], 0)
        self.assertEqual(
            receipt["payload"]["pyodide_payload"],
            {
                "file_count": 1,
                "manifest_algorithm": "For each lexically sorted relative path: path, NUL, byte count, NUL, file SHA-256, newline.",
                "manifest_sha256": "7ad0e413c037de5a9db275d82e19df8f1a665981f6f46e566f873f8c805c387f",
                "total_bytes": 13,
            },
        )
        self.assertTrue(receipt["residue"]["passed"])
        self.assertEqual(
            receipt["critical_files"]["etc/open-webui/open-webui.env"],
            {
                "mode": "0600",
                "owner": "root:root",
                "sha256": "367c9b4686a777259cfcbff592b674e7c523655a2eb413cf37e8125a72bb5cad",
                "size_bytes": 4,
            },
        )

    def test_current_requires_tls_helper_while_archived_v1_reproduces_old_contract(self):
        self.assertEqual(
            hashlib.sha256(HISTORICAL_INSPECTOR.read_bytes()).hexdigest(),
            "a49f63893fd0dd7d07b3215b7175cf86ee3cf815fde016f7fa6e67554e235cc5",
        )
        self.assertEqual(
            hashlib.sha256(
                HISTORICAL_INSPECTOR.with_name(
                    "open-webui-system-providers.txt"
                ).read_bytes()
            ).hexdigest(),
            "fdf91cf245d0f5050229b5ea8ef4067c997f79f012e06a16b18e740981b395a3",
        )
        tls_helper = f"{SITE}/open_webui_service_tls.py"
        old_size = 216 - len(CRITICAL_FILES[tls_helper][1])
        members = [
            file_info(
                info.name,
                body.replace(b"size = 216\n", f"size = {old_size}\n".encode()),
            )
            if info.name == ".PKGINFO"
            else (info, body)
            for info, body in valid_members()
            if info.name != tls_helper
        ]
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "historical-open-webui.pkg.tar"
            write_archive(archive, members)
            historical = subprocess.run(
                [sys.executable, str(HISTORICAL_INSPECTOR), str(archive)],
                check=False,
                capture_output=True,
                text=True,
            )
            current = run_inspector(archive)

        self.assertEqual(historical.returncode, 0, historical.stderr)
        receipt = json.loads(historical.stdout)
        self.assertEqual(
            receipt["schema"], "arch-pkgs.open-webui.package-inspection.v1"
        )
        self.assertNotIn(tls_helper, receipt["critical_files"])
        self.assertNotEqual(current.returncode, 0)
        self.assertIn(tls_helper, current.stderr)
        self.assertEqual(current.stdout, "")

    def test_manifest_identity_is_independent_of_archive_member_order(self):
        with tempfile.TemporaryDirectory() as directory:
            first_archive = Path(directory) / "first.pkg.tar"
            second_archive = Path(directory) / "second.pkg.tar"
            members = valid_members()
            write_archive(first_archive, members)
            write_archive(second_archive, list(reversed(members)))

            first = run_inspector(first_archive)
            second = run_inspector(second_archive)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        first_receipt = json.loads(first.stdout)
        second_receipt = json.loads(second.stdout)
        self.assertNotEqual(
            first_receipt["archive"]["sha256"], second_receipt["archive"]["sha256"]
        )
        self.assertEqual(
            first_receipt["archive"]["manifest_sha256"],
            second_receipt["archive"]["manifest_sha256"],
        )

    def test_output_option_writes_the_canonical_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "open-webui.pkg.tar"
            output = Path(directory) / "receipt.json"
            write_archive(archive, valid_members())

            result = run_inspector(archive, "--output", str(output))
            body = output.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            body, json.dumps(json.loads(body), sort_keys=True, indent=2) + "\n"
        )

    def test_output_aliases_archive_fail_without_modifying_it(self):
        for alias_kind in ("same path", "hardlink", "symlink"):
            with (
                self.subTest(alias_kind=alias_kind),
                tempfile.TemporaryDirectory() as directory,
            ):
                archive = Path(directory) / "open-webui.pkg.tar"
                write_archive(archive, valid_members())
                original = archive.read_bytes()
                if alias_kind == "same path":
                    output = archive
                elif alias_kind == "hardlink":
                    output = Path(directory) / "hardlink-receipt.json"
                    output.hardlink_to(archive)
                else:
                    output = Path(directory) / "symlink-receipt.json"
                    output.symlink_to(archive)

                result = run_inspector(archive, "--output", str(output))
                final_archive = archive.read_bytes()

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("output aliases package archive", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(final_archive, original)

    def test_successful_output_atomically_replaces_an_existing_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "open-webui.pkg.tar"
            output = Path(directory) / "receipt.json"
            write_archive(archive, valid_members())
            output.write_text("stale receipt\n", encoding="utf-8")
            previous_inode = output.stat().st_ino

            result = run_inspector(archive, "--output", str(output))
            replacement_inode = output.stat().st_ino
            body = output.read_text(encoding="utf-8")
            temporary_files = list(Path(directory).glob(".receipt.json.*.tmp"))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(replacement_inode, previous_inode)
        self.assertEqual(
            body, json.dumps(json.loads(body), sort_keys=True, indent=2) + "\n"
        )
        self.assertEqual(temporary_files, [])

    def test_malformed_archive_fails_without_writing_a_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "malformed.pkg.tar"
            output = Path(directory) / "receipt.json"
            archive.write_bytes(b"not an archive")

            result = run_inspector(archive, "--output", str(output))
            output_exists = output.exists()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("malformed or unsupported", result.stderr)
        self.assertFalse(output_exists)

    def test_unsafe_duplicate_non_root_and_special_members_fail_closed(self):
        cases: list[tuple[str, tarfile.TarInfo, bytes | None, str]] = []
        unsafe, unsafe_body = file_info("../escape", b"unsafe")
        cases.append(("unsafe", unsafe, unsafe_body, "unsafe path"))
        duplicate, duplicate_body = file_info(".PKGINFO", b"duplicate")
        cases.append(
            ("duplicate", duplicate, duplicate_body, "duplicate normalized path")
        )
        non_root, non_root_body = file_info("usr/share/non-root", b"owned")
        non_root.uid = 1000
        cases.append(("non-root", non_root, non_root_body, "non-root member"))
        named_non_root, named_non_root_body = file_info(
            "usr/share/named-non-root", b"owned"
        )
        named_non_root.uname = "builder"
        cases.append(
            ("named-non-root", named_non_root, named_non_root_body, "non-root member")
        )
        for label, mode in (
            ("setuid", 0o4755),
            ("setgid", 0o2755),
            ("world-writable", 0o666),
        ):
            unsafe_mode, unsafe_mode_body = file_info(
                f"usr/share/{label}", b"unsafe", mode
            )
            cases.append((label, unsafe_mode, unsafe_mode_body, "unsafe mode member"))
        symlink = tarfile.TarInfo("usr/share/unsafe-link")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "/etc/passwd"
        symlink.mode = 0o777
        cases.append(("symlink", symlink, None, "link member"))
        hardlink = tarfile.TarInfo("usr/share/unsafe-hardlink")
        hardlink.type = tarfile.LNKTYPE
        hardlink.linkname = ".PKGINFO"
        hardlink.mode = 0o644
        cases.append(("hardlink", hardlink, None, "link member"))
        fifo = tarfile.TarInfo("usr/share/unsafe-fifo")
        fifo.type = tarfile.FIFOTYPE
        fifo.mode = 0o644
        cases.append(("special", fifo, None, "unsupported member type"))

        for label, malicious, body, error_fragment in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "malicious.pkg.tar"
                write_archive(archive, [*valid_members(), (malicious, body)])

                result = run_inspector(archive)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error_fragment, result.stderr)
            self.assertEqual(result.stdout, "")

    def test_host_specific_build_paths_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "host-specific.pkg.tar"
            members = valid_members()
            members[0] = file_info(
                ".BUILDINFO",
                b"builddir = /var/tmp/job-123\nstartdir = /var/tmp/job-123\n",
            )
            write_archive(archive, members)

            result = run_inspector(archive)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("generic public path", result.stderr)

    def test_metadata_identity_and_installed_size_mismatches_fail_closed(self):
        cases = {
            "identity": (0, b"pkgver = 0.11.0-4", "package identities differ"),
            "installed size": (1, b"size = 193", "regular-file bytes differ"),
        }
        for label, (member_index, replacement, error_fragment) in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "metadata-mismatch.pkg.tar"
                members = valid_members()
                info, body = members[member_index]
                if label == "identity":
                    changed = body.replace(b"pkgver = 0.11.0-3", replacement)
                else:
                    changed = body.replace(b"size = 216", replacement)
                members[member_index] = file_info(info.name, changed, info.mode)
                write_archive(archive, members)

                result = run_inspector(archive)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error_fragment, result.stderr)

    def test_server_provider_payload_fails_but_browser_wheels_are_enumerated(self):
        provider_cases = {
            "distribution": file_info(
                f"{SITE}/numpy-2.4.3.dist-info/METADATA",
                b"Name: numpy\nVersion: 2.4.3\n",
            ),
            "top-level root": file_info(f"{SITE}/numpy/__init__.py", b""),
        }
        for label, malicious in provider_cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "provider.pkg.tar"
                write_archive(archive, [*valid_members(), malicious])

                result = run_inspector(archive)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("server-side externalized provider payload", result.stderr)

    def test_removed_distributions_fail_by_metadata_or_by_import_root(self):
        cases = {
            "orjson": (
                f"{SITE}/orjson/__init__.py",
                f"{SITE}/orjson-3.11.9.dist-info/WHEEL",
                f"{SITE}/orjson.cpython-314-x86_64-linux-gnu.so",
            ),
            "chromadb": (
                f"{SITE}/chromadb_rust_bindings/__init__.py",
                f"{SITE}/ChromaDB-1.5.9.dist-info/WHEEL",
            ),
            "websocket-client": (f"{SITE}/websocket/__init__.py",),
            "opentelemetry-sdk": (f"{SITE}/opentelemetry/sdk/trace/__init__.py",),
            "opentelemetry-exporter-otlp-proto-grpc": (
                f"{SITE}/opentelemetry/exporter/otlp/proto/grpc/exporter.py",
            ),
        }
        for name, paths in cases.items():
            for path in paths:
                with self.subTest(path=path), tempfile.TemporaryDirectory() as directory:
                    archive = Path(directory) / "removed.pkg.tar"
                    write_archive(archive, [*valid_members(), file_info(path, b"")])
                    result = run_inspector(archive)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(
                        f"removed distribution is present in the package payload: {name}\n",
                        result.stderr,
                    )

    def test_a_missing_required_data_or_startup_file_fails_closed(self):
        for name in (f"{SITE}/sitecustomize.py", TOKENIZER_DATA):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "incomplete.pkg.tar"
                write_archive(
                    archive, [item for item in valid_members() if item[0].name != name]
                )
                result = run_inspector(archive)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"missing critical file: {name}\n", result.stderr)

    def test_unexpected_programs_fail_closed(self):
        scripts = f"private scripts directory is present: {SITE}/bin\n"
        absent = "usr/lib/open-webui/monty-not-packaged"
        directory_member = tarfile.TarInfo(f"{SITE}/bin")
        directory_member.type = tarfile.DIRTYPE
        directory_member.mode = 0o755
        cli = f"{SITE}/icalendar/cli.py"
        env_python = b"#!/usr/bin/env python3\n"
        cases = {
            "private script": (file_info(f"{SITE}/bin/monty", b"\x7fELF", 0o755), scripts),
            "empty scripts directory": ((directory_member, None), scripts),
            "MONTY_BIN path": (file_info(absent, b""), f"path must not exist: {absent}\n"),
            "module": (
                file_info(cli, env_python, 0o755),
                f"unexpected executable file: {cli}\n",
            ),
            "shell script": (
                file_info(f"{SITE}/tqdm/completion.sh", b"#!/usr/bin/env bash\n", 0o755),
                f"unexpected executable file: {SITE}/tqdm/completion.sh\n",
            ),
            "no first line": (
                file_info(f"{SITE}/tqdm/LICENSE", b"text\n", 0o755),
                f"unexpected executable file: {SITE}/tqdm/LICENSE\n",
            ),
            "program outside the private site": (
                file_info("usr/bin/other", b"#! /usr/bin/python3.14 -s\n", 0o755),
                "unexpected executable file: usr/bin/other\n",
            ),
        }
        # The rule goes by the file's own name, and any execute bit counts.
        for path, mode in (
            ("tqdm/other-only", 0o641),
            ("tqdm/group-only", 0o654),
            ("tqdm/owner-only", 0o744),
            ("tqdm/module.sox", 0o755),
            ("tqdm/native.so-notes", 0o755),
            ("tqdm.so/run", 0o755),
            ("tqdm.so.1/run", 0o755),
        ):
            name = f"{SITE}/{path}"
            cases[path] = (
                file_info(name, b"text\n", mode),
                f"unexpected executable file: {name}\n",
            )
        for label, (member, message) in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "program.pkg.tar"
                write_archive(archive, [*valid_members(), member])
                result = run_inspector(archive)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

        # Files named as shared libraries keep the bit, and a first line alone is no
        # program.
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "accepted.pkg.tar"
            members = valid_members()
            extra = [
                file_info(cli, env_python),
                file_info(f"{SITE}/lxml/etree.so", b"\x7fELF", 0o755),
                file_info(f"{SITE}/psycopg_binary.libs/libpq.so.5.18", b"\x7fELF", 0o755),
            ]
            size = 216 + sum(len(body) for _info, body in extra)
            info, body = members[1]
            members[1] = file_info(
                info.name, body.replace(b"size = 216", f"size = {size}".encode())
            )
            write_archive(archive, [*members, *extra])
            result = run_inspector(archive)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_helpers_must_start_isolated(self):
        for name in (
            "usr/lib/open-webui/open-webui-commission-admin",
            "usr/lib/open-webui/open-webui-session-epoch-ledger",
        ):
            with self.subTest(helper=name), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "helper.pkg.tar"
                write_archive(
                    archive,
                    [
                        file_info(name, b"#!/usr/bin/python\n", 0o755)
                        if info.name == name
                        else (info, body)
                        for info, body in valid_members()
                    ],
                )
                result = run_inspector(archive)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"helper has an unexpected first line: {name}\n", result.stderr)

    def test_names_near_a_removed_distribution_are_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "near-removed.pkg.tar"
            write_archive(
                archive,
                [
                    *valid_members(),
                    *(
                        file_info(f"{SITE}/{path}", b"")
                        for path in (
                            "opentelemetry/trace/__init__.py",
                            "opentelemetry_api-1.45.3.dist-info/WHEEL",
                            "websockets/__init__.py",
                            "open_webui/frontend/pyodide/orjson-3.0-py3-none-any.whl",
                            "open_webui/retrieval/vector/dbs/chroma.py",
                        )
                    ),
                ],
            )
            result = run_inspector(archive)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            len(json.loads(result.stdout)["payload"]["removed_distributions_absent"]), 21
        )

    def test_v2_inspector_named_by_the_dated_validation_is_retained(self):
        digest = hashlib.sha256(HISTORICAL_V2_INSPECTOR.read_bytes()).hexdigest()
        record = REPO_ROOT / (
            "docs/maintainers/open-webui-admin-bootstrap-validation-2026-10-26.md"
        )
        self.assertIn(digest, record.read_text(encoding="utf-8"))
        self.assertIn(
            'SCHEMA = "arch-pkgs.open-webui.package-inspection.v2"',
            HISTORICAL_V2_INSPECTOR.read_text(encoding="utf-8"),
        )

    def test_nearby_distribution_names_do_not_match_externalized_providers(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "nearby-name.pkg.tar"
            dist_metadata = b"Name: numpy-financial\nVersion: 1.0\n"
            nearby_wheel = b"nearby browser wheel"
            members = valid_members()
            members[1] = file_info(
                ".PKGINFO",
                (
                    b"pkgname = open-webui\n"
                    b"pkgbase = open-webui\n"
                    b"pkgver = 0.11.0-3\n"
                    b"arch = x86_64\n"
                    + f"size = {216 + len(dist_metadata) + len(nearby_wheel)}\n".encode()
                    + b"builddate = 1787172442\n"
                ),
            )
            write_archive(
                archive,
                [
                    *members,
                    file_info(
                        f"{SITE}/numpy_financial-1.0.dist-info/METADATA",
                        dist_metadata,
                    ),
                    file_info(
                        f"{SITE}/open_webui/frontend/pyodide/numpy_financial-1.0-py3-none-any.whl",
                        nearby_wheel,
                    ),
                ],
            )

            result = run_inspector(archive)

        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["payload"]["pyodide_wheels"]["count"], 2)
        self.assertEqual(
            receipt["payload"]["pyodide_wheels"]["provider_exception_count"], 1
        )

    def test_installer_metadata_and_build_input_residue_fail_closed(self):
        residue_cases = {
            ".lock": file_info(f"{SITE}/.lock", b""),
            "uv_cache.json": file_info(
                f"{SITE}/fixture-1.0.dist-info/uv_cache.json", b"{}"
            ),
            "node_modules": file_info("opt/open-webui/node_modules/module.js", b""),
            "closure archive": file_info(
                "opt/open-webui/open-webui-npm-offline-closure-0.11.0.tar.zst",
                b"archive",
            ),
            "build home": file_info("opt/open-webui/build-home/state", b""),
            "uv cache": file_info("opt/open-webui/uv-cache/state", b""),
            "Cypress cache": file_info("opt/open-webui/cypress-cache/state", b""),
            "uv Python": file_info("opt/open-webui/uv-python/state", b""),
        }
        for label, malicious in residue_cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "residue.pkg.tar"
                write_archive(archive, [*valid_members(), malicious])

                result = run_inspector(archive)

            self.assertNotEqual(result.returncode, 0)
            if label in {".lock", "uv_cache.json"}:
                self.assertIn("uv installer metadata", result.stderr)
            else:
                self.assertIn("build-input or cache residue", result.stderr)


if __name__ == "__main__":
    unittest.main()
