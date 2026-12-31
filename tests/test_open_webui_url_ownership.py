"""Tests for patch 0012: bind automatically generated URL collections to their owner."""

import ast
import asyncio
import contextlib
import copy
import hashlib
import importlib.util
import logging
import re
import shutil
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import fastapi

from tests.open_webui_household_source_fixture import (
    FIXTURE_ROOT,
    materialize_exact_open_webui_source,
)
from tests.test_open_webui_qdrant_paging import AnyModels, GetResult, filter_matches, stub_module

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages/open-webui"
PATCH = PACKAGE / "0012-bind-url-collections-to-owner.patch"
ROUTER = "backend/open_webui/routers/retrieval.py"
UTILS = "backend/open_webui/retrieval/utils.py"
QDRANT = "backend/open_webui/retrieval/vector/dbs/qdrant_multitenancy.py"

SDIST_SHA256 = "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89"
# Exact bytes of the Qdrant multitenancy client and vector utils in the pinned 0.14.3 sdist.
QDRANT_FIXTURE = FIXTURE_ROOT / "open-webui-0.14.3-pristine-qdrant-multitenancy.py"
QDRANT_SHA256 = "1f69ef41660a10cef723aef37c40df88dbeb0a2d97bd0316af973f48bae2f1ee"
VECTOR_UTILS_FIXTURE = FIXTURE_ROOT / "open-webui-0.14.3-pristine-vector-utils.py"
VECTOR_UTILS_SHA256 = "4a221470c0a542853cf72c129a83a880d06a151d0393db4a90b51fa6bc3bd0d8"

PRECEDING_PATCHES = (
    ("0005-require-qualified-reranking.patch", (ROUTER, UTILS)),
    ("0007-keep-rag-credentials-external.patch", (ROUTER,)),
    ("0008-search-without-creating-indexes.patch", (QDRANT,)),
    ("0009-authenticate-service-peers.patch", (QDRANT,)),
)
COLLECTION_PREFIX = "open-webui-rag-v1"
PRECREATED_COLLECTIONS = (
    f"{COLLECTION_PREFIX}_memories",
    f"{COLLECTION_PREFIX}_knowledge",
    f"{COLLECTION_PREFIX}_files",
    f"{COLLECTION_PREFIX}_web-search",
    f"{COLLECTION_PREFIX}_hash-based",
)


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


class RAGUnavailableError(Exception):
    status_code = 503


class Document:
    def __init__(self, page_content, metadata=None):
        self.page_content = page_content
        self.metadata = dict(metadata or {})


class SearchResult(GetResult):
    def __init__(self, ids, documents, metadatas, distances):
        super().__init__(ids, documents, metadatas)
        self.distances = distances


def point_matches(point, qfilter) -> bool:
    if qfilter is None:
        return True
    name, _, clauses = qfilter
    if name != "Filter":
        raise ValueError(f"unsupported filter: {qfilter!r}")
    must = clauses.get("must", [])
    field_conditions = []
    for cond in must:
        if cond[0] == "HasIdCondition":
            if point.id not in cond[2]["has_id"]:
                return False
        else:
            field_conditions.append(cond)
    if not field_conditions:
        return True
    return filter_matches(point.payload, ("Filter", (), {"must": field_conditions}))


class FakeQdrantWire:
    """In-memory Qdrant wire fake with precreated collections and strict no-create rules."""

    def __init__(self, *args, **kwargs):
        self.points_by_collection = {name: [] for name in PRECREATED_COLLECTIONS}
        self.calls = []

    def collection_exists(self, collection_name):
        return collection_name in self.points_by_collection

    def create_collection(self, **kwargs):
        raise AssertionError(f"unexpected collection creation: {kwargs}")

    def create_payload_index(self, **kwargs):
        raise AssertionError(f"unexpected payload index creation: {kwargs}")

    def count(self, collection_name, count_filter=None, exact=True):
        self.calls.append(("count", collection_name))
        matching = [
            p for p in self.points_by_collection[collection_name] if point_matches(p, count_filter)
        ]
        return NS(count=len(matching))

    def upload_points(self, collection_name, points, wait=True):
        self.calls.append(("upload_points", collection_name))
        for pt in points:
            self.points_by_collection[collection_name].append(
                NS(id=pt.id, vector=pt.vector, payload=copy.deepcopy(pt.payload))
            )

    def scroll(self, collection_name, scroll_filter=None, limit=10, offset=None):
        self.calls.append(("scroll", collection_name))
        matching = [
            p for p in self.points_by_collection[collection_name] if point_matches(p, scroll_filter)
        ]
        start = 0 if offset is None else offset
        page = matching[start : start + limit]
        next_offset = start + limit if start + limit < len(matching) else None
        return page, next_offset

    def query_points(self, collection_name, query, limit=10, query_filter=None):
        self.calls.append(("query_points", collection_name))
        matching = [
            p for p in self.points_by_collection[collection_name] if point_matches(p, query_filter)
        ]
        return NS(
            points=[
                NS(id=p.id, payload=copy.deepcopy(p.payload), score=1.0)
                for p in matching[:limit]
            ]
        )

    def delete(self, collection_name, points_selector):
        self.calls.append(("delete", collection_name))
        selector_filter = points_selector[2]["filter"]
        self.points_by_collection[collection_name] = [
            p
            for p in self.points_by_collection[collection_name]
            if not point_matches(p, selector_filter)
        ]

    def facet(self, collection_name, key, limit=10):
        self.calls.append(("facet", collection_name))
        values = sorted(
            {
                p.payload[key]
                for p in self.points_by_collection[collection_name]
                if key in p.payload
            }
        )
        return NS(hits=[NS(value=v) for v in values[:limit]])


