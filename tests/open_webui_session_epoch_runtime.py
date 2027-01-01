"""Run Open WebUI 0.14.3's sign-in code, patched as the recipe patches it.

The source is the pinned 0.14.3 preimages plus a supplemental archive. Patches
0004, 0005, and 0006 are applied with the recipe's own commands; 0001 to 0003
and 0013 change no file under backend/.

A Process stands for one start of the service. It imports the patched modules
afresh, so the epoch credential is read once, as it is by a real process. The
models, the queries, and the SQLite file are real. Settings, events, and the
libraries that the consistency job does not install are stand-ins.
"""

import ast
import asyncio
import base64
import contextlib
import datetime
import hashlib
import hmac
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import Response
from sqlalchemy import JSON
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool
from starlette.responses import JSONResponse

from tests.open_webui_household_source_fixture import (
    FIXTURE_ROOT,
    REPO_ROOT,
    materialize_exact_open_webui_source,
)

PACKAGE_DIR = REPO_ROOT / "packages" / "open-webui"
UDS_PATCH = PACKAGE_DIR / "0004-support-unix-socket.patch"
RAG_GATE = PACKAGE_DIR / "open-webui-rag-gate.py"
RAG_PATCH = PACKAGE_DIR / "0005-require-qualified-reranking.patch"
EPOCH_PATCH = PACKAGE_DIR / "0006-enforce-session-epoch.patch"
LEDGER_HELPER = PACKAGE_DIR / "open-webui-session-epoch-ledger.py"

# Files from the 0.14.3 sdist, byte for byte, with the open_webui-0.14.3/ prefix
# dropped: the ones that 0006 changes and the ones these tests run beside them.
# The archive is made as the preimage bundles are; see
# open_webui_household_source_fixture.py.
SUPPLEMENT = FIXTURE_ROOT / "open-webui-0.14.3-pristine-session-epoch.tar.gz"
SUPPLEMENT_SHA256 = "ec3f8039e2637e0cef08abd4b26329ecd6620a2f2b02757c76548178a3e38a67"
SUPPLEMENT_FILES = frozenset(
    {
        "backend/open_webui/__init__.py",
        "backend/open_webui/internal/db.py",
        "backend/open_webui/models/auth_sessions.py",
        "backend/open_webui/models/auths.py",
        "backend/open_webui/models/users.py",
        "backend/open_webui/routers/auths.py",
        "backend/open_webui/utils/agents/session.py",
        "backend/open_webui/utils/auth.py",
        "backend/open_webui/utils/mfa.py",
        "backend/open_webui/utils/sessions.py",
    }
)
# The files whose digests the patch header records, by trailer name.
BOUND_FILES = {
    "Init": "backend/open_webui/__init__.py",
    "Auth": "backend/open_webui/utils/auth.py",
    "Auth-Router": "backend/open_webui/routers/auths.py",
}
HELPER_PATH = "open_webui/utils/session_epoch.py"
REAL_MODULES = (
    "open_webui.utils.session_epoch",
    "open_webui.models.users",
    "open_webui.models.auth_sessions",
    "open_webui.models.auths",
    "open_webui.utils.auth",
    "open_webui.utils.sessions",
    "open_webui.utils.mfa",
    "open_webui.utils.agents.session",
    "open_webui.utils.tool_approval",
)
MODEL_MODULES = REAL_MODULES[:4]
MODULES_BEFORE_0006 = REAL_MODULES[1:]
# Used when installed; otherwise a stand-in, because the code under test only
# imports them or uses them outside the paths these tests take.
OPTIONAL_LIBRARIES = (
    "bcrypt",
    "cryptography",
    "jwt",
    "loguru",
    "opentelemetry",
    "pyotp",
    "qrcode",
    "redis",
    "requests",
)
SIGNING_KEY = "fixture-signing-key-with-more-than-32-bytes"
CREDENTIAL_NAME = "session-epoch"
ERROR_MESSAGES = SimpleNamespace(
    ACCESS_PROHIBITED="fixture: access prohibited",
    API_KEY_NOT_ALLOWED="fixture: API key not allowed",
    INVALID_TOKEN="fixture: invalid token",
    NOT_FOUND="fixture: not found",
    UNAUTHORIZED="fixture: unauthorized",
)
# The types that upstream's acceptor is asked for, by the type of step.
STEP_KINDS = {
    "enroll": ("enroll", "replace"),
    "replace": ("enroll", "replace"),
    "verify": ("verify",),
    "recover": ("recover",),
}
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


