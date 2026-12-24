"""Check the packaged tokenizer data in a built Open WebUI package.

OPEN_WEBUI_PRIVATE_SITE  the private site-packages folder of an unpacked
                         package. With it, a missing or wrong part of the
                         package is a failure, never a skip. Without it, there
                         is no package to test and the tests skip.

tests/test_open_webui_package.py checks the recipe's side on every run.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSTRAINTS = REPO_ROOT / "packages/open-webui/open-webui-private-constraints.txt"
ENCODING = "cl100k_base"
CACHE_DIR = "/var/lib/open-webui/cache/tiktoken"

if not os.environ.get("OPEN_WEBUI_PRIVATE_SITE"):
    raise unittest.SkipTest("OPEN_WEBUI_PRIVATE_SITE names no built package")
PRIVATE_SITE = Path(os.environ["OPEN_WEBUI_PRIVATE_SITE"]).resolve(strict=True)
PACKAGE_ROOT = PRIVATE_SITE.parents[4]
# Ahead of the system's packages, as in the service.
sys.path.insert(0, str(PRIVATE_SITE))

from tests.open_webui_rag_gate_runtime import (  # noqa: E402
    PACKAGED_CONFIG,
    Config,
    PatchedOpenWebUI,
    run,
)

# Load the encoding in a process that cannot open a socket, and print what the
# tests need. Only the private folder is added to the interpreter's own path.
LOAD = """
import sys

def refuse(event, _arguments):
    if event.startswith("socket."):
        raise OSError("the network is blocked")

sys.addaudithook(refuse)
sys.path.insert(0, sys.argv[1])
import importlib.metadata
import tiktoken

encoding = tiktoken.get_encoding(sys.argv[2])
text = "Open WebUI counts tokens."
assert encoding.decode(encoding.encode(text)) == text
print(importlib.metadata.version("tiktoken"), tiktoken.__file__, len(encoding.encode(text)))
"""
PARAGRAPH = (
    "The committee met on Tuesday to review the plan for the new library. Most "
    "members agreed that the reading room should face the garden, because the "
    "light is better there in the afternoon. Two of them asked how much the "
    "larger windows would cost, and whether the heating could stay as it is.\n\n"
)


def package_links() -> dict[str, str]:
    """The links that the packaged tmpfiles rules put in the tokenizer cache."""
    rules = (PACKAGE_ROOT / "usr/lib/tmpfiles.d/open-webui.conf").read_text()
    fields = [line.split() for line in rules.splitlines()]
    return {
        rule[1].removeprefix(f"{CACHE_DIR}/"): rule[6]
        for rule in fields
        if rule and rule[0] == "L" and rule[1].startswith(f"{CACHE_DIR}/")
    }


class PackagedTokenizerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.empty = Path(directory.name) / "empty"
        self.empty.mkdir()
        # The cache as systemd-tmpfiles leaves it, with each target inside the
        # unpacked package.
        self.cache = Path(directory.name) / "cache"
        self.cache.mkdir()
        for name, target in package_links().items():
            (self.cache / name).symlink_to(PACKAGE_ROOT / target.lstrip("/"))

    def load(self, cache):
        return subprocess.run(
            [sys.executable, "-I", "-c", LOAD, str(PRIVATE_SITE), ENCODING],
            env={"PATH": os.environ["PATH"], "TIKTOKEN_CACHE_DIR": str(cache)},
            text=True,
            capture_output=True,
            timeout=60,
        )

    def test_the_pinned_tiktoken_loads_the_installed_file_without_a_network(self):
        result = self.load(self.cache)
        self.assertEqual(result.returncode, 0, result.stderr)
        version, module, tokens = result.stdout.split()
        self.assertIn(f"tiktoken=={version}", CONSTRAINTS.read_text().splitlines())
        self.assertTrue(Path(module).is_relative_to(PRIVATE_SITE), module)
        self.assertGreater(int(tokens), 1)

        # The installed file is what made that work.
        result = self.load(self.empty)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the network is blocked", result.stderr)

    def test_the_installed_file_is_read_only_for_the_service(self):
        self.assertEqual(len(package_links()), 1)
        for target in package_links().values():
            path = PACKAGE_ROOT / target.lstrip("/")
            self.assertTrue(path.is_file() and not path.is_symlink())
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_an_80_kb_english_file_goes_whole_at_the_default_threshold(self):
        text = (PARAGRAPH * (80_000 // len(PARAGRAPH) + 1))[:80_000]
        app = PatchedOpenWebUI(PRIVATE_SITE)
        self.addCleanup(app.close)
        utils = app["retrieval.utils"]
        self.assertTrue(Path(utils.__file__).is_relative_to(PRIVATE_SITE))
        self.assertTrue(Path(utils.tiktoken.__file__).is_relative_to(PRIVATE_SITE))

        Config.values = {**PACKAGED_CONFIG, "rag.tiktoken_encoding_name": ENCODING}
        user = SimpleNamespace(id="user", role="user")
        record = SimpleNamespace(id="report", user_id="user", data={"content": text})
        files = SimpleNamespace(get_file_by_id=mock.AsyncMock(return_value=record))
        attached = [{"type": "file", "id": "report"}]
        budget = run(utils.get_attached_file_budget(None, {}))
        self.assertEqual(budget, 26_666)

        def whole(cache):
            utils.get_token_encoder.cache_clear()
            utils.tiktoken.registry.ENCODINGS.clear()
            with (
                mock.patch.object(utils, "Files", files),
                mock.patch.dict(os.environ, {"TIKTOKEN_CACHE_DIR": str(cache)}),
                mock.patch("tiktoken.load.read_file", side_effect=OSError("blocked")),
            ):
                return run(utils.get_whole_attachments(attached, budget, user))[0]

        self.assertEqual(whole(self.cache), {("file", "report")})
        # Without the data, the same file is counted in bytes and is too large.
        self.assertEqual(whole(self.empty), frozenset())


if __name__ == "__main__":
    unittest.main()