class AsyncVectorAdapter:
    """Async facade matching ASYNC_VECTOR_DB_CLIENT over the patched QdrantClient."""

    def __init__(self, sync_client):
        self.sync = sync_client

    async def has_collection(self, collection_name: str) -> bool:
        return self.sync.has_collection(collection_name)

    async def delete_collection(self, collection_name: str) -> None:
        return self.sync.delete_collection(collection_name)

    async def insert(self, collection_name: str, items) -> None:
        return self.sync.insert(collection_name, items)

    async def delete(self, collection_name: str, ids=None, filter=None):
        return self.sync.delete(collection_name, ids=ids, filter=filter)

    async def query(self, collection_name: str, filter, limit=None):
        return self.sync.query(collection_name, filter, limit=limit)

    async def get(self, collection_name: str):
        return self.sync.get(collection_name)

    async def list_collections(self):
        return self.sync.list_collections()


def load_vector_utils():
    spec = importlib.util.spec_from_file_location("open_webui_url_test_vector_utils", VECTOR_UTILS_FIXTURE)
    module = importlib.util.module_from_spec(spec)
    stubs = (
        stub_module("open_webui.env", VECTOR_METADATA_MAX_VALUE_CHARS=None),
        stub_module("open_webui.retrieval.vector.main", SearchResult=SearchResult),
        stub_module("open_webui.utils.misc", sanitize_text_for_db=lambda text: text),
    )
    with mock.patch.dict(sys.modules, {s.__name__: s for s in stubs}):
        spec.loader.exec_module(module)
    return module


def load_qdrant_multitenancy(path: Path, vector_utils):
    spec = importlib.util.spec_from_file_location("open_webui_url_test_qdrant_mt", path)
    module = importlib.util.module_from_spec(spec)
    stubs = (
        stub_module("grpc"),
        stub_module(
            "open_webui_service_tls",
            qdrant_client_options=lambda uri, prefer_grpc=False: {"url": uri},
        ),
        stub_module(
            "open_webui.config",
            QDRANT_API_KEY="test-key",
            QDRANT_COLLECTION_PREFIX=COLLECTION_PREFIX,
            QDRANT_GRPC_PORT=6334,
            QDRANT_HNSW_M=16,
            QDRANT_ON_DISK=False,
            QDRANT_PREFER_GRPC=False,
            QDRANT_TIMEOUT=5,
            QDRANT_URI="https://127.0.0.1:6333",
        ),
        stub_module(
            "open_webui.retrieval.vector.main",
            GetResult=GetResult,
            SearchResult=SearchResult,
            VectorDBBase=object,
            VectorItem=dict,
        ),
        stub_module(
            "open_webui.retrieval.vector.utils",
            iter_filter_conditions=vector_utils.iter_filter_conditions,
            process_metadata=vector_utils.process_metadata,
        ),
        stub_module("qdrant_client", QdrantClient=FakeQdrantWire),
        stub_module("qdrant_client.http.models", PointStruct=lambda **kw: NS(**kw)),
        stub_module("qdrant_client.http.exceptions", UnexpectedResponse=Exception),
        stub_module("qdrant_client.models", models=AnyModels()),
    )
    with mock.patch.dict(sys.modules, {s.__name__: s for s in stubs}):
        spec.loader.exec_module(module)
    return module