async def nothing(*_arguments, **_options):
    return None


def run(awaitable):
    return asyncio.run(awaitable)


def materialize_source():
    """The pinned 0.14.3 preimages with the supplemental files beside them."""
    temporary, root = materialize_exact_open_webui_source("0.14.3")
    try:
        digest = hashlib.sha256(SUPPLEMENT.read_bytes()).hexdigest()
        if digest != SUPPLEMENT_SHA256:
            raise RuntimeError(
                f"Open WebUI session-epoch fixture digest mismatch: {digest}"
            )
        with tarfile.open(SUPPLEMENT, mode="r:gz") as archive:
            members = archive.getmembers()
            files = frozenset(member.name for member in members if member.isfile())
            if files != SUPPLEMENT_FILES:
                raise RuntimeError(
                    "Open WebUI session-epoch fixture member set mismatch"
                )
            if any(not (member.isfile() or member.isdir()) for member in members):
                raise RuntimeError(
                    "Open WebUI session-epoch fixture contains an unsafe member"
                )
            archive.extractall(root, filter="data")
    except Exception:
        temporary.cleanup()
        raise
    return temporary, root


def apply_patch(patch, cwd, *options):
    """One of the recipe's `patch --fuzz=0 ... -Np1 -i` commands."""
    command = ["patch", "--batch", "--fuzz=0", *options, "-Np1", "-i", str(patch)]
    result = subprocess.run(
        command, cwd=cwd, text=True, capture_output=True, timeout=30, check=False
    )
    if result.returncode:
        raise RuntimeError(
            f"{Path(patch).name} did not apply exactly:\n"
            f"{result.stdout}{result.stderr}"
        )


def apply_before_0006(root):
    """What the recipe does to backend/ before 0006: 0004, the gate module, 0005."""
    apply_patch(UDS_PATCH, root)
    shutil.copyfile(RAG_GATE, Path(root) / "backend/open_webui/retrieval/rag_gate.py")
    apply_patch(RAG_PATCH, root)


def apply_0006(root):
    apply_patch(EPOCH_PATCH, root, "-d", "backend")


def patch_hunks(text):
    """Each hunk of a unified diff as (path, lines), counted out by its header."""
    hunks, path, lines, index = [], None, text.split("\n"), 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith("+++ "):
            path = line[4:].split("\t")[0]
            path = path[2:] if path.startswith("b/") else path
            continue
        header = HUNK_HEADER.match(line)
        if not header or path is None:
            continue
        old = int(header.group(1) or 1)
        new = int(header.group(2) or 1)
        body = [line]
        while old > 0 or new > 0:
            entry = lines[index]
            index += 1
            body.append(entry)
            if entry.startswith("+"):
                new -= 1
            elif entry.startswith("-"):
                old -= 1
            elif not entry.startswith("\\"):
                old -= 1
                new -= 1
        hunks.append((path, body))
    return hunks


