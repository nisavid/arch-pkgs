import ast
import asyncio
import importlib
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fastapi
import fastapi.responses

from tests.open_webui_household_source_fixture import (
    materialize_exact_open_webui_source,
)
from tests.open_webui_rag_gate_runtime import (
    PACKAGE_DIR,
    PACKAGED_CONFIG,
    RAG_GATE,
    RAG_PATCH,
    ChatRecord,
    Config,
    PatchedOpenWebUI,
    run,
)

SAVED_CHAT = "1f0c3c1e-5b0e-4a55-9a43-0d1a4b8e7c11"
TEMPORARY_CHAT = "temporary:fixture-session"
GLOBAL_MODES = (
    {"rag.full_context": True},
    {"rag.full_context": "false"},
    {"rag.full_context": 1},
    {"rag.bypass_embedding_and_retrieval": True},
    {"rag.bypass_embedding_and_retrieval": "no"},
    {"rag.enable_hybrid_search": False},
    {"rag.enable_hybrid_search": None},
    {"rag.reranking_engine": ""},
    {"rag.reranking_engine": "decisions"},
)
PATCHED_FILES = (
    "backend/open_webui/main.py",
    "backend/open_webui/retrieval/external.py",
    "backend/open_webui/retrieval/models/external.py",
    "backend/open_webui/retrieval/utils.py",
    "backend/open_webui/routers/retrieval.py",
    "backend/open_webui/tools/builtin.py",
    "backend/open_webui/utils/middleware.py",
    "backend/open_webui/utils/tools.py",
)


def attached(file_id, **fields):
    return {"type": "file", "id": file_id, "name": f"{file_id}.md", **fields}


def tool_spec(_function):
    properties = {"method": {}, "image_urls": {}, "model_id": {}}
    return {"description": "", "parameters": {"properties": properties}}


def stored(value):
    """The value as the database gives it back."""

    return json.loads(json.dumps(value))


def words(count, name="word"):
    """Text that the fixture tokenizer counts as ``count`` tokens."""

    return " ".join([name] * count)