def compile_definitions(path: Path, names: set[str], assignments: set[str] = frozenset()):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    selected = []
    found = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            copied = copy.deepcopy(node)
            copied.decorator_list = []
            for arg in ast.walk(copied):
                if isinstance(arg, ast.arg):
                    arg.annotation = None
            copied.returns = None
            selected.append(copied)
            found.add(node.name)
        elif isinstance(node, ast.Assign) and assignments:
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(t in assignments for t in targets):
                selected.append(copy.deepcopy(node))
                found.update(t for t in targets if t in assignments)
    expected = names | assignments
    if found != expected:
        raise AssertionError(f"missing source definitions in {path}: {expected - found}")
    return compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])), str(path), "exec")


UTILS_NAMES = {
    "_url_collection_owner_prefix",
    "get_url_collection_name",
    "_is_safe_collection_name",
    "resolve_collection_names",
    "has_access_to_collection",
    "filter_accessible_collections",
    "get_sources_from_items",
}
ROUTER_NAMES = {
    "_validate_collection_access",
    "_chunk_docs",
    "save_docs_to_vector_db",
    "index_file",
    "process_web",
    "process_url",
    "process_text",
    "process_files_batch",
    "query_doc_handler",
    "query_collection_handler",
    "get_vector_collections",
    "get_vector_collection",
}


class CompiledSource:
    """The Qdrant client module and the selected retrieval functions from one Open WebUI tree."""

    def __init__(self, source: Path, vector_utils):
        self.source = source
        self.qdrant_mod = load_qdrant_multitenancy(source / QDRANT, vector_utils)
        self.utils_code = compile_definitions(source / UTILS, UTILS_NAMES, assignments={"_SAFE_COLLECTION_NAME_RE"})
        self.router_code = compile_definitions(source / ROUTER, ROUTER_NAMES)


