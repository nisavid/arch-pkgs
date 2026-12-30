import hashlib
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = REPO_ROOT / "tools" / "fixtures" / "open-webui-household"
# Each bundle holds the listed files, byte for byte, from the Open WebUI sdist
# of its version, with the open_webui-<version>/ prefix dropped. The 0.14.3
# sdist is the one that packages/open-webui/PKGBUILD pins; the 0.11.4 one
# (sha256 1f1a3166...97be0) serves the patches that still target that release.
# In the 0.14.3 bundle, subagents.py, timers.py, and tool_approval.py come from
# the upstream commit that 0005 names, whose copies of the other files are the
# same as the sdist's. models/apps.py, socket/apps.py, utils/automations.py,
# and utils/headers.py come from the same 0.14.3 release for the machine
# tunnel, forwarded-auth, and app-reconnection tests.
# To regenerate a bundle, write a GNU-format tar with Python's tarfile: every
# file plus its parent directories, sorted by name, mtime 0, uid and gid 0,
# empty user and group names, modes 0755 and 0644. Then compress it with
# `gzip -n -6`.
SOURCE_BUNDLES = {
    "0.11.4": (
        FIXTURE_ROOT / "open-webui-0.11.4-pristine-patch-preimages.tar.gz",
        "0f9d6e793b0a5754ab4059a821555eda9ac1fb587a584ec915246b3d691fc4c2",
        frozenset(
            {
                "backend/open_webui/__init__.py",
                "backend/open_webui/main.py",
                "backend/open_webui/models/config.py",
                "backend/open_webui/retrieval/models/external.py",
                "backend/open_webui/retrieval/utils.py",
                "backend/open_webui/routers/retrieval.py",
                "backend/open_webui/tools/builtin.py",
                "backend/open_webui/utils/auth.py",
                "backend/open_webui/utils/middleware.py",
                "backend/open_webui/utils/tools.py",
                "src/lib/apis/retrieval/index.ts",
                "src/lib/components/admin/Settings/Documents.svelte",
            }
        ),
    ),
    "0.14.3": (
        FIXTURE_ROOT / "open-webui-0.14.3-pristine-patch-preimages.tar.gz",
        "02f2a7dd61e8833e2ee4c8c9f4938da555b851a5016b8418fab66ed047d05e71",
        frozenset(
            {
                "backend/open_webui/main.py",
                "backend/open_webui/models/apps.py",
                "backend/open_webui/retrieval/external.py",
                "backend/open_webui/retrieval/models/external.py",
                "backend/open_webui/retrieval/utils.py",
                "backend/open_webui/routers/mcp.py",
                "backend/open_webui/routers/retrieval.py",
                "backend/open_webui/socket/apps.py",
                "backend/open_webui/tools/builtin.py",
                "backend/open_webui/tools/knowledge_fs.py",
                "backend/open_webui/tools/visualizations.py",
                "backend/open_webui/utils/automations.py",
                "backend/open_webui/utils/chat_id.py",
                "backend/open_webui/utils/context_compaction.py",
                "backend/open_webui/utils/headers.py",
                "backend/open_webui/utils/middleware.py",
                "backend/open_webui/utils/misc.py",
                "backend/open_webui/utils/models.py",
                "backend/open_webui/utils/subagents.py",
                "backend/open_webui/utils/timers.py",
                "backend/open_webui/utils/tool_approval.py",
                "backend/open_webui/utils/tools.py",
            }
        ),
    ),
}
# Patch 0012 still targets 0.11.4, so its tests compose it with the forms that 0005
# and 0007 had there; no test uses the 0.11.4 form of 0005's gate module or of 0006.
RAG_PATCH_0_11_4 = FIXTURE_ROOT / "0005-require-qualified-reranking-0.11.4.patch"
RAG_GATE_0_11_4 = FIXTURE_ROOT / "open-webui-0.11.4-rag-gate.py"
SESSION_EPOCH_PATCH_0_11_4 = FIXTURE_ROOT / "0006-enforce-session-epoch-0.11.4.patch"
EXTERNAL_CREDENTIALS_PATCH_0_11_4 = (
    FIXTURE_ROOT / "0007-keep-rag-credentials-external-0.11.4.patch"
)


def materialize_exact_open_webui_source(
    version: str = "0.11.4",
) -> tuple[tempfile.TemporaryDirectory, Path]:
    bundle, expected_digest, expected_files = SOURCE_BUNDLES[version]
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    if digest != expected_digest:
        raise RuntimeError(f"Open WebUI source fixture digest mismatch: {digest}")

    temporary = tempfile.TemporaryDirectory()
    source_root = Path(temporary.name)
    try:
        with tarfile.open(bundle, mode="r:gz") as archive:
            members = archive.getmembers()
            files = frozenset(member.name for member in members if member.isfile())
            if files != expected_files:
                raise RuntimeError("Open WebUI source fixture member set mismatch")
            if any(not (member.isfile() or member.isdir()) for member in members):
                raise RuntimeError(
                    "Open WebUI source fixture contains an unsafe member"
                )
            archive.extractall(source_root, filter="data")

        if any(not (source_root / relative).is_file() for relative in files):
            raise RuntimeError("Open WebUI source fixture extraction is incomplete")
    except Exception:
        temporary.cleanup()
        raise
    return temporary, source_root