class RAGGateTestCase(unittest.TestCase):
    """The patched modules over an in-memory chat, file store, and provider."""

    # The patched tree. A subclass may name one with more patches applied.
    OPEN_WEBUI = PatchedOpenWebUI

    @classmethod
    def setUpClass(cls):
        cls.webui = cls.OPEN_WEBUI()
        cls.addClassCleanup(cls.webui.close)
        cls.gate = cls.webui["retrieval.rag_gate"]
        cls.utils = cls.webui["retrieval.utils"]
        cls.external = cls.webui["retrieval.models.external"]
        cls.router = cls.webui["routers.retrieval"]
        cls.middleware = cls.webui["utils.middleware"]
        cls.tools = cls.webui["utils.tools"]
        cls.builtin = cls.webui["tools.builtin"]

    def setUp(self):
        self.gate.close_required_reranker()
        self.addCleanup(self.gate.close_required_reranker)
        Config.values = dict(PACKAGED_CONFIG)
        self.utils.get_token_encoder.cache_clear()
        self.addCleanup(self.utils.get_token_encoder.cache_clear)
        self.user = SimpleNamespace(id="fixture-user", role="user")
        self.request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    rf=None,
                    EMBEDDING_FUNCTION=mock.AsyncMock(return_value=[0.1]),
                    YOUTUBE_LOADER_TRANSLATION=None,
                )
            ),
            state=SimpleNamespace(),
        )

        # The provider: scores the qualification pair, then self.scores.
        self.scores = {}
        self.reranked = []
        self.provider_fault = None
        self.post = mock.Mock(side_effect=self.rerank)
        self.replace(self.external, "requests", SimpleNamespace(post=self.post))

        # The vector store: collection name to chunk texts, or an error.
        self.collections = {}
        self.vector_store = SimpleNamespace(
            get=mock.AsyncMock(side_effect=self.read_collection),
            search=mock.AsyncMock(side_effect=self.read_collection),
            supports_hybrid_search=False,
        )
        self.replace(self.utils, "ASYNC_VECTOR_DB_CLIENT", self.vector_store)
        self.unreranked_search = mock.Mock(side_effect=AssertionError("unreranked"))
        self.replace(self.utils, "query_doc", self.unreranked_search)
        self.replace(self.router, "query_doc", self.unreranked_search)
        self.replace(self.utils, "_bm25_search", lambda *_args: [])
        self.replace(
            self.utils,
            "get_vector_db_client",
            lambda: SimpleNamespace(get=self.read_whole_collection),
        )

        # The file records.
        self.files = {}
        self.file_records = SimpleNamespace(
            get_file_by_id=mock.AsyncMock(side_effect=self.files.get),
            get_file_metadatas_by_ids=mock.AsyncMock(return_value=[]),
            get_owner_ids_by_file_ids=mock.AsyncMock(return_value={}),
        )
        for module in (
            self.utils,
            self.tools,
            sys.modules["open_webui.models.files"],
        ):
            self.replace(module, "Files", self.file_records)
        self.replace(
            self.utils, "has_access_to_file", mock.AsyncMock(return_value=False)
        )
        self.replace(
            self.utils,
            "filter_accessible_collections",
            mock.AsyncMock(side_effect=lambda names, _user, **_kwargs: set(names)),
        )
        self.replace(self.router, "_validate_collection_access", mock.AsyncMock())

        # The chat's server record, folders, knowledge, and notes.
        self.record = ChatRecord()
        self.addCleanup(self.record.engine.dispose)
        self.replace(
            self.utils, "get_async_db_context", self.record.get_async_db_context
        )
        self.folder_files = {}
        self.replace(
            self.utils,
            "Folders",
            SimpleNamespace(
                get_folder_by_id=mock.AsyncMock(side_effect=lambda folder_id: folder_id)
            ),
        )
        self.replace(self.utils, "has_folder_access", mock.AsyncMock(return_value=True))
        self.replace(
            self.utils,
            "get_owner_accessible_folder_files",
            mock.AsyncMock(side_effect=lambda folder: list(self.folder_files[folder])),
        )
        self.replace(
            self.utils,
            "Knowledges",
            SimpleNamespace(
                get_knowledge_by_id=mock.AsyncMock(
                    side_effect=lambda knowledge_id: SimpleNamespace(
                        id=knowledge_id, user_id="fixture-user", meta={}
                    )
                )
            ),
        )
        self.note_text = "personal note text"
        note = SimpleNamespace(
            id="note-1",
            title="Note",
            data={
                "pages": [{"id": "p", "title": "P", "content": {"md": self.note_text}}]
            },
        )
        self.replace(
            self.utils,
            "Notes",
            SimpleNamespace(get_note_by_id=mock.AsyncMock(return_value=note)),
        )
        self.replace(self.utils, "has_note_access", mock.AsyncMock(return_value=True))

        # One token per word, with no encoding to download.
        self.get_encoding = mock.Mock(
            return_value=SimpleNamespace(
                encode=lambda text, disallowed_special: text.split()
            )
        )
        self.replace(
            self.utils, "tiktoken", SimpleNamespace(get_encoding=self.get_encoding)
        )

        # Stored models, by id: their parameters.
        self.models = {}
        self.replace(
            self.utils,
            "get_model_info",
            mock.AsyncMock(
                side_effect=lambda _request, model_id: (
                    SimpleNamespace(
                        params=SimpleNamespace(model_dump=lambda: self.models[model_id])
                    )
                    if model_id in self.models
                    else None
                )
            ),
        )

        self.generate_queries = mock.AsyncMock(side_effect=RuntimeError("no model"))
        self.replace(self.middleware, "generate_queries", self.generate_queries)

    def replace(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    # Fixture data

    def rerank(self, _url, *, json, **_kwargs):
        documents = json["documents"]
        if self.provider_fault is not None:
            raise self.provider_fault
        if tuple(documents) == tuple(self.gate.RAG_QUALIFICATION_DOCUMENTS):
            scores = [0.9, 0.1]
        else:
            self.reranked.extend(documents)
            scores = [self.scores.get(document, 0.5) for document in documents]
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "results": [
                    {"index": index, "relevance_score": score}
                    for index, score in enumerate(scores)
                ]
            },
        )

    def read_collection(self, collection_name, **_kwargs):
        chunks = self.collections.get(collection_name)
        if isinstance(chunks, Exception):
            raise chunks
        if chunks is None:
            return None
        return SimpleNamespace(
            ids=[[f"{collection_name}/{index}" for index in range(len(chunks))]],
            documents=[list(chunks)],
            metadatas=[[{"name": collection_name} for _ in chunks]],
            distances=[[0.0 for _ in chunks]],
        )

    def read_whole_collection(self, collection_name):
        result = self.read_collection(collection_name)
        if result is not None:
            result.model_dump = lambda: {
                "ids": result.ids,
                "documents": result.documents,
                "metadatas": result.metadatas,
            }
        return result

    def add_file(self, file_id, content, owner="fixture-user"):
        """Store a file and its one searchable chunk; return the chunk's text."""

        self.files[file_id] = SimpleNamespace(
            id=file_id,
            filename=f"{file_id}.md",
            user_id=owner,
            data={"content": content},
            meta={},
            created_at=1,
            updated_at=1,
        )
        chunk = f"chunk of {file_id}"
        self.collections[f"file-{file_id}"] = [chunk]
        return chunk

    # Actions

    def qualify(self):
        run(self.router.load_reranking_model(self.request.app))

    def metadata(self, files, *, merged=(), chat_id=TEMPORARY_CHAT, params=None):
        """The chat's metadata: files the user attached, then merged ones."""

        return {
            "chat_id": chat_id,
            "model_id": "chat",
            "params": params or {},
            "attached_items": run(self.utils.get_attached_items(files, chat_id)),
            "files": [*files, *merged],
        }

    def chat(self, files, **options):
        """Answer one chat turn; return the document texts sent, in order."""

        return self.send(self.metadata(files, **options))

    def send(self, metadata):
        body = {
            "metadata": metadata,
            "messages": [{"role": "user", "content": "private query"}],
            "model": "chat",
        }
        _, flags = run(
            self.middleware.chat_completion_files_handler(
                self.request, body, {"__event_emitter__": mock.AsyncMock()}, self.user
            )
        )
        return [text for source in flags["sources"] for text in source["document"]]

    def assert_refused(self, action, *args, **kwargs):
        with self.assertRaises(self.gate.RAGUnavailableError) as refused:
            action(*args, **kwargs)
        self.assertEqual(refused.exception.status_code, 503)
        self.assertEqual(str(refused.exception), self.gate.RAG_UNAVAILABLE_DETAIL)
        return refused.exception

    def assert_503(self, awaitable):
        with self.assertRaises(fastapi.HTTPException) as refused:
            run(awaitable)
        self.assertEqual(refused.exception.status_code, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(refused.exception.detail, self.gate.RAG_UNAVAILABLE_DETAIL)

    def assert_tool_refused(self, result):
        self.assertEqual(
            json.loads(result),
            {
                "error": self.gate.RAG_UNAVAILABLE_DETAIL,
                "status": HTTPStatus.SERVICE_UNAVAILABLE,
            },
        )


class OpenWebUIHouseholdRAGGateTests(RAGGateTestCase):
    # The gate and its reranker

    def test_required_gate_starts_closed_and_only_semantic_qualification_reopens(self):
        reranker = self.utils.get_external_reranker(Config.values)
        self.assert_refused(self.gate.require_required_reranker, None)
        self.assert_refused(self.gate.require_required_reranker, reranker)
        for invalid in ([0.1, 0.9], [0.1], [math.nan, 0.1], [0.5, 0.5]):
            with self.subTest(invalid=invalid):
                self.assert_refused(
                    self.gate.qualify_required_reranker, invalid, reranker.rag_identity
                )
                self.assert_refused(self.gate.require_required_reranker, reranker)

        self.gate.qualify_required_reranker([0.91, 0.08], reranker.rag_identity)
        self.gate.require_required_reranker(reranker)
        # An invalid qualification also closes a gate that was open.
        self.assert_refused(
            self.gate.qualify_required_reranker, [0.1, 0.9], reranker.rag_identity
        )
        self.assert_refused(self.gate.require_required_reranker, reranker)

    def test_only_the_reranker_that_qualified_passes(self):
        self.qualify()
        ready = self.utils.require_app_document_retrieval
        run(ready(self.request.app))
        self.assert_refused(self.gate.require_required_reranker, None)
        self.assert_refused(self.gate.require_required_reranker, object())
        for setting in ("url", "api_key"):
            key = f"rag.external_reranker_{setting}"
            with (
                self.subTest(setting=setting),
                mock.patch.dict(Config.values, {key: "changed"}),
            ):
                self.assert_refused(run, ready(self.request.app))
        with mock.patch.dict(Config.values, {"rag.reranking_model": "changed"}):
            self.assert_refused(run, ready(self.request.app))
        # A changed timeout is still the same reranker.
        with mock.patch.dict(Config.values, {"rag.external_reranker_timeout": "2.5"}):
            run(ready(self.request.app))

    def test_external_results_require_exact_indices_cardinality_and_finite_scores(self):
        self.assertEqual(
            self.gate.validate_external_rerank_results(
                [
                    {"index": 1, "relevance_score": 0.2},
                    {"index": 0, "relevance_score": 0.8},
                ],
                2,
            ),
            [0.8, 0.2],
        )
        first = {"index": 0, "relevance_score": 0.8}
        for results in (
            None,
            [first],
            [first, {"index": 0, "relevance_score": 0.2}],
            [first, {"index": 2, "relevance_score": 0.2}],
            [first, {"index": 1, "relevance_score": math.inf}],
            [
                {"index": True, "relevance_score": 0.8},
                {"index": 1, "relevance_score": 0.2},
            ],
        ):
            with self.subTest(results=results):
                self.assert_refused(
                    self.gate.validate_external_rerank_results, results, 2
                )

    def test_external_reranker_qualifies_then_latches_closed_on_runtime_fault(self):
        self.qualify()
        reranker = self.utils.get_external_reranker(Config.values)
        self.assertEqual(reranker.predict([("query", "document")]), [0.5])
        self.assertEqual(self.post.call_args.kwargs["timeout"], 30.0)

        self.provider_fault = OSError("connection refused")
        self.assert_refused(reranker.predict, [("query", "document")])
        self.provider_fault = None
        calls = self.post.call_count
        self.assert_refused(reranker.predict, [("query", "document")])
        # The closed gate refuses without touching the provider.
        self.assertEqual(self.post.call_count, calls)
        self.qualify()
        self.assertEqual(reranker.predict([("query", "document")]), [0.5])

    def test_a_failed_rerank_closes_the_gate_for_its_own_reranker_only(self):
        def replace_reranker_then_fail(*_args, **_kwargs):
            Config.values["rag.external_reranker_url"] = "http://127.0.0.1:9000/new"
            self.qualify()
            raise self.gate.RAGUnavailableError()

        candidate = SimpleNamespace(page_content="text", metadata={})
        for path in ("predict", "compressor"):
            with self.subTest(path=path):
                Config.values = dict(PACKAGED_CONFIG)
                self.qualify()
                old = self.utils.get_external_reranker(Config.values)
                if path == "predict":
                    with mock.patch.object(
                        old, "_predict", side_effect=replace_reranker_then_fail
                    ):
                        self.assert_refused(old.predict, [("query", "document")])
                else:
                    rerank = mock.Mock(side_effect=replace_reranker_then_fail)
                    rerank.rag_identity = old.rag_identity
                    compressor = self.utils.RerankCompressor(
                        embedding_function=None,
                        top_n=3,
                        reranking_function=rerank,
                        r_score=0.0,
                    )
                    self.assert_refused(
                        run, compressor.acompress_documents([candidate], "query")
                    )
                self.assert_refused(self.gate.require_required_reranker, old)
                new = self.utils.get_external_reranker(Config.values)
                self.gate.require_required_reranker(new)

    def test_a_malformed_provider_answer_raises_and_closes_the_gate(self):
        for answer in ([], {}, {"results": [{"index": 1, "relevance_score": 0.9}]}):
            with self.subTest(answer=answer):
                self.qualify()
                reranker = self.utils.get_external_reranker(Config.values)
                response = SimpleNamespace(
                    raise_for_status=lambda: None, json=lambda answer=answer: answer
                )
                with mock.patch.object(
                    self.external,
                    "requests",
                    SimpleNamespace(post=lambda *_a, **_k: response),
                ):
                    self.assert_refused(reranker.predict, [("query", "document")])
                self.assert_refused(self.gate.require_required_reranker, reranker)

    def test_a_reranker_without_a_finite_timeout_never_qualifies(self):
        for timeout in (None, "", "0", 0, -1, math.inf, "nan", True):
            with (
                self.subTest(timeout=timeout),
                mock.patch.dict(
                    Config.values, {"rag.external_reranker_timeout": timeout}
                ),
            ):
                self.assert_refused(self.qualify)
        self.post.assert_not_called()

    def test_empty_rerank_candidates_return_nothing_and_keep_the_gate_open(self):
        self.qualify()
        rerank = mock.Mock(return_value=[])
        rerank.rag_identity = self.utils.get_external_reranker(
            Config.values
        ).rag_identity
        compressor = self.utils.RerankCompressor(
            embedding_function=None, top_n=3, reranking_function=rerank, r_score=0.0
        )
        self.assertEqual(run(compressor.acompress_documents([], "query")), [])
        rerank.assert_not_called()
        self.gate.require_required_reranker(rerank)

        # Real candidates pass only with one valid score each.
        candidate = SimpleNamespace(page_content="unscored text", metadata={})
        self.assert_refused(run, compressor.acompress_documents([candidate], "query"))
        self.assert_refused(self.gate.require_required_reranker, rerank)

    def test_the_compressor_refuses_to_run_without_the_qualified_reranker(self):
        self.qualify()
        embedding = mock.AsyncMock()
        candidate = SimpleNamespace(page_content="unscored text", metadata={})
        for reranking_function in (None, lambda _query, _documents: [1.0]):
            compressor = self.utils.RerankCompressor(
                embedding_function=embedding,
                top_n=3,
                reranking_function=reranking_function,
                r_score=0.0,
            )
            self.assert_refused(
                run, compressor.acompress_documents([candidate], "query")
            )
        embedding.assert_not_awaited()

    # Startup, settings, and health

    def health(self):
        return self.router.get_rag_health(self.request, self.user)

    def test_failed_startup_qualification_keeps_chat_up_and_health_probe_503(self):
        self.provider_fault = OSError("connection refused")
        self.assert_refused(self.qualify)
        # Ordinary chat is outside the gate.
        self.assertEqual(self.chat([]), [])
        self.assert_503(self.health())

        self.provider_fault = None
        self.qualify()
        self.assertEqual(run(self.health()), {"status": "qualified"})
        for mode in GLOBAL_MODES:
            with self.subTest(mode=mode), mock.patch.dict(Config.values, mode):
                self.assert_503(self.health())

    def test_health_route_is_registered_for_signed_in_users(self):
        route = next(
            route for route in self.router.router.routes if route.path == "/health"
        )
        self.assertEqual(route.methods, {"GET"})
        self.assertIn(
            self.router.get_verified_user,
            [dependency.call for dependency in route.dependant.dependencies],
        )

    def test_no_model_or_another_engine_leaves_the_gate_closed(self):
        for settings in (
            {"rag.reranking_model": ""},
            {"rag.reranking_engine": "decisions"},
            {"rag.enable_hybrid_search": False},
            {"rag.bypass_embedding_and_retrieval": True},
        ):
            self.qualify()
            calls = self.post.call_count
            with (
                self.subTest(settings=settings),
                mock.patch.dict(Config.values, settings),
            ):
                self.qualify()
                self.assertEqual(self.post.call_count, calls)
            self.assert_503(self.health())

    def test_saving_document_settings_requalifies_and_reports_a_failure(self):
        def form():
            return self.router.ConfigForm(RELEVANCE_THRESHOLD=0.25)

        self.replace(self.router, "validate_url", mock.Mock())
        save = self.router.update_rag_config
        self.provider_fault = OSError("connection refused")
        self.assert_503(save(self.request, form(), self.user))
        # The settings are stored, and hybrid search is not turned off.
        self.assertEqual(Config.values["rag.relevance_threshold"], 0.25)
        self.assertIs(Config.values["rag.enable_hybrid_search"], True)
        self.assert_503(self.health())

        self.provider_fault = None
        self.assertIs(run(save(self.request, form(), self.user))["status"], True)
        self.assertEqual(run(self.health()), {"status": "qualified"})

    # Search

    def search(self, names):
        return run(
            self.utils.query_collection(
                self.request,
                collection_names=names,
                queries=["private query"],
                embedding_function=self.request.app.state.EMBEDDING_FUNCTION,
                k=3,
                user=self.user,
            )
        )

    def hybrid_search(self, names):
        reranker = run(self.utils.get_app_reranking_function(self.request.app))
        return run(
            self.utils.query_collection_with_hybrid_search(
                collection_names=names,
                queries=["private query"],
                embedding_function=self.request.app.state.EMBEDDING_FUNCTION,
                k=3,
                reranking_function=reranker,
                k_reranker=3,
                r=0.0,
                hybrid_bm25_weight=0.5,
            )
        )

    def test_search_returns_reranked_passages_only(self):
        self.collections = {"kb": ["low", "high"]}
        self.scores = {"low": 0.2, "high": 0.8}
        self.assert_refused(self.search, ["kb"])
        self.assert_refused(self.hybrid_search, ["kb"])
        self.assert_refused(
            run,
            self.utils.query_doc_with_hybrid_search(
                collection_name="kb",
                collection_result=None,
                query="private query",
                embedding_function=self.request.app.state.EMBEDDING_FUNCTION,
                k=3,
                reranking_function=None,
                k_reranker=3,
                r=0.0,
                hybrid_bm25_weight=0.5,
            ),
        )
        self.request.app.state.EMBEDDING_FUNCTION.assert_not_awaited()
        self.vector_store.get.assert_not_awaited()
        self.vector_store.search.assert_not_awaited()
        self.qualify()
        for search in (self.search, self.hybrid_search):
            result = search(["kb"])
            self.assertEqual(result["documents"], [["high", "low"]])
            self.assertEqual(result["distances"], [[0.8, 0.2]])
        for mode in GLOBAL_MODES:
            with self.subTest(mode=mode), mock.patch.dict(Config.values, mode):
                self.assert_refused(self.search, ["kb"])

    def test_native_hybrid_search_lets_the_gate_error_through(self):
        self.collections = {"kb": ["text"]}
        self.vector_store.supports_hybrid_search = True
        self.vector_store.hybrid_search = mock.AsyncMock(
            side_effect=self.read_collection
        )
        self.qualify()
        self.assertEqual(self.search(["kb"])["documents"], [["text"]])
        self.provider_fault = OSError("connection refused")
        self.assert_refused(self.search, ["kb"])
        self.vector_store.search.assert_not_awaited()

    def test_hybrid_search_error_fails_closed_without_unreranked_vector_fallback(self):
        # An ordinary search fault refuses the request. It is not a reranker
        # fault, so the gate stays open and the next request tries again.
        self.collections = {"file-a": ["reranked text"], "file-b": ["other text"]}
        self.qualify()
        fault = TypeError("'NoneType' object is not a mapping")
        with mock.patch.object(
            self.utils, "query_doc_with_hybrid_search", side_effect=fault
        ):
            for names in (["file-a"], ["file-a", "file-b"]):
                with self.subTest(names=names):
                    self.assert_refused(self.search, names)
        with mock.patch.object(
            self.utils, "query_collection_with_hybrid_search", side_effect=fault
        ):
            self.assert_refused(self.search, ["file-a"])
        self.unreranked_search.assert_not_called()
        self.assertEqual(self.search(["file-a"])["documents"], [["reranked text"]])

    def test_a_search_that_fails_for_one_collection_refuses_the_request(self):
        self.collections = {"file-a": ["text a"], "file-b": ["text b"]}
        self.qualify()
        search = self.utils.query_doc_with_hybrid_search

        async def fail_for_b(*, collection_name, **kwargs):
            if collection_name == "file-b":
                raise ValueError("fault")
            return await search(collection_name=collection_name, **kwargs)

        with mock.patch.object(
            self.utils, "query_doc_with_hybrid_search", side_effect=fail_for_b
        ):
            self.assert_refused(self.search, ["file-a", "file-b"])
            self.assertEqual(self.search(["file-a"])["documents"], [["text a"]])

    def test_failed_hybrid_prefetch_fails_closed_instead_of_empty_sources(self):
        # A collection that can't be read refuses the request. One that is
        # missing is skipped. Neither closes the gate.
        injected = RuntimeError("Unexpected Response: 400 (Bad Request)")
        self.collections = {"file-a": ["reranked text"], "file-down": injected}
        self.qualify()
        for path, search in (
            ("chat", self.search),
            ("/query/collection", self.hybrid_search),
        ):
            self.vector_store.search.reset_mock()
            for names in (["file-a", "file-down"], ["file-down"]):
                with self.subTest(path=path, names=names):
                    refused = self.assert_refused(search, names)
                    self.assertIs(refused.__cause__, injected)
                    self.vector_store.search.assert_not_awaited()
                    self.unreranked_search.assert_not_called()
            with self.subTest(path=path, names="missing"):
                self.assertEqual(
                    search(["file-a", "file-missing"])["documents"],
                    [["reranked text"]],
                )

    def test_failed_prefetch_escapes_get_sources_from_items(self):
        injected = RuntimeError("Unexpected Response: 400 (Bad Request)")
        self.add_file("file-a", words(5))
        self.collections["file-file-a"] = injected
        self.qualify()
        refused = self.assert_refused(self.sources, [attached("file-a")])
        # The cause shows that the refusal came from the prefetch.
        self.assertIs(refused.__cause__, injected)

    def test_failed_prefetch_reaches_the_chat_503_through_the_files_handler(self):
        # The refusal passes assembly, the files handler, and
        # process_chat_payload's own statement; then chat completion answers
        # with it. The model is never asked.
        injected = RuntimeError("Unexpected Response: 400 (Bad Request)")
        self.add_file("file-a", words(5))
        self.collections["file-file-a"] = injected
        self.qualify()
        files = [attached("file-a")]
        # Not attached by the user, so it needs a search.
        metadata = self.metadata([], merged=files, chat_id=None)

        ask_model = mock.AsyncMock()
        self.assert_503(self.complete_chat(metadata, ask_model))
        self.vector_store.get.assert_awaited_once()
        ask_model.assert_not_called()

    def test_failed_prefetch_makes_query_collection_answer_503(self):
        self.collections = {"file-a": RuntimeError("400 (Bad Request)")}
        self.qualify()
        form = self.router.QueryCollectionsForm(
            collection_names=["file-a"], query="private query"
        )
        self.assert_503(
            self.router.query_collection_handler(self.request, form, self.user)
        )
        self.vector_store.get.assert_awaited_once()

    def test_query_routes_answer_reranked_passages_or_503(self):
        self.collections = {"kb": ["text"]}
        doc = (self.router.query_doc_handler, self.router.QueryDocForm)
        collection = (
            self.router.query_collection_handler,
            self.router.QueryCollectionsForm,
        )

        def ask(route, **fields):
            handler, form = route
            name = (
                {"collection_name": "kb"}
                if route is doc
                else {"collection_names": ["kb"]}
            )
            return handler(
                self.request, form(query="private query", **name, **fields), self.user
            )

        for route in (doc, collection):
            self.gate.close_required_reranker()
            with self.subTest(route=route[0].__name__):
                self.assert_503(ask(route))
                self.qualify()
                self.reranked.clear()
                self.assertEqual(run(ask(route))["documents"], [["text"]])
                self.assertEqual(self.reranked, ["text"])
                self.assert_503(ask(route, hybrid=False))
                for mode in GLOBAL_MODES:
                    with mock.patch.dict(Config.values, mode):
                        self.assert_503(ask(route))

    def test_a_failed_whole_collection_read_is_an_error_and_a_missing_one_is_not(self):
        self.collections = {"kb": ["text"], "down": OSError("fault")}
        read = self.utils.get_all_items_from_collections
        self.assertEqual(read(["kb", "missing"])["documents"], [["text"]])
        self.assert_refused(read, ["kb", "down"])

    def test_external_knowledge_is_always_reranked(self):
        external = self.webui["retrieval.external"]
        chunks = [
            {"content": text, "metadata": {}, "distance": 0.0}
            for text in ("low", "high")
        ]
        self.scores = {"low": 0.2, "high": 0.8}
        retrieve = mock.AsyncMock(side_effect=lambda *_args: [dict(c) for c in chunks])
        self.replace(external, "_retrieve_qdrant", retrieve)

        def ask(rerank):
            result = run(
                external.retrieve_external_knowledge_for_connection(
                    self.request,
                    SimpleNamespace(id="kb", meta={"external": {}}),
                    {"id": "c", "provider": "qdrant", "config": {"rerank": rerank}},
                    ["private query"],
                    3,
                    user=self.user,
                )
            )
            return result["documents"]

        self.assert_refused(ask, True)
        retrieve.assert_not_awaited()
        self.qualify()
        for rerank in (True, False):
            with self.subTest(rerank=rerank):
                self.assertEqual(ask(rerank), [["high", "low"]])

    # Source assembly and the chat files handler

    def sources(self, items, attachments=(), budget=0, full_context=False):
        sources = run(
            self.utils.get_sources_from_items(
                self.request,
                [dict(item) for item in items],
                ["private query"],
                self.request.app.state.EMBEDDING_FUNCTION,
                3,
                run(self.utils.get_app_reranking_function(self.request.app)),
                3,
                0.0,
                0.5,
                True,
                full_context=full_context,
                user=self.user,
                attachments=attachments,
                attached_file_budget=budget,
            )
        )
        return [text for source in sources for text in source["document"]]

    def test_state_table(self):
        # Every cell of the design's table, at both values of the constant
        # that decides whether files that all fit work while the gate is closed.
        small, large = words(5, "small"), words(30_000, "large")
        small_chunk = self.add_file("small", small)
        large_chunk = self.add_file("large", large)
        self.collections["kb"] = ["knowledge chunk"]
        self.folder_files["folder"] = [attached("small")]
        fits = [attached("small")]
        does_not_fit = [attached("large")]
        folder = [{"type": "folder", "id": "folder"}]
        knowledge = [{"type": "collection", "id": "kb"}]
        cases = {
            "fits": (dict(files=fits), [small]),
            "does not fit": (dict(files=does_not_fit), [large_chunk]),
            "mixed": (dict(files=fits + does_not_fit), [small, large_chunk]),
            "folder": (dict(files=[], merged=folder), [small_chunk]),
            "knowledge base": (
                dict(files=[], merged=knowledge),
                ["knowledge chunk"],
            ),
            "model knowledge file": (dict(files=[], merged=fits), [small_chunk]),
        }
        for allow in (True, False):
            with mock.patch.object(self.utils, "ALLOW_WHOLE_FILES_WHILE_CLOSED", allow):
                for name, (arguments, expected) in cases.items():
                    with self.subTest(allow=allow, case=name, state="closed"):
                        self.gate.close_required_reranker()
                        if allow and name == "fits":
                            self.assertEqual(self.chat(**arguments), expected)
                        else:
                            self.assert_refused(self.chat, **arguments)
                    self.qualify()
                    with self.subTest(allow=allow, case=name, state="qualified"):
                        self.assertEqual(self.chat(**arguments), expected)
                    for mode in GLOBAL_MODES:
                        with (
                            self.subTest(allow=allow, case=name, mode=mode),
                            mock.patch.dict(Config.values, mode),
                        ):
                            self.assert_refused(self.chat, **arguments)
        self.assertIs(self.gate.ALLOW_WHOLE_FILES_WHILE_CLOSED, True)

    def test_chat_handler_refuses_required_rag_before_query_or_source_work(self):
        self.add_file("large", words(30_000))
        for mode in ({}, *GLOBAL_MODES):
            if mode:
                self.qualify()
            with self.subTest(mode=mode), mock.patch.dict(Config.values, mode):
                self.assert_refused(self.chat, [attached("large")])
        self.generate_queries.assert_not_awaited()
        self.vector_store.get.assert_not_awaited()

    def test_an_ordinary_chat_and_personal_attachments_work_in_every_state(self):
        note = {"type": "note", "id": "note-1"}
        for mode in ({}, *GLOBAL_MODES):
            with self.subTest(mode=mode), mock.patch.dict(Config.values, mode):
                self.assertEqual(self.chat([]), [])
                self.assertEqual(self.chat([note]), [self.note_text])
        # The same note as knowledge is a document, and needs the gate.
        self.assert_refused(self.chat, [], merged=[note])
        self.qualify()
        self.assertEqual(self.chat([], merged=[note]), [self.note_text])

    def test_only_a_file_the_user_attached_goes_whole(self):
        content = words(5)
        chunk = self.add_file("file-a", content)
        self.folder_files["folder"] = [attached("file-a")]
        self.qualify()
        item = attached("file-a")
        folder = {"type": "folder", "id": "folder"}
        self.assertEqual(self.chat([], merged=[item]), [chunk])
        self.assertEqual(self.chat([], merged=[folder]), [chunk])
        self.assertEqual(self.chat([item]), [content])
        # Also present in the folder, the attached file is still sent once.
        self.assertEqual(self.chat([item], merged=[folder, item]), [content])
        # Another user's file that this user can't read is not sent.
        self.add_file("other", content, owner="other-user")
        self.assertEqual(self.chat([attached("other")]), [])

    def test_a_saved_chat_takes_its_files_from_the_server_record(self):
        content = words(5)
        chunk = self.add_file("recorded", content)
        other_chunk = self.add_file("unrecorded", content)
        self.record.insert(SAVED_CHAT, "recorded")
        self.record.insert("another-chat", "unrecorded")
        files = [attached("unrecorded"), attached("recorded")]
        self.qualify()
        self.assertEqual(self.chat(files, chat_id=SAVED_CHAT), [other_chunk, content])
        # A temporary chat has no record, so its request says what is attached.
        self.assertEqual(self.chat(files), [content, content])
        self.assertNotIn(chunk, self.reranked)

        self.gate.close_required_reranker()
        self.assert_refused(self.chat, files, chat_id=SAVED_CHAT)
        self.assertEqual(self.chat(files[1:], chat_id=SAVED_CHAT), [content])

    def test_a_copied_chat_takes_its_files_from_its_stored_user_messages(self):
        # A cloned, forked, or imported chat has messages and no file rows.
        content = words(5)
        chunks = {
            name: self.add_file(name, content)
            for name in ("kept", "picked", "answered", "elsewhere", "nowhere")
        }
        self.add_file("unreadable", content, owner="other-user")
        self.record.insert_message(SAVED_CHAT, "user", None)
        self.record.insert_message(
            SAVED_CHAT, "user", [attached("kept"), attached("unreadable")]
        )
        picked = attached("picked", **{self.gate.PICKED_UP: True})
        self.record.insert_message(SAVED_CHAT, "user", [picked])
        self.record.insert_message(SAVED_CHAT, "assistant", [attached("answered")])
        self.record.insert_message("another-chat", "user", [attached("elsewhere")])

        def ask(name, **fields):
            return self.chat([attached(name, **fields)], chat_id=SAVED_CHAT)

        for state in ("closed", "qualified"):
            if state == "qualified":
                self.qualify()
            # Each later prompt sends the file again.
            for prompt in (1, 2):
                with self.subTest(state=state, prompt=prompt):
                    self.assertEqual(ask("kept"), [content])
            for name in ("picked", "answered", "elsewhere", "nowhere"):
                with self.subTest(state=state, name=name):
                    if state == "closed":
                        self.assert_refused(ask, name)
                    else:
                        self.assertEqual(ask(name), [chunks[name]])
        self.assertEqual(ask("unreadable"), [])
        self.gate.close_required_reranker()
        self.assert_refused(ask, "unreadable")

    def test_an_attached_page_counts_as_text_and_never_as_a_stored_file(self):
        def page(text, **fields):
            return {
                "type": "text",
                "name": "page",
                "url": "https://example.invalid/",
                "collection_name": "page",
                "file": {"data": {"content": text}, "meta": {}},
                **fields,
            }

        self.collections["page"] = ["page chunk"]
        small, large = words(5), words(30_000)
        self.assertEqual(self.chat([page(small)]), [small])
        self.assert_refused(self.chat, [page(large)])
        self.assertEqual(self.chat([page(large, context="full")]), [large])
        self.qualify()
        self.assertEqual(self.chat([page(large)]), ["page chunk"])
        self.assertEqual(self.chat([], merged=[page(small)]), ["page chunk"])

    def test_attached_text_with_no_collection_is_never_searched(self):
        small, large = words(5), words(30_000)

        def text(content):
            return {"type": "text", "name": "note", "content": content}

        self.assertEqual(self.chat([text(small)]), [small])
        self.assert_refused(self.chat, [text(large)])
        self.qualify()
        self.assertEqual(self.chat([text(large)]), [large])
        self.assertEqual(self.reranked, [])

    def test_attached_text_goes_whole_only_when_the_item_carries_it(self):
        self.add_file("small", words(5))
        self.collections["page"] = ["page chunk"]
        page = {"type": "text", "name": "page", "collection_name": "page"}
        items = (
            {**page, "context": "full"},
            page,
            {"type": "text", "name": "note", "content": ""},
            {"type": "text", "name": "note", "content": "", "context": "full"},
        )
        for item in items:
            for files in ([item], [attached("small"), item]):
                with self.subTest(files=files):
                    self.assert_refused(self.chat, files)
        self.qualify()
        self.assertEqual(self.chat([items[1]]), ["page chunk"])

    def test_an_attached_file_with_no_text_adds_nothing(self):
        small = words(5)
        self.add_file("small", small)
        self.add_file("clip", "")
        clip = attached("clip")
        read = self.vector_store.get
        for state in ("closed", "qualified"):
            if state == "qualified":
                self.qualify()
            for data in (
                {"content": "", "status": "completed"},
                {"status": "completed"},
                {"content": ""},
                None,
            ):
                self.files["clip"].data = data
                with self.subTest(state=state, data=data):
                    self.assertEqual(self.chat([clip]), [])
                    self.assertEqual(self.chat([clip, attached("small")]), [small])
                    self.assertEqual(self.answer(self.metadata([clip])), [])
        read.assert_not_awaited()
        for mode in GLOBAL_MODES:
            with self.subTest(mode=mode), mock.patch.dict(Config.values, mode):
                self.assert_refused(self.chat, [clip])

    def test_a_file_whose_text_could_not_be_read_needs_the_qualified_gate(self):
        self.add_file("small", words(5))
        self.add_file("clip", "")
        self.add_file("unreadable", "", owner="other-user")
        clip = self.files["clip"]
        cases = [
            ("clip", {"content": "", "status": status}, {})
            for status in ("failed", "pending", "processing")
        ]
        cases += [
            ("clip", {"status": "completed"}, {"collection_name": "file-clip"}),
            ("unreadable", None, {}),
            ("missing", None, {}),
        ]
        for file_id, clip.data, clip.meta in cases:
            for fields in ({}, {"context": "full"}):
                item = attached(file_id, **fields)
                for files in ([item], [attached("small"), item]):
                    with self.subTest(files=files, data=clip.data, meta=clip.meta):
                        self.assert_refused(self.chat, files)

    def test_the_total_decides_in_the_order_of_attachment(self):
        # Three files that each fit, and together don't.
        contents = {name: words(10_000, name) for name in ("a", "b", "c")}
        chunks = {name: self.add_file(name, text) for name, text in contents.items()}
        files = [attached(name) for name in contents]
        self.assert_refused(self.chat, files)
        for item in files:
            self.assertEqual(self.chat([item]), [contents[item["id"]]])
        self.qualify()
        self.assertEqual(self.chat(files), [contents["a"], contents["b"], chunks["c"]])
        self.assertEqual(
            self.chat(files[::-1]), [contents["c"], contents["b"], chunks["a"]]
        )

    def test_a_file_set_to_the_whole_document_goes_whole_and_counts(self):
        large, small = words(26_000, "large"), words(1_000, "small")
        self.add_file("large", large)
        small_chunk = self.add_file("small", small)
        full = attached("large", context="full")
        # In either state, whatever its size.
        self.assertEqual(self.chat([full]), [large])
        self.assert_refused(self.chat, [full, attached("small")])
        self.qualify()
        self.assertEqual(self.chat([full, attached("small")]), [large, small_chunk])

        Config.values["chat.context_compaction.token_threshold"] = 900
        self.assertEqual(self.chat([full]), [large])

    def test_the_budget_follows_the_number_declared_for_the_model(self):
        budget = self.gate.whole_file_budget
        self.assertEqual(budget(None, 80_000), 26_666)
        self.assertEqual(budget(240_000, 80_000), 80_000)
        self.assertEqual(budget("6000", 80_000), 2_000)
        for unset in (None, "", 0, -5, "many", True, math.inf):
            with self.subTest(unset=unset):
                self.assertEqual(budget(unset, 30_000), 10_000)
                self.assertEqual(budget(unset, unset), 26_666)

        self.add_file("file-a", words(50_000))
        self.add_file("file-b", words(3_000))
        # A lower compaction cap clips upstream's number, not the gate's.
        Config.values["chat.context_compaction.token_cap"] = 1_000
        for model, default, file_id, whole in (
            (240_000, None, "file-a", True),
            (None, 240_000, "file-a", True),
            (6_000, 240_000, "file-b", False),
            (240_000, 6_000, "file-a", True),
            (None, None, "file-a", False),
            (None, None, "file-b", True),
            (6_000, None, "file-b", False),
        ):
            self.models = {"chat": {"compact_token_threshold": model}}
            Config.values["models.default_params"] = (
                {"compact_token_threshold": default} if default else None
            )
            # The number a request brings along changes nothing.
            for requested in (None, 1, 900_000):
                params = {"compact_token_threshold": requested} if requested else {}
                with self.subTest(
                    model=model, default=default, file=file_id, requested=requested
                ):
                    if whole:
                        self.assertEqual(
                            self.chat([attached(file_id)], params=params),
                            [self.files[file_id].data["content"]],
                        )
                    else:
                        self.assert_refused(
                            self.chat, [attached(file_id)], params=params
                        )

        # A model with no stored settings has only the defaults.
        self.models = {}
        Config.values["models.default_params"] = {"compact_token_threshold": 6_000}
        self.assert_refused(self.chat, [attached("file-b")])
        for metadata in (None, {}, {"params": {"compact_token_threshold": 1}}):
            budget = run(self.utils.get_attached_file_budget(self.request, metadata))
            self.assertEqual(budget, 26_666)

    def test_counting_falls_back_to_bytes_without_a_tokenizer(self):
        self.get_encoding.side_effect = OSError("no network")
        Config.values["chat.context_compaction.token_threshold"] = 30
        self.add_file("ten", "é" * 5)
        self.add_file("eleven", "x" * 11)
        with self.assertLogs(self.utils.log.name, "WARNING") as logged:
            self.assertEqual(self.chat([attached("ten")]), ["é" * 5])
            self.assert_refused(self.chat, [attached("eleven")])
        self.assertEqual(len(logged.output), 1)
        self.get_encoding.assert_called_once()

    def test_text_far_over_the_budget_is_not_encoded(self):
        encode = mock.Mock(return_value=[1])
        limit = 10
        size = limit * self.gate.MAX_TOKEN_BYTES
        self.assertEqual(self.gate.count_tokens("x" * size, limit, encode), 1)
        encode.reset_mock()
        self.assertGreater(
            self.gate.count_tokens("x" * (size + 1), limit, encode), limit
        )
        encode.assert_not_called()

    def test_later_prompts_get_the_same_files_once_each(self):
        small, large = words(5, "small"), words(30_000, "large")
        self.add_file("small", small)
        large_chunk = self.add_file("large", large)
        self.record.insert(SAVED_CHAT, "small", "large")
        files = [attached("small"), attached("large")]
        self.qualify()
        first = self.chat(files, chat_id=SAVED_CHAT)
        # The browser sends the chat's files again with each prompt.
        second = self.chat([dict(item) for item in files], chat_id=SAVED_CHAT)
        self.assertEqual(first, [small, large_chunk])
        self.assertEqual(second, first)

    def test_a_whole_file_is_once_in_the_request_of_a_later_prompt(self):
        # Upstream rebuilds a saved chat's history from its stored messages, so
        # the text sent with the first prompt must not come back from there.
        text = "The brass key opens the seed cabinet."
        self.add_file("small", text)
        self.record.insert(SAVED_CHAT, "small")
        files = [attached("small")]
        first_sources = {
            "document": [text],
            "metadata": [{"file_id": "small", "source": "small.md"}],
            "source": files[0],
        }
        stored = {
            "1": {"id": "1", "role": "user", "content": "first", "files": files},
            "2": {
                "id": "2",
                "parentId": "1",
                "role": "assistant",
                "content": "answer",
                "sources": [first_sources],
            },
            "3": {"id": "3", "parentId": "2", "role": "user", "content": "second"},
        }
        self.replace(
            self.middleware,
            "Chats",
            SimpleNamespace(
                get_messages_map_by_chat_id=mock.AsyncMock(return_value=stored)
            ),
        )
        self.replace(
            self.middleware,
            "rag_template",
            mock.AsyncMock(side_effect=lambda _t, context, _q: context),
        )
        self.replace(self.middleware, "RETRIEVAL_SYSTEM_CONTEXT", False)

        history = run(self.middleware.load_messages_from_db(SAVED_CHAT, "3"))
        self.assertEqual([m["content"] for m in history], ["first", "answer", "second"])
        self.assertNotIn(text, json.dumps(history))
        metadata = self.metadata(files, chat_id=SAVED_CHAT)
        for state in ("closed", "qualified"):
            if state == "qualified":
                self.qualify()
            body = {
                "metadata": metadata,
                "messages": [dict(message) for message in history],
                "model": "chat",
            }
            body, flags = run(
                self.middleware.chat_completion_files_handler(
                    self.request,
                    body,
                    {"__event_emitter__": mock.AsyncMock()},
                    self.user,
                )
            )
            messages = run(
                self.middleware.apply_source_context_to_messages(
                    self.request, body["messages"], flags["sources"], {}, "second"
                )
            )
            with self.subTest(state=state):
                self.assertEqual(json.dumps(messages).count(text), 1)
                self.assertIn(text, messages[-1]["content"])

    def test_compaction_leaves_the_files_of_a_later_prompt_whole(self):
        compaction = self.webui["utils.context_compaction"]
        Config.values |= {
            "chat.context_compaction.enable": True,
            "chat.context_compaction.token_threshold": 300,
            "chat.context_compaction.token_cap": 300,
            "chat.context_compaction.retention_percentage": 40,
        }
        self.replace(
            compaction, "_generate_summary", mock.AsyncMock(return_value="summary")
        )
        self.replace(
            compaction, "_estimate_request_tokens", mock.Mock(return_value=1_000)
        )
        self.replace(compaction, "_find_compaction_boundary", mock.Mock(return_value=2))
        self.replace(
            compaction,
            "Chats",
            SimpleNamespace(
                upsert_message_to_chat_by_id_and_message_id=mock.AsyncMock()
            ),
        )
        small = words(5, "small")
        self.add_file("small", small)
        self.record.insert(SAVED_CHAT, "small")
        metadata = self.metadata([attached("small")], chat_id=SAVED_CHAT)
        history = [
            {"id": "1", "role": "user", "content": "first"},
            {"id": "2", "role": "assistant", "content": "answer"},
            {"id": "3", "role": "user", "content": "second"},
        ]
        split = run(compaction.split_messages(history, metadata))
        self.assertEqual(split.compacted, history[:2])
        messages, summary, _ = run(
            compaction.compact_messages(
                self.request, None, self.user, split, metadata, "chat", {}
            )
        )
        self.assertEqual((messages, summary), (history[2:], "summary"))
        body = {"metadata": metadata, "messages": messages, "model": "chat"}
        _, flags = run(
            self.middleware.chat_completion_files_handler(
                self.request, body, {"__event_emitter__": mock.AsyncMock()}, self.user
            )
        )
        self.assertEqual([s["document"] for s in flags["sources"]], [[small]])

    def test_the_request_is_built_with_each_whole_file_once(self):
        # What upstream puts in the prompt comes only from these sources, so a
        # file listed twice, or also in the model's knowledge, is sent once.
        small = words(5, "small")
        self.add_file("small", small)
        item = attached("small")
        self.assertEqual(self.chat([item, dict(item)], merged=[dict(item)]), [small])

    # A model whose files reach it through tools only

    def exec_file_context_statement(self):
        """Run process_chat_payload's own file-context statement."""

        path = self.webui.source / "backend/open_webui/utils/middleware.py"
        payload = next(
            node
            for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_chat_payload"
        )
        statement = next(
            node
            for node in ast.walk(payload)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "file_context_enabled"
        )
        runner = ast.parse(
            "async def run_statement(request, form_data, extra_params, user,"
            " metadata, sources, file_context_enabled):\n"
            "    return sources\n"
        ).body[0]
        runner.body.insert(0, statement)
        namespace = dict(vars(self.middleware))
        exec(  # noqa: S102 - executes one statement of the exact patched source
            compile(
                ast.fix_missing_locations(ast.Module(body=[runner], type_ignores=[])),
                str(path),
                "exec",
            ),
            namespace,
        )
        return namespace["run_statement"]

    def answer(self, metadata, *, file_context=False):
        form_data = {
            "metadata": metadata,
            "messages": [{"role": "user", "content": "private query"}],
            "model": "chat",
        }
        return run(
            self.exec_file_context_statement()(
                self.request,
                form_data,
                {"__event_emitter__": mock.AsyncMock()},
                self.user,
                metadata,
                [],
                file_context,
            )
        )

    def test_file_context_off_attachment_chat_refuses_while_closed(self):
        self.add_file("small", words(5))
        self.add_file("large", words(30_000))
        self.folder_files["folder"] = [attached("small")]
        workspace = {"type": "filesystem", "id": "workspace"}
        media = {**self.metadata([attached("large")]), "media_file_ids": ["large"]}
        always = {
            "nothing": self.metadata([]),
            "workspace": self.metadata([workspace]),
            "media": media,
            "note": self.metadata([{"type": "note", "id": "note-1"}, workspace]),
        }
        fits = self.metadata([attached("small")])
        needs_search = {
            "large": self.metadata([attached("large")]),
            "mixed": self.metadata([attached("small"), attached("large")]),
            "collection": self.metadata([{"type": "collection", "id": "kb"}]),
            "folder": self.metadata([], merged=[{"type": "folder", "id": "folder"}]),
            "url": self.metadata([{"type": "url", "url": "https://example.invalid"}]),
        }
        for metadata in (*always.values(), fits):
            self.assertEqual(self.answer(metadata), [])
        for name, metadata in needs_search.items():
            with self.subTest(state="closed", files=name):
                self.assert_refused(self.answer, metadata)
        self.qualify()
        for metadata in (*always.values(), fits, *needs_search.values()):
            self.assertEqual(self.answer(metadata), [])
        for mode in GLOBAL_MODES:
            with mock.patch.dict(Config.values, mode):
                for metadata in always.values():
                    self.answer(metadata)
                for metadata in (fits, *needs_search.values()):
                    self.assert_refused(self.answer, metadata)

    def test_file_context_on_reraises_the_gate_error_and_hides_no_other_error(self):
        self.add_file("large", words(30_000))
        metadata = self.metadata([attached("large")])
        self.assert_refused(self.answer, metadata, file_context=True)
        self.qualify()
        self.assertEqual(
            self.answer(metadata, file_context=True)[0]["document"], ["chunk of large"]
        )
        with mock.patch.object(
            self.middleware,
            "get_sources_from_items",
            mock.AsyncMock(side_effect=KeyError("fault")),
        ):
            self.assert_refused(self.answer, metadata, file_context=True)

    def main_gate_names(self, parsed):
        """What main.py's own import statement takes from the gate module."""

        return {
            alias.name: getattr(self.gate, alias.name)
            for node in parsed.body
            if isinstance(node, ast.ImportFrom)
            and node.module == "open_webui.retrieval.rag_gate"
            for alias in node.names
        }

    def test_an_uncaught_gate_error_answers_503_on_every_route(self):
        path = self.webui.source / "backend/open_webui/main.py"
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        handler = next(
            node
            for node in parsed.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "rag_unavailable_handler"
        )
        app = fastapi.FastAPI()
        exec(  # noqa: S102 - executes one definition of the exact patched source
            compile(ast.Module(body=[handler], type_ignores=[]), str(path), "exec"),
            {
                **self.main_gate_names(parsed),
                "JSONResponse": fastapi.responses.JSONResponse,
                "Request": fastapi.Request,
                "app": app,
            },
        )
        error = self.gate.RAGUnavailableError()
        response = run(app.exception_handlers[type(error)](None, error))
        self.assertEqual(response.status_code, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(json.loads(response.body), {"detail": str(error)})

    def complete_chat(self, metadata, ask_model):
        """Run chat completion's direct path around the real files handler."""

        path = self.webui.source / "backend/open_webui/main.py"
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        process_chat = next(
            node
            for node in ast.walk(parsed)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat"
        )
        answer = next(
            node
            for node in ast.walk(parsed)
            if isinstance(node, ast.Try)
            and isinstance(node.body[-1], ast.Return)
            and "process_chat(" in ast.unparse(node.body[-1])
        )
        completion = ast.parse(
            "async def chat_completion(request, form_data, user, metadata, model,"
            " tasks, message_ids):\n    pass\n"
        ).body[0]
        completion.body = [answer]
        statement = self.exec_file_context_statement()

        async def process_chat_payload(request, form_data, user, metadata, _model):
            sources = await statement(
                request,
                form_data,
                {"__event_emitter__": mock.AsyncMock()},
                user,
                metadata,
                [],
                True,
            )
            return {**form_data, "sources": sources}, metadata, [], False

        class FixtureResponse:
            pass

        namespace = {
            **self.main_gate_names(parsed),
            **dict.fromkeys(
                ("model_params", "model_capabilities", "default_params"), {}
            ),
            "HTTPException": fastapi.HTTPException,
            "Response": FixtureResponse,
            "aiohttp": SimpleNamespace(ClientPayloadError=ConnectionError),
            "apply_chat_model_params": lambda *_args: {},
            "asyncio": asyncio,
            "build_chat_response_context": mock.AsyncMock(),
            "chat_completion_handler": ask_model,
            "is_new_chat": False,
            "is_saved_chat_id": lambda _chat_id: False,
            "log": mock.Mock(),
            "merge_model_params": lambda *_args: {},
            "model_controls": {},
            "model_id": "chat",
            "process_chat_payload": process_chat_payload,
            "process_chat_response": mock.AsyncMock(return_value="answer"),
            "status": fastapi.status,
            "time": time,
            "tool_approval_mode": None,
        }
        exec(  # noqa: S102 - executes definitions of the exact patched source
            compile(
                ast.fix_missing_locations(
                    ast.Module(body=[process_chat, completion], type_ignores=[])
                ),
                str(path),
                "exec",
            ),
            namespace,
        )
        metadata = {**metadata, "message_id": None, "model_id": "chat"}
        return namespace["chat_completion"](
            self.request,
            {
                "metadata": metadata,
                "messages": [{"role": "user", "content": "private query"}],
                "model": "chat",
            },
            self.user,
            metadata,
            {},
            None,
            [{"message_id": None}],
        )

    def test_chat_completion_answers_503_or_asks_the_model(self):
        self.add_file("small", words(5))
        self.add_file("large", words(30_000))
        ask_model = mock.AsyncMock()
        large = self.metadata([attached("large")], chat_id=None)
        self.assert_503(self.complete_chat(large, ask_model))
        ask_model.assert_not_awaited()
        small = self.metadata([attached("small")], chat_id=None)
        self.assertEqual(run(self.complete_chat(small, ask_model)), "answer")
        ask_model.assert_awaited_once()

    # Whole documents the user asked for by name

    def test_mixed_full_context_chat_refuses_while_closed_and_passes_when_qualified(
        self,
    ):
        whole = words(30_000, "whole")
        self.add_file("full-file", whole)
        chunk = self.add_file("searched-file", words(30_000))
        mixed = [attached("full-file", context="full"), attached("searched-file")]
        self.assert_refused(self.chat, mixed)
        self.generate_queries.assert_not_awaited()
        self.qualify()
        self.assertEqual(self.chat(mixed), [whole, chunk])
        self.assertEqual(self.reranked, [chunk])

    def test_a_knowledge_base_set_to_the_whole_document_needs_the_qualified_gate(self):
        self.collections["kb"] = ["one", "two"]
        self.utils.Knowledges.get_files_by_id = mock.AsyncMock(
            return_value=[
                SimpleNamespace(id=text, filename=text, data={"content": text})
                for text in ("one", "two")
            ]
        )
        knowledge = {"type": "collection", "id": "kb", "context": "full"}
        self.assert_refused(self.chat, [knowledge])
        self.qualify()
        self.assertEqual(self.chat([knowledge]), ["one", "two"])

    def test_all_full_context_chat_passes_when_qualified_but_not_in_global_modes(
        self,
    ):
        texts = [words(30_000, name) for name in ("first", "second")]
        full = []
        for index, text in enumerate(texts):
            self.add_file(f"file-{index}", text)
            full.append(attached(f"file-{index}", context="full"))
        self.qualify()
        self.assertEqual(self.chat(full), texts)
        self.generate_queries.assert_not_awaited()
        for mode in GLOBAL_MODES:
            with self.subTest(mode=mode), mock.patch.dict(Config.values, mode):
                self.assert_refused(self.chat, full)


class BuiltinToolGateTests(RAGGateTestCase):
    """Every built-in tool passes the gate where the tool list is built."""

    USER = {"id": "fixture-user", "role": "user"}

    def build(self, *functions, metadata=None, model_knowledge=None):
        metadata = metadata or {}
        with mock.patch.object(self.tools, "get_builtin_tool_spec", tool_spec):
            return run(
                self.tools._build_builtin_tools(
                    self.request,
                    {"__user__": self.USER, "__metadata__": metadata},
                    functions,
                    {},
                    {},
                    metadata.get("files"),
                    model_knowledge,
                )
            )

    def call(self, name, metadata=None, model_knowledge=None, **arguments):
        # As in a chat with the notes tools, where manage_note may also write.
        tool = self.build(
            getattr(self.builtin, name),
            self.builtin.search_notes,
            metadata=metadata,
            model_knowledge=model_knowledge,
        )[name]["callable"]
        return run(tool(**arguments))

    def upstream_tool_names(self):
        path = self.webui.source / "backend/open_webui/utils/tools.py"
        imports = next(
            node
            for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.ImportFrom)
            and node.module == "open_webui.tools.builtin"
        )
        return {alias.name for alias in imports.names}

    def test_the_table_names_exactly_the_builtin_tools_upstream_offers(self):
        names = self.upstream_tool_names()
        self.assertGreater(len(names), 50)
        self.assertEqual(set(self.gate.BUILTIN_TOOL_POLICY), names)
        gate = self.gate
        self.assertEqual(
            {
                name: policy
                for name, policy in gate.BUILTIN_TOOL_POLICY.items()
                if policy != gate.OPEN
            },
            {
                "grep_chat_files": gate.DOCUMENT,
                "grep_knowledge_files": gate.DOCUMENT,
                "kb_exec": gate.DOCUMENT,
                "manage_artifact": gate.DOCUMENT,
                "query_knowledge_files": gate.DOCUMENT,
                "view_file": gate.DOCUMENT,
                "query_chat_files": gate.ASSEMBLY,
                "manage_note": gate.NOTE_READ,
                "search_notes": gate.NOTE_SEARCH,
            },
        )

    def test_every_builtin_tool_is_bound_through_the_gate(self):
        # Rebinding at call time starts from __function__, so that function
        # must be the gated one.
        self.replace(
            importlib.import_module("open_webui.utils.subagents"),
            "get_subagent_models",
            mock.AsyncMock(return_value=[]),
        )
        functions = {
            name: getattr(self.builtin, name) for name in self.upstream_tool_names()
        }
        tools = self.build(*functions.values())
        self.assertEqual(set(tools), set(functions))
        for name, function in functions.items():
            with self.subTest(tool=name):
                bound = tools[name]["callable"].__function__
                self.assertIsNot(bound, function)
                self.assertIs(bound.__wrapped__, function)
                self.assertEqual(inspect.signature(bound), inspect.signature(function))

    def test_a_tool_the_table_does_not_list_is_always_refused(self):
        called = mock.AsyncMock()

        async def new_upstream_tool(query: str) -> str:
            await called(query)
            return "document text"

        self.qualify()
        tool = self.build(new_upstream_tool)["new_upstream_tool"]["callable"]
        self.assert_tool_refused(run(tool(query="q")))
        called.assert_not_awaited()

    def test_document_tools_refuse_while_closed_and_run_when_qualified(self):
        documents = [
            name
            for name, policy in self.gate.BUILTIN_TOOL_POLICY.items()
            if policy == self.gate.DOCUMENT
        ]
        for name in documents:
            reader = mock.AsyncMock(return_value="document text")

            async def function(reader=reader):
                return await reader()

            function.__name__ = name
            tool = self.build(function)[name]["callable"]
            with self.subTest(tool=name):
                self.gate.close_required_reranker()
                self.assert_tool_refused(run(tool()))
                self.qualify()
                self.assertEqual(run(tool()), "document text")
                for mode in GLOBAL_MODES:
                    with mock.patch.dict(Config.values, mode):
                        self.assert_tool_refused(run(tool()))
                reader.assert_awaited_once()

    def test_open_tools_run_while_closed_and_keep_their_result(self):
        async def view_chat(chat_id: str) -> dict:
            return {"id": chat_id}

        def get_current_timestamp() -> str:
            return "now"

        tools = self.build(view_chat, get_current_timestamp)
        self.assertEqual(run(tools["view_chat"]["callable"](chat_id="a")), {"id": "a"})
        self.assertEqual(run(tools["get_current_timestamp"]["callable"]()), "now")

    def test_builtin_knowledge_tools_refuse_while_closed_and_read_when_qualified(self):
        # The real tools, for a tools-only model with one large attached file.
        text = "The brass key opens the seed cabinet. " + words(30_000)
        chunk = self.add_file("file-1", text)
        metadata = self.metadata([attached("file-1")])
        self.replace(
            self.builtin, "_has_read_access_to_file", mock.AsyncMock(return_value=True)
        )
        self.replace(
            self.builtin,
            "_grep_file_models",
            lambda files, *_args: json.dumps([f.data["content"][:40] for f in files]),
        )
        self.replace(
            self.builtin,
            "Groups",
            SimpleNamespace(get_groups_by_member_id=mock.AsyncMock(return_value=[])),
        )
        self.replace(
            sys.modules["open_webui.models.knowledge"],
            "Knowledges",
            SimpleNamespace(get_knowledges_by_file_id=mock.AsyncMock(return_value=[])),
        )
        calls = {
            "query_chat_files": ({"query": "cabinet"}, chunk),
            "grep_chat_files": ({"pattern": "brass"}, "brass key"),
            "grep_knowledge_files": (
                {"pattern": "brass", "file_id": "file-1"},
                "brass key",
            ),
            "view_file": ({"file_id": "file-1"}, "brass key"),
        }
        for name, (arguments, _) in calls.items():
            with self.subTest(state="closed", tool=name):
                self.assert_tool_refused(self.call(name, metadata, **arguments))
        self.qualify()
        for name, (arguments, expected) in calls.items():
            with self.subTest(state="qualified", tool=name):
                self.assertIn(expected, self.call(name, metadata, **arguments))

    def test_query_knowledge_files_reranks_and_reports_a_failed_search(self):
        chunk = self.add_file("file-1", words(5))
        knowledge = [{"type": "file", "id": "file-1", "source": "model"}]
        self.replace(
            self.builtin,
            "Groups",
            SimpleNamespace(get_groups_by_member_id=mock.AsyncMock(return_value=[])),
        )

        def ask():
            return self.call(
                "query_knowledge_files", {}, knowledge, query="private query"
            )

        self.assert_tool_refused(ask())
        self.vector_store.get.assert_not_awaited()
        self.qualify()
        self.assertEqual([c["content"] for c in json.loads(ask())], [chunk])
        self.collections["file-file-1"] = OSError("fault")
        self.assert_tool_refused(ask())

    def test_query_chat_files_follows_the_attached_file_rules(self):
        small, large = words(5, "small"), words(30_000, "large")
        self.add_file("small", small)
        large_chunk = self.add_file("large", large)

        def ask(files, **arguments):
            return json.loads(
                self.call(
                    "query_chat_files",
                    self.metadata(files, chat_id=TEMPORARY_CHAT),
                    query="private query",
                    **arguments,
                )
            )

        both = [attached("large"), attached("small")]
        # A tools-only model still gets its small file on a later turn.
        for _turn in range(2):
            self.assertEqual([c["content"] for c in ask(both[1:])], [small])
        self.assertEqual(ask(both)["status"], 503)
        # Asking for one file does not count the others against it.
        self.assertEqual([c["content"] for c in ask(both, file_id="small")], [small])
        self.qualify()
        # The count limits passages, never the files that go whole.
        self.assertEqual(
            [c["content"] for c in ask(both, count=1)], [small, large_chunk]
        )

    def test_a_tools_only_model_is_offered_its_file_tools_on_later_turns(self):
        model = {"info": {"meta": {"capabilities": {"file_context": False}}}}
        Config.values = {**Config.values, "user.permissions": {}}
        self.replace(
            self.tools,
            "get_permissions",
            mock.AsyncMock(return_value={"chat": {"file_upload": True}}),
        )
        self.replace(self.tools, "get_builtin_tool_spec", tool_spec)
        for turn in (1, 2):
            metadata = {
                **self.metadata([attached("small")], chat_id=SAVED_CHAT),
                "session_id": "session",
                "user_message": {"files": [attached("small")] if turn == 1 else []},
            }
            tools = run(
                self.tools.get_builtin_tools(
                    self.request,
                    {"__user__": self.USER, "__metadata__": metadata},
                    {},
                    model,
                )
            )
            with self.subTest(turn=turn):
                self.assertLessEqual(
                    {"list_chat_files", "query_chat_files", "view_file"}, set(tools)
                )

    def test_rebinding_at_call_time_keeps_the_gate_and_the_types(self):
        received = []

        async def view_file(file_id: str, offset: int = 0) -> str:
            received.append((file_id, offset))
            return "document text"

        tool = self.build(view_file)["view_file"]["callable"]
        updated = run(self.tools.get_updated_tool_function(tool, {"__messages__": []}))
        self.assert_tool_refused(run(updated(file_id="a")))
        self.qualify()
        self.assertEqual(run(updated(file_id="a", offset="3")), "document text")
        self.assertEqual(received, [("a", 3)])

    def test_the_mcp_route_answers_with_the_gate_error(self):
        # A call from outside a chat uses the same tool list.
        mcp = self.webui["routers.mcp"]
        self.replace(self.tools, "get_builtin_tool_spec", tool_spec)
        self.replace(
            self.tools, "get_permissions", mock.AsyncMock(return_value={"chat": {}})
        )
        user = SimpleNamespace(**self.USER, model_dump=lambda: self.USER)
        self.replace(mcp, "get_system_oauth_token", mock.AsyncMock(return_value=None))
        self.replace(self.middleware, "prepare_tool_call", lambda *_a, **_k: None)
        self.replace(
            self.middleware,
            "requires_tool_approval",
            mock.AsyncMock(return_value=False),
        )
        self.replace(
            self.middleware,
            "process_tool_result",
            mock.AsyncMock(side_effect=lambda _r, _n, result, *_a: (result, [], [])),
        )
        self.files["file-1"] = SimpleNamespace(id="file-1")
        request = SimpleNamespace(
            app=self.request.app,
            state=SimpleNamespace(),
            json=mock.AsyncMock(
                return_value={
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "view_file", "arguments": {}},
                }
            ),
        )
        response = run(mcp.handle_tools(request, None, user))
        result = json.loads(response.body)["result"]
        self.assert_tool_refused(result["content"][0]["text"])
        self.file_records.get_file_by_id.assert_not_awaited()

    # Notes

    def add_notes(self):
        self.stored_notes = {
            note_id: SimpleNamespace(
                id=note_id,
                title=note_id,
                user_id="fixture-user",
                created_at=1,
                updated_at=1,
                meta={},
                data={
                    "content": {"md": f"text of {note_id}"},
                    "pages": [
                        {
                            "id": "p",
                            "title": "P",
                            "content": {"md": f"text of {note_id}"},
                        }
                    ],
                },
            )
            for note_id in ("model-note", "folder-note", "chat-note", "own-note")
        }
        links = [
            {
                "note_id": note_id,
                "note_title": note_id,
                "page_id": "p",
                "page_title": "P",
                "context": f"text of {note_id}",
            }
            for note_id in ("model-note", "own-note")
        ]
        self.note_records = SimpleNamespace(
            get_note_by_id=mock.AsyncMock(side_effect=self.stored_notes.get),
            search_notes=mock.AsyncMock(
                return_value=SimpleNamespace(items=list(self.stored_notes.values()))
            ),
            get_backlinks=mock.AsyncMock(return_value=links),
        )
        self.replace(self.builtin, "Notes", self.note_records)
        self.replace(self.builtin, "has_note_access", mock.AsyncMock(return_value=True))
        self.replace(self.builtin, "matching_page", lambda data, _q: data["pages"][0])
        self.replace(self.builtin, "_note_pages", lambda _data: [])
        self.replace(self.builtin, "get_content_links", lambda _content: [])
        self.replace(self.builtin, "NotePageConflict", KeyError)
        self.replace(self.builtin, "get_page", lambda data, _page: data["pages"][0])
        self.replace(
            self.builtin,
            "Groups",
            SimpleNamespace(get_groups_by_member_id=mock.AsyncMock(return_value=[])),
        )

    def test_knowledge_attached_notes_refuse_while_closed_but_personal_notes_stay(self):
        self.add_notes()
        knowledge = [
            {"type": "note", "id": "model-note", "source": "model"},
            {"type": "note", "id": "folder-note", "source": "folder"},
            {"type": "note", "id": "chat-note", "source": "chat"},
        ]
        gated, personal = ("model-note", "folder-note"), ("chat-note", "own-note")

        def manage(note_id, method="view"):
            return self.call(
                "manage_note", {}, knowledge, method=method, note_id=note_id
            )

        def search():
            return [
                note["id"]
                for note in json.loads(
                    self.call("search_notes", {}, knowledge, query="text")
                )
            ]

        for note_id in gated:
            for method in ("view", "update"):
                with self.subTest(note=note_id, method=method):
                    self.assert_tool_refused(manage(note_id, method))
        self.note_records.get_note_by_id.assert_not_awaited()
        for note_id in personal:
            note = json.loads(manage(note_id))
            self.assertEqual(note["content"], f"text of {note_id}")
            self.assertEqual(
                [link["note_id"] for link in note["backlinks"]], ["own-note"]
            )
        self.assertEqual(search(), list(personal))
        with mock.patch.dict(Config.values, {"rag.full_context": True}):
            self.assert_tool_refused(manage("model-note"))

        self.qualify()
        for note_id in self.stored_notes:
            self.assertIn(note_id, json.loads(manage(note_id))["content"])
        self.assertEqual(len(json.loads(manage("own-note"))["backlinks"]), 2)
        self.assertEqual(search(), list(self.stored_notes))

    def test_attached_knowledge_reaches_the_wrapped_note_tools(self):
        # The server derives the attached knowledge from the model, the folder,
        # and the chat. The model supplies only the tool's own arguments.
        self.add_notes()
        Config.values = {**Config.values, "notes.enable": True, "user.permissions": {}}
        self.replace(
            self.tools,
            "get_permissions",
            mock.AsyncMock(return_value={"features": {"notes": True}, "chat": {}}),
        )
        self.replace(self.tools, "get_builtin_tool_spec", tool_spec)
        model = {
            "info": {
                "meta": {
                    "knowledge": [{"type": "note", "id": "model-note"}],
                    "capabilities": {"file_context": False},
                }
            }
        }
        metadata = {
            "folder_knowledge": [{"type": "note", "id": "folder-note"}],
            "files": [{"type": "note", "id": "chat-note"}],
        }
        tools = run(
            self.tools.get_builtin_tools(
                self.request,
                {"__user__": self.USER, "__metadata__": metadata},
                {},
                model,
            )
        )
        view, search = (tools[n]["callable"] for n in ("manage_note", "search_notes"))
        self.assertNotIn("__metadata__", inspect.signature(view).parameters)
        for note_id in ("model-note", "folder-note"):
            self.assert_tool_refused(run(view(method="view", note_id=note_id)))
        for note_id in ("chat-note", "own-note"):
            self.assertIn(
                note_id,
                json.loads(run(view(method="view", note_id=note_id)))["content"],
            )
        self.assertEqual(
            [note["id"] for note in json.loads(run(search(query="text")))],
            ["chat-note", "own-note"],
        )


