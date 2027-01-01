"""Fail-closed readiness gate for the household Open WebUI RAG boundary."""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import math
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

RAG_UNAVAILABLE_DETAIL = (
    "Document retrieval is temporarily unavailable while its inference "
    "provider is unhealthy."
)
RAG_QUALIFICATION_QUERY = "What color is a clear daytime sky?"
RAG_QUALIFICATION_DOCUMENTS = (
    "A clear daytime sky is blue.",
    "Bananas are yellow.",
)

# Whether a chat whose attached files all go whole still works while the
# reranker is not qualified.  A constant, not a setting, so that no stored
# value can change what the gate permits.
ALLOW_WHOLE_FILES_WHILE_CLOSED = True

# The settings that decide whether retrieval would skip the reranker.
RAG_MODE_KEYS = (
    "rag.full_context",
    "rag.bypass_embedding_and_retrieval",
    "rag.enable_hybrid_search",
    "rag.reranking_engine",
)

DEFAULT_TOKEN_THRESHOLD = 80000
WHOLE_FILE_BUDGET_DIVISOR = 3
# No token of a tiktoken encoding is longer than this, so a longer text cannot
# fit and is not worth encoding.
MAX_TOKEN_BYTES = 128


class RAGUnavailableError(RuntimeError):
    """Stable public failure for a required but unqualified RAG provider."""

    status_code = 503

    def __init__(self) -> None:
        super().__init__(RAG_UNAVAILABLE_DETAIL)