class Trees:
    """The source before 0006 and after it, each patched by the recipe's commands."""

    def __init__(self):
        self._temporary, root = materialize_source()
        try:
            self.pristine_digests = {
                relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
                for relative in BOUND_FILES.values()
            }
            apply_before_0006(root)
            self.before = root / "before-0006"
            shutil.copytree(root / "backend", self.before)
            apply_0006(root)
            self.patched = root / "backend"
        except BaseException:
            self._temporary.cleanup()
            raise

    def without(self, path, hunk):
        """A copy of the patched tree with one hunk of 0006 taken back out."""
        directory = Path(tempfile.mkdtemp(dir=self._temporary.name))
        backend = directory / "backend"
        shutil.copytree(self.patched, backend)
        single = directory / "one-hunk.patch"
        single.write_text(
            "\n".join([f"--- a/{path}", f"+++ b/{path}", *hunk]) + "\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-R", "-p1", "-i", str(single)],
            cwd=backend,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(
                f"a hunk of {path} did not come out exactly:\n"
                f"{result.stdout}{result.stderr}"
            )
        return backend

    def close(self):
        self._temporary.cleanup()


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(head, body, key):
    return hmac.new(key.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()


def sign_token(claims, key=SIGNING_KEY):
    """An HS256 token over these claims, signed without the code under test."""
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    return f"{head}.{body}.{_b64(_signature(head, body, key))}"


def token_claims(token):
    """A token's claims as sent, read without checking anything."""
    return json.loads(_unb64(token.split(".")[1]))


def _stand_in_jwt():
    """HS256 only, for a host without PyJWT. Claims pass through JSON, as PyJWT's do."""
    module = types.ModuleType("jwt")

    def encode(payload, key, algorithm="HS256"):
        if algorithm != "HS256":
            raise ValueError(algorithm)
        claims = dict(payload)
        for name in ("exp", "iat", "nbf"):
            if isinstance(claims.get(name), datetime.datetime):
                claims[name] = int(claims[name].timestamp())
        return sign_token(claims, key)

    def decode(token, key, algorithms=None):
        head, body, signature = token.split(".")
        if list(algorithms or ()) != ["HS256"]:
            raise ValueError("algorithm")
        if json.loads(_unb64(head)).get("alg") != "HS256":
            raise ValueError("algorithm")
        if not hmac.compare_digest(_unb64(signature), _signature(head, body, key)):
            raise ValueError("signature")
        claims = json.loads(_unb64(body))
        if not isinstance(claims, dict):
            raise ValueError("claims")
        if "exp" in claims and claims["exp"] <= time.time():
            raise ValueError("expired")
        return claims

    module.encode, module.decode = encode, decode
    return module


def load_function(path, name, namespace):
    """One function of an upstream module, without its decorators, over the names given."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    node = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )
    node.decorator_list = []
    future = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0
    )
    module = ast.fix_missing_locations(ast.Module(body=[future, node], type_ignores=[]))
    exec(compile(module, str(path), "exec"), namespace)  # noqa: S102 - upstream source
    return namespace[name]


def load_helper(backend):
    """The shipped helper, as a fresh module that has read nothing yet."""
    path = Path(backend) / HELPER_PATH
    spec = importlib.util.spec_from_file_location(
        "open_webui_session_epoch_under_test", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_credential(directory, value, mode=0o400):
    """What LoadCredential= leaves for the unit: a read-only copy, made at each start."""
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / CREDENTIAL_NAME
    path.unlink(missing_ok=True)
    path.write_bytes(value)
    path.chmod(mode)
    return directory


def stored_auth(database, user_id):
    """An account's stored second-factor record and stamp, exactly as the file holds them."""
    with contextlib.closing(sqlite3.connect(database)) as connection:
        return connection.execute(
            "SELECT mfa, session_stamp FROM auth WHERE id = ?", (user_id,)
        ).fetchone()


def rewrite_mfa(database, user_id, change):
    """Change an account's stored second-factor record in place, outside the service."""
    record = json.loads(stored_auth(database, user_id)[0])
    change(record)
    with contextlib.closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE auth SET mfa = ? WHERE id = ?", (json.dumps(record), user_id)
        )
        connection.commit()