class PickedUpItemTests(RAGGateTestCase):
    """Files that a request picks up, there and in the requests that follow."""

    USER = {"id": "fixture-user", "role": "user"}
    NOTE = {"type": "note", "id": "note-1", "name": "Note"}
    LATER_CHAT = "6f1d2c0a-9f8e-4b7d-8c6b-5a4938271605"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.subagents = cls.webui["utils.subagents"]
        cls.timers = cls.webui["utils.timers"]
        cls.tool_approval = cls.webui["utils.tool_approval"]
        cls.join_files = staticmethod(cls.exec_join_statements())

    def setUp(self):
        super().setUp()
        self.text = words(5, "attached")
        self.add_file("attached", self.text)
        self.knowledge_text = words(5, "knowledge")
        self.knowledge_chunk = self.add_file("knowledge", self.knowledge_text)
        self.knowledge = [attached("knowledge"), dict(self.NOTE)]
        self.record.insert(SAVED_CHAT, "attached")

        self.folder = None
        self.inlet_filter = lambda form_data: form_data
        self.sent = []
        self.request.app.state.redis = None
        self.request.app.state.CHAT_COMPLETION_HANDLER = mock.AsyncMock(
            side_effect=lambda _request, form_data, user: self.sent.append(
                stored(form_data)
            )
        )
        self.chats = mock.AsyncMock()
        self.chats.get_chat_folder_id.side_effect = lambda *_args: self.folder
        self.chats.get_messages_map_by_chat_id.return_value = {}
        self.chats.get_chat_by_id.return_value = None
        for module in (
            self.middleware,
            self.subagents,
            self.timers,
            self.tool_approval,
        ):
            self.replace(module, "Chats", self.chats)
        for module in (self.subagents, self.timers, self.tool_approval):
            self.replace(module, "machine_id_of", lambda _source: None)

    @classmethod
    def exec_join_statements(cls):
        """Run process_chat_payload's own statements that build the file list."""

        path = cls.webui.source / "backend/open_webui/utils/middleware.py"
        payload = next(
            node
            for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_chat_payload"
        )
        sources = [ast.unparse(node) for node in payload.body]

        def find(pattern):
            return next(
                index
                for index, source in enumerate(sources)
                if re.match(pattern, source)
            )

        first = find(r"form_data\['files'\] = ")
        last = find(r"try:\n    form_data = await process_pipeline_inlet_filter")
        pop = find(r"files = form_data\.pop\('files'")
        update = find(r"metadata\.update\(\n?\{'model_id'")
        dedupe = find(r"if files:\n    files = ")
        runner = ast.parse(
            "async def join_files(request, form_data, user, metadata, model,"
            " event_emitter, models=None, tool_ids=None, skill_ids=None,"
            " machine_id=None, features=None):\n    return metadata\n"
        ).body[0]
        runner.body[:0] = [
            *payload.body[first : last + 1],
            payload.body[pop],
            payload.body[dedupe],
            payload.body[update],
        ]
        namespace = dict(vars(cls.middleware))
        exec(  # noqa: S102 - executes statements of the exact patched source
            compile(
                ast.fix_missing_locations(ast.Module(body=[runner], type_ignores=[])),
                str(path),
                "exec",
            ),
            namespace,
        )
        return namespace["join_files"]

    def turn(self, files, *, knowledge=(), chat_id=SAVED_CHAT, media=()):
        """The metadata of one legacy-mode turn, after files joined the request."""

        async def inlet_filter(_request, form_data, _user, _models):
            return self.inlet_filter(form_data)

        folder = SimpleNamespace(id=self.folder, data={"files": []})
        self.join_files.__globals__.update(
            Chats=self.chats,
            Folders=SimpleNamespace(
                get_folder_by_id=mock.AsyncMock(return_value=folder)
            ),
            has_folder_access=mock.AsyncMock(return_value=True),
            process_pipeline_inlet_filter=inlet_filter,
        )
        return run(
            self.join_files(
                self.request,
                {
                    "files": files,
                    "messages": [{"role": "user", "content": "private query"}],
                    "model": "chat",
                },
                self.user,
                {
                    "chat_id": chat_id,
                    "media_file_ids": list(media),
                    "params": {"function_calling": "legacy"},
                },
                {"info": {"meta": {"knowledge": list(knowledge)}}},
                mock.AsyncMock(),
            )
        )

    def assert_searched(self, metadata, expected):
        """Refused while closed; and what a qualified gate sends."""

        self.gate.close_required_reranker()
        self.assert_refused(self.send, metadata)
        self.qualify()
        self.assertEqual(self.send(metadata), expected)
        self.gate.close_required_reranker()

    def assert_whole(self, metadata, expected):
        for state in ("closed", "qualified"):
            if state == "qualified":
                self.qualify()
            with self.subTest(state=state):
                self.assertEqual(self.send(metadata), expected)
        self.gate.close_required_reranker()

    def test_only_what_the_request_came_with_counts_as_attached(self):
        self.add_file("unrecorded", words(5))
        self.record.insert(SAVED_CHAT, "image")
        self.folder = "folder"
        self.folder_files["folder"] = []
        web = {"type": "web_search", "name": "web", "collection_name": "web"}
        filtered = attached("filtered")
        self.record.insert(SAVED_CHAT, "filtered")
        self.inlet_filter = lambda form_data: {
            **form_data,
            "files": [*form_data["files"], web, filtered],
        }
        incoming = [attached(name) for name in ("attached", "image", "unrecorded")]
        metadata = self.turn(incoming, knowledge=self.knowledge, media=["image"])
        self.assertEqual(metadata["attached_items"], [attached("attached")])
        mark = {self.gate.PICKED_UP: True}
        self.assertCountEqual(
            metadata["files"],
            [
                *incoming,
                {"type": "folder", "id": "folder", **mark},
                *({**item, **mark} for item in self.knowledge),
                {**web, **mark},
                {**filtered, **mark},
            ],
        )

    def test_the_models_own_settings_and_the_request_stay_unchanged(self):
        knowledge = stored(self.knowledge)
        files = [attached("attached")]
        self.turn(files, knowledge=self.knowledge)
        self.assertEqual(self.knowledge, knowledge)
        # A chat with several models gives each of them the same list.
        self.assertEqual(files, [attached("attached")])
        self.assertEqual(self.turn(files)["files"], [attached("attached")])

    def test_a_file_both_attached_and_in_the_models_knowledge_is_attached(self):
        metadata = self.turn(
            [attached("attached")], knowledge=[attached("attached", legacy=True)]
        )
        self.assert_whole(metadata, [self.text])
        # Also after an earlier request picked it up.
        earlier = attached("attached", **{self.gate.PICKED_UP: True})
        metadata = self.turn(
            [earlier, attached("attached")], knowledge=[attached("attached")]
        )
        self.assert_whole(metadata, [self.text])

    def test_a_later_turn_with_the_same_knowledge_lists_each_item_once(self):
        self.add_file("both", words(5))
        self.record.insert(SAVED_CHAT, "both")
        files = [attached("attached"), attached("both")]
        knowledge = [*self.knowledge, attached("both")]
        expected = [
            *files,
            *({**item, self.gate.PICKED_UP: True} for item in self.knowledge),
        ]
        for turn in (1, 2, 3):
            metadata = self.turn(files, knowledge=knowledge)
            with self.subTest(turn=turn):
                self.assertEqual(metadata["files"], expected)
                self.assertEqual(
                    metadata["attached_items"], [attached("attached"), attached("both")]
                )
            files = stored(metadata["files"])

    # A helper

    def delegate(self, metadata, *file_ids):
        """Start a helper with these files; return the request it sends."""

        self.sent.clear()
        self.chats.insert_new_chat.reset_mock()
        self.chats.get_message_by_id_and_message_id.return_value = {
            "content": "done",
            "done": True,
        }

        async def create_run(_redis, work, **_ids):
            return None, asyncio.ensure_future(work)

        with (
            mock.patch.object(self.subagents, "create_run", create_run),
            mock.patch.object(
                self.subagents,
                "_build_request",
                mock.AsyncMock(return_value=SimpleNamespace(state=SimpleNamespace())),
            ),
            mock.patch.object(
                sys.modules["open_webui.socket.main"], "sio", mock.AsyncMock()
            ),
        ):
            answer = run(
                self.subagents.delegate(
                    "task",
                    "",
                    file_ids=list(file_ids),
                    background=False,
                    request=self.request,
                    user_data=self.USER,
                    metadata={**metadata, "model_id": "chat"},
                    parent_chat_id=SAVED_CHAT,
                    parent_message_id="message",
                )
            )
        self.assertIn("done", answer)
        (request,) = self.sent
        return request

    def store_helper_chat(self, chat_id, request, *, rows):
        """Store the helper's chat; a copy of it has no file rows."""

        files = stored(request["user_message"]["files"])
        self.record.insert_message(chat_id, "user", files)
        if rows:
            self.record.insert(chat_id, *(item["id"] for item in files))

    def test_a_knowledge_item_handed_to_a_helper_is_not_attached(self):
        parent = self.turn([], knowledge=self.knowledge)
        for file_id, expected in (
            ("knowledge", [self.knowledge_chunk]),
            ("note-1", [self.note_text]),
        ):
            request = self.delegate(parent, file_id)
            self.assertEqual([item["id"] for item in request["files"]], [file_id])
            for rows in (True, False):
                chat_id = f"{file_id}-{rows}"
                self.store_helper_chat(chat_id, request, rows=rows)
                metadata = self.turn(stored(request["files"]), chat_id=chat_id)
                with self.subTest(file=file_id, rows=rows):
                    self.assertEqual(metadata["attached_items"], [])
                    self.assert_searched(metadata, expected)
            # The helper's stored chat keeps the item as it was handed over.
            form = self.chats.insert_new_chat.call_args.args[2].chat
            self.assertEqual(stored(form["files"]), request["files"])

            # The helper's model may have the same item in its own knowledge.
            metadata = self.turn(stored(request["files"]), knowledge=self.knowledge)
            self.assertEqual(metadata["attached_items"], [])
            for item in metadata["files"]:
                self.assertIs(item[self.gate.PICKED_UP], True)

    def test_a_file_the_user_attached_and_a_helper_received_goes_whole(self):
        parent = self.turn([attached("attached")], knowledge=self.knowledge)
        request = self.delegate(parent, "attached")
        for rows in (True, False):
            chat_id = f"attached-{rows}"
            self.store_helper_chat(chat_id, request, rows=rows)
            metadata = self.turn(stored(request["files"]), chat_id=chat_id)
            with self.subTest(rows=rows):
                self.assert_whole(metadata, [self.text])

    # A timer, and a reply that waited for the user's approval

    def fire_timer(self, metadata):
        """Set a timer in this turn, let it fire, and return its request."""

        self.sent.clear()
        run(
            self.timers.create_timer(
                prompt="later",
                at="5m",
                cancel_on=None,
                request=self.request,
                user_data=self.USER,
                metadata={**metadata, "model_id": "chat"},
                parent_chat_id=SAVED_CHAT,
                parent_message_id="message",
            )
        )
        created = self.chats.insert_new_chat.call_args
        meta = stored(created.kwargs["internal_meta"])
        self.chats.get_chat_by_id.return_value = SimpleNamespace(
            user_id="fixture-user", meta={**meta, "status": "running"}
        )
        self.chats.get_message_by_id_and_message_id.return_value = {"content": "later"}
        session = mock.AsyncMock()
        session.bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
        session.execute.return_value = SimpleNamespace(
            scalar_one_or_none=lambda: SimpleNamespace(id=SAVED_CHAT)
        )
        session.get.return_value = None
        database = mock.MagicMock()
        database.return_value.__aenter__.return_value = session
        messages = mock.AsyncMock()
        messages.get_messages_map_by_chat_id.return_value = {}
        with (
            mock.patch.multiple(
                self.timers,
                get_async_db=database,
                select=mock.MagicMock(),
                Chat=mock.MagicMock(),
                ChatMessages=messages,
                Users=mock.AsyncMock(),
                has_active_runs=mock.AsyncMock(return_value=False),
            ),
            mock.patch.object(
                self.subagents,
                "build_internal_request",
                mock.AsyncMock(return_value=SimpleNamespace(state=SimpleNamespace())),
            ),
            mock.patch.object(
                sys.modules["open_webui.socket.main"], "sio", mock.AsyncMock()
            ),
        ):
            run(self.timers.execute_due_timer(self.request.app, "timer"))
        (request,) = self.sent
        return request

    def resume_after_approval(self, metadata):
        """Pause this turn's reply for approval; return the resumed request."""

        with mock.patch.object(
            self.middleware, "get_event_emitter", mock.AsyncMock(return_value=None)
        ):
            run(
                self.middleware.pause_for_tool_approval(
                    SAVED_CHAT, "message", [], {}, metadata
                )
            )
        saved = self.chats.upsert_message_to_chat_by_id_and_message_id.call_args.args
        self.chats.get_message_by_id_and_message_id.return_value = {
            **stored(saved[2]),
            "model": "chat",
            "parentId": "question",
        }
        chat = SimpleNamespace(user_id="fixture-user", chat={}, variables={})
        users = SimpleNamespace(get_user_by_id=mock.AsyncMock(return_value=None))
        with mock.patch.object(self.tool_approval, "Users", users):
            return stored(
                run(
                    self.tool_approval.build_tool_approval_resume_payload(
                        SAVED_CHAT, "message", chat=chat
                    )
                )
            )

    def test_a_timer_and_a_resumed_reply_keep_what_counts_as_attached(self):
        for follow_up in (self.fire_timer, self.resume_after_approval):
            with self.subTest(follow_up=follow_up.__name__):
                first = self.turn([], knowledge=self.knowledge)
                request = follow_up(first)
                self.assertEqual(request["files"], first["files"])
                self.assertEqual(len(request["files"]), 2)
                # Even once the chat's record lists the file.
                self.record.insert(self.LATER_CHAT + follow_up.__name__, "knowledge")
                for item, expected in zip(
                    request["files"],
                    ([self.knowledge_chunk], [self.note_text]),
                    strict=True,
                ):
                    later = self.turn(
                        [item], chat_id=self.LATER_CHAT + follow_up.__name__
                    )
                    self.assertEqual(later["attached_items"], [])
                    self.assert_searched(later, expected)

                # A file that the user attached still counts there.
                first = self.turn([attached("attached")], knowledge=self.knowledge)
                later = self.turn(follow_up(first)["files"])
                self.assertEqual(later["attached_items"], [attached("attached")])
                later = self.turn(follow_up(self.turn([attached("attached")]))["files"])
                self.assert_whole(later, [self.text])