def _finite_score(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RAGUnavailableError()
    score = float(value)
    if not math.isfinite(score):
        raise RAGUnavailableError()
    return score


def validate_rerank_scores(scores: Any, document_count: int) -> list[float]:
    """Return exact, finite per-document scores or fail the RAG boundary."""

    if (
        isinstance(document_count, bool)
        or not isinstance(document_count, int)
        or document_count < 1
    ):
        raise RAGUnavailableError()
    if hasattr(scores, "tolist"):
        scores = scores.tolist()
    if not isinstance(scores, Sequence) or isinstance(scores, (str, bytes)):
        raise RAGUnavailableError()
    if len(scores) != document_count:
        raise RAGUnavailableError()
    return [_finite_score(score) for score in scores]


def validate_external_rerank_results(results: Any, document_count: int) -> list[float]:
    """Validate an external response as one finite score for every exact index."""

    if not isinstance(results, list) or len(results) != document_count:
        raise RAGUnavailableError()

    scores_by_index: dict[int, float] = {}
    for result in results:
        if not isinstance(result, dict):
            raise RAGUnavailableError()
        index = result.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise RAGUnavailableError()
        if index < 0 or index >= document_count or index in scores_by_index:
            raise RAGUnavailableError()
        scores_by_index[index] = _finite_score(result.get("relevance_score"))

    if set(scores_by_index) != set(range(document_count)):
        raise RAGUnavailableError()
    return [scores_by_index[index] for index in range(document_count)]


def reranker_identity(url: str, model: str, api_key: Any) -> str:
    """Name one configured reranker without keeping its credential."""

    return hashlib.sha256(
        json.dumps([url, model, str(api_key or "")]).encode()
    ).hexdigest()


class _RequiredRerankerGate:
    """Closed until one reranker qualifies, and open for that reranker only."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._qualified_identity: str | None = None

    def close(self, identity: str | None = None) -> None:
        """Close the gate; with an identity, only if that reranker holds it open."""

        with self._lock:
            if identity is None or identity == self._qualified_identity:
                self._qualified_identity = None

    def qualify(self, scores: Any, identity: str) -> None:
        try:
            if not isinstance(identity, str) or not identity:
                raise RAGUnavailableError()
            validated = validate_rerank_scores(scores, len(RAG_QUALIFICATION_DOCUMENTS))
            if validated[0] <= validated[1]:
                raise RAGUnavailableError()
        except RAGUnavailableError:
            self.close()
            raise
        with self._lock:
            self._qualified_identity = identity

    def require(self, reranker: Any) -> None:
        identity = getattr(reranker, "rag_identity", None)
        with self._lock:
            qualified = self._qualified_identity
        if qualified is None or identity != qualified:
            raise RAGUnavailableError()


_REQUIRED_RERANKER_GATE = _RequiredRerankerGate()


def qualify_required_reranker(scores: Any, identity: str) -> None:
    _REQUIRED_RERANKER_GATE.qualify(scores, identity)


def close_required_reranker(identity: str | None = None) -> None:
    _REQUIRED_RERANKER_GATE.close(identity)


def require_required_reranker(reranker: Any) -> None:
    """Require a reranker, or a function bound to one, that has qualified.

    Either carries its ``rag_identity``.  After a change of URL, model, or
    credential the new reranker has to qualify before it is used.
    """

    _REQUIRED_RERANKER_GATE.require(reranker)


def require_safe_retrieval_modes(config: Mapping[str, Any]) -> None:
    """Reject the global modes that would skip the required reranker.

    Qualification does not make them safe.  Upstream reads the first two for
    truth, so any truthy stored value counts as on.
    """

    if (
        config.get("rag.full_context")
        or config.get("rag.bypass_embedding_and_retrieval")
        or config.get("rag.enable_hybrid_search") is not True
        or config.get("rag.reranking_engine") != "external"
    ):
        raise RAGUnavailableError()


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def whole_file_budget(model_threshold: Any, global_threshold: Any) -> int:
    """Tokens of attached files that one request may carry whole.

    One third of the number declared for the model, else of the global one.
    Upstream's resolver clips the model's number at a global cap; the gate reads
    it unclipped, because the cap bounds compaction, not the model.
    """

    declared = (
        _positive_int(model_threshold)
        or _positive_int(global_threshold)
        or DEFAULT_TOKEN_THRESHOLD
    )
    return declared // WHOLE_FILE_BUDGET_DIVISOR


def count_tokens(
    content: str, limit: int, encode: Callable[[str], Sequence] | None
) -> int:
    """Count tokens, or return an upper bound when counting is not possible.

    A byte-level encoding never has more tokens than the text has bytes.  Text
    too long to fit ``limit`` in any encoding is not encoded.
    """

    size = len(content.encode("utf-8", "replace"))
    if encode is None or size > limit * MAX_TOKEN_BYTES:
        return size
    return len(encode(content))


def attachment_key(item: Any) -> tuple[str, str] | None:
    """Identify an attached item: a file by its id, inline text by its content."""

    if not isinstance(item, Mapping):
        return None
    kind = item.get("type", "file")
    if kind == "text":
        data = (item.get("file") or {}).get("data") or {}
        text = [
            data.get("content") or item.get("content") or "",
            item.get("collection_name") or "",
            item.get("url") or "",
        ]
        return kind, hashlib.sha256(json.dumps(text, default=str).encode()).hexdigest()
    identity = item.get("id")
    if not isinstance(kind, str) or not isinstance(identity, str):
        return None
    return kind, identity


# Marks an item that joined a request from a folder, the model's knowledge, a web
# search, or a filter.  Requests store their items and pass them on whole, so the
# mark goes along to a later request.
PICKED_UP = "picked_up"


def _request_key(item: Any) -> Any:
    return attachment_key(item) or json.dumps(item, sort_keys=True, default=str)


def incoming_keys(items: Iterable[Any]) -> frozenset:
    """Identify the items a request came with, except those an earlier one picked up."""

    return frozenset(
        _request_key(item)
        for item in items
        if isinstance(item, Mapping) and not item.get(PICKED_UP)
    )


def mark_picked_up(items: Iterable[Any], incoming: frozenset) -> list:
    """Mark a copy of each item that the request did not come with."""

    return [
        {**item, PICKED_UP: True}
        if isinstance(item, Mapping) and _request_key(item) not in incoming
        else item
        for item in items
    ]


def select_whole_files(
    attachments: Iterable[tuple[tuple[str, str], int, bool]], budget: int
) -> frozenset[tuple[str, str]]:
    """Choose the attached files that go whole.

    ``attachments`` holds (key, tokens, explicit) in the order of attachment.  A
    file goes whole while the running total stays inside the budget.  One that
    the user switched to the whole document always goes whole, and counts.
    """

    whole = set()
    total = 0
    for key, tokens, explicit in attachments:
        if key in whole:
            continue
        if explicit or 0 < tokens <= budget - total:
            whole.add(key)
            total += tokens
    return frozenset(whole)


# What each built-in tool may do while the gate forbids document retrieval.
OPEN = "open"  # returns no document text
DOCUMENT = "document"  # can return document text: refused
ASSEMBLY = "assembly"  # reaches source assembly, which decides per file
NOTE_READ = "note-read"  # refused for a note attached as knowledge
NOTE_SEARCH = "note-search"  # leaves out notes attached as knowledge

BUILTIN_TOOL_POLICY = {
    "query_chat_files": ASSEMBLY,
    "manage_note": NOTE_READ,
    "search_notes": NOTE_SEARCH,
    **dict.fromkeys(
        (
            "grep_chat_files",
            "grep_knowledge_files",
            "kb_exec",
            "manage_artifact",
            "query_knowledge_files",
            "view_file",
        ),
        DOCUMENT,
    ),
    **dict.fromkeys(
        (
            "ask_user",
            "create_skill",
            "delegate_task",
            "display_file",
            "execute_code",
            "fetch_url",
            "generate_image",
            "generate_video",
            "get_current_timestamp",
            "grep_skill_files",
            "list_automations",
            "list_calendars",
            "list_chat_files",
            "list_knowledge",
            "list_memories",
            "list_memory_paths",
            "manage_automation",
            "manage_calendar_event",
            "manage_canvas",
            "manage_model",
            "manage_task",
            "manage_tool",
            "notify",
            "query_knowledge_bases",
            "read_memory_path",
            "read_skill_file",
            "render_visualization",
            "run_program",
            "search_artifacts",
            "search_calendar_events",
            "search_canvases",
            "search_channel_messages",
            "search_channels",
            "search_chats",
            "search_knowledge_bases",
            "search_knowledge_files",
            "search_memories",
            "search_tasks",
            "search_users",
            "search_web",
            "send_message",
            "timer",
            "update_memory",
            "update_skill_files",
            "view_channel_message",
            "view_chat",
            "view_skill",
            "write_todos",
        ),
        OPEN,
    ),
}


def rag_unavailable_tool_error() -> str:
    return json.dumps(
        {"error": RAG_UNAVAILABLE_DETAIL, "status": RAGUnavailableError.status_code}
    )


def knowledge_note_ids(model_knowledge: Any) -> frozenset[str]:
    """Notes attached as knowledge to the chat's model or folder.

    A note that the user attached to the chat is personal data, not knowledge.
    """

    return frozenset(
        item["id"]
        for item in model_knowledge or []
        if isinstance(item, Mapping)
        and item.get("type") == "note"
        and item.get("source") != "chat"
        and item.get("id")
    )


def _without_notes(result: Any, note_ids: frozenset[str]) -> Any:
    """Drop hidden notes from a search, and their quotes from a viewed note."""

    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        raise RAGUnavailableError() from None
    if isinstance(data, list):
        data = [note for note in data if note.get("id") not in note_ids]
    elif isinstance(data.get("backlinks"), list):
        data["backlinks"] = [
            link for link in data["backlinks"] if link.get("note_id") not in note_ids
        ]
    return json.dumps(data, ensure_ascii=False)


def gate_builtin_tool(
    function: Callable,
    require_ready: Callable[[], Awaitable[None]],
    model_knowledge: Any = None,
) -> Callable[..., Awaitable]:
    """Put one built-in tool behind the gate, keeping its name and signature.

    A tool that ``BUILTIN_TOOL_POLICY`` does not list is always refused.
    """

    policy = BUILTIN_TOOL_POLICY.get(function.__name__)
    note_ids = knowledge_note_ids(model_knowledge)

    async def is_ready() -> bool:
        try:
            await require_ready()
        except RAGUnavailableError:
            return False
        return True

    @functools.wraps(function)
    async def gated(*args: Any, **kwargs: Any) -> Any:
        hidden: frozenset[str] = frozenset()
        try:
            if policy is None:
                raise RAGUnavailableError()
            if policy == DOCUMENT:
                await require_ready()
            elif policy in (NOTE_READ, NOTE_SEARCH) and note_ids:
                if not await is_ready():
                    hidden = note_ids
            if policy == NOTE_READ and hidden:
                call = inspect.signature(function).bind_partial(*args, **kwargs)
                if call.arguments.get("note_id") in hidden:
                    raise RAGUnavailableError()
            result = function(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            if hidden:
                result = _without_notes(result, hidden)
            return result
        except RAGUnavailableError:
            return rag_unavailable_tool_error()

    return gated
