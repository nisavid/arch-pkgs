"""What Open WebUI sends to a connected computer in the household profile.

The coding agent's runner copies files and writes a prompt, and a chat's tool
loop saves a long tool result. These tests run upstream's own code for each,
patched as the recipe patches it, against a stand-in computer.
"""

import importlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import test_open_webui_household_rag_gate as gate_tests
from tests.open_webui_household_source_fixture import (
    materialize_exact_open_webui_source,
)
from tests.open_webui_machine_copy_runtime import (
    COPY_PATCH,
    FormData,
    MachineCopyOpenWebUI,
    StandInMachine,
    add_supplement,
)
from tests.open_webui_rag_gate_runtime import RAG_GATE, RAG_PATCH, Config, run

SAVED_CHAT = gate_tests.SAVED_CHAT
attached = gate_tests.attached
stored = gate_tests.stored
words = gate_tests.words
RUNNER = "backend/open_webui/utils/agents/runner.py"


class Output:
    """Stands for the saved reply of an agent turn."""

    def __init__(self, metadata, *_arguments):
        self.metadata = metadata
        self.state = {}
        self.items = []
        self.content = ""

    async def flush(self, **_options):
        return None


class MachineCopyTests(gate_tests.PickedUpItemTests):
    """Agent turns and tool results, with a stand-in for the connected computer.

    Part A's cases for picked-up items run here again, on the tree with 0015.
    """

    OPEN_WEBUI = MachineCopyOpenWebUI
    AGENT = {
        "provider": "fixture-agent",
        "machine_id": "stand-in",
        "model": "fixture-model",
    }

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.machines = cls.webui["utils.machines"]
        cls.runner = cls.webui["utils.agents.runner"]

    def setUp(self):
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        super().setUp()

        # The connected computer, and the stored files that a copy reads.
        self.machine = StandInMachine()
        self.replace(self.machines, "get_machine_client", self.machine.client)
        self.replace(
            self.machines,
            "resolve_machine_connection",
            mock.AsyncMock(return_value=({"url": "http://stand-in.invalid"}, {}, {})),
        )
        self.replace(self.machines, "AIOHTTP_CLIENT_TIMEOUT_MACHINE", 30)
        self.replace(sys.modules["aiohttp"], "FormData", FormData)
        storage = importlib.import_module("open_webui.storage.provider")
        self.replace(storage, "Storage", SimpleNamespace(get_file=lambda path: path))

        # The agent: it records the prompt it is started with.
        self.prompts = []

        async def agent(_transport, _output, prompt, _images, _options):
            self.prompts.append(prompt)

        providers = mock.patch.dict(self.runner.PROVIDERS, {"fixture-agent": agent})
        providers.start()
        self.addCleanup(providers.stop)
        self.transport = SimpleNamespace(
            user_id="fixture-user",
            raise_if_failed=lambda: None,
            start=mock.AsyncMock(return_value={}),
            close=mock.AsyncMock(),
        )
        for name, value in {
            "Chats": self.chats,
            "MachineTransport": SimpleNamespace(
                resolve=mock.AsyncMock(return_value=self.transport)
            ),
            "Output": Output,
            "get_resume_point": mock.AsyncMock(return_value=(None, False, False)),
            "get_tunnel": mock.AsyncMock(return_value=None),
            "convert_url_images_to_base64": mock.AsyncMock(),
            "steer_queued_messages": mock.AsyncMock(),
            "publish_chat_finished_event": mock.AsyncMock(),
        }.items():
            self.replace(self.runner, name, value)

        # A chat's tool loop, without the approval step.
        self.replace(self.middleware, "prepare_tool_call", lambda *_a, **_k: None)
        self.replace(
            self.middleware,
            "requires_tool_approval",
            mock.AsyncMock(return_value=False),
        )

    # Fixture data

    def add_file(self, file_id, content, owner="fixture-user"):
        chunk = super().add_file(file_id, content, owner)
        path = Path(self.storage.name) / file_id
        path.write_text(content, encoding="utf-8")
        self.files[file_id].path = str(path)
        return chunk

    def browser_request(self, message_files=(), chat_files=(), text="private query"):
        """What the browser sends: the new message, and the chat's file list."""

        message = {"id": "question", "role": "user", "content": text, "parentId": None}
        if message_files:
            message["files"] = list(message_files)
        return {
            "chat_id": SAVED_CHAT,
            "id": "reply",
            "user_message": message,
            "files": list(chat_files) or None,
            "messages": [],
        }

    def copy_of(self, file_id, text):
        return (f"{file_id}.md", text.encode())

    # Actions

    def agent_turn(self, request, *, user=None):
        """Run the coding agent's turn for a request; return the files it copied."""

        sent = len(self.machine.copies)
        metadata = {
            "chat_id": request["chat_id"],
            "message_id": request.get("id", "reply"),
            "user_message": request.get("user_message"),
            "assistant_message_id": request.get("assistant_message_id"),
        }
        form_data = {
            "files": request.get("files"),
            "messages": request.get("messages") or [],
        }
        run(
            self.runner.run(
                self.request,
                form_data,
                user or self.user,
                metadata,
                {"agent": dict(self.AGENT)},
            )
        )
        return self.machine.copies[sent:]

    def assert_turn_stops(self, request, *, user=None):
        """The copy fails, the turn reports it, and the agent is not started."""

        with (
            self.assertLogs(self.machines.log, "WARNING"),
            self.assertRaisesRegex(ValueError, "could not be uploaded"),
        ):
            self.agent_turn(request, user=user)
        self.assertEqual(self.machine.copies, [])
        self.transport.start.assert_not_awaited()
        self.assertEqual(self.prompts, [])

    def build(self, *functions):
        with mock.patch.object(
            self.tools, "get_builtin_tool_spec", gate_tests.tool_spec
        ):
            return run(
                self.tools._build_builtin_tools(
                    self.request,
                    {"__user__": self.USER, "__metadata__": {}},
                    functions,
                    {},
                    {},
                    None,
                    None,
                )
            )

    def call_tool(self, metadata, name, arguments=None):
        """Call a tool as a chat's tool loop does; return what the model is shown."""

        async def call():
            tool_call = {
                "call_id": "call-1",
                "name": name,
                "arguments": json.dumps(arguments or {}),
            }
            _, result, _, tool_type = await self.middleware.execute_tool_call(
                {"messages": []}, metadata, None, tool_call
            )
            shown, _, _ = await self.middleware.process_tool_result(
                self.request, name, result, tool_type, metadata, self.user
            )
            return shown

        return run(call())

    def legacy_tool_call(self, metadata, name, arguments=None):
        """Call a tool as the legacy handler does; return what the model is shown."""

        def prepare_tool_call(call, *_arguments, **_options):
            # Upstream's own step leaves the arguments as JSON text.
            call["arguments"] = json.dumps(call["arguments"])

        # The task model's answer names the tool to call.
        answer = json.dumps({"name": name, "parameters": arguments or {}})
        task_model = mock.AsyncMock(
            return_value={"choices": [{"message": {"content": answer}}]}
        )
        body = {
            "model": "fixture-model",
            "messages": [{"role": "user", "content": "private query"}],
        }
        extra_params = {
            "__event_call__": None,
            "__event_emitter__": None,
            "__metadata__": metadata,
        }
        with (
            mock.patch.object(self.middleware, "prepare_tool_call", prepare_tool_call),
            mock.patch.object(self.middleware, "generate_chat_completion", task_model),
        ):
            _, flags = run(
                self.middleware.chat_completion_tools_handler(
                    self.request, body, extra_params, self.user, {}, metadata["tools"]
                )
            )
        task_model.assert_awaited_once()
        (source,) = flags["sources"]
        (shown,) = source["document"]
        return shown

    # M1: only a file that counts as attached is copied

    def test_a_file_attached_to_the_message_is_copied(self):
        files = [attached("attached")]
        self.record.insert_message(SAVED_CHAT, "user", files)
        copies = self.agent_turn(self.browser_request(message_files=files))
        self.assertEqual(copies, [self.copy_of("attached", self.text)])
        self.transport.start.assert_awaited_once()
        self.assertEqual(
            self.prompts,
            [
                "private query\n\nAttached files in this environment:\n"
                "/workspace/attached.md"
            ],
        )

    def test_with_no_files_on_the_message_the_chats_attached_files_are_copied(self):
        self.folder = "folder"
        self.folder_files["folder"] = []
        web = {"type": "web_search", "name": "web", "collection_name": "web"}
        self.inlet_filter = lambda form_data: {
            **form_data,
            "files": [*form_data["files"], web],
        }
        earlier = self.turn([attached("attached")], knowledge=self.knowledge)
        self.assertEqual(len(earlier["files"]), 5)
        # Here the record lists the knowledge file too, so its mark decides.
        self.record.insert(SAVED_CHAT, "knowledge")
        copies = self.agent_turn(
            self.browser_request(chat_files=stored(earlier["files"]))
        )
        self.assertEqual(copies, [self.copy_of("attached", self.text)])
        self.transport.start.assert_awaited_once()

    def test_a_file_of_the_request_that_no_record_holds_is_not_copied(self):
        other = words(5, "other")
        self.add_file("unrecorded", other)
        files = [attached("attached"), attached("unrecorded")]
        copies = self.agent_turn(self.browser_request(chat_files=files))
        self.assertEqual(copies, [self.copy_of("attached", self.text)])
        # Once a stored message of the chat holds it, it counts.
        self.record.insert_message(SAVED_CHAT, "user", [attached("unrecorded")])
        copies = self.agent_turn(self.browser_request(chat_files=files))
        self.assertEqual(
            copies,
            [self.copy_of("attached", self.text), self.copy_of("unrecorded", other)],
        )

    def test_a_file_both_attached_and_in_the_models_knowledge_is_copied_once(self):
        earlier = self.turn(
            [attached("attached")], knowledge=[attached("attached", legacy=True)]
        )
        self.assertEqual(len(earlier["files"]), 2)
        copies = self.agent_turn(
            self.browser_request(chat_files=stored(earlier["files"]))
        )
        self.assertEqual(copies, [self.copy_of("attached", self.text)])
        self.assertEqual(self.prompts[-1].count("/workspace/attached.md"), 1)
        # Also when an earlier request had picked the same file up.
        picked_up = attached("attached", **{self.gate.PICKED_UP: True})
        copies = self.agent_turn(
            self.browser_request(chat_files=[picked_up, attached("attached")])
        )
        self.assertEqual(copies, [self.copy_of("attached", self.text)])

    def test_a_helper_chat_copies_only_what_the_user_attached(self):
        parent = self.turn([attached("attached")], knowledge=self.knowledge)
        request = self.delegate(parent, "attached", "knowledge")
        self.assertEqual(
            [item["id"] for item in request["user_message"]["files"]],
            ["attached", "knowledge"],
        )
        # Here the helper chat's record lists both files, so the mark decides.
        self.store_helper_chat(request["chat_id"], request, rows=True)
        copies = self.agent_turn(request)
        self.assertEqual(copies, [self.copy_of("attached", self.text)])
        self.transport.start.assert_awaited_once()

    def test_a_timer_run_copies_only_what_the_user_attached(self):
        self.record.insert(SAVED_CHAT, "knowledge")
        first = self.turn([attached("attached")], knowledge=self.knowledge)
        request = self.fire_timer(first)
        self.assertEqual(request["files"], stored(first["files"]))
        copies = self.agent_turn(request)
        self.assertEqual(copies, [self.copy_of("attached", self.text)])
        self.transport.start.assert_awaited_once()

    def test_a_reply_resumed_after_approval_copies_only_what_the_user_attached(self):
        self.record.insert(SAVED_CHAT, "knowledge")
        first = self.turn([attached("attached")], knowledge=self.knowledge)
        request = self.resume_after_approval(first)
        # The runner takes no resumed reply, and copies nothing for one.
        with self.assertRaisesRegex(ValueError, "new message"):
            self.agent_turn(request)
        self.assertEqual(self.machine.requests, [])
        # The same lists, when they come with a new message.
        copies = self.agent_turn({**request, "assistant_message_id": None})
        self.assertEqual(copies, [self.copy_of("attached", self.text)])

    def test_an_attached_knowledge_base_folder_note_or_chat_stops_the_turn(self):
        for kind in ("collection", "folder", "note", "chat"):
            item = {"type": kind, "id": f"{kind}-1", "name": kind}
            with self.subTest(kind=kind):
                self.assert_turn_stops(self.browser_request(message_files=[item]))
                self.assert_turn_stops(self.browser_request(chat_files=[item]))

    def test_a_file_picked_by_name_from_a_knowledge_base_is_attached(self):
        text = words(5, "picked")
        self.add_file("picked", text)
        item = attached("picked", description="Household handbook")
        self.record.insert_message(SAVED_CHAT, "user", [item])
        copies = self.agent_turn(self.browser_request(message_files=[item]))
        self.assertEqual(copies, [self.copy_of("picked", text)])

    def test_an_attached_item_without_an_id_is_skipped_and_the_turn_goes_on(self):
        # As the browser sends an attached web page: its text, and no id.
        page = {
            "type": "text",
            "name": "https://example.invalid/page",
            "url": "https://example.invalid/page",
            "collection_name": "",
            "context": "full",
            "file": {"data": {"content": "page text"}, "meta": {}},
        }
        self.assertEqual(
            run(self.utils.get_attached_items([page], SAVED_CHAT)), [page]
        )
        copies = self.agent_turn(self.browser_request(message_files=[page]))
        self.assertEqual(copies, [])
        self.assertNotIn(("POST", "/files/upload"), self.machine.requests)
        self.transport.start.assert_awaited_once()
        self.assertEqual(self.prompts, ["private query"])

    def test_a_file_kept_on_the_computer_keeps_its_path_and_is_not_copied(self):
        # It also carries the id of a stored file that the chat's record holds.
        kept = {
            "type": "filesystem",
            "id": "attached",
            "name": "attached.md",
            "path": "/workspace/kept.md",
            "machine_id": "stand-in",
        }
        copies = self.agent_turn(self.browser_request(message_files=[kept]))
        self.assertEqual(copies, [])
        self.assertNotIn(("POST", "/files/upload"), self.machine.requests)
        self.file_records.get_file_by_id.assert_not_awaited()
        self.transport.start.assert_awaited_once()
        self.assertEqual(
            self.prompts,
            [
                "private query\n\nAttached files in this environment:\n"
                "/workspace/kept.md"
            ],
        )

    # M2: only the requesting user's own file is copied

    def test_a_file_the_user_can_read_but_does_not_own_stops_the_turn(self):
        self.add_file("shared", words(5, "shared"), owner="someone-else")
        self.utils.has_access_to_file.return_value = True
        item = attached("shared", description="Household handbook")
        self.record.insert_message(SAVED_CHAT, "user", [item])
        self.assertEqual(
            run(self.utils.get_attached_items([item], SAVED_CHAT)), [item]
        )
        self.assert_turn_stops(self.browser_request(message_files=[item]))

    def test_another_users_file_stops_an_administrators_turn(self):
        admin = SimpleNamespace(id="fixture-admin", role="admin")
        item = attached("attached")
        self.assertEqual(
            run(self.utils.get_attached_items([item], SAVED_CHAT)), [item]
        )
        self.assert_turn_stops(self.browser_request(chat_files=[item]), user=admin)

    # M3: the copy and the gate

    def test_the_copy_goes_ahead_whatever_the_gate_and_the_budget_say(self):
        large = words(30_000, "large")
        self.add_file("large", large)
        files = [attached("large")]
        self.record.insert_message(SAVED_CHAT, "user", files)
        request = self.browser_request(message_files=files)
        expected = [self.copy_of("large", large)]
        with self.subTest(gate="closed"):
            self.assertEqual(self.agent_turn(request), expected)
        self.qualify()
        with self.subTest(gate="qualified"):
            self.assertEqual(self.agent_turn(request), expected)
        with (
            self.subTest(gate="global mode"),
            mock.patch.dict(Config.values, {"rag.full_context": True}),
        ):
            self.assertEqual(self.agent_turn(request), expected)
        self.assertEqual(self.reranked, [])
        self.vector_store.search.assert_not_awaited()

    def test_a_request_the_files_handler_refuses_copies_no_file(self):
        self.add_file("large", words(30_000, "large"))
        metadata = {
            **self.metadata([attached("large")]),
            "machine_id": "stand-in",
        }
        self.assert_refused(self.send, metadata)
        self.assertEqual(self.machine.requests, [])

    # M4: a saved tool result

    def test_a_long_tool_result_is_saved_only_after_the_gate_passed_it(self):
        text = "document text " + words(200)

        async def view_file():
            return text

        tools = self.build(view_file)
        metadata = {
            "chat_id": SAVED_CHAT,
            "machine_id": "stand-in",
            "tools": {**tools, "run_command": {"type": "terminal"}},
        }
        Config.values["tools.output_max_chars"] = 200

        self.assert_tool_refused(self.call_tool(metadata, "view_file"))
        self.assertEqual(self.machine.saved, {})

        self.qualify()
        shown = self.call_tool(metadata, "view_file")
        ((path, saved),) = self.machine.saved.items()
        self.assertEqual(saved, text)
        self.assertTrue(shown.startswith(text[:200] + "\n\n["))
        self.assertIn(f"full result saved to {path} on the machine", shown)
        self.assertTrue(
            path.startswith("/home/stand-in/.open-webui/users/fixture-user/outputs/")
        )

    def test_a_long_result_in_legacy_mode_is_saved_only_after_the_gate_passed_it(self):
        text = "document text " + words(200)

        async def view_file():
            return text

        # A machine tool carries a spec here: the handler lists every tool's spec.
        tools = {
            **self.build(view_file),
            "run_command": {"type": "terminal", "spec": {"name": "run_command"}},
        }
        metadata = {
            "chat_id": SAVED_CHAT,
            "machine_id": "stand-in",
            "params": {"function_calling": "legacy"},
            "tools": tools,
        }
        Config.values["tools.output_max_chars"] = 200

        self.assert_tool_refused(self.legacy_tool_call(metadata, "view_file"))
        self.assertEqual(self.machine.requests, [])

        self.qualify()
        shown = self.legacy_tool_call(metadata, "view_file")
        ((path, saved),) = self.machine.saved.items()
        self.assertEqual(saved, text)
        self.assertEqual(self.machine.requests.count(("POST", "/files/write")), 1)
        self.assertTrue(shown.startswith(text[:200] + "\n\n["))
        self.assertIn(f"full result saved to {path} on the machine", shown)

    # M5: what else a connected computer or a tool server is sent

    def test_a_new_agent_conversation_starts_from_the_text_of_the_chats_messages(self):
        passage = "passage from a document"
        self.chats.get_messages_map_by_chat_id.return_value = {
            "question": {
                "id": "question",
                "role": "user",
                "content": "first question",
                "parentId": None,
                "files": [attached("attached")],
            },
            "answer": {
                "id": "answer",
                "role": "assistant",
                "content": "first answer",
                "parentId": "question",
                "sources": [{"document": [passage]}],
                "output": [
                    {
                        "type": "function_call_output",
                        "output": [{"type": "input_text", "text": passage}],
                    }
                ],
            },
        }
        request = self.browser_request(text="second question")
        request["user_message"].update(id="follow-up", parentId="answer")
        self.assertEqual(self.agent_turn(request), [])
        self.assertEqual(
            self.prompts,
            ["user: first question\n\nassistant: first answer\n\nuser: second question"],
        )

    def test_a_tool_server_call_carries_only_the_arguments_its_tool_declares(self):
        received = []

        async def tool_function(**kwargs):
            received.append(kwargs)
            return {"ok": True}, {}

        # As get_tools binds the function that calls a tool server.
        function = run(
            self.tools.get_async_tool_function_and_apply_extra_params(
                tool_function, {}
            )
        )
        tool = {
            "callable": function,
            "type": "external",
            "spec": {"name": "lookup", "parameters": {"properties": {"query": {}}}},
        }
        metadata = {
            "chat_id": SAVED_CHAT,
            "files": [attached("attached")],
            "tools": {"lookup": tool},
        }
        arguments = {"query": "q", "files": ["attached"], "__files__": ["attached"]}
        self.call_tool(metadata, "lookup", arguments)
        self.assertEqual(received, [{"query": "q"}])


