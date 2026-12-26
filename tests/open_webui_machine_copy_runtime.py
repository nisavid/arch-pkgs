"""Import Open WebUI 0.14.3's coding-agent runner, patched as the recipe patches it.

The tree is the gate runtime's, which carries 0005, plus a supplemental archive
and patch 0015. The runner and the module that talks to a connected computer
run as they are. A StandInMachine takes the computer's place: it lives in the
test process and keeps what it is sent, so no test opens a connection.
"""

import hashlib
import subprocess
import tarfile
from pathlib import Path
from urllib.parse import urlsplit

from tests.open_webui_household_source_fixture import FIXTURE_ROOT
from tests.open_webui_rag_gate_runtime import (
    PACKAGE_DIR,
    REAL_MODULES,
    PatchedOpenWebUI,
)

COPY_PATCH = PACKAGE_DIR / "0015-copy-only-attached-files.patch"

# Files from the 0.14.3 sdist, byte for byte, with the open_webui-0.14.3/ prefix
# dropped: the one that 0015 changes and the one its tests run beside it. The
# archive is made as the preimage bundles are; see
# open_webui_household_source_fixture.py.
SUPPLEMENT = FIXTURE_ROOT / "open-webui-0.14.3-pristine-machine-copy.tar.gz"
SUPPLEMENT_SHA256 = "4e0139e620016ac1fe9c24eb27f71e53b3fcb43c26336b90648f8c662aeba36d"
SUPPLEMENT_FILES = frozenset(
    {
        "backend/open_webui/utils/agents/runner.py",
        "backend/open_webui/utils/machines/__init__.py",
    }
)
MACHINE_MODULES = (
    "open_webui.utils.machines",
    "open_webui.utils.agents.runner",
)


def add_supplement(source_root: Path) -> None:
    """Add the supplemental files to a materialized 0.14.3 source tree."""

    digest = hashlib.sha256(SUPPLEMENT.read_bytes()).hexdigest()
    if digest != SUPPLEMENT_SHA256:
        raise RuntimeError(f"Open WebUI machine-copy fixture digest mismatch: {digest}")
    with tarfile.open(SUPPLEMENT, mode="r:gz") as archive:
        members = archive.getmembers()
        files = frozenset(member.name for member in members if member.isfile())
        if files != SUPPLEMENT_FILES:
            raise RuntimeError("Open WebUI machine-copy fixture member set mismatch")
        if any(not (member.isfile() or member.isdir()) for member in members):
            raise RuntimeError(
                "Open WebUI machine-copy fixture contains an unsafe member"
            )
        archive.extractall(source_root, filter="data")
    if any(not (source_root / relative).is_file() for relative in files):
        raise RuntimeError("Open WebUI machine-copy fixture extraction is incomplete")


class MachineCopyOpenWebUI(PatchedOpenWebUI):
    """The 0005 tree with 0015 applied, and its runner and machine module."""

    real_modules = (*REAL_MODULES, *MACHINE_MODULES)

    def _patched_backend(self) -> Path:
        backend = super()._patched_backend()
        add_supplement(self.source)
        subprocess.run(
            ["git", "apply", str(COPY_PATCH)],
            cwd=self.source,
            text=True,
            capture_output=True,
            timeout=20,
            check=True,
        )
        return backend


class FormData:
    """An upload body. It reads the file it is given, as the HTTP client would."""

    def __init__(self):
        self.files = {}

    def add_field(self, _name, value, *, filename, content_type):
        with value:
            self.files[filename] = value.read()


class _Answer:
    def __init__(self, body):
        self.body = body
        self.status = 200 if body is not None else 500

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return False

    async def json(self):
        return self.body


class StandInMachine:
    """A connected computer inside the test process. It keeps what it is sent."""

    WORKSPACE = "/workspace"
    HOME = "/home/stand-in"

    def __init__(self):
        self.requests = []  # (method, path) of every request
        self.copies = []  # (name, bytes) of every uploaded file, in order
        self.saved = {}  # path to text, for every written file

    def client(self, *_arguments, **_options):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return False

    def request(self, method, url, *, data=None, json=None, **_options):
        path = urlsplit(url).path
        self.requests.append((method, path))
        if (method, path) == ("GET", "/files/cwd"):
            return _Answer({"cwd": self.WORKSPACE, "home": self.HOME})
        if (method, path) == ("POST", "/files/upload"):
            self.copies.extend(data.files.items())
            (name,) = data.files
            return _Answer({"path": f"{self.WORKSPACE}/{name}"})
        if (method, path) == ("POST", "/files/write"):
            self.saved[json["path"]] = json["content"]
            return _Answer({"path": json["path"]})
        raise AssertionError(f"unexpected machine request: {method} {path}")
