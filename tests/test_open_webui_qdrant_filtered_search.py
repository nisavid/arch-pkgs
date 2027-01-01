"""Tests for patch 0008: search the shared Qdrant collections without asking for new indexes."""

import hashlib
import importlib.util
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tests.test_open_webui_qdrant_paging import (
    DBS,
    FIXTURE_ROOT,
    PACKAGE_DIR,
    PATCH_0008,
    QDRANT_CONFIG,
    AnyModels,
    GetResult,
    filter_matches,
    load_client_module,
    materialize_clients,
    model,
    stub_module,
)

PATCHED_FILE = f"{DBS}/qdrant_multitenancy.py"
# Exact bytes of upstream's filter and metadata helpers in the pinned 0.14.3 sdist.
VECTOR_UTILS = FIXTURE_ROOT / "open-webui-0.14.3-pristine-vector-utils.py"
VECTOR_UTILS_SHA256 = "4a221470c0a542853cf72c129a83a880d06a151d0393db4a90b51fa6bc3bd0d8"
TENANT = "user-memory-u1"
COLLECTION = "open-webui_memories"
METADATA_INDEXES = [
    "metadata.hash",
    "metadata.file_id",
    "metadata.knowledge_base_id",
    "metadata.folder_id",
]


class IndexRefused(Exception):
    pass


class Models(AnyModels):
    KeywordIndexType = types.SimpleNamespace(KEYWORD="keyword")
    Distance = types.SimpleNamespace(COSINE="Cosine")


class RecordingQdrant:
    """Fake Qdrant that records requests and can refuse to create indexes."""

    def __init__(self, *args, **kwargs):
        self.requests = []
        self.points = []
        self.exists = True
        self.may_create_indexes = False

    def collection_exists(self, collection_name):
        return self.exists

    def create_collection(self, **kwargs):
        self.requests.append(("create_collection", kwargs))

    def create_payload_index(self, **kwargs):
        self.requests.append(("create_payload_index", kwargs))
        if not self.may_create_indexes:
            raise IndexRefused(kwargs["field_name"])

    def upload_points(self, collection_name, points, wait):
        self.requests.append(("upload_points", {"collection_name": collection_name}))

    def query_points(self, **kwargs):
        self.requests.append(("query_points", kwargs))
        matching = [p for p in self.points if filter_matches(p.payload, kwargs["query_filter"])]
        return types.SimpleNamespace(points=matching[: kwargs["limit"]])


class SearchResult(GetResult):
    def __init__(self, ids, documents, metadatas, distances):
        super().__init__(ids, documents, metadatas)
        self.distances = distances


def load_vector_utils() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("open_webui_vector_utils", VECTOR_UTILS)
    module = importlib.util.module_from_spec(spec)
    stubs = (
        stub_module("open_webui.env", VECTOR_METADATA_MAX_VALUE_CHARS=None),
        stub_module("open_webui.retrieval.vector.main", SearchResult=SearchResult),
        stub_module("open_webui.utils.misc", sanitize_text_for_db=lambda text: text),
    )
    with mock.patch.dict(sys.modules, {stub.__name__: stub for stub in stubs}):
        spec.loader.exec_module(module)
    return module


def point(point_id: str, tenant: str, **metadata) -> types.SimpleNamespace:
    payload = {"text": f"text {point_id}", "metadata": metadata, "tenant_id": tenant}
    return types.SimpleNamespace(id=point_id, payload=payload, score=0.5)


def condition(key: str, match: str, **wanted) -> tuple:
    return model("FieldCondition", key=key, match=model(match, **wanted))


TENANT_CONDITION = condition("tenant_id", "MatchValue", value=TENANT)
# (caller's filter, condition it becomes, IDs it finds)
FILTERED_SEARCHES = (
    (
        {"folder_id": "f1"},
        condition("metadata.folder_id", "MatchValue", value="f1"),
        ["own-f1"],
    ),
    (
        {"knowledge_base_id": {"$in": ["k1", "k2"]}},
        condition("metadata.knowledge_base_id", "MatchAny", any=["k1", "k2"]),
        ["own-k1", "own-k2"],
    ),
)


class QdrantFilteredSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        utils = load_vector_utils()
        cls.modules = {}
        for name, patched in (("patched", True), ("upstream", False)):
            root = Path(temporary.name) / name
            materialize_clients(root, patched=patched)
            module = load_client_module(f"open_webui_{name}_multitenancy", root / PATCHED_FILE)
            module.Qclient = RecordingQdrant
            module.models = Models()
            module.SearchResult = SearchResult
            module.iter_filter_conditions = utils.iter_filter_conditions
            module.process_metadata = utils.process_metadata
            cls.modules[name] = module

    def client(self, name: str = "patched"):
        client = self.modules[name].QdrantClient()
        client.client.points = [
            point("own-f1", TENANT, folder_id="f1"),
            point("own-f2", TENANT, folder_id="f2"),
            point("own-k1", TENANT, knowledge_base_id="k1"),
            point("own-k2", TENANT, knowledge_base_id="k2"),
            point("other-f1", "user-memory-u2", folder_id="f1"),
            point("other-k1", "user-memory-u2", knowledge_base_id="k1"),
        ]
        return client

    def test_filtered_search_only_queries_with_tenant_and_caller_conditions(self):
        client = self.client()
        for caller_filter, caller_condition, expected in FILTERED_SEARCHES:
            with self.subTest(filter=caller_filter):
                client.client.requests.clear()
                result = client.search(TENANT, [[0.1, 0.2]], caller_filter, 7)
                self.assertEqual(client.client.requests, [("query_points", {
                    "collection_name": COLLECTION,
                    "query": [0.1, 0.2],
                    "limit": 7,
                    "query_filter": model("Filter", must=[TENANT_CONDITION, caller_condition]),
                })])
                self.assertEqual(result.ids, [expected])
                self.assertEqual(result.distances, [[0.75] * len(expected)])

    def test_upstream_filtered_search_stops_when_it_may_not_create_indexes(self):
        # When this fails on copies refreshed for an upgrade, check whether patch 0008 can go.
        client = self.client("upstream")
        for caller_filter, _, _ in FILTERED_SEARCHES:
            with self.subTest(filter=caller_filter):
                client.client.requests.clear()
                with self.assertRaises(IndexRefused):
                    client.search(TENANT, [[0.1, 0.2]], caller_filter, 7)
                self.assertEqual([name for name, _ in client.client.requests], ["create_payload_index"])

    def test_unfiltered_search_is_the_same_as_upstream(self):
        for caller_filter in (None, {}):
            with self.subTest(filter=caller_filter):
                requests = {}
                for name in self.modules:
                    client = self.client(name)
                    result = client.search(TENANT, [[0.1, 0.2]], caller_filter, 7)
                    self.assertEqual(result.ids, [["own-f1", "own-f2", "own-k1", "own-k2"]])
                    requests[name] = client.client.requests
                self.assertEqual(requests["patched"], requests["upstream"])
                self.assertEqual(requests["patched"], [("query_points", {
                    "collection_name": COLLECTION,
                    "query": [0.1, 0.2],
                    "limit": 7,
                    "query_filter": model("Filter", must=[TENANT_CONDITION]),
                })])

    def test_a_new_collection_still_gets_its_indexes(self):
        requests = {}
        for name in self.modules:
            client = self.client(name)
            client.client.exists = False
            client.client.may_create_indexes = True
            item = {"id": "i1", "text": "t", "vector": [0.1, 0.2], "metadata": {"folder_id": "f1"}}
            client.upsert(TENANT, [item])
            requests[name] = client.client.requests
        self.assertEqual(requests["patched"], requests["upstream"])
        self.assertEqual(
            [request for request, _ in requests["patched"]],
            ["create_collection", *["create_payload_index"] * 5, "upload_points"],
        )
        self.assertEqual({fields["collection_name"] for _, fields in requests["patched"]}, {COLLECTION})
        self.assertEqual(
            [fields["field_name"] for request, fields in requests["patched"] if request == "create_payload_index"],
            ["tenant_id", *METADATA_INDEXES],
        )

    def test_packaged_qdrant_allows_filtered_reads_without_an_index(self):
        config = yaml.safe_load(QDRANT_CONFIG.read_text(encoding="utf-8"))
        strict_mode = config["storage"]["collection"]["strict_mode"]
        self.assertIs(strict_mode["unindexed_filtering_retrieve"], True)


class QdrantFilteredSearchPatchFileTests(unittest.TestCase):
    def test_patch_header_and_file_list(self):
        self.assertEqual(hashlib.sha256(VECTOR_UTILS.read_bytes()).hexdigest(), VECTOR_UTILS_SHA256)
        text = PATCH_0008.read_text(encoding="utf-8")
        header = text.split("\ndiff --git ", 1)[0]
        for expected in (
            "# Search the shared Qdrant collections without asking for new indexes.",
            "Open WebUI commit: dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5",
            "Open WebUI 0.14.3 sdist SHA-256: 2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89",
        ):
            self.assertIn(expected, header)
        self.assertEqual(re.findall(r"^diff --git a/(\S+) b/\1$", text, re.MULTILINE), [PATCHED_FILE])

    def test_no_earlier_patch_touches_the_client(self):
        # So applying 0008 to the pristine file is the same as applying it in recipe order.
        recipe = (PACKAGE_DIR / "PKGBUILD").read_text(encoding="utf-8")
        applied = re.findall(r'^  patch --fuzz=0 .*-i "\$\{srcdir\}/(\S+\.patch)"$', recipe, re.MULTILINE)
        earlier = applied[: applied.index(PATCH_0008.name)]
        self.assertIn("0007-keep-rag-credentials-external.patch", earlier)
        for name in earlier:
            with self.subTest(patch=name):
                text = (PACKAGE_DIR / name).read_text(encoding="utf-8")
                self.assertNotIn("vector/dbs/qdrant_multitenancy.py", text)


if __name__ == "__main__":
    unittest.main()