class ModelDefaultsTests(RAGGateTestCase):
    def packaged_default(self):
        text = (PACKAGE_DIR / "open-webui.env").read_text(encoding="utf-8")
        line = re.search(r"^DEFAULT_MODEL_METADATA=(.*)$", text, re.MULTILINE)
        self.assertIsNotNone(line)
        value = line.group(1)
        # systemd removes the single quotes and keeps the double ones inside.
        self.assertRegex(value, r"^'[^'\\]*'$")
        return json.loads(value[1:-1])

    def test_a_model_without_settings_gets_file_context_from_the_profile(self):
        default = self.packaged_default()
        self.assertEqual(default, {"capabilities": {"file_context": True}})
        models = self.webui["utils.models"]
        merge = next(
            node
            for node in ast.walk(ast.parse(Path(models.__file__).read_text()))
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "default_metadata"
        )
        listed = [
            {"id": "no-settings"},
            {"id": "workspace", "info": {"meta": {"capabilities": {"vision": True}}}},
            {
                "id": "tools-only",
                "info": {"meta": {"capabilities": {"file_context": False}}},
            },
        ]
        exec(  # noqa: S102 - executes one statement of the exact upstream source
            compile(ast.Module(body=[merge], type_ignores=[]), models.__file__, "exec"),
            {**vars(models), "default_metadata": default, "models": listed},
        )
        chat = {"session_id": "session", "params": {}}
        enabled = self.tools.is_file_context_enabled
        self.assertEqual(
            [enabled(model, chat) for model in listed], [True, True, False]
        )
        # Without the default, upstream gives this model file tools instead.
        self.assertIs(enabled({"id": "no-settings"}, chat), False)