class _Stub(types.ModuleType):
    """A module that is not under test: whatever is asked of it is a mock."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        value = mock.MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, value)
        return value


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, backend, stubbed):
        self.backend = backend
        self.stubbed = stubbed

    def find_spec(self, name, _path=None, _target=None):
        if name in REAL_MODULES:
            return importlib.util.spec_from_file_location(
                name, self.backend / (name.replace(".", "/") + ".py")
            )
        if name.partition(".")[0] in self.stubbed:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        return _Stub(spec.name)

    def exec_module(self, module):
        pass


class _Chats:
    """The chat store, as far as the agent-session code reads it."""

    def __init__(self):
        self.chats = {}
        self.messages = {}

    async def get_accessible_chat_by_id(self, chat_id, _user, permission="read"):
        return self.chats.get(chat_id)

    async def get_messages_map_by_chat_id(self, chat_id):
        return self.messages.get(chat_id)

    async def get_message_metadata_map_by_chat_id(self, chat_id):
        return self.messages.get(chat_id)

    @contextlib.asynccontextmanager
    async def edit_message_output(self, chat_id, message_id):
        yield (self.messages.get(chat_id) or {}).get(message_id)


class Process:
    """One start of the service over a database file.

    `credentials` is the credentials directory that the unit would pass, or
    None for a start without one.
    """

    _live = None

    def __init__(self, backend, credentials, database, *, settings=None, modules=None):
        if Process._live is not None:
            raise RuntimeError("one service process at a time")
        self.backend = Path(backend)
        self.database = Path(database)
        self.settings = {"auth.session_expiry": "7d", **(settings or {})}
        self.chats = _Chats()
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.database}", poolclass=NullPool
        )
        missing = {
            name
            for name in OPTIONAL_LIBRARIES
            if importlib.util.find_spec(name) is None
        }
        self._stand_in_jwt = "jwt" in missing
        self._stubbed = frozenset({"open_webui"} | (missing - {"jwt"}))
        self._environment = mock.patch.dict(os.environ)
        self._environment.start()
        for name in ("CREDENTIALS_DIRECTORY", "WEBUI_SECRET_KEY", "MFA_ENCRYPTION_KEY"):
            os.environ.pop(name, None)
        if credentials is not None:
            os.environ["CREDENTIALS_DIRECTORY"] = str(credentials)
        self._replaced = {
            name: sys.modules.pop(name) for name in list(sys.modules) if self._owns(name)
        }
        if self._stand_in_jwt:
            sys.modules["jwt"] = _stand_in_jwt()
        self._finder = _Finder(self.backend, self._stubbed)
        sys.meta_path.insert(0, self._finder)
        self._writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        Process._live = self
        try:
            self._supply()
            for name in REAL_MODULES if modules is None else modules:
                importlib.import_module(name)
            run(self._create_tables())
        except BaseException:
            self.close()
            raise

    def _owns(self, name):
        top = name.partition(".")[0]
        return top in self._stubbed or (self._stand_in_jwt and top == "jwt")

    def _supply(self):
        settings = self.settings

        class Config:
            PERSISTENT_ENABLED = True

            @classmethod
            async def get(cls, key, default=None):
                return settings.get(key, default)

            @classmethod
            async def get_many(cls, *keys):
                return {key: settings.get(key) for key in keys}

        async def allowed(*_arguments, **_options):
            return True

        def stub(name):
            return importlib.import_module(f"open_webui.{name}")

        vars(stub("env")).update(
            DATABASE_USER_ACTIVE_STATUS_UPDATE_INTERVAL=0,
            ENABLE_BEARER_SESSIONS=True,
            ENABLE_OTEL=False,
            ENABLE_PASSWORD_VALIDATION=False,
            LICENSE_BLOB=None,
            PASSWORD_HASH_ALGORITHM="bcrypt",
            WEBUI_AUTH=True,
            WEBUI_AUTH_COOKIE_SAME_SITE="lax",
            WEBUI_AUTH_COOKIE_SECURE=False,
            WEBUI_AUTH_TRUSTED_EMAIL_HEADER=None,
            WEBUI_SECRET_KEY=SIGNING_KEY,
        )
        vars(stub("config")).update(
            ACCESS_TOKEN_MAX_AGE_SECONDS=900,
            BROWSER_SESSION_IDLE_SECONDS=-1,
            BROWSER_SESSION_MAX_AGE_KEY="auth.jwt_expiry",
            SESSION_MAX_AGE_KEY="auth.session_expiry",
        )
        stub("constants").ERROR_MESSAGES = ERROR_MESSAGES
        stub("models.config").Config = Config
        stub("models.chats").Chats = self.chats
        stub("models.chat_messages").ChatMessages = self.chats
        stub("events").publish_event = nothing
        stub("socket.main").disconnect_user_sessions = nothing
        stub("utils.access_control").has_permission = allowed
        stub("utils.json_codec").JSONCodec = json
        stub("utils.machines").normalize_machine_id = (
            lambda data, key="machine_id": data
        )
        vars(stub("utils.misc")).update(
            parse_duration=lambda value: datetime.timedelta(days=7) if value else None,
            throttle=lambda _interval: lambda function: function,
        )
        # A session that was started without a browser binding has none to verify.
        vars(stub("utils.session_binding")).update(
            BrowserProof=type("BrowserProof", (), {}),
            verify_browser_binding=lambda row, token_id, request_id, proof: None,
        )
        stub("utils.validate").validate_image_url = lambda value: value
        vars(stub("utils.audit")).update(
            AuditLevel=SimpleNamespace(METADATA=SimpleNamespace(value="METADATA")),
            AuditLogEntry=lambda **fields: fields,
            AuditLogger=lambda logger: SimpleNamespace(
                write=lambda entry, extra=None: None
            ),
        )
        database = stub("internal.db")
        vars(database).update(
            AsyncSession=AsyncSession,
            AsyncSessionLocal=async_sessionmaker(
                bind=self.engine,
                class_=AsyncSession,
                autoflush=False,
                expire_on_commit=False,
            ),
            Base=declarative_base(),
            DATABASE_ENABLE_SESSION_SHARING=False,
            JSONField=JSON,
            asynccontextmanager=contextlib.asynccontextmanager,
        )
        # Upstream's own session contexts, not a double of them.
        source = (self.backend / "open_webui/internal/db.py").read_text(encoding="utf-8")
        contexts = [
            node
            for node in ast.parse(source).body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"get_async_db", "get_async_db_context"}
        ]
        if len(contexts) != 2:
            raise RuntimeError("upstream's session contexts were not found")
        exec(  # noqa: S102 - upstream source
            compile(
                ast.Module(body=contexts, type_ignores=[]),
                "upstream-db-contexts",
                "exec",
            ),
            vars(database),
        )
        self._base = database.Base

    async def _create_tables(self):
        async with self.engine.begin() as connection:
            await connection.run_sync(self._base.metadata.create_all)

    def __getitem__(self, name):
        return importlib.import_module(f"open_webui.{name}")

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def close(self):
        if Process._live is not self:
            return
        Process._live = None
        with contextlib.suppress(ValueError):
            sys.meta_path.remove(self._finder)
        for name in list(sys.modules):
            if self._owns(name):
                del sys.modules[name]
        sys.modules.update(self._replaced)
        sys.dont_write_bytecode = self._writes_bytecode
        run(self.engine.dispose())
        self._environment.stop()

    run = staticmethod(run)

    def load_cli(self):
        """The patched open_webui/__init__.py, which holds the commands."""
        spec = importlib.util.spec_from_file_location(
            "open_webui_cli_under_test", self.backend / "open_webui/__init__.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    # Accounts and sessions

    def account(self, role="user"):
        name = f"person-{uuid.uuid4().hex[:10]}"
        auths = self["models.auths"].Auths
        created = self.run(
            auths.insert_new_auth(
                f"{name}@example.invalid", "stored-hash", name, role=role
            )
        )
        return created.id

    def email(self, user_id):
        return self.run(self["models.users"].Users.get_user_by_id(user_id)).email

    def stamp(self, user_id):
        return self.run(self["utils.mfa"].get_auth(user_id)).session_stamp

    def proof(self, user_id):
        """The sign-in proof that upstream puts into a session's tokens."""
        return {
            "auth_method": "password",
            "auth_time": int(time.time()),
            "session_stamp": self.stamp(user_id),
            "mfa_verified": False,
        }

    def sign_in(self, user_id):
        """A completed browser sign-in: the session row and both tokens."""
        start = self["utils.sessions"].start_session
        return self.run(
            start(
                user_id,
                self.proof(user_id),
                name="Browser",
                browser=True,
                renewable=True,
            )
        )

    def user_for(self, token, *, via_cookie=True):
        verify = self["utils.auth"].get_verified_user_by_token
        return self.run(verify(token, via_cookie=via_cookie))

    def rotate(self, refresh_token, request_id=None, socket_id=None):
        rotate = self["utils.sessions"].rotate_session
        return self.run(
            rotate(refresh_token, request_id, browser=True, socket_id=socket_id)
        )

    def run_token(self, user_id):
        """A run token, as utils/automations.py mints it."""
        return self["utils.auth"].create_token(
            {"id": user_id, "typ": "automation", "session_stamp": self.stamp(user_id)},
            datetime.timedelta(hours=1),
        )

    def view_tokens(self, user_id, session_id):
        """Page tokens, as utils/artifacts.py mints them: one tied to the session, one not."""
        stamp = self.stamp(user_id)
        return tuple(
            self["utils.auth"].create_token(
                {
                    "typ": "artifact_view",
                    "artifact": "artifact",
                    "version": "version",
                    "user": user_id,
                    "session_stamp": stamp,
                    "sid": sid,
                    "origin": "https://app.example.invalid",
                }
            )
            for sid in (session_id, None)
        )

    def view_accepted(self, token):
        """get_artifact_page's checks on its token and session, restated by hand.

        utils/artifacts.py is not loaded here. The source scan checks that
        get_artifact_page calls decode_token.
        """
        auth = self["utils.auth"]
        data = auth.decode_token(token)
        if not data or data.get("typ") != "artifact_view":
            return False
        lookup = self["models.auths"].Auths.get_auth_user_session
        stored, user, session = self.run(lookup(data["user"], data.get("sid")))
        if stored is None or not auth.is_verified_user(user):
            return False
        if data["session_stamp"] != stored.session_stamp:
            return False
        deadline = self["models.auth_sessions"].session_deadline
        return not (
            data.get("sid") and (not session or deadline(session) <= time.time())
        )

    # Second-factor steps and reset tickets

    def give_factor(self, user_id):
        mfa = self["utils.mfa"]
        stored = self.run(mfa.get_auth(user_id))
        data = self["models.auths"].MfaData(secret="stored-factor")
        self.run(mfa.save_mfa(stored, data))

    def step(self, kind, user_id=None):
        """Issue a step of one type with upstream's own makers.

        Returns (user id, step token). Without a user id, a new account is put
        into the state that gets this type.
        """
        mfa = self["utils.mfa"]
        if user_id is None:
            user_id = self.account()
            if kind in ("verify", "replace"):
                self.give_factor(user_id)
            elif kind == "recover":
                self.reset(user_id)
        stored = self.run(mfa.get_auth(user_id))
        if kind == "replace":
            data = stored.mfa.model_copy(deep=True)
            token, data.manage_challenge = mfa.new_challenge(
                stored, "replace", "password", int(time.time())
            )
            self.run(mfa.save_mfa(stored, data))
            return user_id, token
        answer = self.run(mfa.start_mfa_login(stored, "password"))
        if answer["next_step"] != kind:
            raise AssertionError(f"expected a {kind} step, got {answer['next_step']}")
        return user_id, answer["challenge_token"]

    def accept_step(self, token, kind):
        load = self["utils.mfa"].load_challenge
        return self.run(load(token, set(STEP_KINDS[kind])))[3]

    def reset(self, user_id):
        """Issue a reset ticket with upstream's own maker."""
        return self.run(self["utils.mfa"].reset_mfa(self.email(user_id), "fixture"))

    def redeem(self, user_id, ticket):
        """Present a reset ticket with a recovery step issued now."""
        _, step = self.step("recover", user_id)
        return self.run(self["utils.mfa"].redeem_mfa_reset_token(step, ticket))

    def reset_command(self, email):
        """Run `open-webui mfa reset` in this process; returns (exit status, output)."""
        cli = self.load_cli()
        os.environ["WEBUI_SECRET_KEY"] = SIGNING_KEY
        output = io.StringIO()
        try:
            with (
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                cli.reset(email, reason="fixture")
        except cli.typer.Exit as stop:
            return stop.exit_code, output.getvalue()
        return 0, output.getvalue()

    # Sign-out

    def sign_out(self, signed_in):
        """Run upstream's sign-out route for a browser that holds these cookies.

        Returns (the sessions it revoked, the cookies it cleared).
        """
        auth, sessions = self["utils.auth"], self["utils.sessions"]
        revoked = []

        async def revoke_session(session_id, user_id):
            revoked.append((session_id, user_id))
            return True

        namespace = {
            "Depends": lambda dependency=None: None,
            "EVENTS": SimpleNamespace(AUTH_LOGGED_OUT="auth.logged_out"),
            "JSONResponse": JSONResponse,
            "REFRESH_COOKIE": sessions.REFRESH_COOKIE,
            "Users": self["models.users"].Users,
            "WEBUI_AUTH_SIGNOUT_REDIRECT_URL": None,
            "clear_browser_cookies": sessions.clear_browser_cookies,
            "decode_token": auth.decode_token,
            "get_async_session": None,
            "get_http_authorization_cred": auth.get_http_authorization_cred,
            "publish_event": nothing,
            "require_same_origin": nothing,
            "revoke_session": revoke_session,
        }
        signout = load_function(
            self.backend / "open_webui/routers/auths.py", "signout", namespace
        )
        request = SimpleNamespace(
            headers={},
            cookies={
                "token": signed_in["token"],
                sessions.REFRESH_COOKIE: signed_in["refresh_token"],
            },
            session={},
        )
        answer = self.run(signout(request, Response(), None))
        cleared = {
            value.split("=", 1)[0]
            for value in answer.headers.getlist("set-cookie")
            if "Max-Age=0" in value
        }
        return revoked, cleared

    # Agent conversations

    def _agent_chat(self, user_id, saved):
        chat = SimpleNamespace(
            id="chat-1", user_id=user_id, chat={"history": {"currentId": "reply"}}
        )
        reply = {
            "id": "reply",
            "role": "assistant",
            "parentId": "ask",
            "timestamp": 2,
            "user_id": user_id,
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "shell",
                    "status": "pending",
                    "provider_data": {},
                }
            ],
        }
        if saved is not None:
            reply["meta"] = {"agent": saved}
        ask = {"id": "ask", "role": "user", "parentId": None, "timestamp": 1}
        self.chats.chats = {"chat-1": chat}
        self.chats.messages = {"chat-1": {"ask": ask, "reply": reply}}
        return chat

    def agent_resume(self, user_id, saved):
        """Upstream's lookup of the agent conversation that a new message continues."""
        chat = self._agent_chat(user_id, saved)
        lookup = self["utils.agents.session"].get_resume_point
        return self.run(lookup(chat, "reply", user_id))

    def agent_approve(self, user_id, saved):
        """Upstream's handler for an answer to a pending agent approval."""
        self._agent_chat(user_id, saved)
        approval = self["utils.tool_approval"]
        form = approval.ResolveToolCallForm(call_id="call-1", action="approve")
        user = SimpleNamespace(id=user_id)
        return self.run(
            approval.resolve_tool_call_output("chat-1", "reply", form, user)
        )


class Installation:
    """A disposable installation: its database file and the unit's credentials directory."""

    def __init__(self, backend, *, settings=None):
        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name)
        self.backend = backend
        self.settings = settings
        self.database = root / "webui.db"
        self.credentials = root / "credentials"
        self._backups = 0

    def start(self, epoch):
        """Start the service. The unit copies the epoch at each start."""
        credentials = write_credential(self.credentials, str(epoch).encode("ascii"))
        return Process(
            self.backend,
            credentials,
            self.database,
            settings=self.settings,
        )

    def backup(self):
        self._backups += 1
        copy = self.database.with_name(f"backup-{self._backups}.db")
        shutil.copyfile(self.database, copy)
        return copy

    def restore(self, copy):
        shutil.copyfile(copy, self.database)

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self._temporary.cleanup()
