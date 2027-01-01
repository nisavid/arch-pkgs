import contextlib
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import socketserver
import subprocess
import sys
import tempfile
import textwrap
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
OPEN_WEBUI = REPO_ROOT / "packages" / "open-webui"
RAPIDOCR = REPO_ROOT / "packages" / "python-rapidocr"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def environment_assignments(text: str) -> dict[str, str]:
    """Parse the active assignments of a systemd EnvironmentFile.

    Covers the forms these files use: comments, blank lines, plain values,
    single-quoted values, and double-quoted values that span lines.
    """

    values: dict[str, str] = {}
    lines = iter(text.splitlines())
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        key, separator, value = stripped.partition("=")
        if not separator:
            continue
        if value.startswith('"'):
            value = value[1:]
            while not value.endswith('"'):
                value += "\n" + next(lines)
            value = value[:-1]
        elif value.startswith("'"):
            if value.count("'") != 2 or not value.endswith("'"):
                raise ValueError(f"{key} is not a single-quoted value")
            value = value[1:-1]
        if key in values:
            raise ValueError(f"{key} is assigned twice")
        values[key] = value
    return values


# The settings the household profile carries. Only ENABLE_OPENAI_API also
# appears in open-webui.env (as false); every other packaged key is a generic,
# security, or RAG-gate default.
HOUSEHOLD_PROFILE_KEYS = frozenset(
    {
        "ENABLE_OPENAI_API",
        "OPENAI_API_BASE_URLS",
        "OPENAI_API_KEYS",
        "RAG_EMBEDDING_ENGINE",
        "RAG_OPENAI_API_BASE_URL",
        "RAG_EMBEDDING_MODEL",
        "RAG_EMBEDDING_BATCH_SIZE",
        "RAG_EMBEDDING_CONCURRENT_REQUESTS",
        "RAG_EMBEDDING_QUERY_PREFIX",
        "RAG_EMBEDDING_CONTENT_PREFIX",
        "RAG_RERANKING_MODEL",
        "RAG_EXTERNAL_RERANKER_URL",
        "RAG_RERANKING_BATCH_SIZE",
        "ENABLE_CALENDAR",
        "ENABLE_RETRIEVAL_QUERY_GENERATION",
    }
)
PACKAGED_DEFAULT_KEYS = frozenset(
    {
        "ENV",
        "FROM_INIT_PY",
        "UVICORN_WORKERS",
        "FRONTEND_BUILD_DIR",
        "STATIC_DIR",
        "DATA_DIR",
        "DATABASE_URL",
        "CACHE_DIR",
        "HF_HOME",
        "SENTENCE_TRANSFORMERS_HOME",
        "TIKTOKEN_CACHE_DIR",
        "WHISPER_MODEL_DIR",
        "WEBUI_AUTH",
        "ENABLE_SIGNUP",
        "DEFAULT_USER_ROLE",
        "ENABLE_API_KEYS",
        "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS",
        "API_KEYS_ALLOWED_ENDPOINTS",
        "ENABLE_PERSISTENT_CONFIG",
        "WEBUI_SESSION_COOKIE_SECURE",
        "WEBUI_SESSION_COOKIE_SAME_SITE",
        "WEBUI_AUTH_COOKIE_SECURE",
        "WEBUI_AUTH_COOKIE_SAME_SITE",
        "BYPASS_ADMIN_ACCESS_CONTROL",
        "BYPASS_MODEL_ACCESS_CONTROL",
        "BYPASS_RETRIEVAL_ACCESS_CONTROL",
        "ENABLE_PLUGINS",
        "ENABLE_TOOLS",
        "ENABLE_FUNCTIONS",
        "ENABLE_TOOL_SERVERS",
        "ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS",
        "ENABLE_OPENAI_API_PASSTHROUGH",
        "ENABLE_FORWARD_USER_INFO_HEADERS",
        "ENABLE_VERSION_UPDATE_CHECK",
        "OFFLINE_MODE",
        "ENABLE_RUNTIMES",
        "ENABLE_PROFILE_IMAGE_URL_FORWARDING",
        "ENABLE_LOCAL_WEB_FETCH",
        "AIOHTTP_CLIENT_ALLOW_REDIRECTS",
        "ENABLE_CODE_EXECUTION",
        "ENABLE_CODE_INTERPRETER",
        "USER_PERMISSIONS_FEATURES_CODE_INTERPRETER",
        "ENABLE_AUTOMATIONS",
        "USER_PERMISSIONS_FEATURES_AUTOMATIONS",
        "ENABLE_PROGRAMMATIC_TOOL_CALLING",
        "ENABLE_TOOL_SANDBOX",
        "ENABLE_OLLAMA_API",
        "ENABLE_OPENAI_API",
        "VECTOR_DB",
        "QDRANT_URI",
        "QDRANT_CA_CERT",
        "VALKEY_CA_CERT",
        "QDRANT_ON_DISK",
        "QDRANT_PREFER_GRPC",
        "QDRANT_COLLECTION_PREFIX",
        "ENABLE_QDRANT_MULTITENANCY_MODE",
        "RAG_RERANKING_ENGINE",
        "ENABLE_RAG_HYBRID_SEARCH",
        "RAG_EXTERNAL_RERANKER_TIMEOUT",
        "DEFAULT_MODEL_METADATA",
        "REDIS_KEY_PREFIX",
        "ENABLE_STAR_SESSIONS_MIDDLEWARE",
        "WEBSOCKET_MANAGER",
        "SCARF_NO_ANALYTICS",
        "DO_NOT_TRACK",
        "ANONYMIZED_TELEMETRY",
    }
)
HOUSEHOLD_PROFILE = "/etc/open-webui/household.env"
HOUSEHOLD_EXAMPLE = "/usr/share/open-webui/household.env.example"
HOUSEHOLD_PROFILE_GUARD = (
    "ExecStartPre=/bin/sh -c '"
    f"if [ -e {HOUSEHOLD_PROFILE} ] || [ -L {HOUSEHOLD_PROFILE} ]; then "
    f"[ -f {HOUSEHOLD_PROFILE} ] && [ -r {HOUSEHOLD_PROFILE} ] || "
    f'{{ echo "open-webui: {HOUSEHOLD_PROFILE} exists but is not a file this '
    'service can read" >&2; exit 1; }; fi\''
)


# True only for the exact exception that FastAPI and Qdrant's client expect.
ORJSON_PROBE = """
import importlib.util
def blocked():
    try:
        import orjson
    except ModuleNotFoundError:
        return importlib.util.find_spec("orjson") is None
    return False
"""
# The lookup order of pydantic_monty/_binary.py. With OPEN_WEBUI_PRIVATE_SITE
# set to a built package's private site-packages, that file itself is used.
MONTY_LOOKUP = """
import os, shutil, sysconfig
def find_monty_binary():
    if named := os.environ.get("MONTY_BIN"):
        return named
    for scheme in (sysconfig.get_default_scheme(), "posix_user"):
        program = os.path.join(sysconfig.get_path("scripts", scheme), "monty")
        if os.path.isfile(program):
            return program
    return shutil.which("monty")
"""


