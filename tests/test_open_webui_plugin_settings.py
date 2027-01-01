"""Load a custom tool and a custom function under the packaged settings.

Upstream's own switch assignments and plugin loader run against the packaged
environment file, with the database models and the web framework stubbed.
"""

import ast
import asyncio
import hashlib
import importlib.util
import os
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.test_open_webui_package import environment_assignments

REPO_ROOT = Path(__file__).resolve().parents[1]
ENVIRONMENT_FILE = REPO_ROOT / "packages" / "open-webui" / "open-webui.env"
# Upstream's switch and plugin-loader files with its three license files, byte
# for byte, from the 0.14.3 sdist that packages/open-webui/PKGBUILD pins (sha256
# 2df31dbd...d89), with the open_webui-0.14.3/ prefix dropped. To regenerate it,
# write a GNU-format tar with Python's tarfile: all five files plus their parent
# directories, sorted by name, mtime 0, uid and gid 0, empty user and group
# names, modes 0755 and 0644. Then compress it with `gzip -n -6`.
FIXTURE = (
    REPO_ROOT
    / "tools"
    / "fixtures"
    / "open-webui-household"
    / "open-webui-0.14.3-pristine-plugin-loader.tar.gz"
)
FIXTURE_SHA256 = "eb589a5a32a0685867d4a7c802ac734e7694e22c7f6752dd9eb0b218e150d34d"
SWITCHES = frozenset(
    {
        "ENABLE_PLUGINS",
        "ENABLE_TOOLS",
        "ENABLE_FUNCTIONS",
        "ENABLE_TOOL_SERVERS",
        "ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS",
        "OFFLINE_MODE",
        "PIP_OPTIONS",
        "PIP_PACKAGE_INDEX_OPTIONS",
    }
)
TOOL = """
class Tools:
    async def answer(self) -> str:
        return "tool"
"""
FUNCTION = """
class Pipe:
    async def pipe(self, body: dict) -> str:
        return "function"
"""


class PluginSettingsTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual(
            hashlib.sha256(FIXTURE.read_bytes()).hexdigest(), FIXTURE_SHA256
        )
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with tarfile.open(FIXTURE, mode="r:gz") as archive:
            archive.extractall(temporary.name, filter="data")
        self.source = Path(temporary.name) / "backend" / "open_webui"
        self.packaged = environment_assignments(
            ENVIRONMENT_FILE.read_text(encoding="utf-8")
        )

    def switches(self, environment):
        """Evaluate upstream's switch assignments under one environment."""

        path = self.source / "env.py"
        body = [
            node
            for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in SWITCHES
        ]
        module = types.ModuleType("open_webui.env")
        module.os = os
        with mock.patch.dict(os.environ, environment, clear=True):
            exec(
                compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"),
                module.__dict__,
            )
        self.assertLessEqual(SWITCHES, vars(module).keys())
        return module

    def load(self, loader_name, content, environment):
        """Call one of upstream's loaders under one environment."""

        class Config:
            @staticmethod
            async def get(key):
                return None  # The tool sandbox is off by default.

        stubs = {
            "fastapi": {"HTTPException": type("HTTPException", (Exception,), {})},
            "open_webui": {},
            "open_webui.models": {},
            "open_webui.models.config": {"Config": Config},
            "open_webui.models.functions": {"FunctionModel": None, "Functions": None},
            "open_webui.models.tools": {"Tools": None},
            "open_webui.utils": {},
            "open_webui.utils.tools": {
                "get_functions_from_tool": lambda tool: [tool.answer]
            },
        }
        modules = {"open_webui.env": self.switches(environment)}
        for name, attributes in stubs.items():
            modules[name] = types.ModuleType(name)
            vars(modules[name]).update(attributes)
        spec = importlib.util.spec_from_file_location(
            "open_webui.utils.plugin", self.source / "utils" / "plugin.py"
        )
        plugin = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, modules):
            spec.loader.exec_module(plugin)
            return asyncio.run(getattr(plugin, loader_name)("example", content))

    def test_packaged_switches_keep_tool_servers_and_turn_custom_code_off(self):
        for key, value in (
            ("ENABLE_PLUGINS", "true"),
            ("ENABLE_TOOLS", "false"),
            ("ENABLE_FUNCTIONS", "false"),
            ("ENABLE_TOOL_SERVERS", "true"),
        ):
            self.assertEqual(self.packaged.get(key), value, key)

        switches = self.switches(self.packaged)
        self.assertIs(switches.ENABLE_PLUGINS, True)
        self.assertIs(switches.ENABLE_TOOLS, False)
        self.assertIs(switches.ENABLE_FUNCTIONS, False)
        self.assertIs(switches.ENABLE_TOOL_SERVERS, True)
        self.assertIs(switches.ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS, False)

    def test_custom_tools_and_functions_do_not_load(self):
        for loader_name, content, switch in (
            ("load_tool_module_by_id", TOOL, "ENABLE_TOOLS"),
            ("load_function_module_by_id", FUNCTION, "ENABLE_FUNCTIONS"),
        ):
            with self.subTest(switch=switch):
                with self.assertRaisesRegex(RuntimeError, f"disabled by .*{switch}"):
                    self.load(loader_name, content, self.packaged)
                # The same source loads once its switch is on, so the refusal
                # comes from the setting.
                self.load(loader_name, content, {**self.packaged, switch: "true"})


if __name__ == "__main__":
    unittest.main()