class PatchFileTests(unittest.TestCase):
    def test_patch_is_bound_to_exact_source_and_covers_every_gated_file(self):
        patch = RAG_PATCH.read_text(encoding="utf-8")
        self.assertIn(
            "Open WebUI commit: dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5", patch
        )
        self.assertIn(
            "Open WebUI 0.14.3 sdist SHA-256: "
            "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89",
            patch,
        )
        self.assertEqual(
            re.findall(r"^diff --git a/(\S+) b/\1$", patch, re.MULTILINE),
            list(PATCHED_FILES),
        )

    def test_patch_applies_to_retained_exact_open_webui_source_and_compiles(self):
        temporary, source_root = materialize_exact_open_webui_source("0.14.3")
        self.addCleanup(temporary.cleanup)
        applied = subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-Np1", "-i", str(RAG_PATCH)],
            cwd=source_root,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        shutil.copyfile(
            RAG_GATE, source_root / "backend/open_webui/retrieval/rag_gate.py"
        )
        with tempfile.TemporaryDirectory() as bytecode:
            compiled = subprocess.run(
                [sys.executable, "-m", "compileall", "-q", "backend/open_webui"],
                cwd=source_root,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
                env={**os.environ, "PYTHONPYCACHEPREFIX": bytecode},
            )
        self.assertEqual(compiled.returncode, 0, compiled.stderr or compiled.stdout)


if __name__ == "__main__":
    unittest.main()