@contextlib.contextmanager
def packaged_launcher(app: str):
    """Run the packaged launcher on a stub Open WebUI whose app() body is `app`.

    `system` stands for the system's packages and holds an orjson. `state` is
    the service account's home and working directory, as in the unit.
    """

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site, system, state = root / "site", root / "system", root / "state"
        credentials = root / "credentials"
        for path in (site / "open_webui", system, state, credentials):
            path.mkdir(parents=True)
        (system / "orjson.py").write_text("loads = None\n", encoding="utf-8")
        for name, text in {
            "sitecustomize.py": read(OPEN_WEBUI / "open-webui-sitecustomize.py"),
            "probe.py": ORJSON_PROBE,
            "open_webui_service_tls.py": "def configure_or_exit(): pass\n",
            "open_webui/__init__.py": "def app():\n" + textwrap.indent(app, "    "),
            "open_webui/env.py": (
                "import importlib.util\nfrom probe import blocked\n"
                "VERSION = [blocked(), importlib.util.find_spec('state_module') is None]\n"
            ),
        }.items():
            (site / name).write_text(text, encoding="utf-8")
        for name in (
            "webui-secret-key",
            "oauth-client-info-encryption-key",
            "oauth-session-token-encryption-key",
            "valkey-url",
            "qdrant-runtime-api-key",
        ):
            (credentials / name).write_text(name, encoding="utf-8")
        wrapper = root / "open-webui-wrapper"
        wrapper.write_text(
            read(OPEN_WEBUI / "open-webui-wrapper")
            .replace("/usr/bin/python", sys.executable)
            .replace("/opt/open-webui/lib/python3.14/site-packages", str(site)),
            encoding="utf-8",
        )
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(state),
            "XDG_CONFIG_HOME": str(root / "config"),
            "GIT_CONFIG_GLOBAL": str(root / "gitconfig"),
            "PYTHONPATH": str(system),
            "PYTHONDONTWRITEBYTECODE": "1",
            "CREDENTIALS_DIRECTORY": str(credentials),
            "VECTOR_DB": "qdrant",
        }

        def run(*command, **extra):
            result = subprocess.run(
                command,
                env={**environment, **extra},
                cwd=state,
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode:
                raise AssertionError(f"{command}: {result.stderr}")
            return result.stdout.strip()

        yield types.SimpleNamespace(
            root=root,
            site=site,
            system=system,
            state=state,
            run=run,
            launch=lambda *arguments, **extra: run(
                "/bin/sh", str(wrapper), *arguments, **extra
            ),
        )


def household_profile_guard(service: str) -> list[str]:
    """The guard's argv, as systemd splits its unit-file quoting."""

    line = next(
        line for line in service.splitlines() if line.startswith("ExecStartPre=/bin/sh ")
    )
    return shlex.split(line.removeprefix("ExecStartPre="))


class OpenWebUIPackageContractTests(unittest.TestCase):
    def test_recipe_binds_exact_release_and_frozen_closures(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")

        self.assertIn("pkgver=0.14.3", recipe)
        self.assertIn(
            "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89",
            recipe,
        )
        self.assertIn(
            "3ac23e4b582f73fafa2ad3c91a1798ede29821b1531b893c46ed701b0289a2d6",
            recipe,
        )
        self.assertIn("open-webui-private-requirements.lock", recipe)
        self.assertIn('python "${srcdir}/verify-open-webui-private-lock.py"', recipe)
        self.assertNotIn("'SKIP'", recipe)
        self.assertEqual(recipe.count("patch --fuzz=0"), 17)
        self.assertIn(
            '-i "${srcdir}/0006-enforce-session-epoch.patch"\n'
            '  patch --fuzz=0 -Np1 -i "${srcdir}/0015-copy-only-attached-files.patch"\n'
            '  patch --fuzz=0 -Np1 -i "${srcdir}/0014-refuse-local-machines.patch"\n'
            '  patch --fuzz=0 -Np1 -i "${srcdir}/0016-sandbox-html-files.patch"\n'
            '  patch --fuzz=0 -Np1 -i "${srcdir}/0017-turn-off-shared-replies.patch"\n'
            '  patch --fuzz=0 -Np1 -i "${srcdir}/0007-keep-rag-credentials-external.patch"\n',
            recipe,
        )
        for provenance_asset in (
            "open-webui-private-constraints.txt",
            "open-webui-system-providers.txt",
            "generate-open-webui-private-lock.zsh",
            "verify-open-webui-private-lock.py",
        ):
            self.assertIn(provenance_asset, recipe)
        self.assertIn("'python-packaging'", recipe)
        for asset in (
            "0005-require-qualified-reranking.patch",
            "0006-enforce-session-epoch.patch",
            "0007-keep-rag-credentials-external.patch",
            "0008-search-without-creating-indexes.patch",
            "0009-authenticate-service-peers.patch",
            "0010-isolate-explicit-redis-trust.patch",
            "0011-require-admin-bootstrap.patch",
            "0012-bind-url-collections-to-owner.patch",
            "0013-select-frontend-releases.patch",
            "0014-refuse-local-machines.patch",
            "0015-copy-only-attached-files.patch",
            "0016-sandbox-html-files.patch",
            "0017-turn-off-shared-replies.patch",
            "open-webui-service-tls.py",
            "open-webui-rag-gate.py",
            "open-webui-session-epoch-ledger.py",
        ):
            self.assertIn(asset, recipe)
        self.assertIn(
            'backend/open_webui/retrieval/rag_gate.py',
            recipe,
        )
        self.assertIn(
            '${pkgdir}/usr/lib/open-webui/open-webui-session-epoch-ledger',
            recipe,
        )
        self.assertIn("--require-hashes", recipe)
        self.assertGreaterEqual(recipe.count("--no-deps"), 2)
        self.assertIn("npm ci", read(OPEN_WEBUI / "0003-build-frozen-frontend.patch"))
        self.assertIn(
            "198658434ac1bcdcb3e5b404328e217caeaa71ea5abdc09e30ba2df126aea0e2",
            recipe,
        )
        self.assertIn("LC_ALL=C sort -z", recipe)
        self.assertNotIn("rapidocr-onnxruntime", recipe)
        self.assertIn("'python-rapidocr'", recipe)

    def test_local_sources_match_recipe_and_srcinfo_checksums(self):
        generated = subprocess.run(
            ["makepkg", "--printsrcinfo"],
            cwd=OPEN_WEBUI,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        committed = read(OPEN_WEBUI / ".SRCINFO")

        def source_digests(srcinfo: str) -> list[tuple[str, str]]:
            listed: dict[str, list[str]] = {"source": [], "sha256sums": []}
            for line in srcinfo.splitlines():
                key, separator, value = line.strip().partition(" = ")
                if separator and key in listed:
                    listed[key].append(value)
            self.assertEqual(len(listed["source"]), len(listed["sha256sums"]))
            return list(zip(listed["source"], listed["sha256sums"]))

        generated_sources = source_digests(generated)
        committed_sources = source_digests(committed)
        self.assertEqual(committed_sources, generated_sources)

        local_sources = [
            (entry, digest)
            for entry, digest in generated_sources
            if "://" not in entry
        ]
        local_names = {entry for entry, _ in local_sources}
        self.assertIn("open-webui.env", local_names)
        self.assertIn("0014-refuse-local-machines.patch", local_names)
        for entry, expected in local_sources:
            with self.subTest(source=entry):
                path = OPEN_WEBUI / entry
                self.assertTrue(path.is_file(), entry)
                actual = hashlib.sha256(path.read_bytes()).hexdigest()
                self.assertEqual(expected, actual)

    def test_augmented_native_qdrant_lock_is_complete_and_hashed(self):
        lock_path = OPEN_WEBUI / "open-webui-private-requirements.lock"
        lock_bytes = lock_path.read_bytes()
        lock = lock_bytes.decode()
        entries = re.findall(r"(?m)^([A-Za-z0-9][A-Za-z0-9._-]*)==([^ \\\n]+)", lock)

        self.assertEqual(len(entries), 161)
        self.assertEqual(len({name.casefold().replace("_", "-") for name, _ in entries}), 161)
        self.assertIn(("qdrant-client", "1.20.0"), entries)
        self.assertIn(("portalocker", "3.2.0"), entries)
        # GHSA-82r6-8w77-94w6: upstream locks the affected anyio 4.14.0 (#118).
        self.assertIn(
            "anyio==4.14.2 \\\n"
            "    --hash=sha256:9f505dda5ac9f0c8309b5e8bd445a8c2bf7246f3ce950121e45ea15bc41d1494 \\\n"
            "    --hash=sha256:cfa139f3ed1a23ee8f88a145ddb5ac7605b8bbfd8592baacd7ce3d8bb4313c7f\n",
            lock,
        )
        self.assertEqual(
            hashlib.sha256(lock_bytes).hexdigest(),
            "9106b5e27ed458cba9412bbee2b44167952442ca8fba80a24228a12215b550bc",
        )
        for block in re.split(r"(?m)(?=^[A-Za-z0-9][A-Za-z0-9._-]*==)", lock):
            if re.search(r"(?m)^[A-Za-z0-9][A-Za-z0-9._-]*==", block):
                self.assertIn("--hash=sha256:", block)

        externalized = {
            "accelerate",
            "av",
            "ctranslate2",
            "faster-whisper",
            "numpy",
            "onnxruntime",
            "opencv-python-headless",
            "pandas",
            "pillow",
            "pyarrow",
            "pyclipper",
            "rapidocr",
            "scikit-learn",
            "scipy",
            "sentence-transformers",
            "sentencepiece",
            "shapely",
            "tokenizers",
            "torch",
            "transformers",
        }
        self.assertTrue(externalized.isdisjoint({name for name, _ in entries}))

    def test_offline_dependency_bundles_are_makepkg_sources_and_only_build_inputs(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        frontend_patch = read(OPEN_WEBUI / "0003-build-frozen-frontend.patch")
        source_info = subprocess.run(
            ["makepkg", "--printsrcinfo"],
            cwd=OPEN_WEBUI,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

        self.assertIn("pkgrel=2", recipe)
        self.assertIn(
            "_npm_closure_release=open-webui-0.14.3-offline-closures-v2", recipe
        )
        lock_digest = hashlib.sha256(
            (OPEN_WEBUI / "open-webui-private-requirements.lock").read_bytes()
        ).hexdigest()
        self.assertIn(
            "_python_closure_release=open-webui-0.14.3-python-closure-"
            f"{lock_digest[:8]}",
            recipe,
        )
        self.assertIn(
            "releases/download/${_npm_closure_release}/"
            "open-webui-npm-offline-closure-${pkgver}.tar.zst",
            recipe,
        )
        self.assertIn(
            "releases/download/${_python_closure_release}/"
            "open-webui-python-offline-closure-${pkgver}-cp314-x86_64.tar.zst",
            recipe,
        )
        for asset, digest in (
            (
                "open-webui-npm-offline-closure-0.14.3.tar.zst",
                "165f4d50aeb6734cb2bf68ba9cd78df665b980484c655d7e93e961ade0f5e81d",
            ),
            (
                "open-webui-python-offline-closure-0.14.3-cp314-x86_64.tar.zst",
                "4e7682620512a42a66c2359e65147105d5dbe0d47ddb556c8887a1011a71718d",
            ),
        ):
            self.assertIn(asset, source_info)
            self.assertIn(digest, source_info)
            self.assertIn(f"noextract = {asset}", source_info)
        for asset in (
            "npm-offline-closure.py",
            "npm-offline-closure-manifest.json",
            "python-offline-closure.py",
        ):
            self.assertIn(asset, recipe)
        self.assertIn('npm-offline-closure.py" seed', recipe)
        self.assertIn('python-offline-closure.py" verify-archive', recipe)
        self.assertIn("NPM_CONFIG_OFFLINE=true", recipe)
        self.assertIn("NPM_CONFIG_ALLOW_REMOTE=root", recipe)
        self.assertLess(
            recipe.index('-i "${srcdir}/0013-select-frontend-releases.patch"'),
            recipe.index('npm-offline-closure.py" seed'),
        )
        self.assertIn("npm, 'ci', '--offline'", frontend_patch)
        for argument in (
            "--offline",
            "--no-index",
            '--find-links "${srcdir}/open-webui-python-offline-closure/wheelhouse"',
        ):
            self.assertIn(argument, recipe)

    def test_private_lock_has_reproducible_package_local_provenance(self):
        lock = read(OPEN_WEBUI / "open-webui-private-requirements.lock")
        constraints = read(OPEN_WEBUI / "open-webui-private-constraints.txt").splitlines()
        providers = read(OPEN_WEBUI / "open-webui-system-providers.txt").splitlines()
        generator = read(OPEN_WEBUI / "generate-open-webui-private-lock.zsh")
        verifier = read(OPEN_WEBUI / "verify-open-webui-private-lock.py")

        self.assertTrue(lock.startswith("# Generated by generate-open-webui-private-lock.zsh"))
        self.assertEqual(len(constraints), 161)
        self.assertEqual(constraints, sorted(set(constraints)))
        self.assertEqual(len(providers), 20)
        self.assertEqual(providers, sorted(set(providers)))
        self.assertIn("portalocker==3.2.0", constraints)
        self.assertIn("qdrant-client==1.20.0", constraints)
        for binding in (
            "e4856018f0286c06f32d1b79ea15708f86fad3746d22c0ea24df552bc432883a",
            "x86_64-unknown-linux-gnu",
            "2026-12-18T17:27:25Z",
            "--generate-hashes",
            "--default-index https://pypi.org/simple",
            "--no-header",
            "--no-annotate",
        ):
            self.assertIn(binding, generator)
        self.assertIn('/usr/bin/env -i "${clean_environment[@]}"', generator)
        self.assertIn("EXPECTED_EXTERNALIZED", verifier)
        self.assertIn("EXPECTED_QDRANT_CLOSURE", verifier)
        self.assertIn("EXPECTED_SECURITY_OVERRIDES", verifier)
        self.assertTrue(os.access(OPEN_WEBUI / "generate-open-webui-private-lock.zsh", os.X_OK))

        spec = importlib.util.spec_from_file_location(
            "verify_open_webui_private_lock",
            OPEN_WEBUI / "verify-open-webui-private-lock.py",
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        verifier_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier_module)
        self.assertEqual(
            verifier_module.parse_constraints(
                OPEN_WEBUI / "open-webui-private-constraints.txt"
            ),
            verifier_module.parse_hashed_requirements(
                OPEN_WEBUI / "open-webui-private-requirements.lock"
            ),
        )

    def test_datasets_is_left_out_of_the_project_file_and_the_lock(self):
        patch = read(OPEN_WEBUI / "0002-use-system-ml-stack.patch")
        removed = re.findall(r'(?m)^-    "([A-Za-z0-9._-]+)==', patch)
        self.assertIn("datasets", removed)
        self.assertNotRegex(patch, r'(?m)^[+ ]    "datasets\b')
        self.assertRegex(patch, r"(?m)^# datasets is dropped too")

        # datasets, plus what only datasets brings in. No system package stands in.
        left_out = {
            "datasets",
            "dill",
            "filelock",
            "fsspec",
            "hf-xet",
            "huggingface-hub",
            "multiprocess",
            "xxhash",
        }
        for name in (
            "open-webui-private-constraints.txt",
            "open-webui-private-requirements.lock",
            "open-webui-system-providers.txt",
        ):
            names = {
                re.split(r"[= ]", line)[0]
                for line in read(OPEN_WEBUI / name).splitlines()
                if line and not line.startswith(("#", " "))
            }
            self.assertTrue(left_out.isdisjoint(names), name)
        self.assertNotIn("python-datasets", read(OPEN_WEBUI / "PKGBUILD"))

    def test_chromadb_and_what_only_it_needs_are_left_out(self):
        def load(name, filename):
            spec = importlib.util.spec_from_file_location(name, OPEN_WEBUI / filename)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        verifier = load("verify_open_webui_removed", "verify-open-webui-private-lock.py")
        inspector = load("inspect_open_webui_removed", "inspect-open-webui-package.py")
        removed = verifier.EXPECTED_REMOVED
        self.assertEqual(len(removed), 21)
        self.assertIn("chromadb", removed)
        self.assertIn("orjson", removed)
        self.assertEqual(verifier.EXPECTED_RETAINED, ("packaging", "shellingham", "typer"))
        self.assertEqual(sorted(inspector.REMOVED_ROOTS), sorted(removed))

        requirements = verifier.parse_hashed_requirements(
            OPEN_WEBUI / "open-webui-private-requirements.lock"
        )
        self.assertTrue(set(removed).isdisjoint(requirements))
        self.assertLessEqual(set(verifier.EXPECTED_RETAINED), set(requirements))

        verifier.verify_no_removed(requirements, "lock")
        for name in removed:
            with self.subTest(removed=name), self.assertRaisesRegex(
                verifier.VerificationError, f"lock contains removed distributions: {name}$"
            ):
                verifier.verify_no_removed([*requirements, name], "lock")

    def test_project_file_names_the_shipped_direct_dependencies(self):
        patch = read(OPEN_WEBUI / "0002-use-system-ml-stack.patch")
        self.assertRegex(patch, r'(?m)^-    "chromadb==')
        self.assertNotRegex(patch, r'(?m)^[+ ]    "chromadb\b')
        # Every version the patch sets is the one the package installs.
        selected = re.findall(r'(?m)^\+    "([A-Za-z0-9._-]+==[^"]+)"', patch)
        self.assertEqual(selected, ["pypdf==7.2.0"])
        constraints = read(OPEN_WEBUI / "open-webui-private-constraints.txt").splitlines()
        self.assertLessEqual(set(selected), set(constraints))

    def test_private_lock_verifier_recomputes_what_only_chromadb_needs(self):
        spec = importlib.util.spec_from_file_location(
            "verify_open_webui_chromadb_closure",
            OPEN_WEBUI / "verify-open-webui-private-lock.py",
        )
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)

        def lock(root=("chromadb", "idna"), drop=(), extra=()):
            needs = [
                name
                for name in (*verifier.EXPECTED_REMOVED, *verifier.EXPECTED_RETAINED, *extra)
                if name != "chromadb" and name not in drop
            ]
            return {
                "package": [
                    {
                        "name": "open-webui",
                        "dependencies": [{"name": name} for name in root],
                        "optional-dependencies": {"all": [{"name": "qdrant-client"}]},
                    },
                    {
                        "name": "chromadb",
                        "version": "1",
                        "dependencies": [{"name": name} for name in needs],
                    },
                    {"name": "idna", "version": "1"},
                    {"name": "qdrant-client", "version": "1"},
                    *({"name": name, "version": "1"} for name in needs),
                ]
            }

        self.assertEqual(
            sorted(verifier.remove_chromadb_closure(lock(), ())),
            ["idna", "packaging", "qdrant-client", "shellingham", "typer"],
        )
        for label, changed, message in (
            ("new", lock(extra=("newcomer",)), r"unrecorded=\['newcomer'\], stale=\[\]"),
            ("gone", lock(drop=("mmh3",)), r"unrecorded=\[\], stale=\['mmh3'\]"),
            (
                "needed elsewhere",
                lock(root=("chromadb", "idna", "tenacity")),
                r"unrecorded=\[\], stale=\['tenacity'\]",
            ),
        ):
            with self.subTest(change=label), self.assertRaisesRegex(
                verifier.VerificationError, message
            ):
                verifier.remove_chromadb_closure(changed, ())

    def test_every_packaged_python_entry_point_blocks_a_present_orjson(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        self.assertIn(
            'install -Dm644 "${srcdir}/open-webui-sitecustomize.py" "${_site}/sitecustomize.py"',
            recipe,
        )
        # Every executable the recipe installs. A new one must join this test.
        installed = re.findall(r'install -Dm755 "\$\{srcdir\}/([^"]+)"', recipe)
        self.assertEqual(
            sorted(installed),
            [
                "open-webui-commission-admin",
                "open-webui-session-epoch-ledger.py",
                "open-webui-wrapper",
            ],
        )

        app = textwrap.dedent(
            """
            import json, multiprocessing, subprocess, sys
            from probe import blocked
            child = subprocess.run(
                [sys.executable, "-c", "from probe import blocked; print(blocked())"],
                capture_output=True, text=True, check=True).stdout.strip()
            with multiprocessing.get_context("spawn").Pool(1) as pool:
                spawned = pool.apply(blocked)
            print(json.dumps([blocked(), child, spawned]))
            """
        )
        with packaged_launcher(app) as launcher:
            # Control: without the block, this orjson is importable.
            find = "import orjson; print('found')"
            self.assertEqual(launcher.run(sys.executable, "-c", find), "found")
            self.assertEqual(json.loads(launcher.launch("serve")), [True, "True", True])
            self.assertEqual(launcher.launch("--version"), "[True, True]")

            for name in ("open-webui-commission-admin", "open-webui-session-epoch-ledger.py"):
                helper = OPEN_WEBUI / name
                load = f"import runpy; runpy.run_path({str(helper)!r}, run_name='helper')\n"
                with self.subTest(helper=name, started="by python"):
                    # Covers the helper's own entry: its first line has no effect here.
                    self.assertEqual(
                        launcher.run(
                            sys.executable, "-c", f"{ORJSON_PROBE}{load}print(blocked())"
                        ),
                        "True",
                    )
                with self.subTest(helper=name, started="by its first line"):
                    first_line = read(helper).splitlines()[0]
                    self.assertEqual(first_line, "#!/usr/bin/python -IS")
                    script = launcher.root / "first-line-probe"
                    script.write_text(
                        first_line.replace("/usr/bin/python", sys.executable)
                        + f"\nimport sys\n{ORJSON_PROBE}"
                        # Before the helper's own entry, then with the helper loaded.
                        "print('orjson' in sys.modules, blocked(), sys.flags.isolated,"
                        " sys.flags.no_site)\n"
                        f"{load}print(blocked())\n",
                        encoding="utf-8",
                    )
                    script.chmod(0o755)
                    self.assertEqual(
                        launcher.run(str(script)).split(),
                        ["False", "True", "1", "1", "True"],
                    )

    def test_launcher_imports_nothing_the_service_account_can_write(self):
        look = (
            "import importlib.util, json\n"
            "from probe import blocked\n"
            "print(json.dumps([blocked(), importlib.util.find_spec('state_module') is None]))\n"
        )
        app = f"import subprocess, sys\n{look}subprocess.run([sys.executable, '-c', {look!r}], check=True)\n"
        app = app.replace("subprocess.run(", "sys.stdout.flush()\nsubprocess.run(")
        with packaged_launcher(app) as launcher:
            user_site = Path(
                launcher.run(
                    sys.executable, "-c", "import site; print(site.getusersitepackages())"
                )
            )
            self.assertTrue(user_site.is_relative_to(launcher.state), user_site)
            user_site.mkdir(parents=True)
            (user_site / "usercustomize.py").write_text(
                "import sys\nsys.modules.pop('orjson', None)\n", encoding="utf-8"
            )
            (launcher.state / "state_module.py").write_text("", encoding="utf-8")

            # Control: the launcher's PYTHONPATH alone lets both files in.
            path = f"{launcher.site}:{launcher.system}"
            self.assertEqual(
                json.loads(launcher.run(sys.executable, "-c", look, PYTHONPATH=path)),
                [False, False],
            )
            self.assertEqual(
                [json.loads(line) for line in launcher.launch("serve").splitlines()],
                [[True, True], [True, True]],
            )
            self.assertEqual(launcher.launch("--version"), "[True, True]")

    def test_launcher_keeps_pydantic_monty_from_finding_a_program(self):
        app = textwrap.dedent(
            """
            import json, subprocess
            from monty_lookup import find_monty_binary
            program = find_monty_binary()
            try:
                output = subprocess.run([program], capture_output=True, text=True).stdout
            except FileNotFoundError:
                output = None
            print(json.dumps([program, output]))
            """
        )
        absent = "/usr/lib/open-webui/monty-not-packaged"
        private_site = os.environ.get("OPEN_WEBUI_PRIVATE_SITE")
        lookup = (
            read(Path(private_site) / "pydantic_monty/_binary.py")
            if private_site
            else MONTY_LOOKUP
        )
        with packaged_launcher(app) as launcher:
            (launcher.site / "monty_lookup.py").write_text(lookup, encoding="utf-8")
            on_path = launcher.root / "path/monty"
            in_home = launcher.state / ".local/bin/monty"
            for decoy in (on_path, in_home):
                decoy.parent.mkdir(parents=True)
                decoy.write_text("#!/bin/sh\necho decoy\n", encoding="utf-8")
                decoy.chmod(0o755)
            path = {"PATH": f"{on_path.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

            # Control: without the launcher's value, each decoy runs.
            start = [sys.executable, "-c", "from open_webui import app; app()"]
            python_path = {"PYTHONPATH": str(launcher.site)}
            for decoy in (in_home, on_path):
                self.assertEqual(
                    json.loads(launcher.run(*start, **path, **python_path)),
                    [str(decoy), "decoy\n"],
                )
                if decoy == in_home:
                    in_home.rename(in_home.with_name("monty-aside"))
            in_home.with_name("monty-aside").rename(in_home)

            for inherited in ({}, {"MONTY_BIN": str(on_path)}, {"MONTY_BIN": ""}):
                with self.subTest(inherited=inherited):
                    self.assertEqual(
                        json.loads(launcher.launch("serve", **path, **inherited)),
                        [absent, None],
                    )

    def test_recipe_ships_no_program_of_a_private_distribution(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        cleanup = re.search(
            r"""(?m)^  rm -rf "\$\{_site\}/bin"\n  find "\$\{_site\}" .*$""", recipe
        )
        self.assertIsNotNone(cleanup)
        # Everything that adds to the private site has run by then.
        self.assertGreater(cleanup.start(), recipe.rindex("uv pip install"))
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory)
            modes = {
                "bin/monty": 0o755,
                "package/cli.py": 0o755,
                "package/module.py": 0o644,
                "package/completion.sh": 0o755,
                "package/LICENSE": 0o755,
                "package/other-only": 0o641,
                "package/group-only": 0o654,
                "package/owner-only": 0o744,
                "package/module.sox": 0o755,
                "package/native.so-notes": 0o755,
                "package.so/run": 0o755,
                "package.so.1/run": 0o755,
                "package/native.so": 0o755,
                "package.libs/libnative.so.1.2": 0o755,
            }
            for name, mode in modes.items():
                (site / name).parent.mkdir(exist_ok=True)
                (site / name).write_text("", encoding="utf-8")
                (site / name).chmod(mode)
            subprocess.run(
                ["bash", "-euc", cleanup.group()], env={**os.environ, "_site": directory}, check=True
            )
            self.assertEqual(
                {
                    str(path.relative_to(site)): path.stat().st_mode & 0o777
                    for path in site.rglob("*")
                    if path.is_file()
                },
                {
                    "package/cli.py": 0o644,
                    "package/module.py": 0o644,
                    "package/completion.sh": 0o644,
                    "package/LICENSE": 0o644,
                    "package/other-only": 0o640,
                    "package/group-only": 0o644,
                    "package/owner-only": 0o644,
                    "package/module.sox": 0o644,
                    "package/native.so-notes": 0o644,
                    "package.so/run": 0o644,
                    "package.so.1/run": 0o644,
                    "package/native.so": 0o755,
                    "package.libs/libnative.so.1.2": 0o755,
                },
            )

    def test_recipe_empties_the_migration_path_entry(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        prepare = recipe[recipe.index("\nprepare() {") : recipe.index("\nbuild() {")]
        step = re.search(
            r"(?m)^  grep .* backend/open_webui/alembic\.ini\n  sed .* backend/open_webui/alembic\.ini$",
            prepare,
        )
        self.assertIsNotNone(step)
        template = "[alembic]\nscript_location = migrations\n{}\nversion_path_separator = os\n"
        for line, passes in (
            ("prepend_sys_path = ..", True),
            ("prepend_sys_path = .", False),
            ("# prepend_sys_path = ..", False),
            ("", False),
        ):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "backend/open_webui/alembic.ini"
                config.parent.mkdir(parents=True)
                config.write_text(template.format(line), encoding="utf-8")
                result = subprocess.run(
                    ["bash", "-euc", step.group()], cwd=directory, check=False
                )
                self.assertEqual(result.returncode == 0, passes)
                self.assertEqual(
                    read(config),
                    template.format("prepend_sys_path =" if passes else line),
                )

    def test_launcher_refuses_any_vector_store_but_qdrant(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (
                "webui-secret-key",
                "oauth-client-info-encryption-key",
                "oauth-session-token-encryption-key",
                "valkey-url",
                "qdrant-runtime-api-key",
            ):
                (root / name).write_text(name, encoding="utf-8")
            wrapper = root / "open-webui-wrapper"
            wrapper.write_text(
                read(OPEN_WEBUI / "open-webui-wrapper").replace(
                    "/usr/bin/python", "/bin/echo started"
                ),
                encoding="utf-8",
            )
            for value in (None, "", "chroma", "Qdrant", "qdrant ", "pgvector", "qdrant"):
                environment = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "CREDENTIALS_DIRECTORY": directory,
                } | ({} if value is None else {"VECTOR_DB": value})
                result = subprocess.run(
                    ["/bin/sh", str(wrapper), "serve"],
                    env=environment,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                with self.subTest(value=value):
                    if value == "qdrant":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertTrue(result.stdout.startswith("started"))
                        continue
                    self.assertEqual(result.returncode, 78)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("supports only VECTOR_DB=qdrant", result.stderr)
                    self.assertIn(
                        f"VECTOR_DB is '{value}'" if value else "VECTOR_DB is not set",
                        result.stderr,
                    )

    def test_frontend_build_sets_the_release_version_and_commit(self):
        patch = read(OPEN_WEBUI / "0003-build-frozen-frontend.patch")
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        pkgver = re.search(r"(?m)^pkgver=(.+)$", recipe).group(1)
        self.assertIn("+        os.environ['npm_package_version'] = release\n", patch)
        self.assertIn(
            f"+        os.environ['APP_BUILD_HASH'] = {{'{pkgver}': "
            "'dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5'}[release]\n",
            patch,
        )
        self.assertIn("npm, 'run', 'crypto:verify'", patch)
        self.assertNotIn("APP_BUILD_HASH", recipe)

    def test_only_the_recipe_sets_the_frontend_heap_limit(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        patch = read(OPEN_WEBUI / "0003-build-frozen-frontend.patch")
        self.assertEqual(
            re.findall(r"(?m)^ *export NODE_OPTIONS=(.*)$", recipe),
            ['"--max-old-space-size=12288"'],
        )
        self.assertNotRegex(patch, r"(?m)^[+-].*max.old.space.size")

    def test_private_lock_verifier_rejects_a_locked_but_unrelated_root_swap(self):
        spec = importlib.util.spec_from_file_location(
            "verify_open_webui_private_lock_closure",
            OPEN_WEBUI / "verify-open-webui-private-lock.py",
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)

        lock = {
            "package": [
                {
                    "name": "open-webui",
                    "dependencies": [
                        {"name": "direct-root", "extra": ["feature"]},
                        {"name": "system-provider"},
                    ],
                    "optional-dependencies": {"all": [{"name": "qdrant-client"}]},
                },
                {
                    "name": "direct-root",
                    "version": "1.0",
                    "dependencies": [{"name": "transitive"}],
                    "optional-dependencies": {
                        "feature": [{"name": "feature-dependency"}]
                    },
                },
                {"name": "transitive", "version": "2.0"},
                {"name": "feature-dependency", "version": "3.0"},
                {"name": "system-provider", "version": "4.0"},
                {
                    "name": "qdrant-client",
                    "version": "1.18.0",
                    "dependencies": [{"name": "portalocker"}],
                },
                {"name": "portalocker", "version": "3.2.0"},
                {"name": "unrelated-locked-package", "version": "9.9"},
            ]
        }
        closure = verifier.target_private_closure(lock, ("system-provider",))
        self.assertEqual(
            closure,
            {
                "direct-root": "1.0",
                "feature-dependency": "3.0",
                "portalocker": "3.2.0",
                "qdrant-client": "1.18.0",
                "transitive": "2.0",
            },
        )

        swapped = dict(closure)
        del swapped["direct-root"]
        swapped["unrelated-locked-package"] = "9.9"
        with self.assertRaisesRegex(verifier.VerificationError, "closure"):
            verifier.verify_exact_closure(closure, swapped)

    def test_private_lock_verifier_binds_security_overrides_to_upstream(self):
        spec = importlib.util.spec_from_file_location(
            "verify_open_webui_private_lock_overrides",
            OPEN_WEBUI / "verify-open-webui-private-lock.py",
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)

        recorded = {
            "anyio": ("4.14.0", "4.14.2"),
            "certifi": ("2026.6.17", "2026.11.20"),
            "h2": ("4.3.0", "4.4.1"),
            "hpack": ("4.1.0", "4.2.0"),
            "mako": ("1.3.12", "1.4.3"),
            "multidict": ("6.7.1", "6.9.1"),
            "opentelemetry-api": ("1.44.0", "1.45.3"),
            "pyasn1": ("0.6.3", "0.6.5"),
            "pypdf": ("6.21.4", "7.2.0"),
            "urllib3": ("2.7.0", "2.8.1"),
        }
        self.assertEqual(verifier.EXPECTED_SECURITY_OVERRIDES, recorded)
        constraints = read(OPEN_WEBUI / "open-webui-private-constraints.txt").splitlines()
        lock = read(OPEN_WEBUI / "open-webui-private-requirements.lock")
        readme = read(OPEN_WEBUI / "README.md")
        for name, (locked, selected) in recorded.items():
            with self.subTest(override=name):
                self.assertIn(f"{name}=={selected}", constraints)
                self.assertIn(f"\n{name}=={selected} \\\n", lock)
                self.assertRegex(
                    readme,
                    rf"(?m)^\| `{name}` \| {re.escape(locked)} \| {re.escape(selected)} "
                    r"\| GHSA-",
                )

        overrides = {"anyio": ("4.14.0", "4.14.2")}
        upstream = {"anyio": "4.14.0", "idna": "3.10"}
        selected = verifier.apply_security_overrides(upstream, overrides)
        self.assertEqual(selected, {"anyio": "4.14.2", "idna": "3.10"})
        self.assertEqual(upstream["anyio"], "4.14.0")
        verifier.verify_exact_closure(selected, {"anyio": "4.14.2", "idna": "3.10"})

        with self.assertRaisesRegex(verifier.VerificationError, "drifted=\\['anyio'\\]"):
            verifier.verify_exact_closure(selected, dict(upstream))
        for stale in ({"anyio": "4.14.1", "idna": "3.10"}, {"idna": "3.10"}):
            with self.subTest(stale=stale), self.assertRaisesRegex(
                verifier.VerificationError, "security override for anyio"
            ):
                verifier.apply_security_overrides(stale, overrides)

        # The overrides must flow through verify_upstream_binding, the path main() uses:
        # only each replacement version satisfies it, never an arbitrary one.
        target = {"idna": "3.10"} | {name: pair[0] for name, pair in recorded.items()}
        accepted = {"idna": "3.10"} | {name: pair[1] for name, pair in recorded.items()}
        with mock.patch.object(verifier, "remove_chromadb_closure", return_value=target):
            verifier.verify_upstream_binding({}, accepted)
            for name, (locked, selected) in recorded.items():
                for version in (locked, f"{selected}.1"):
                    with self.subTest(override=name, version=version), self.assertRaisesRegex(
                        verifier.VerificationError, rf"drifted=\['{name}'\]"
                    ):
                        verifier.verify_upstream_binding({}, accepted | {name: version})

    def test_provider_boundary_rejects_missing_system_file_inventories(self):
        verifier_path = OPEN_WEBUI / "verify-open-webui-provider-boundary.py"
        spec = importlib.util.spec_from_file_location(
            "verify_open_webui_provider_boundary", verifier_path
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)

        class DistributionWithoutFiles:
            entry_points = ()

            def __init__(self, files):
                self.files = files

        for inventory in (None, ()):
            with self.subTest(inventory=inventory), mock.patch.object(
                verifier.importlib.metadata,
                "distribution",
                return_value=DistributionWithoutFiles(inventory),
            ), self.assertRaisesRegex(RuntimeError, "file inventory"):
                verifier.provider_payload()

    def test_private_install_drops_uv_build_metadata(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")

        self.assertIn('rm -f "${_site}/.lock"', recipe)
        self.assertIn(
            'find "${_site}" -type f -name uv_cache.json -delete',
            recipe,
        )

    def test_source_patches_are_narrow_and_runtime_is_uds_only(self):
        python_patch = read(OPEN_WEBUI / "0001-support-python-3.14.patch")
        provider_patch = read(OPEN_WEBUI / "0002-use-system-ml-stack.patch")
        uds_patch = read(OPEN_WEBUI / "0004-support-unix-socket.patch")
        service = read(OPEN_WEBUI / "open-webui.service")
        environment = read(OPEN_WEBUI / "open-webui.env")

        self.assertIn('< 3.15.0a1', python_patch)
        self.assertNotIn("pydantic", python_patch.casefold())
        self.assertNotIn("psycopg", python_patch.casefold())
        for dependency in ("transformers", "sentence-transformers", "rapidocr", "onnxruntime"):
            self.assertIn(f'-    "{dependency}', provider_patch)
        self.assertIn("--uds", uds_patch)
        self.assertIn("serve --uds /run/open-webui/open-webui.sock", service)
        self.assertNotIn("--host", service)
        self.assertNotIn("--port", service)
        self.assertNotIn("OPEN_WEBUI_HOST", environment)
        self.assertNotIn("OPEN_WEBUI_PORT", environment)
        self.assertIn("STATIC_DIR=/var/lib/open-webui/static", environment)

    def test_runtime_credentials_are_automatic_and_fail_closed(self):
        service = read(OPEN_WEBUI / "open-webui.service")
        wrapper = read(OPEN_WEBUI / "open-webui-wrapper")

        for credential in (
            "webui-secret-key",
            "oauth-client-info-encryption-key",
            "oauth-session-token-encryption-key",
            "valkey-url",
            "qdrant-runtime-api-key",
        ):
            self.assertIn(f"LoadCredentialEncrypted={credential}:", service)
            self.assertIn(credential, wrapper)
        self.assertIn(
            "LoadCredential=session-epoch:/var/lib/open-webui-session-epoch/current",
            service,
        )
        self.assertIn(
            'CREDENTIAL_NAME = "session-epoch"',
            read(OPEN_WEBUI / "0006-enforce-session-epoch.patch"),
        )
        self.assertIn("CREDENTIALS_DIRECTORY", wrapper)
        self.assertIn("exit 78", wrapper)
        # The service loads exactly these credentials: no administrative
        # identity, and Open WebUI stores no secret for its model connections.
        self.assertEqual(
            re.findall(r"(?m)^LoadCredential(?:Encrypted)?=([^:]+):", service),
            [
                "webui-secret-key",
                "oauth-client-info-encryption-key",
                "oauth-session-token-encryption-key",
                "valkey-url",
                "qdrant-runtime-api-key",
                "session-epoch",
            ],
        )
        self.assertEqual(
            re.findall(r"(?m)^\s*load_credential (\S+) ", wrapper),
            [
                "webui-secret-key",
                "oauth-client-info-encryption-key",
                "oauth-session-token-encryption-key",
                "valkey-url",
                "qdrant-runtime-api-key",
                "admin-email",
                "admin-name",
                "admin-bootstrap-password",
            ],
        )
        for key in (
            "EMBEDDING_OPENAI_API_KEY",
            "EMBEDDING_OLLAMA_API_KEY",
            "EMBEDDING_AZURE_OPENAI_API_KEY",
            "EXTERNAL_RERANKER_API_KEY",
            "RAG_OPENAI_API_KEY",
            "RAG_OLLAMA_API_KEY",
            "RAG_AZURE_OPENAI_API_KEY",
            "RAG_EXTERNAL_RERANKER_API_KEY",
        ):
            self.assertNotIn(key, wrapper, key)
        self.assertEqual(
            re.findall(r"(?m)^IPAddressDeny=(.*)$", service),
            ["any"],
        )
        self.assertEqual(
            re.findall(r"(?m)^IPAddressAllow=(.*)$", service),
            ["localhost 100.64.0.0/10 fd7a:115c:a1e0::/48"],
        )

    def test_stable_signing_and_encryption_authorities_must_be_distinct(self):
        wrapper = OPEN_WEBUI / "open-webui-wrapper"
        credential_values = {
            "webui-secret-key": "repeated-stable-secret",
            "oauth-client-info-encryption-key": "repeated-stable-secret",
            "oauth-session-token-encryption-key": "independent-session-secret",
            "valkey-url": "redis://open-webui@127.0.0.1:6379/0",
            "qdrant-runtime-api-key": "qdrant-runtime-only",
        }
        with tempfile.TemporaryDirectory() as directory:
            credential_directory = Path(directory)
            for credential_name, value in credential_values.items():
                (credential_directory / credential_name).write_text(value, encoding="utf-8")
            result = subprocess.run(
                ["/bin/sh", str(wrapper), "--version"],
                env={**os.environ, "CREDENTIALS_DIRECTORY": directory},
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(result.returncode, 78)
        self.assertIn("must be pairwise distinct", result.stderr)
        for value in credential_values.values():
            self.assertNotIn(value, result.stderr)

    def test_packaged_defaults_close_signup_and_server_code_installation(self):
        environment = environment_assignments(read(OPEN_WEBUI / "open-webui.env"))

        for key, value in (
            ("WEBUI_AUTH", "true"),
            ("ENABLE_SIGNUP", "false"),
            ("DEFAULT_USER_ROLE", "pending"),
            ("WEBUI_SESSION_COOKIE_SECURE", "true"),
            ("WEBUI_SESSION_COOKIE_SAME_SITE", "strict"),
            ("ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS", "false"),
            ("ENABLE_VERSION_UPDATE_CHECK", "false"),
            ("OFFLINE_MODE", "true"),
            ("ENABLE_RUNTIMES", "false"),
            ("ENABLE_API_KEYS", "false"),
            ("ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS", "true"),
            ("API_KEYS_ALLOWED_ENDPOINTS", "/api/v1/mcp"),
            ("UVICORN_WORKERS", "1"),
            ("ENABLE_PROFILE_IMAGE_URL_FORWARDING", "false"),
            ("ENABLE_LOCAL_WEB_FETCH", "false"),
            ("AIOHTTP_CLIENT_ALLOW_REDIRECTS", "false"),
            ("ENABLE_CODE_EXECUTION", "false"),
            ("ENABLE_CODE_INTERPRETER", "false"),
            ("ENABLE_AUTOMATIONS", "false"),
            ("USER_PERMISSIONS_FEATURES_AUTOMATIONS", "false"),
            ("ENABLE_PROGRAMMATIC_TOOL_CALLING", "false"),
            ("ENABLE_TOOL_SANDBOX", "false"),
            ("VECTOR_DB", "qdrant"),
            ("QDRANT_COLLECTION_PREFIX", "open-webui-rag-v1"),
            ("ENABLE_QDRANT_MULTITENANCY_MODE", "true"),
            ("ENABLE_STAR_SESSIONS_MIDDLEWARE", "true"),
            ("WEBSOCKET_MANAGER", "redis"),
            # No default model peer: neither Ollama nor api.openai.com.
            ("ENABLE_OLLAMA_API", "false"),
            ("ENABLE_OPENAI_API", "false"),
            # The 0005 RAG gate qualifies only an external reranker, refuses
            # non-hybrid retrieval, and refuses a reranker without a finite
            # positive timeout, so these stay packaged.
            ("RAG_RERANKING_ENGINE", "external"),
            ("ENABLE_RAG_HYBRID_SEARCH", "true"),
            ("RAG_EXTERNAL_RERANKER_TIMEOUT", "30"),
        ):
            self.assertEqual(environment.get(key), value, key)

    def test_household_settings_live_only_in_the_example_profile(self):
        packaged = environment_assignments(read(OPEN_WEBUI / "open-webui.env"))
        example_text = read(OPEN_WEBUI / "household.env.example")
        example = environment_assignments(example_text)

        self.assertEqual(set(packaged), PACKAGED_DEFAULT_KEYS)
        self.assertEqual(set(example), HOUSEHOLD_PROFILE_KEYS)
        # The profile overrides exactly one packaged value: it turns on the
        # household's OpenAI-compatible connection.
        self.assertEqual(set(packaged) & set(example), {"ENABLE_OPENAI_API"})
        self.assertEqual(
            PACKAGED_DEFAULT_KEYS & HOUSEHOLD_PROFILE_KEYS, {"ENABLE_OPENAI_API"}
        )
        self.assertEqual(packaged["ENABLE_OPENAI_API"], "false")
        self.assertEqual(example["ENABLE_OPENAI_API"], "true")
        for key in (
            "RAG_RERANKING_ENGINE",
            "ENABLE_RAG_HYBRID_SEARCH",
            "RAG_EXTERNAL_RERANKER_TIMEOUT",
        ):
            self.assertNotIn(key, example, key)
        # The packaged defaults name no model provider: the only URL they
        # carry is the package's own Qdrant dependency.
        self.assertEqual(
            {key for key, value in packaged.items() if re.match(r"https?://", value)},
            {"QDRANT_URI"},
        )
        for key, suffix in (
            ("OPENAI_API_BASE_URLS", "/api/v1"),
            ("RAG_OPENAI_API_BASE_URL", "/api/v1"),
            ("RAG_EXTERNAL_RERANKER_URL", "/api/v1/rerank"),
        ):
            self.assertEqual(example[key], f"<lemond>{suffix}", key)
        self.assertEqual(example["OPENAI_API_KEYS"], "")
        self.assertEqual(example["RAG_EMBEDDING_ENGINE"], "openai")
        self.assertEqual(example["RAG_RERANKING_MODEL"], "zerank-2-GGUF")
        # The canonical origin is documented but never set by the example.
        for key in ("WEBUI_URL", "CORS_ALLOW_ORIGIN"):
            self.assertNotIn(key, packaged, key)
            self.assertNotIn(key, example, key)
            self.assertIn(f"#{key}=https://<name>.<tailnet>.ts.net", example_text)

    def test_household_example_carries_no_private_data(self):
        text = read(OPEN_WEBUI / "household.env.example")
        example = environment_assignments(text)

        self.assertIsNone(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text))
        self.assertNotIn("::", text)
        self.assertNotIn("localhost", text.casefold())
        self.assertIsNone(re.search(r"[0-9a-f]{32}", text.casefold()))
        # Every origin is a placeholder.
        for origin in re.findall(r"[a-z][a-z0-9+.-]*://[^/\s]+", text):
            self.assertEqual(origin, "https://<name>.<tailnet>.ts.net")
        for key, value in example.items():
            if "://" in value or re.search(r"<[a-z]+>", value):
                self.assertTrue(value.startswith("<lemond>/"), key)
                self.assertEqual(re.findall(r"<([a-z]+)>", value), ["lemond"], key)
            self.assertIsNone(re.search(r"[A-Za-z0-9_+/=-]{32,}", value), key)
            if key.endswith(("_KEY", "_KEYS", "_SECRET", "_TOKEN", "_PASSWORD")):
                self.assertEqual(value, "", key)

    def test_proxy_group_can_reach_the_socket_directory(self):
        settings = {}
        for line in read(OPEN_WEBUI / "open-webui.service").splitlines():
            if "=" in line and not line.lstrip().startswith(("#", ";")):
                key, _, value = line.partition("=")
                settings.setdefault(key.strip(), []).append(value.strip())
        rules = [
            line.split()
            for line in read(OPEN_WEBUI / "open-webui.tmpfiles").splitlines()
            if line and not line.startswith("#")
        ]

        # The setgid bit gives the socket the directory's group.
        self.assertEqual(
            [rule for rule in rules if rule[1].startswith("/run")],
            [["d", "/run/open-webui", "2750", "open-webui", "open-webui-proxy", "-"]],
        )
        # With RuntimeDirectory=, systemd resets the directory's group and mode
        # for every command, after any step that changes them.
        self.assertEqual([key for key in settings if key.startswith("RuntimeDirectory")], [])
        # The service's main group keeps the proxy group out of its data.
        self.assertEqual(settings["User"], ["open-webui"])
        self.assertEqual(settings["Group"], ["open-webui"])
        self.assertEqual(settings["ProtectSystem"], ["strict"])
        # Without "-", a missing directory stops the unit before the step that
        # creates it.
        self.assertEqual(
            settings["ReadWritePaths"], ["/var/lib/open-webui -/run/open-webui"]
        )
        self.assertNotIn("ExecStartPost", settings)

    def test_recipe_installs_the_tmpfiles_rules_the_unit_names(self):
        self.assertIn(
            'install -Dm644 "${srcdir}/open-webui.tmpfiles" \\\n'
            '    "${pkgdir}/usr/lib/tmpfiles.d/open-webui.conf"',
            read(OPEN_WEBUI / "PKGBUILD"),
        )
        self.assertIn(
            "\nExecStartPre=+/usr/bin/systemd-tmpfiles --create"
            " --prefix=/run/open-webui open-webui.conf\n",
            read(OPEN_WEBUI / "open-webui.service"),
        )

    def test_service_reads_the_optional_household_profile_last(self):
        service = read(OPEN_WEBUI / "open-webui.service")
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        source_info = read(OPEN_WEBUI / ".SRCINFO")

        # A missing profile is ignored, so a vanilla install still starts; the
        # profile comes second, so its values override the packaged defaults.
        self.assertEqual(
            re.findall(r"(?m)^EnvironmentFile=(.*)$", service),
            ["/etc/open-webui/open-webui.env", f"-{HOUSEHOLD_PROFILE}"],
        )
        self.assertIn("'household.env.example'", recipe)
        self.assertIn("source = household.env.example", source_info)
        self.assertIn(
            'install -Dm644 "${srcdir}/household.env.example" \\\n'
            f'    "${{pkgdir}}{HOUSEHOLD_EXAMPLE}"',
            recipe,
        )
        # The package never ships or claims the live profile.
        self.assertIn("backup=('etc/open-webui/open-webui.env')", recipe)
        self.assertNotIn("etc/open-webui/household.env", recipe)
        self.assertNotIn("etc/open-webui/household.env", source_info)

    def test_service_refuses_a_household_profile_it_cannot_read(self):
        service = read(OPEN_WEBUI / "open-webui.service")

        # The guard runs first and as the service user (no "+" prefix), before
        # the privileged socket-directory step.
        self.assertEqual(
            re.findall(r"(?m)^ExecStartPre=.*$", service),
            [
                HOUSEHOLD_PROFILE_GUARD,
                "ExecStartPre=+/usr/bin/systemd-tmpfiles --create"
                " --prefix=/run/open-webui open-webui.conf",
            ],
        )
        # systemd would expand "$" and "%" in an Exec line.
        self.assertNotIn("$", HOUSEHOLD_PROFILE_GUARD)
        self.assertNotIn("%", HOUSEHOLD_PROFILE_GUARD)

    def test_household_profile_guard_passes_only_a_missing_or_readable_file(self):
        argv = household_profile_guard(read(OPEN_WEBUI / "open-webui.service"))
        self.assertEqual(argv[:2], ["/bin/sh", "-c"])
        self.assertEqual(len(argv), 3)

        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "household.env"
            script = argv[2].replace(HOUSEHOLD_PROFILE, str(profile))
            self.assertNotIn(HOUSEHOLD_PROFILE, script)

            def guard() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [argv[0], argv[1], script],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            def refused(case: str) -> None:
                result = guard()
                self.assertEqual(result.returncode, 1, case)
                self.assertEqual(
                    result.stderr,
                    f"open-webui: {profile} exists but is not a file this service can read\n",
                    case,
                )

            with self.subTest("missing"):
                result = guard()
                self.assertEqual((result.returncode, result.stderr), (0, ""))

            profile.write_text("ENABLE_OPENAI_API=true\n", encoding="utf-8")
            profile.chmod(0o640)
            with self.subTest("readable"):
                result = guard()
                self.assertEqual((result.returncode, result.stderr), (0, ""))

            profile.chmod(0o000)
            with self.subTest("unreadable"):
                if os.geteuid() == 0:
                    self.skipTest("root can read a mode-0000 file")
                refused("unreadable")
            profile.chmod(0o600)
            profile.unlink()

            profile.mkdir()
            with self.subTest("directory"):
                refused("directory")
            profile.rmdir()

            profile.symlink_to(Path(directory) / "missing")
            with self.subTest("dangling symlink"):
                refused("dangling symlink")

    def test_public_text_keeps_no_connection_credential_wording(self):
        for path in (
            OPEN_WEBUI / "README.md",
            OPEN_WEBUI / "open-webui.env",
            OPEN_WEBUI / "household.env.example",
            REPO_ROOT / "docs" / "maintainers" / "open-webui-household-envelope.md",
            REPO_ROOT / "docs" / "maintainers" / "lemonade-provider-port-status-2026-08-19.md",
        ):
            self.assertNotIn("uses no credential", read(path), path.name)
        # The README scopes the generic phrase to an empty key, and the
        # example's key comment says where a key set there is stored and names
        # the environment-only RAG key variables for a provider that requires a
        # key. Both are generic: neither names the model server or states its
        # key needs.
        readme = read(OPEN_WEBUI / "README.md")
        secret_bullet = next(
            bullet for bullet in readme.split("\n- ") if "stores no secret" in bullet
        )
        self.assertIn(
            "Open WebUI stores no secret for its model connections while the"
            " profile's `OPENAI_API_KEYS` is empty; a key set there becomes a"
            " persistent setting in its database.",
            " ".join(secret_bullet.split()),
        )
        example = read(OPEN_WEBUI / "household.env.example")
        key_comments = re.findall(r"(?m)((?:^#.*\n)+)OPENAI_API_KEYS=\n", example)
        self.assertEqual(
            key_comments,
            [
                "# OPENAI_API_KEYS: set to the provider's API key if it requires"
                " one; otherwise\n# leave empty. A key set here is a persistent"
                " setting: the first start stores\n# it in Open WebUI's database,"
                " not in a systemd credential.\n"
                "# If the embedding or reranking provider requires a key, set\n"
                "# EMBEDDING_OPENAI_API_KEY (or EMBEDDING_OLLAMA_API_KEY /\n"
                "# EMBEDDING_AZURE_OPENAI_API_KEY for those engines) or\n"
                "# EXTERNAL_RERANKER_API_KEY here, and leave the legacy RAG_* key"
                " names unset\n# (environment-only: Open WebUI never stores them"
                " in its database, returns\n# them from its APIs, or shows them"
                " in its document settings form).\n"
            ],
        )
        packaged = environment_assignments(read(OPEN_WEBUI / "open-webui.env"))
        example_values = environment_assignments(example)
        for key in (
            "EMBEDDING_OPENAI_API_KEY",
            "EMBEDDING_OLLAMA_API_KEY",
            "EMBEDDING_AZURE_OPENAI_API_KEY",
            "EXTERNAL_RERANKER_API_KEY",
            "RAG_OPENAI_API_KEY",
            "RAG_OLLAMA_API_KEY",
            "RAG_AZURE_OPENAI_API_KEY",
            "RAG_EXTERNAL_RERANKER_API_KEY",
        ):
            self.assertNotIn(key, packaged, key)
            self.assertNotIn(key, example_values, key)
        for text in (secret_bullet, *key_comments):
            self.assertIsNone(re.search(r"lemonade|lemond", text, re.IGNORECASE))
        self.assertNotIn("stores no secret", example)

    def test_embedding_prefixes_are_the_zembed_wrapper_heads(self):
        packaged = environment_assignments(read(OPEN_WEBUI / "open-webui.env"))
        example = environment_assignments(read(OPEN_WEBUI / "household.env.example"))
        provider_path = REPO_ROOT / "tools" / "fixtures" / "open-webui-household" / "provider.py"
        spec = importlib.util.spec_from_file_location("open_webui_household_provider", provider_path)
        provider = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(provider)

        # No JSON discriminator: the wrapper heads travel as text prefixes.
        self.assertNotIn("RAG_EMBEDDING_PREFIX_FIELD_NAME", packaged)
        self.assertNotIn("RAG_EMBEDDING_PREFIX_FIELD_NAME", example)
        for setting, input_type in (
            ("RAG_EMBEDDING_QUERY_PREFIX", "query"),
            ("RAG_EMBEDDING_CONTENT_PREFIX", "document"),
        ):
            self.assertNotIn(setting, packaged)
            # systemd reads a double-quoted EnvironmentFile value across lines.
            prefix = example[setting]
            # Open WebUI 0.14.3 joins a text prefix as f"{prefix}{text}".
            text = "household canary"
            self.assertTrue(
                provider.format_zembed_input(text, input_type).startswith(f"{prefix}{text}"),
                setting,
            )
            self.assertEqual(prefix, f"<|im_start|>system\n{input_type}<|im_end|>\n<|im_start|>user\n")

    def test_recipe_ships_the_default_tokenizer_data(self):
        url = (
            "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
        )
        digest = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
        installed = "/usr/share/open-webui/cl100k_base.tiktoken"
        listed: dict[str, list[str]] = {"source": [], "sha256sums": []}
        for line in read(OPEN_WEBUI / ".SRCINFO").splitlines():
            key, _, value = line.strip().partition(" = ")
            if key in listed:
                listed[key].append(value)
        self.assertEqual(len(listed["source"]), len(listed["sha256sums"]))
        self.assertEqual(
            dict(zip(listed["source"], listed["sha256sums"]))[url], digest
        )
        self.assertIn(
            'install -Dm644 "${srcdir}/cl100k_base.tiktoken" \\\n'
            f'    "${{pkgdir}}{installed}"',
            read(OPEN_WEBUI / "PKGBUILD"),
        )

        # tiktoken finds an encoding in its cache under the SHA-1 of the URL.
        cache = environment_assignments(read(OPEN_WEBUI / "open-webui.env"))[
            "TIKTOKEN_CACHE_DIR"
        ]
        name = hashlib.sha1(url.encode()).hexdigest()
        rules = read(OPEN_WEBUI / "open-webui.tmpfiles").splitlines()
        folder = f"d {cache} 0750 open-webui open-webui -"
        link = f"L {cache}/{name} - - - - {installed}"
        self.assertLess(rules.index(folder), rules.index(link))

        # Both closure archives are published, and neither carries the data.
        for closure_input in (
            "open-webui-private-requirements.lock",
            "npm-offline-closure-manifest.json",
            "npm-offline-closure.py",
            "python-offline-closure.py",
        ):
            with self.subTest(closure_input):
                text = read(OPEN_WEBUI / closure_input)
                self.assertNotIn("cl100k_base", text)
                self.assertNotIn(digest, text)

    def test_session_epoch_state_is_root_owned_and_outside_restore_state(self):
        tmpfiles = read(OPEN_WEBUI / "open-webui.tmpfiles")
        service = read(OPEN_WEBUI / "open-webui.service")

        self.assertIn(
            "d /var/lib/open-webui-session-epoch 0700 root root -",
            tmpfiles,
        )
        self.assertIn(
            "LoadCredential=session-epoch:/var/lib/open-webui-session-epoch/current",
            service,
        )
        self.assertNotIn("StateDirectory=open-webui-session-epoch", service)

    def test_operator_notes_describe_only_the_disposable_candidate(self):
        notes = read(OPEN_WEBUI / "README.md")

        self.assertIn("Open WebUI 0.14.3", notes)
        self.assertIn("not approved for production activation or publication", notes)
        self.assertIn("/run/open-webui/open-webui.sock", notes)
        self.assertIn("open-webui-session-epoch-ledger reserve", notes)
        self.assertIn("open-webui-commission-admin", notes)
        for collection in ("memories", "knowledge", "files", "web-search", "hash-based"):
            self.assertIn(f"open-webui-rag-v1_{collection}", notes)
        self.assertIn("create or reset collections", notes)
        self.assertIn("closure archives are immutable", notes)
        self.assertIn("`makepkg` sources", notes)
        self.assertIn("npm ci --offline", notes)
        self.assertIn("uv --offline --no-index --require-hashes", notes)
        self.assertIn("integrated provider, restore, and rollback evidence", notes)
        self.assertIn("## Household Profile", notes)
        self.assertIn(
            "sudo test ! -e /etc/open-webui/household.env &&\n"
            "  sudo install -m 0640 -g open-webui /usr/share/open-webui/household.env.example"
            " /etc/open-webui/household.env\n"
            "sudoedit /etc/open-webui/household.env\n",
            notes,
        )
        self.assertIn("-p EnvironmentFile=/etc/open-webui/household.env", notes)
        # The unit retries a refused start every five seconds, so the section
        # says to stop it before fixing the profile.
        self.assertIn(
            "\nRestart=on-failure\nRestartSec=5s\n", read(OPEN_WEBUI / "open-webui.service")
        )
        household = notes.split("## Household Profile\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn(
            "systemd retries a refused start every five seconds", " ".join(household.split())
        )
        self.assertIn("`sudo systemctl stop open-webui.service`", household)
        # A browser chat's request returns before the gate refuses it, so the
        # gate bullets name the 503 detail, not an HTTP status the chat gets.
        flat_notes = " ".join(notes.split())
        self.assertIn("is refused with the gate's 503 detail", flat_notes)
        self.assertIn("fails with the same 503 detail instead", flat_notes)
        self.assertNotIn("returns that 503", flat_notes)
        self.assertIn("IPAddressAllow=localhost 100.64.0.0/10 fd7a:115c:a1e0::/48", notes)
        self.assertIn("shared address space (RFC 6598)", flat_notes)
        self.assertIn("admits those computers too", flat_notes)
        self.assertIn("ENABLE_LOCAL_WEB_FETCH=false", notes)
        self.assertIn("AIOHTTP_CLIENT_ALLOW_REDIRECTS=false", notes)
        self.assertIn("redirects are not followed", flat_notes)
        self.assertIn(
            "For a YouTube link, the settings cover only the link itself, not the "
            "requests of the library that loads the transcript.",
            flat_notes,
        )
        self.assertIn("by default it loads no web pages or transcripts", flat_notes)
        self.assertIn(
            "profile-image URL forwarding, code execution/interpreter", flat_notes
        )
        self.assertNotIn("non-loopback IP egress", flat_notes)
        self.assertNotIn("127.0.0.1:13305", notes)
        self.assertNotIn("0.9.5", notes)
        self.assertNotIn("127.0.0.1:8080", notes)
        self.assertNotIn("enable --now", notes)

    def test_tailnet_sidecar_is_unprivileged_nameless_and_private(self):
        recipe = read(OPEN_WEBUI / "PKGBUILD")
        values = {}
        section = None
        unit_lines = read(OPEN_WEBUI / "open-webui-tailnet.service").splitlines()
        self.assertFalse([line for line in unit_lines if line.rstrip().endswith("\\")])
        for line in unit_lines:
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("["):
                section = line.strip("[]")
                continue
            key, _, value = line.partition("=")
            values.setdefault((section, key.strip()), []).append(value.strip())

        self.assertIn("'open-webui-tailnet.service'", recipe)
        self.assertIn(
            '"${pkgdir}/usr/lib/systemd/system/open-webui-tailnet.service"',
            recipe,
        )
        self.assertRegex(recipe, r"'tailscale: [^']+'")
        self.assertNotIn("'tailscale'", recipe.split("optdepends=")[0])
        for section, key, value in (
            ("Unit", "After", "network-online.target"),
            ("Unit", "Wants", "network-online.target"),
            ("Service", "DynamicUser", "yes"),
            ("Service", "SupplementaryGroups", "open-webui-proxy"),
            ("Service", "StateDirectory", "open-webui-tailnet"),
            ("Service", "RuntimeDirectory", "open-webui-tailnet"),
            ("Service", "Environment", "TS_NO_LOGS_NO_SUPPORT=true"),
            ("Service", "ProtectSystem", "strict"),
            ("Service", "ProtectHome", "yes"),
            ("Service", "NoNewPrivileges", "yes"),
            ("Service", "CapabilityBoundingSet", ""),
            ("Service", "AmbientCapabilities", ""),
            ("Service", "IPAddressDeny", "127.0.0.1 ::1"),
            ("Service", "Restart", "on-failure"),
            (
                "Service",
                "ExecStart",
                "/usr/bin/tailscaled"
                " --statedir=%S/open-webui-tailnet"
                " --socket=%t/open-webui-tailnet/tailscaled.sock"
                " --tun=userspace-networking --port=0",
            ),
        ):
            self.assertEqual(values.get((section, key)), [value], key)
        pinned_service_keys = {
            "DynamicUser",
            "Environment",
            "CapabilityBoundingSet",
            "AmbientCapabilities",
            "IPAddressDeny",
        }
        keys = [key for _, key in values]
        for key in pinned_service_keys:
            self.assertEqual(keys.count(key), 1, key)
        self.assertEqual([key for key in keys if key.startswith("Exec")], ["ExecStart"])
        self.assertFalse(
            set(keys)
            & {"User", "Group", "UnsetEnvironment", "EnvironmentFile", "IPAddressAllow"}
        )
        for (_, key), entries in values.items():
            for entry in entries:
                for forbidden in ("--hostname", "tag:", ".ts.net"):
                    self.assertNotIn(forbidden, entry, key)

    def test_commissioning_helper_uses_uds_and_never_accepts_secret_arguments(self):
        helper = read(OPEN_WEBUI / "open-webui-commission-admin")

        self.assertIn("AF_UNIX", helper)
        self.assertIn("CREDENTIALS_DIRECTORY", helper)
        self.assertIn("/api/v1/auths/signin", helper)
        self.assertIn("/api/v1/auths/update/password", helper)
        self.assertIn("/api/v1/users/", helper)
        self.assertIn("/api/config", helper)
        self.assertIn('credential("admin-name")', helper)
        self.assertIn('intended.get("name")', helper)
        self.assertNotIn("argparse", helper)
        self.assertNotRegex(helper, r"sys\.argv\[[1-9]")


def load_commissioning_helper():
    path = OPEN_WEBUI / "open-webui-commission-admin"
    loader = importlib.machinery.SourceFileLoader(
        "open_webui_commission_admin", str(path)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeClock:
    """A wall clock that moves only when the code under test sleeps."""

    def __init__(self, now: float):
        self.now = now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        self.now += seconds


class FakeOpenWebUI:
    """The 0.11.4 auth routes the helper calls, served on a real Unix socket.

    A password change records its whole second and rejects every token whose
    whole-second iat is at or before it, as upstream is_valid_token does in
    backend/open_webui/utils/auth.py.
    """

    def __init__(self, clock: FakeClock, email: str, name: str, password: str):
        self.clock = clock
        self.email = email
        self.name = name
        self.password = password
        self.revoked_at: int | None = None
        self.requests: list[tuple[str, str, int]] = []

    def respond(self, method, path, token, payload):
        if method == "POST" and path == "/api/v1/auths/signin":
            if payload != {"email": self.email, "password": self.password}:
                return 400, {"detail": "incorrect credentials"}
            return 200, {"token": f"admin:{int(self.clock.time())}"}
        if token is None or not token.startswith("admin:"):
            return 401, {"detail": "Not authenticated"}
        issued_at = int(token.removeprefix("admin:"))
        if self.revoked_at is not None and issued_at <= self.revoked_at:
            return 401, {"detail": "Invalid token"}
        if method == "POST" and path == "/api/v1/auths/update/password":
            if payload is None or payload.get("password") != self.password:
                return 400, {"detail": "incorrect password"}
            self.password = payload["new_password"]
            self.revoked_at = int(self.clock.time())
            return 200, True
        if method == "GET" and path == "/api/v1/users/":
            user = {"email": self.email, "name": self.name, "role": "admin"}
            return 200, {"total": 1, "users": [user]}
        if method == "GET" and path == "/api/config":
            return 200, {"features": {"enable_signup": False}}
        return 404, {"detail": "Not Found"}

    def handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _dispatch(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length)) if length else None
                authorization = self.headers.get("Authorization", "")
                token = authorization.removeprefix("Bearer ") or None
                status, body = fake.respond(self.command, self.path, token, payload)
                fake.requests.append((self.command, self.path, status))
                encoded = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            do_GET = _dispatch
            do_POST = _dispatch

            def log_message(self, _format, *_args):
                return

        return Handler


@contextlib.contextmanager
def serving_unix_socket(socket_path: Path, handler):
    server = socketserver.ThreadingUnixStreamServer(str(socket_path), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class CommissioningHelperTests(unittest.TestCase):
    def test_final_session_outlives_the_password_change_revocation(self):
        helper = load_commissioning_helper()
        # Start mid-second so every request before the helper's wait falls in
        # the second that the password change revokes.
        start = 1_790_000_000.25
        clock = FakeClock(start)
        server = FakeOpenWebUI(
            clock, "admin@example.invalid", "Administrator", "bootstrap-secret"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credentials = root / "credentials"
            credentials.mkdir()
            for name, value in (
                ("admin-email", "Admin@Example.invalid"),
                ("admin-name", "Administrator"),
                ("admin-bootstrap-password", "bootstrap-secret"),
                ("admin-final-password", "final-secret"),
            ):
                (credentials / name).write_text(f"{value}\n", encoding="utf-8")
            socket_path = root / "open-webui.sock"
            environment = {
                "CREDENTIALS_DIRECTORY": str(credentials),
                "OPEN_WEBUI_SOCKET": str(socket_path),
            }
            with (
                serving_unix_socket(socket_path, server.handler()),
                mock.patch.dict(os.environ, environment),
                mock.patch.object(helper, "time", clock),
                contextlib.redirect_stdout(open(os.devnull, "w")),
            ):
                self.assertEqual(helper.main(), 0)

        self.assertEqual(server.password, "final-secret")
        self.assertNotIn(401, [status for _, _, status in server.requests])
        self.assertEqual(
            server.requests[-2:],
            [("GET", "/api/v1/users/", 200), ("GET", "/api/config", 200)],
        )
        # The helper waits out only the rest of the revoked second.
        self.assertLess(clock.now - start, 1.0)


class RapidOCRPackageContractTests(unittest.TestCase):
    def test_recipe_binds_commit_models_and_successor_boundary(self):
        recipe = read(RAPIDOCR / "PKGBUILD")

        self.assertIn("pkgname=python-rapidocr", recipe)
        self.assertIn("pkgver=3.9.2", recipe)
        self.assertIn("095232a4c94f7f0e6600ba5bba1177010ad696d4", recipe)
        for digest in (
            "be524502995f5a2628b777daa6cf37d207aa7a6d9d3488c942338ff3698aef5f",
            "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f",
            "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
            "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884",
        ):
            self.assertIn(digest, recipe)
        self.assertIn("'python-onnxruntime'", recipe)
        self.assertIn("conflicts=('python-rapidocr-onnxruntime')", recipe)
        self.assertIn("replaces=('python-rapidocr-onnxruntime')", recipe)
        self.assertNotIn("provides=", recipe)
        self.assertNotIn("'SKIP'", recipe)
        self.assertIn("patch --fuzz=0", recipe)
        self.assertNotIn("/etc/rapidocr", recipe)
        self.assertIn("rapidocr/models", recipe)


if __name__ == "__main__":
    unittest.main()