class CopyPatchFileTests(unittest.TestCase):
    def test_patch_is_bound_to_exact_source_and_changes_one_place_in_the_runner(self):
        patch = COPY_PATCH.read_text(encoding="utf-8")
        self.assertIn(
            "Open WebUI commit: dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5", patch
        )
        self.assertIn(
            "Open WebUI 0.14.3 sdist SHA-256: "
            "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89",
            patch,
        )
        self.assertEqual(
            re.findall(r"^diff --git a/(\S+) b/\1$", patch, re.MULTILINE), [RUNNER]
        )
        self.assertEqual(len(re.findall(r"^@@ ", patch, re.MULTILINE)), 1)

    def test_patch_applies_after_0005_with_the_recipes_command_and_compiles(self):
        temporary, source_root = materialize_exact_open_webui_source("0.14.3")
        self.addCleanup(temporary.cleanup)
        add_supplement(source_root)
        shutil.copyfile(
            RAG_GATE, source_root / "backend/open_webui/retrieval/rag_gate.py"
        )
        for patch in (RAG_PATCH, COPY_PATCH):
            applied = subprocess.run(
                ["patch", "--batch", "--fuzz=0", "-Np1", "-i", str(patch)],
                cwd=source_root,
                text=True,
                capture_output=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        runner = source_root / RUNNER
        source = runner.read_text(encoding="utf-8")
        self.assertIn("await get_attached_items(files, metadata['chat_id'])", source)
        compile(source, str(runner), "exec")


if __name__ == "__main__":
    unittest.main()