class Runtime:
    def __init__(self, compiled: CompiledSource):
        self.owner = NS(id="00000000-0000-0000-0000-000000000001", role="user", name="Owner")
        self.other = NS(id="00000000-0000-0000-0000-000000000002", role="user", name="Other")
        self.admin = NS(id="00000000-0000-0000-0000-000000000099", role="admin", name="Admin")
        self.config = {
            "web.search.bypass_embedding_and_retrieval": False,
            "rag.bypass_embedding_and_retrieval": False,
            "rag.file.max_size": None,
            "rag.enable_markdown_header_text_splitter": False,
            "rag.text_splitter": "character",
            "rag.chunk_size": 1000,
            "rag.chunk_overlap": 0,
            "rag.embedding_engine": "openai",
            "rag.embedding_model": "local-test",
            "rag.embedding_batch_size": 1,
            "rag.embedding_content_prefix": "",
            "rag.embedding_query_prefix": "",
            "rag.enable_hybrid_search": True,
            "rag.top_k": 5,
            "rag.top_k_reranker": 3,
            "rag.relevance_threshold": 0.0,
            "rag.hybrid_bm25_weight": 0.5,
            "rag.enable_hybrid_search_enriched_texts": False,
        }
        self.knowledge = NS(
            check_access_by_user_id=AsyncMock(return_value=False),
            get_knowledge_by_id=AsyncMock(return_value=None),
            get_knowledge_names_by_ids=AsyncMock(return_value={}),
        )
        self.file_access = AsyncMock(return_value=False)
        self.files_by_id = {}

        self.vector = compiled.qdrant_mod.QdrantClient()
        self.async_vector = AsyncVectorAdapter(self.vector)

        async def get_many(*keys):
            return {k: self.config.get(k) for k in keys}

        def read_collections_sync(collection_names):
            docs, metas = [], []
            for cname in collection_names:
                res = self.vector.get(cname)
                if res and res.documents:
                    docs.extend(res.documents[0])
                    metas.extend(res.metadatas[0])
            return {"documents": [docs], "metadatas": [metas], "distances": [[1.0] * len(docs)]}

        async def fake_query_doc_hybrid(collection_name, **kw):
            return read_collections_sync([collection_name])

        async def fake_query_collections_hybrid(collection_names, **kw):
            return read_collections_sync(collection_names)

        async def fake_query_collection(request, collection_names, **kw):
            return read_collections_sync(collection_names)

        async def fake_expand_folder_items(items, user):
            return list(items), set()

        async def fake_require_items_ready(*args, **kwargs):
            return frozenset(), frozenset()

        async def get_file_by_id(file_id, db=None):
            return self.files_by_id.get(file_id)

        @contextlib.asynccontextmanager
        async def get_async_db():
            yield NS()

        quiet_log = logging.getLogger("test_open_webui_url_ownership.runtime")
        quiet_log.handlers = [logging.NullHandler()]
        quiet_log.propagate = False

        self.ns = dict(
            hashlib=hashlib,
            re=re,
            asyncio=asyncio,
            time=time,
            uuid=uuid,
            log=quiet_log,
            HTTPException=HTTPException,
            RAGUnavailableError=RAGUnavailableError,
            Document=Document,
            status=NS(
                HTTP_403_FORBIDDEN=403,
                HTTP_400_BAD_REQUEST=400,
                HTTP_404_NOT_FOUND=404,
                HTTP_500_INTERNAL_SERVER_ERROR=500,
            ),
            ERROR_MESSAGES=NS(
                ACCESS_PROHIBITED="forbidden",
                NOT_FOUND="not found",
                EMPTY_CONTENT="empty",
                DUPLICATE_CONTENT="duplicate",
                DEFAULT=lambda *a: str(a),
            ),
            Depends=lambda x: None,
            Query=fastapi.Query,
            get_verified_user=object(),
            get_admin_user=object(),
            Config=NS(get_many=get_many),
            RETRIEVAL_CONFIG_KEYS={k: k for k in self.config},
            Knowledges=self.knowledge,
            Files=NS(
                get_file_by_id=AsyncMock(side_effect=get_file_by_id),
                get_file_metadatas_by_ids=AsyncMock(return_value=[]),
                update_file_data_by_id=AsyncMock(),
                update_file_hash_by_id=AsyncMock(),
            ),
            get_async_db=get_async_db,
            Users=NS(get_users_by_user_ids=AsyncMock(return_value=[])),
            has_access_to_file=self.file_access,
            ENABLE_RETRIEVAL_UNSCOPED_COLLECTIONS=False,
            BYPASS_RETRIEVAL_ACCESS_CONTROL=False,
            calculate_sha256_string=lambda s: hashlib.sha256(s.encode()).hexdigest(),
            get_content_from_url=AsyncMock(side_effect=self.content),
            YoutubeTranscriptError=type("YoutubeTranscriptError", (Exception,), {}),
            RecursiveCharacterTextSplitter=lambda **kw: NS(split_documents=lambda docs: docs),
            sanitize_text_for_db=lambda s: s,
            EMBEDDING_BUFFER_SIZE=100,
            EMBEDDING_TIMEOUT=5,
            get_embedding_function_by_config=lambda cfg, ef: self.embed,
            is_youtube_url=lambda url: urlsplit(url).hostname in {"youtube.com", "www.youtube.com", "youtu.be"},
            _fetch_url=AsyncMock(return_value={"kind": "web"}),
            ASYNC_VECTOR_DB_CLIENT=self.async_vector,
            get_vector_db_client=lambda: self.vector,
            run_in_threadpool=asyncio.to_thread,
            aiohttp=NS(
                ClientResponseError=type("ClientResponseError", (Exception,), {"status": 500}),
                ClientConnectionError=type("ClientConnectionError", (Exception,), {}),
            ),
            EVENTS=NS(
                RETRIEVAL_CONTENT_PROCESSED="processed",
                RETRIEVAL_CONTENT_PROCESS_FAILED="failed",
            ),
            publish_event=AsyncMock(),
            require_app_document_retrieval=AsyncMock(),
            get_app_reranking_function=AsyncMock(return_value=object()),
            query_doc_with_hybrid_search=fake_query_doc_hybrid,
            query_collection_with_hybrid_search=fake_query_collections_hybrid,
            query_collection=fake_query_collection,
            query_doc=lambda collection_name, query_embedding, k, user=None: self.vector.search(
                collection_name, [query_embedding], limit=k
            ),
            get_all_items_from_collections=read_collections_sync,
            expand_folder_items=fake_expand_folder_items,
            require_items_ready=fake_require_items_ready,
            attachment_key=lambda item: None,
            VECTOR_DB="qdrant",
            VECTOR_COLLECTION_PAGE_SIZE=50,
            BatchProcessFilesResponse=lambda results, errors: NS(results=results, errors=errors),
            BatchProcessFilesResult=lambda **kw: NS(**kw),
        )

        exec(compiled.utils_code, self.ns)
        exec(compiled.router_code, self.ns)

    @property
    def calls(self):
        return self.vector.client.calls

    def key(self, name: str) -> tuple[str, str]:
        return self.vector._get_collection_and_tenant_id(name)

    def tenant_points(self, name: str):
        mt_collection, tenant_id = self.key(name)
        return [
            p
            for p in self.vector.client.points_by_collection[mt_collection]
            if p.payload.get("tenant_id") == tenant_id
        ]

    async def content(self, request, url, config=None):
        # Loader-supplied created_by metadata must not establish ownership.
        return request.content, [Document(page_content=request.content, metadata={"created_by": "loader-origin"})]

    async def embed(self, texts, **kw):
        return [[1.0, 0.0] for _ in texts]

    def make_request(self, content="first"):
        return NS(
            content=content,
            app=NS(state=NS(ef=None, EMBEDDING_FUNCTION=self.embed)),
        )

    async def ingest(
        self,
        user,
        *,
        name=None,
        content="first",
        overwrite=True,
        process=True,
        entry="process_web",
        url="https://example.invalid/article",
    ):
        request = self.make_request(content=content)
        kwargs = dict(process=process, user=user)
        if entry == "process_web":
            kwargs["overwrite"] = overwrite
        return await self.ns[entry](request, NS(url=url, collection_name=name), **kwargs)

    async def query_doc(self, user, collection_name, query="q"):
        form = NS(
            collection_name=collection_name,
            query=query,
            k=5,
            k_reranker=3,
            r=0.0,
            hybrid=True,
            hybrid_bm25_weight=0.5,
        )
        return await self.ns["query_doc_handler"](self.make_request(), form, user=user)

    async def query_collections(self, user, collection_names, query="q"):
        form = NS(
            collection_names=list(collection_names),
            query=query,
            k=5,
            k_reranker=3,
            r=0.0,
            hybrid=True,
            hybrid_bm25_weight=0.5,
            enable_enriched_texts=False,
        )
        return await self.ns["query_collection_handler"](self.make_request(), form, user=user)

    async def chat_sources(self, user, items):
        return await self.ns["get_sources_from_items"](
            request=self.make_request(),
            items=items,
            queries=["q"],
            embedding_function=self.embed,
            k=5,
            reranking_function=object(),
            k_reranker=3,
            r=0.0,
            hybrid_bm25_weight=0.5,
            hybrid_search=True,
            full_context=False,
            user=user,
        )


def materialize_tree():
    temp, source = materialize_exact_open_webui_source("0.14.3")
    try:
        if hashlib.sha256(QDRANT_FIXTURE.read_bytes()).hexdigest() != QDRANT_SHA256:
            raise AssertionError("qdrant multitenancy fixture digest mismatch")
        if hashlib.sha256(VECTOR_UTILS_FIXTURE.read_bytes()).hexdigest() != VECTOR_UTILS_SHA256:
            raise AssertionError("vector utils fixture digest mismatch")
        (source / QDRANT).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(QDRANT_FIXTURE, source / QDRANT)
        for patch_name, targets in PRECEDING_PATCHES:
            args = ["git", "apply", *(f"--include={t}" for t in targets), str(PACKAGE / patch_name)]
            subprocess.run(args, cwd=source, check=True, capture_output=True)
        subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-Np1", "-i", str(PATCH)],
            cwd=source,
            check=True,
            capture_output=True,
        )
    except BaseException:
        temp.cleanup()
        raise
    return temp, source


class URLCollectionOwnershipTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.vector_utils = load_vector_utils()
        cls.temp, cls.source = materialize_tree()
        # Compile the complete patched modules, not only the extracted functions.
        for relative in (ROUTER, UTILS, QDRANT):
            compile((cls.source / relative).read_text(encoding="utf-8"), relative, "exec")
        cls.compiled = CompiledSource(cls.source, cls.vector_utils)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    async def asyncSetUp(self):
        self.rt = Runtime(self.compiled)

    def test_fixtures_match_recorded_digests_and_recipe_names_the_sdist_hash(self):
        self.assertEqual(hashlib.sha256(QDRANT_FIXTURE.read_bytes()).hexdigest(), QDRANT_SHA256)
        self.assertEqual(hashlib.sha256(VECTOR_UTILS_FIXTURE.read_bytes()).hexdigest(), VECTOR_UTILS_SHA256)
        self.assertIn(SDIST_SHA256, (PACKAGE / "PKGBUILD").read_text(encoding="utf-8"))

    async def test_two_users_same_url_get_separate_owner_bound_collections(self):
        for entry, url in (
            ("process_web", "https://example.invalid/article"),
            ("process_url", "https://example.invalid/article"),
            ("process_url", "https://youtube.com/watch?v=test"),
            ("process_url", "https://youtu.be/testvideo11"),
        ):
            for name in (None, ""):
                with self.subTest(entry=entry, name=name, url=url):
                    rt = Runtime(self.compiled)
                    first = await rt.ingest(rt.owner, entry=entry, name=name, url=url, content="first")
                    second = await rt.ingest(rt.other, entry=entry, name=name, url=url, content="second")
                    a, b = first["collection_name"], second["collection_name"]
                    self.assertNotEqual(a, b)
                    self.assertRegex(a, r"^url-[0-9a-f]{32}-[0-9a-f]{26}$")
                    self.assertRegex(b, r"^url-[0-9a-f]{32}-[0-9a-f]{26}$")
                    self.assertEqual(len(a), 63)
                    self.assertEqual(rt.key(a), (f"{COLLECTION_PREFIX}_hash-based", a))
                    self.assertEqual(rt.key(b), (f"{COLLECTION_PREFIX}_hash-based", b))
                    a_points = rt.tenant_points(a)
                    b_points = rt.tenant_points(b)
                    self.assertEqual([p.payload["text"] for p in a_points], ["first"])
                    self.assertEqual([p.payload["text"] for p in b_points], ["second"])
                    self.assertEqual(a_points[0].payload["metadata"]["created_by"], rt.owner.id)
                    self.assertEqual(b_points[0].payload["metadata"]["created_by"], rt.other.id)

    async def test_generated_and_supplied_names_run_write_authorization_before_storage(self):
        rt = self.rt
        original_validate = rt.ns["_validate_collection_access"]
        checked = []

        async def recording_validate(names, user, access_type="read"):
            # Must run before any vector store write or deletion on this call.
            self.assertEqual(rt.calls, [])
            checked.append((list(names), user.id, access_type))
            return await original_validate(names, user, access_type=access_type)

        rt.ns["_validate_collection_access"] = recording_validate
        generated = (await rt.ingest(rt.owner, name=None, content="generated"))["collection_name"]
        self.assertEqual(checked, [([generated], rt.owner.id, "write")])

        checked.clear()
        rt.calls.clear()
        await rt.ingest(rt.owner, name=generated, content="supplied", overwrite=False)
        self.assertEqual(checked, [([generated], rt.owner.id, "write")])

    async def test_owner_can_read_overwrite_and_append_own_url_collection(self):
        rt = self.rt
        name = (await rt.ingest(rt.owner, content="owner-v1"))["collection_name"]
        other_name = (await rt.ingest(rt.other, content="other-v1"))["collection_name"]

        # Owner reads own URL collection with ENABLE_RETRIEVAL_UNSCOPED_COLLECTIONS=False.
        self.assertEqual(await rt.ns["filter_accessible_collections"]({name}, rt.owner), {name})
        doc_res = await rt.query_doc(rt.owner, name)
        self.assertEqual(doc_res["documents"], [["owner-v1"]])
        col_res = await rt.query_collections(rt.owner, [name])
        self.assertEqual(col_res["documents"], [["owner-v1"]])
        sources = await rt.chat_sources(rt.owner, [{"type": "text", "collection_name": name}])
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["document"], ["owner-v1"])

        # Same URL remains stable for the owner and overwrites only the owner's tenant.
        again = await rt.ingest(rt.owner, content="owner-v2")
        self.assertEqual(again["collection_name"], name)
        self.assertEqual([p.payload["text"] for p in rt.tenant_points(name)], ["owner-v2"])
        self.assertEqual([p.payload["text"] for p in rt.tenant_points(other_name)], ["other-v1"])

        # Owner can append to own collection.
        await rt.ingest(rt.owner, name=name, content="owner-v3", overwrite=False)
        self.assertEqual([p.payload["text"] for p in rt.tenant_points(name)], ["owner-v2", "owner-v3"])
        self.assertTrue(all(p.payload["metadata"]["created_by"] == rt.owner.id for p in rt.tenant_points(name)))

        # process=False and web.search.bypass_embedding_and_retrieval perform no vector writes.
        rt.calls.clear()
        self.assertNotIn("collection_name", await rt.ingest(rt.other, name=name, process=False))
        self.assertEqual(rt.calls, [])
        rt.config["web.search.bypass_embedding_and_retrieval"] = True
        self.assertIsNone((await rt.ingest(rt.owner))["collection_name"])
        self.assertEqual(rt.calls, [])

    async def test_non_owner_is_denied_read_overwrite_and_append_on_url_collection(self):
        rt = self.rt
        name = (await rt.ingest(rt.owner, content="owner-only"))["collection_name"]
        rt.files_by_id["other-file"] = NS(
            id="other-file",
            user_id=rt.other.id,
            filename="note.txt",
            meta={},
            data={"content": "other-file-content"},
            path=None,
        )
        for unscoped in (False, True):
            rt.ns["ENABLE_RETRIEVAL_UNSCOPED_COLLECTIONS"] = unscoped
            with self.subTest(unscoped=unscoped):
                for overwrite in (True, False):
                    rt.calls.clear()
                    with self.assertRaises(HTTPException) as err:
                        await rt.ingest(rt.other, name=name, content="other-write", overwrite=overwrite)
                    self.assertEqual(err.exception.status_code, 403)
                    self.assertEqual(rt.calls, [])

                rt.calls.clear()
                with self.assertRaises(HTTPException) as err:
                    await rt.ingest(rt.other, entry="process_url", name=name, content="other-url")
                self.assertEqual(err.exception.status_code, 403)
                self.assertEqual(rt.calls, [])

                rt.calls.clear()
                with self.assertRaises(HTTPException) as err:
                    await rt.ns["process_text"](
                        rt.make_request(),
                        NS(name="note", content="other-text", collection_name=name),
                        user=rt.other,
                    )
                self.assertEqual(err.exception.status_code, 403)
                self.assertEqual(rt.calls, [])

                rt.calls.clear()
                with self.assertRaises(HTTPException) as err:
                    await rt.ns["index_file"](
                        rt.make_request(),
                        NS(file_id="other-file", content="other-file-content", collection_name=name),
                        user=rt.other,
                        db=NS(commit=AsyncMock()),
                    )
                self.assertIn(err.exception.status_code, (400, 403))
                self.assertIn("forbidden", str(err.exception.detail))
                self.assertEqual(rt.calls, [])

                rt.calls.clear()
                with self.assertRaises(HTTPException) as err:
                    await rt.ns["process_files_batch"](
                        rt.make_request(),
                        NS(files=[], collection_name=name),
                        user=rt.other,
                    )
                self.assertEqual(err.exception.status_code, 403)
                self.assertEqual(rt.calls, [])

                rt.calls.clear()
                with self.assertRaises(HTTPException) as err:
                    await rt.query_doc(rt.other, name)
                self.assertEqual(err.exception.status_code, 403)
                self.assertEqual(rt.calls, [])

                rt.calls.clear()
                with self.assertRaises(HTTPException) as err:
                    await rt.query_collections(rt.other, [name])
                self.assertEqual(err.exception.status_code, 403)
                self.assertEqual(rt.calls, [])

                rt.calls.clear()
                self.assertEqual(await rt.ns["filter_accessible_collections"]({name}, rt.other), set())
                for item in (
                    {"type": "text", "collection_name": name},
                    {"type": "web_search", "collection_name": name},
                ):
                    self.assertEqual(await rt.chat_sources(rt.other, [item]), [])
                rt.ns["BYPASS_RETRIEVAL_ACCESS_CONTROL"] = True
                try:
                    self.assertEqual(await rt.chat_sources(rt.other, [{"collection_name": name}]), [])
                    self.assertEqual(await rt.chat_sources(rt.other, [{"collection_names": [name]}]), [])
                finally:
                    rt.ns["BYPASS_RETRIEVAL_ACCESS_CONTROL"] = False
                self.assertEqual(rt.calls, [])

        self.assertEqual([p.payload["text"] for p in rt.tenant_points(name)], ["owner-only"])

    async def test_url_namespace_binds_complete_user_id_and_canonical_format(self):
        rt = self.rt
        mint = rt.ns["get_url_collection_name"]
        owner = NS(id="x" * 200 + "a", role="user")
        other = NS(id="x" * 200 + "b", role="user")
        name = mint(owner.id, "same-url")
        self.assertEqual(len(name), 63)
        self.assertNotEqual(name, mint(other.id, "same-url"))
        self.assertNotEqual(name, mint(owner.id, "same-url/"))

        rt.ns["ENABLE_RETRIEVAL_UNSCOPED_COLLECTIONS"] = True
        malformed = {
            name + "\n",
            name[:-1],
            name + "a",
            name.upper(),
            "url-not-an-owner",
            "url-",
            "url_",
            "-url-",
            "_URL_",
        }
        self.assertEqual(await rt.ns["filter_accessible_collections"](malformed, owner), set())
        self.assertEqual(await rt.ns["filter_accessible_collections"]({name}, other), set())
        for variant in malformed:
            with self.subTest(variant=variant):
                self.assertFalse(await rt.ns["has_access_to_collection"](variant, owner, "read"))
                self.assertFalse(await rt.ns["has_access_to_collection"](variant, other, "write"))

    async def test_backend_normalized_url_aliases_remain_denied(self):
        rt = self.rt
        name = (await rt.ingest(rt.owner))["collection_name"]
        aliases = {
            name.replace("-", "_"),
            name.replace("-", "_", 1),
            name.capitalize(),
            "_" + name + "_",
            "-" + name + "-",
            "_" + name.replace("-", "_").capitalize() + "_",
        }
        self.assertTrue(
            all(
                alias.replace("-", "_").strip("_")[0].upper() + alias.replace("-", "_").strip("_")[1:]
                == name.replace("-", "_").capitalize()
                for alias in aliases
            )
        )
        rt.ns["ENABLE_RETRIEVAL_UNSCOPED_COLLECTIONS"] = True
        for alias in aliases:
            for caller in (rt.other, rt.owner):
                with self.subTest(alias=alias, caller=caller.id):
                    rt.calls.clear()
                    with self.assertRaises(HTTPException) as err:
                        await rt.ingest(caller, name=alias)
                    self.assertEqual(err.exception.status_code, 403)
                    self.assertEqual(rt.calls, [])
                    self.assertEqual(await rt.ns["filter_accessible_collections"]({alias}, caller), set())

    async def test_legacy_url_hashes_remain_unclaimed_and_routed_to_hash_based(self):
        rt = self.rt
        url = "https://example.invalid/legacy-article"
        legacy = hashlib.sha256(url.encode()).hexdigest()[:63]
        self.assertEqual(rt.key(legacy), (f"{COLLECTION_PREFIX}_hash-based", legacy))
        rt.vector.insert(
            legacy,
            [{"id": str(uuid.uuid4()), "text": "legacy-data", "vector": [1.0, 0.0], "metadata": {"source": url}}],
        )

        # Under the default setting, a non-admin user cannot read or write the legacy hash.
        self.assertEqual(await rt.ns["filter_accessible_collections"]({legacy}, rt.owner), set())
        rt.calls.clear()
        with self.assertRaises(HTTPException) as err:
            await rt.ingest(rt.owner, name=legacy, content="claim-attempt")
        self.assertEqual(err.exception.status_code, 403)
        self.assertEqual(rt.calls, [])

        # Reprocessing the same URL under its owner creates a separate owner-bound collection.
        reprocessed = (await rt.ingest(rt.owner, url=url, content="reprocessed"))["collection_name"]
        self.assertNotEqual(reprocessed, legacy)
        self.assertEqual([p.payload["text"] for p in rt.tenant_points(reprocessed)], ["reprocessed"])
        self.assertEqual([p.payload["text"] for p in rt.tenant_points(legacy)], ["legacy-data"])

    async def test_explicit_file_shared_knowledge_and_admin_permissions_preserved(self):
        rt = self.rt
        rt.knowledge.check_access_by_user_id.side_effect = (
            lambda name, user_id, permission: name == "shared-kb" and permission == "write"
        )
        rt.file_access.side_effect = (
            lambda file_id, access_type, user: file_id == "shared-file" and access_type == "write"
        )
        for name in ("shared-kb", "file-shared-file"):
            await rt.ingest(rt.owner, name=name, content="first")
            await rt.ingest(rt.other, name=name, content="second", overwrite=False)
            self.assertEqual(len(rt.tenant_points(name)), 2)

        rt.knowledge.check_access_by_user_id.side_effect = None
        rt.knowledge.check_access_by_user_id.return_value = False
        rt.calls.clear()
        with self.assertRaises(HTTPException) as err:
            await rt.ingest(rt.other, name="shared-kb")
        self.assertEqual(err.exception.status_code, 403)
        self.assertEqual(rt.calls, [])

        # Admin gets an isolated owner-bound collection when submitting the same URL,
        # and can still list, inspect, and overwrite user collections.
        owner_name = (await rt.ingest(rt.owner, content="owner-doc"))["collection_name"]
        admin_name = (await rt.ingest(rt.admin, content="admin-doc"))["collection_name"]
        self.assertNotEqual(owner_name, admin_name)
        self.assertEqual([p.payload["text"] for p in rt.tenant_points(owner_name)], ["owner-doc"])

        listing = await rt.ns["get_vector_collections"](user=rt.admin)
        listed_names = {item["name"] for item in listing["items"]}
        self.assertIn(owner_name, listed_names)
        self.assertIn(admin_name, listed_names)

        inspected = await rt.ns["get_vector_collection"](owner_name, page=1, user=rt.admin)
        self.assertEqual([row["text"] for row in inspected["items"]], ["owner-doc"])

        await rt.ingest(rt.admin, name=owner_name, content="admin-replacement")
        self.assertEqual([p.payload["text"] for p in rt.tenant_points(owner_name)], ["admin-replacement"])

    def test_router_imports_the_collection_name_helper(self):
        # The runtime above shares one namespace, so it cannot notice a missing import.
        tree = ast.parse((self.source / ROUTER).read_text(encoding="utf-8"))
        imported = {
            alias.asname or alias.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module == "open_webui.retrieval.utils"
            for alias in node.names
        }
        self.assertIn("get_url_collection_name", imported)

    def test_web_and_youtube_routes_share_process_web_handler(self):
        tree = ast.parse((self.source / ROUTER).read_text(encoding="utf-8"))
        handler = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "process_web")
        paths = {d.args[0].value for d in handler.decorator_list if isinstance(d, ast.Call)}
        self.assertEqual(paths, {"/process/web", "/process/youtube"})


if __name__ == "__main__":
    unittest.main()
