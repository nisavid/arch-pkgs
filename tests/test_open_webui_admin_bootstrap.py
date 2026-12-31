"""Tests for patch 0011 and the packaged launcher's administrator bootstrap gate.

Patch 0011 requires an unarchived administrator in the database before startup
completes, allows initial administrator creation only through credential-driven
startup on an empty user table (including archived users), and requires an
existing unarchived administrator for every other account-creation path.

These tests run the patched Open WebUI 0.14.3 functions against isolated
in-memory stores and check that removing each hunk of patch 0011 breaks its
corresponding invariant. See test_open_webui_admin_bootstrap_sqlite.py for real
ORM and SQLite coverage.
"""

import ast
import asyncio
import contextlib
import copy
import hashlib
import inspect
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
import urllib.parse
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import open_webui_session_epoch_runtime as epoch_runtime

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO_ROOT / "packages" / "open-webui"
FIXTURE_ROOT = REPO_ROOT / "tools" / "fixtures" / "open-webui-household"
SUPPLEMENT_ARCHIVE = FIXTURE_ROOT / "open-webui-0.14.3-pristine-admin-bootstrap.tar.gz"
SUPPLEMENT_SHA256 = (
    "ae695adbdb92115b1484ab0d3156ba015f40055e1ff48e549a64a6ead8c7d828"
)
OPEN_WEBUI_COMMIT = "dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5"
OPEN_WEBUI_SDIST_SHA256 = (
    "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89"
)
# Supplemental 0.14.3 files beside the pinned preimages and session-epoch
# bundle, byte-for-byte from the sdist pinned by PKGBUILD. Regenerate with
# Python tarfile GNU_FORMAT (sorted files and parent directories, uid/gid/mtime
# 0, empty uname/gname, modes 0755/0644) and `gzip -n -6`.
SUPPLEMENT_HASHES = {
    "backend/open_webui/routers/saml.py": (
        "e12b5d694b772c6b74018bc2bb37cb8e7eeafd22187863e878b9972e74c0528a"
    ),
    "backend/open_webui/routers/scim.py": (
        "407b0546e6422b58de0b347d14092ce371e4c66cd42963a4127ddf11667aeb8c"
    ),
    "backend/open_webui/utils/oauth.py": (
        "fa03a018414ada7f60035128060c10ecd50a9c1f287a8a475e7010cde7930630"
    ),
}
PATCH = PACKAGE_DIR / "0011-require-admin-bootstrap.patch"
PATCHED_FILES = (
    "backend/open_webui/models/auths.py",
    "backend/open_webui/utils/auth.py",
    "backend/open_webui/main.py",
)
ADMIN_ENV = ("WEBUI_ADMIN_EMAIL", "WEBUI_ADMIN_NAME", "WEBUI_ADMIN_PASSWORD")
ADMIN_CREDENTIALS = {
    "admin-email": "Admin@Example.invalid",
    "admin-name": "Household Administrator",
    "admin-bootstrap-password": "synthetic-bootstrap-password",
}
STABLE_CREDENTIALS = {
    "webui-secret-key": "synthetic-signing-key",
    "oauth-client-info-encryption-key": "synthetic-client-encryption-key",
    "oauth-session-token-encryption-key": "synthetic-session-encryption-key",
    "valkey-url": "redis://synthetic.invalid/0",
    "qdrant-runtime-api-key": "synthetic-vector-key",
}


def materialize_0_14_3_admin_bootstrap_source() -> tuple[tempfile.TemporaryDirectory, Path]:
    """Materialize the pinned 0.14.3 preimages, session-epoch bundle, and bootstrap supplement."""
    temporary, source_root = epoch_runtime.materialize_source()
    try:
        digest = hashlib.sha256(SUPPLEMENT_ARCHIVE.read_bytes()).hexdigest()
        if digest != SUPPLEMENT_SHA256:
            raise RuntimeError(
                f"Open WebUI 0.14.3 admin-bootstrap fixture digest mismatch: {digest}"
            )
        expected = set(SUPPLEMENT_HASHES)
        for name in SUPPLEMENT_HASHES:
            expected.update(
                str(parent) for parent in Path(name).parents if str(parent) != "."
            )
        with tarfile.open(SUPPLEMENT_ARCHIVE, "r:gz") as archive:
            members = archive.getmembers()
            if len(members) != len(expected) or {m.name for m in members} != expected:
                raise RuntimeError(
                    "Open WebUI 0.14.3 admin-bootstrap fixture member set mismatch"
                )
            if any(
                not (m.isfile() if m.name in SUPPLEMENT_HASHES else m.isdir())
                for m in members
            ):
                raise RuntimeError(
                    "Open WebUI 0.14.3 admin-bootstrap fixture contains an unsafe member"
                )
            archive.extractall(source_root, filter="data")
        for name, expected_hash in SUPPLEMENT_HASHES.items():
            actual = hashlib.sha256((source_root / name).read_bytes()).hexdigest()
            if actual != expected_hash:
                raise RuntimeError(f"Open WebUI fixture source digest mismatch: {name}")
    except Exception:
        temporary.cleanup()
        raise
    return temporary, source_root


def _split_patch_by_file(patch_text: str) -> dict[str, str]:
    """Split a multi-file unified diff into per-file patches preserving patch headers."""
    sections: dict[str, str] = {}
    current_path: str | None = None
    current_lines: list[str] = []
    for line in patch_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current_path is not None:
                sections[current_path] = "".join(current_lines)
            current_path = line.split(" b/", 1)[1].strip()
            current_lines = [line]
        elif current_path is not None:
            current_lines.append(line)
    if current_path is not None:
        sections[current_path] = "".join(current_lines)
    return sections


def _function(path: Path, name: str, namespace: dict, owner: str | None = None):
    """Compile the real function body; strip only decorators and type annotations."""
    parsed = ast.parse(path.read_text(encoding="utf-8"))
    body = parsed.body
    if owner:
        body = next(
            node
            for node in body
            if isinstance(node, ast.ClassDef) and node.name == owner
        ).body
    node = copy.deepcopy(
        next(
            node
            for node in body
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
            and node.name == name
        )
    )
    node.decorator_list = []
    node.returns = None
    for item in ast.walk(node):
        if isinstance(item, ast.arg):
            item.annotation = None
    exec(  # noqa: S102 - byte-bound upstream source under isolated dependencies
        compile(
            ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
            str(path),
            "exec",
        ),
        namespace,
    )
    return namespace[name]


class _Session:
    def __init__(self):
        self.credentials = []
        self.users = []
        self.writes = []

    def add(self, credential):
        self.credentials.append(credential)
        self.writes.append("credential.add")

    async def commit(self):
        self.writes.append("commit")

    async def rollback(self):
        self.writes.append("rollback")


class _DBContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_args):
        return False


class _Users:
    def __init__(self, session):
        self.session = session
        self.calls = []
        self.admin_lookup_error = None
        self.has_users_error = None

    async def get_super_admin_user(self, db=None):
        self.calls.append(("get_super_admin_user", db))
        if self.admin_lookup_error:
            raise self.admin_lookup_error
        return next(
            (
                user
                for user in self.session.users
                if user.role == "admin" and user.archived_at is None
            ),
            None,
        )

    async def has_users(self, db=None):
        self.calls.append(("has_users", db))
        if self.has_users_error:
            raise self.has_users_error
        return bool(self.session.users)

    async def insert_new_user(self, user_id, name, email, image, role, *, oauth, db):
        if db is not self.session:
            raise AssertionError("User and auth inserts must share the checked session")
        self.session.writes.append("user.insert")
        user = SimpleNamespace(
            id=user_id,
            name=name,
            email=email,
            profile_image_url=image,
            role=role,
            oauth=oauth,
            scim=None,
            archived_at=None,
            created_at=1_700_000_000,
            updated_at=1_700_000_000,
            model_dump=lambda: {
                "id": user_id,
                "name": name,
                "email": email,
                "profile_image_url": image,
                "role": role,
            },
        )
        self.session.users.append(user)
        return user

    async def get_num_users(self, db=None, *, include_archived: bool = False):
        if include_archived:
            return len(self.session.users)
        return sum(1 for user in self.session.users if user.archived_at is None)

    async def update_user_role_by_id(self, user_id, role, db=None):
        self.session.writes.append("user.promote")
        user = await self.get_user_by_id(user_id, db=db)
        user.role = role
        return user

    async def update_user_scim_by_id(self, user_id, provider, external_id, db=None):
        self.session.writes.append("user.scim")
        user = await self.get_user_by_id(user_id, db=db)
        user.scim = {provider: {"external_id": external_id}}
        return user

    async def get_user_by_id(self, user_id, db=None):
        return next((user for user in self.session.users if user.id == user_id), None)

    async def get_user_by_email(self, email, db=None):
        return next(
            (user for user in self.session.users if user.email.lower() == email.lower()),
            None,
        )

    async def get_user_by_oauth_sub(self, provider, sub, db=None):
        return next(
            (
                user
                for user in self.session.users
                if isinstance(user.oauth, dict)
                and isinstance(user.oauth.get(provider), dict)
                and user.oauth[provider].get("sub") == str(sub)
            ),
            None,
        )


class _Config:
    def __init__(self):
        self.values = {
            "ui.default_user_role": "pending",
            "ui.enable_signup": False,
            "ui.enable_login_form": True,
            "ui.default_group_id": None,
            "webui.url": "https://webui.example.invalid",
            "user.permissions": {},
            "ldap.enable": True,
            "ldap.server.label": "LDAP",
            "ldap.server.host": "ldap.example.invalid",
            "ldap.server.port": 636,
            "ldap.server.attribute_for_mail": "mail",
            "ldap.server.default_email_domain": "",
            "ldap.server.attribute_for_username": "uid",
            "ldap.server.users_dn": "ou=users,dc=example,dc=invalid",
            "ldap.server.search_filter": "",
            "ldap.server.app_dn": "cn=app,dc=example,dc=invalid",
            "ldap.server.app_password": "synthetic-bind-password",
            "ldap.server.use_tls": True,
            "ldap.server.ca_cert_file": None,
            "ldap.server.validate_cert": True,
            "ldap.server.ciphers": "ALL",
            "ldap.group.enable_management": False,
            "ldap.group.enable_creation": False,
            "ldap.server.attribute_for_groups": "memberOf",
            "models.base_models_cache": False,
            "tool_server.connections": [],
            "machines.connections": [],
        }
        self.writes = []

    async def get(self, name, default=None):
        return self.values.get(name, default)

    async def upsert(self, values):
        self.writes.append(dict(values))
        self.values.update(values)


class _HTTPException(Exception):
    def __init__(self, status_code, detail=""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class _RedirectResponse:
    def __init__(self, url, status_code=307, headers=None):
        self.url = url
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.headers["location"] = url
        self.cookies = []

    def set_cookie(self, *args, **kwargs):
        self.cookies.append((args, kwargs))


class _FakeLDAPEntry:
    def __init__(self, uid: str, mail: str, cn: str):
        self._attrs = {
            "uid": SimpleNamespace(value=uid),
            "mail": SimpleNamespace(value=mail),
            "cn": cn,
        }
        self.entry_dn = f"uid={uid},ou=users,dc=example,dc=invalid"

    def __getitem__(self, key):
        return self._attrs[key]

    def __contains__(self, key):
        return key in self._attrs


class _FakeLDAPConnection:
    def __init__(self, entry: _FakeLDAPEntry):
        self.entries = [entry]

    def bind(self):
        return True

    def search(self, **_kwargs):
        return True


class _Runtime:
    def __init__(self, source: Path):
        self.source = source
        self.session = _Session()
        self.users = _Users(self.session)
        self.config = _Config()
        self.uuid4 = mock.Mock(return_value="synthetic-caller-uuid")
        self.insert_uuid4 = mock.Mock(return_value="synthetic-new-user-id")
        self.hash_password = mock.AsyncMock(return_value="synthetic-password-hash")
        self.verify_password = mock.AsyncMock(return_value=True)
        self.publish = mock.AsyncMock()
        self.groups = mock.AsyncMock()
        self.create_signin_response = mock.AsyncMock(return_value={"token": "synthetic-session"})
        self.rate_limiter = SimpleNamespace(is_limited=mock.AsyncMock(return_value=False))
        self.mfa_config = SimpleNamespace(ENABLE_MFA=False)
        self.oauth_config = SimpleNamespace(
            ENABLE_OAUTH=True,
            ENABLE_OAUTH_SIGNUP=True,
            ENABLE_OAUTH_ROLE_MANAGEMENT=False,
            ENABLE_OAUTH_GROUP_MANAGEMENT=False,
            OAUTH_MERGE_ACCOUNTS_BY_EMAIL=False,
            OAUTH_SUB_CLAIM=None,
            OAUTH_EMAIL_CLAIM="email",
            OAUTH_USERNAME_CLAIM="name",
            OAUTH_PICTURE_CLAIM=None,
            OAUTH_ALLOWED_DOMAINS=["*"],
            OAUTH_ROLES_CLAIM="roles",
            OAUTH_ALLOWED_ROLES=["user"],
            OAUTH_ADMIN_ROLES=["admin"],
            OAUTH_UPDATE_NAME_ON_LOGIN=False,
            OAUTH_UPDATE_EMAIL_ON_LOGIN=False,
            OAUTH_UPDATE_PICTURE_ON_LOGIN=False,
            DEFAULT_USER_ROLE="pending",
            BROWSER_SESSION_MAX_AGE="4w",
        )
        self.namespace = {
            "asyncio": asyncio,
            "urllib": urllib,
            "Users": self.users,
            "Config": self.config,
            "Auth": SimpleNamespace,
            "uuid": SimpleNamespace(uuid4=self.uuid4),
            "log": mock.Mock(),
            "get_async_db_context": self.context,
            "IntegrityError": type("IntegrityError", (Exception,), {}),
            "get_password_hash": self.hash_password,
            "verify_password": self.verify_password,
            "HTTPException": _HTTPException,
            "ERROR_MESSAGES": SimpleNamespace(
                CREATE_USER_ERROR="create-user-error",
                ACCESS_PROHIBITED="access-prohibited",
                INVALID_EMAIL_FORMAT="invalid-email",
                EMAIL_TAKEN="email-taken",
                INVALID_CRED="invalid-cred",
                INVALID_TRUSTED_HEADER="invalid-trusted-header",
                EXISTING_USERS="existing-users",
                ACTION_PROHIBITED="action-prohibited",
                RATE_LIMIT_EXCEEDED="rate-limit-exceeded",
                OAUTH_LOGIN_FAILED="oauth-login-failed",
                DEFAULT=lambda msg="default": msg,
            ),
            "EVENTS": SimpleNamespace(
                USER_CREATED="user-created",
                USER_UPDATED="user-updated",
                USER_ROLE_UPDATED="user-role-updated",
                AUTH_SIGNED_UP="auth-signed-up",
            ),
            "publish_event": self.publish,
            "apply_default_group_assignment": self.groups,
            "create_signin_response": self.create_signin_response,
            "validate_email_format": lambda _email: True,
            "validate_password": lambda _password: True,
            "WEBUI_AUTH": True,
            "ENABLE_PASSWORD_AUTH": True,
            "ENABLE_BEARER_SESSIONS": False,
            "ENABLE_INITIAL_ADMIN_SIGNUP": False,
            "is_browser_request": lambda _req: True,
            "start_session": mock.AsyncMock(),
            "WEBUI_AUTH_TRUSTED_EMAIL_HEADER": None,
            "WEBUI_AUTH_TRUSTED_NAME_HEADER": None,
            "WEBUI_AUTH_TRUSTED_GROUPS_HEADER": None,
            "WEBUI_AUTH_TRUSTED_ROLE_HEADER": None,
            "Depends": lambda *_args: None,
            "get_async_session": None,
            "get_admin_user": None,
            "signin_rate_limiter": self.rate_limiter,
            "get_mfa_config": mock.AsyncMock(return_value=self.mfa_config),
            "limit_account": mock.AsyncMock(),
            "decode_token": mock.Mock(return_value=None),
            "Groups": SimpleNamespace(
                create_groups_by_group_names=mock.AsyncMock(),
                sync_groups_by_group_names=mock.AsyncMock(),
            ),
            "CERT_REQUIRED": 2,
            "CERT_NONE": 0,
            "PROTOCOL_TLS": 2,
            "NONE": "NONE",
            "Tls": mock.Mock(return_value=object()),
            "Server": mock.Mock(return_value=object()),
            "escape_filter_chars": lambda value: value,
            "escape_rdn": lambda value: value,
            "status": SimpleNamespace(
                HTTP_403_FORBIDDEN=403,
                HTTP_400_BAD_REQUEST=400,
                HTTP_409_CONFLICT=409,
                HTTP_429_TOO_MANY_REQUESTS=429,
                HTTP_500_INTERNAL_SERVER_ERROR=500,
            ),
        }
        auths_ns = dict(self.namespace)
        auths_ns["uuid"] = SimpleNamespace(uuid4=self.insert_uuid4)
        method = _function(
            source / "backend/open_webui/models/auths.py",
            "insert_new_auth",
            auths_ns,
            owner="AuthsTable",
        )
        self.auths = SimpleNamespace(
            insert_new_auth=types.MethodType(method, SimpleNamespace()),
            authenticate_user=self._authenticate_user,
            authenticate_user_by_email=self._authenticate_user_by_email,
            get_auth_by_id=mock.AsyncMock(return_value=None),
        )
        self.namespace["Auths"] = self.auths
        self.create_admin = _function(
            source / "backend/open_webui/utils/auth.py",
            "create_admin_user",
            self.namespace,
        )
        _function(
            source / "backend/open_webui/routers/auths.py",
            "signup_handler",
            self.namespace,
        )
        self.signup = _function(
            source / "backend/open_webui/routers/auths.py",
            "signup",
            self.namespace,
        )
        self.signin = _function(
            source / "backend/open_webui/routers/auths.py",
            "signin",
            self.namespace,
        )
        self.authenticate_ldap = _function(
            source / "backend/open_webui/routers/auths.py",
            "authenticate_ldap",
            self.namespace,
        )
        self.add_user = _function(
            source / "backend/open_webui/routers/auths.py",
            "add_user",
            self.namespace,
        )

    async def _authenticate_user(self, email, verify_password, db=None):
        user = await self.users.get_user_by_email(email, db=db)
        if not user:
            return None
        return user, SimpleNamespace(id=user.id, email=user.email, session_stamp="stamp")

    async def _authenticate_user_by_email(self, email, db=None):
        return await self.users.get_user_by_email(email, db=db)

    def context(self, db=None):
        if db is not None and db is not self.session:
            raise AssertionError("Unexpected database session")
        return _DBContext(self.session)

    def existing_user(self, role: str, *, archived: bool = False):
        index = len(self.session.users) + 1
        user = SimpleNamespace(
            id=f"existing-{role}-{index}",
            email=f"{role}-{index}@example.invalid",
            name=f"Existing {role}",
            role=role,
            oauth=None,
            scim=None,
            archived_at=1_700_000_000 if archived else None,
            created_at=1_700_000_000,
            updated_at=1_700_000_000,
        )
        self.session.users.append(user)
        return user

    def oauth_manager(self):
        """Compile real 0.14.3 OAuthManager.get_user_role and handle_callback."""
        oauth_ns = dict(self.namespace)
        oauth_ns.update(
            {
                "OAUTH_PROVIDERS": {"oidc": {"name": "OIDC"}, "saml": {"name": "SAML"}},
                "ENABLE_OAUTH_EMAIL_FALLBACK": False,
                "ENABLE_OAUTH_ID_TOKEN_COOKIE": False,
                "WEBUI_AUTH_COOKIE_SECURE": True,
                "WEBUI_AUTH_COOKIE_SAME_SITE": "strict",
                "OAUTH_MAX_SESSIONS_PER_USER": 5,
                "OAUTH_ROLES_SEPARATOR": ",",
                "_get_claim": lambda data, claim: data.get(claim),
                "RedirectResponse": _RedirectResponse,
                "parse_duration": lambda _value: None,
                "get_oauth_runtime_config": mock.AsyncMock(return_value=self.oauth_config),
                "UserInfo": dict,
                "OAuthSessions": SimpleNamespace(
                    get_sessions_by_user_id=mock.AsyncMock(return_value=[]),
                    create_session=mock.AsyncMock(return_value=None),
                ),
            }
        )
        get_user_role = _function(
            self.source / "backend/open_webui/utils/oauth.py",
            "get_user_role",
            oauth_ns,
            owner="OAuthManager",
        )
        handle_callback = _function(
            self.source / "backend/open_webui/utils/oauth.py",
            "handle_callback",
            oauth_ns,
            owner="OAuthManager",
        )
        manager = SimpleNamespace()
        manager.get_user_role = types.MethodType(get_user_role, manager)
        manager.handle_callback = types.MethodType(handle_callback, manager)
        manager.update_user_role_from_oauth = mock.AsyncMock(
            side_effect=lambda **kwargs: kwargs["user"]
        )
        manager.update_user_groups = mock.AsyncMock()
        manager._get_oidc_user_data = mock.AsyncMock(
            return_value=(
                {},
                {
                    "sub": "oauth-sub-1",
                    "email": "oauth@example.invalid",
                    "name": "OAuth User",
                    "roles": ["admin"],
                },
            )
        )
        return manager

    def saml_acs(self, manager, *, email="saml@example.invalid", name="SAML User"):
        """Compile real 0.14.3 routers/saml.py saml_acs wired to OAuthManager."""
        fake_saml = SimpleNamespace(
            process_response=mock.Mock(),
            get_last_error_reason=mock.Mock(return_value=""),
            get_errors=mock.Mock(return_value=[]),
            is_authenticated=mock.Mock(return_value=True),
            get_last_assertion_not_on_or_after=mock.Mock(return_value=1_900_000_000),
            get_last_assertion_id=mock.Mock(return_value="assertion-1"),
            get_attributes=mock.Mock(
                return_value={"email": [email], "name": [name], "roles": ["admin"]}
            ),
            get_nameid=mock.Mock(return_value="saml-sub-1"),
            get_nameid_format=mock.Mock(return_value="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"),
        )
        saml_ns = dict(self.namespace)
        saml_ns.update(
            {
                "get_saml_auth": mock.Mock(return_value=fake_saml),
                "get_saml_settings": mock.AsyncMock(return_value={}),
                "mark_assertion_used": mock.AsyncMock(return_value=True),
                "get_error_redirect": mock.AsyncMock(
                    return_value=_RedirectResponse("https://webui.example.invalid/auth?error=saml", 303)
                ),
                "OneLogin_Saml2_Constants": SimpleNamespace(
                    NAMEID_EMAIL_ADDRESS="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"
                ),
                "get_oauth_runtime_config": mock.AsyncMock(return_value=self.oauth_config),
            }
        )
        acs = _function(self.source / "backend/open_webui/routers/saml.py", "saml_acs", saml_ns)
        request = SimpleNamespace(
            form=mock.AsyncMock(return_value={"SAMLResponse": "synthetic"}),
            query_params={},
            base_url="https://webui.example.invalid/",
            url=SimpleNamespace(scheme="https"),
            app=SimpleNamespace(state=SimpleNamespace(oauth_manager=manager, redis=None)),
        )
        response = SimpleNamespace(headers={})
        return acs, request, response

    def scim_create_user(self):
        """Compile real 0.14.3 routers/scim.py create_user."""
        scim_ns = dict(self.namespace)
        scim_ns.update(
            {
                "find_user_by_external_id": mock.AsyncMock(return_value=None),
                "get_scim_provider": lambda: "oidc",
                "get_scim_auth": None,
                "set_scim_active": mock.AsyncMock(side_effect=lambda _req, user, _active, _db: user),
                "user_to_scim": mock.AsyncMock(side_effect=lambda user, _req, db=None: user),
            }
        )
        return _function(
            self.source / "backend/open_webui/routers/scim.py",
            "create_user",
            scim_ns,
        )

    def lifespan(self, *, email="", password="", name="Administrator", hash_error=None):
        """Compile real 0.14.3 main.py lifespan."""
        namespace = dict(self.namespace)
        namespace.update(
            {
                "THREAD_POOL_SIZE": 0,
                "INSTANCE_ID": "test-instance",
                "platform": SimpleNamespace(libc_ver=lambda: ("", "")),
                "start_logger": mock.Mock(),
                "RESET_CONFIG_ON_START": False,
                "LICENSE_KEY": "",
                "WEBUI_ADMIN_EMAIL": email,
                "WEBUI_ADMIN_PASSWORD": password,
                "WEBUI_ADMIN_NAME": name,
                "SAFE_MODE": False,
                "ENABLE_TOOL_SERVERS": False,
                "get_redis_client": mock.Mock(return_value=None),
                "WEBSOCKET_MANAGER": "",
                "REDIS_TASK_TTL": 0,
                "Request": lambda scope: SimpleNamespace(scope=scope),
                "create_admin_user": self.create_admin,
                "EVENTS": SimpleNamespace(
                    SYSTEM_STARTUP_STARTED="starting",
                    SYSTEM_STARTUP_COMPLETED="ready",
                    SYSTEM_SHUTDOWN_STARTED="stopping",
                    SYSTEM_SHUTDOWN_COMPLETED="stopped",
                ),
            }
        )
        for async_helper in (
            "import_legacy_config_json",
            "seed_registered_defaults",
            "initialize_runtime_config",
            "migrate_legacy_webhook_config",
            "migrate_legacy_image_config",
            "install_tool_and_function_dependencies",
            "periodic_socket_authentication",
            "periodic_usage_pool_cleanup",
            "periodic_session_pool_cleanup",
        ):
            namespace[async_helper] = mock.AsyncMock()
        if hash_error:
            self.hash_password.side_effect = hash_error
        mfa_mod = types.ModuleType("open_webui.utils.mfa")
        mfa_mod.validate_mfa_configuration = mock.AsyncMock()
        apps_mod = types.ModuleType("open_webui.socket.apps")
        apps_mod.connections = SimpleNamespace(
            start=mock.AsyncMock(), close=mock.AsyncMock()
        )
        automations_mod = types.ModuleType("open_webui.utils.automations")
        automations_mod.scheduler_worker_loop = mock.AsyncMock()
        session_pool_mod = types.ModuleType("open_webui.utils.session_pool")
        session_pool_mod.close_session = mock.AsyncMock()
        lifecycle = _function(
            self.source / "backend/open_webui/main.py", "lifespan", namespace
        )
        app = SimpleNamespace(
            state=SimpleNamespace(
                startup_complete=False,
                oauth_manager=SimpleNamespace(initialize=mock.AsyncMock()),
            )
        )

        async def run():
            stubs = {
                "open_webui.utils.mfa": mfa_mod,
                "open_webui.socket.apps": apps_mod,
                "open_webui.utils.automations": automations_mod,
                "open_webui.utils.session_pool": session_pool_mod,
            }
            with mock.patch.dict(sys.modules, stubs):
                async with contextlib.asynccontextmanager(lifecycle)(app):
                    if not app.state.startup_complete:
                        raise AssertionError("lifespan yielded before startup_complete was set")
            return app

        return run, app, namespace


class AdminBootstrapSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary, cls.before_0011 = materialize_0_14_3_admin_bootstrap_source()
        cls.addClassCleanup(cls.temporary.cleanup)
        epoch_runtime.apply_before_0006(cls.before_0011)
        epoch_runtime.apply_0006(cls.before_0011)

        cls.patched_temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.patched_temporary.cleanup)
        cls.source = Path(cls.patched_temporary.name)
        shutil.copytree(cls.before_0011, cls.source, dirs_exist_ok=True)
        epoch_runtime.apply_patch(PATCH, cls.source)

    def setUp(self):
        self.runtime = _Runtime(self.source)

    def assert_no_writes(self, runtime: _Runtime | None = None):
        target = runtime or self.runtime
        self.assertEqual(target.session.writes, [])
        self.assertEqual(target.session.credentials, [])
        self.assertEqual(target.config.writes, [])
        target.insert_uuid4.assert_not_called()

    def _run_oauth_callback(self, runtime: _Runtime, provider: str = "oidc"):
        manager = runtime.oauth_manager()
        request = SimpleNamespace(
            query_params={},
            base_url="https://webui.example.invalid/",
            url=SimpleNamespace(scheme="https"),
            app=SimpleNamespace(state=SimpleNamespace(redis=None)),
        )
        response = SimpleNamespace(headers={})
        mfa_mod = types.ModuleType("open_webui.routers.mfa")
        mfa_mod.CHALLENGE_COOKIE = "mfa_challenge"
        auth_mod = types.ModuleType("open_webui.utils.auth")
        auth_mod.create_signin_response = runtime.create_signin_response
        sessions_mod = types.ModuleType("open_webui.utils.sessions")
        sessions_mod.clear_browser_cookies = mock.Mock()
        with mock.patch.dict(
            sys.modules,
            {
                "open_webui.routers.mfa": mfa_mod,
                "open_webui.utils.auth": auth_mod,
                "open_webui.utils.sessions": sessions_mod,
            },
        ):
            if provider == "saml":
                acs, saml_req, saml_resp = runtime.saml_acs(manager)
                return asyncio.run(acs(saml_req, saml_resp, runtime.session))
            return asyncio.run(
                manager.handle_callback(request, provider, response, db=runtime.session)
            )

    def test_exact_bound_patch_applies_after_0004_0005_0006_and_compiles(self):
        patch_text = PATCH.read_text(encoding="utf-8")
        self.assertIn(f"X-Open-WebUI-Commit: {OPEN_WEBUI_COMMIT}", patch_text)
        self.assertIn(f"X-Open-WebUI-Sdist-SHA256: {OPEN_WEBUI_SDIST_SHA256}", patch_text)
        self.assertEqual(set(_split_patch_by_file(patch_text)), set(PATCHED_FILES))
        for relative in (
            *PATCHED_FILES,
            *SUPPLEMENT_HASHES,
            "backend/open_webui/models/users.py",
            "backend/open_webui/internal/db.py",
            "backend/open_webui/routers/auths.py",
        ):
            compile((self.source / relative).read_text(encoding="utf-8"), relative, "exec")

    def test_ordinary_insert_requires_unarchived_admin_before_staging(self):
        cases = (
            ("empty", ()),
            ("pending_only", (("pending", False),)),
            ("user_only", (("user", False),)),
            ("archived_admin_only", (("admin", True),)),
            ("archived_admin_and_active_user", (("admin", True), ("user", False))),
        )
        for label, seed_users in cases:
            for requested_role in ("pending", "admin"):
                with self.subTest(state=label, requested_role=requested_role):
                    self.runtime = _Runtime(self.source)
                    for role, archived in seed_users:
                        self.runtime.existing_user(role, archived=archived)
                    before = list(self.runtime.session.users)
                    result = asyncio.run(
                        self.runtime.auths.insert_new_auth(
                            "account@example.invalid",
                            "hash",
                            "Account",
                            role=requested_role,
                            db=self.runtime.session,
                        )
                    )
                    self.assertIsNone(result)
                    self.assertEqual(self.runtime.session.users, before)
                    self.assertEqual(
                        self.runtime.users.calls,
                        [("get_super_admin_user", self.runtime.session)],
                    )
                    self.assert_no_writes()

    def test_admin_lookup_exception_stops_insert_before_staging(self):
        self.runtime.users.admin_lookup_error = RuntimeError("database lookup failed")
        with self.assertRaisesRegex(RuntimeError, "database lookup failed"):
            asyncio.run(
                self.runtime.auths.insert_new_auth(
                    "account@example.invalid", "hash", "Account", db=self.runtime.session
                )
            )
        self.assert_no_writes()

    def test_initialized_database_preserves_positional_arguments(self):
        self.runtime.existing_user("admin")
        self.runtime.existing_user("user", archived=True)
        oauth = {"provider": "synthetic"}
        user = asyncio.run(
            self.runtime.auths.insert_new_auth(
                "new@example.invalid",
                "hash",
                "New",
                "/profile.png",
                "user",
                oauth,
                self.runtime.session,
            )
        )
        self.assertEqual(
            (user.email, user.role, user.profile_image_url, user.oauth),
            ("new@example.invalid", "user", "/profile.png", oauth),
        )
        self.assertEqual(
            self.runtime.users.calls, [("get_super_admin_user", self.runtime.session)]
        )
        self.assertEqual(
            self.runtime.session.writes, ["credential.add", "user.insert", "commit"]
        )
        signature = inspect.signature(self.runtime.auths.insert_new_auth)
        self.assertEqual(
            signature.parameters["initial_admin"].kind,
            inspect.Parameter.KEYWORD_ONLY,
        )
        self.assertIs(signature.parameters["initial_admin"].default, False)

    def test_initial_admin_opt_in_requires_admin_role_and_empty_user_table(self):
        cases = (
            ("empty_pending", (), "pending"),
            ("empty_user", (), "user"),
            ("active_pending", (("pending", False),), "admin"),
            ("active_user", (("user", False),), "admin"),
            ("active_admin", (("admin", False),), "admin"),
            ("archived_pending", (("pending", True),), "admin"),
            ("archived_user", (("user", True),), "admin"),
            ("archived_admin", (("admin", True),), "admin"),
        )
        for label, seed_users, role in cases:
            with self.subTest(case=label, role=role):
                self.runtime = _Runtime(self.source)
                for existing_role, archived in seed_users:
                    self.runtime.existing_user(existing_role, archived=archived)
                before = list(self.runtime.session.users)
                result = asyncio.run(
                    self.runtime.auths.insert_new_auth(
                        "admin@example.invalid",
                        "hash",
                        "Admin",
                        role=role,
                        db=self.runtime.session,
                        initial_admin=True,
                    )
                )
                self.assertIsNone(result)
                self.assertEqual(self.runtime.session.users, before)
                self.assert_no_writes()

    def test_initial_admin_empty_check_exception_stops_before_staging(self):
        self.runtime.users.has_users_error = RuntimeError("database lookup failed")
        with self.assertRaisesRegex(RuntimeError, "database lookup failed"):
            asyncio.run(
                self.runtime.auths.insert_new_auth(
                    "admin@example.invalid",
                    "hash",
                    "Admin",
                    role="admin",
                    db=self.runtime.session,
                    initial_admin=True,
                )
            )
        self.assertEqual(self.runtime.users.calls, [("has_users", self.runtime.session)])
        self.assert_no_writes()

    def test_complete_credentials_create_sole_initial_administrator(self):
        user = asyncio.run(
            self.runtime.create_admin(
                "  Admin@Example.invalid  ", "protected-password", "Administrator"
            )
        )
        self.assertEqual(
            (user.email, user.role, user.name),
            ("admin@example.invalid", "admin", "Administrator"),
        )
        self.runtime.hash_password.assert_awaited_once_with("protected-password")
        self.assertEqual(
            self.runtime.session.writes, ["credential.add", "user.insert", "commit"]
        )
        self.assertEqual(
            self.runtime.users.calls,
            [("has_users", None), ("has_users", self.runtime.session)],
        )
        self.assertEqual(
            self.runtime.session.credentials[0].password, "synthetic-password-hash"
        )

    def test_incomplete_credentials_or_nonempty_table_skip_hashing_and_writes(self):
        cases = (
            ("", "password", ()),
            ("   ", "password", ()),
            ("admin@example.invalid", "", ()),
            ("admin@example.invalid", "password", (("pending", False),)),
            ("admin@example.invalid", "password", (("admin", False),)),
            ("admin@example.invalid", "password", (("admin", True),)),
            ("admin@example.invalid", "password", (("user", True),)),
        )
        for email, password, seed_users in cases:
            with self.subTest(email=email, has_password=bool(password), seed=seed_users):
                self.runtime = _Runtime(self.source)
                for role, archived in seed_users:
                    self.runtime.existing_user(role, archived=archived)
                self.assertIsNone(asyncio.run(self.runtime.create_admin(email, password)))
                self.runtime.hash_password.assert_not_awaited()
                self.assert_no_writes()

    def test_signup_route_requires_active_admin(self):
        states = (
            ("empty", (), False),
            ("pending_only", (("pending", False),), True),
            ("archived_admin_only", (("admin", True),), True),
        )
        for label, seed_users, enable_signup in states:
            for default_role in ("pending", "admin"):
                with self.subTest(state=label, default_role=default_role):
                    self.runtime = _Runtime(self.source)
                    for role, archived in seed_users:
                        self.runtime.existing_user(role, archived=archived)
                    self.runtime.config.values["ui.enable_signup"] = enable_signup
                    self.runtime.config.values["ui.default_user_role"] = default_role
                    form = SimpleNamespace(
                        email="Account@Example.invalid",
                        password="account-secret",
                        name="Account",
                        profile_image_url="/user.png",
                    )
                    with self.assertRaises(_HTTPException) as error:
                        asyncio.run(
                            self.runtime.signup(
                                SimpleNamespace(),
                                SimpleNamespace(),
                                form,
                                self.runtime.session,
                            )
                        )
                    self.assertEqual(error.exception.status_code, 500)
                    self.assertEqual(error.exception.detail, "create-user-error")
                    self.assertIn(
                        ("get_super_admin_user", self.runtime.session),
                        self.runtime.users.calls,
                    )
                    self.runtime.groups.assert_not_awaited()
                    self.runtime.publish.assert_not_awaited()
                    self.runtime.create_signin_response.assert_not_awaited()
                    self.assert_no_writes()

    def test_signup_route_adds_pending_user_when_active_admin_exists(self):
        self.runtime.existing_user("admin")
        self.runtime.config.values["ui.enable_signup"] = True
        form = SimpleNamespace(
            email="New@Example.invalid",
            password="new-secret",
            name="New",
            profile_image_url="/user.png",
        )
        result = asyncio.run(
            self.runtime.signup(
                SimpleNamespace(), SimpleNamespace(), form, self.runtime.session
            )
        )
        self.assertEqual(result, {"token": "synthetic-session"})
        self.assertEqual([user.role for user in self.runtime.session.users], ["admin", "pending"])
        self.assertNotIn("user.promote", self.runtime.session.writes)

    def test_trusted_header_and_no_auth_signin_require_active_admin(self):
        for label, seed_users in (
            ("empty", ()),
            ("archived_admin_only", (("admin", True),)),
        ):
            with self.subTest(mode="trusted_header", state=label):
                self.runtime = _Runtime(self.source)
                for role, archived in seed_users:
                    self.runtime.existing_user(role, archived=archived)
                self.runtime.namespace["WEBUI_AUTH_TRUSTED_EMAIL_HEADER"] = "X-Email"
                request = SimpleNamespace(headers={"X-Email": "proxy@example.invalid"})
                form = SimpleNamespace(email="", password="")
                with self.assertRaises(_HTTPException) as error:
                    asyncio.run(
                        self.runtime.signin(
                            request, SimpleNamespace(), form, self.runtime.session
                        )
                    )
                self.assertEqual(error.exception.status_code, 500)
                self.assertEqual(error.exception.detail, "create-user-error")
                self.assertIn(
                    ("get_super_admin_user", self.runtime.session),
                    self.runtime.users.calls,
                )
                self.assert_no_writes()

        with self.subTest(mode="trusted_header", state="active_admin_present"):
            self.runtime = _Runtime(self.source)
            self.runtime.existing_user("admin")
            self.runtime.namespace["WEBUI_AUTH_TRUSTED_EMAIL_HEADER"] = "X-Email"
            request = SimpleNamespace(headers={"X-Email": "proxy@example.invalid"})
            form = SimpleNamespace(email="", password="")
            result = asyncio.run(
                self.runtime.signin(
                    request, SimpleNamespace(), form, self.runtime.session
                )
            )
            self.assertEqual(result, {"token": "synthetic-session"})
            self.assertEqual(
                [user.role for user in self.runtime.session.users], ["admin", "pending"]
            )
            self.assertNotIn("user.promote", self.runtime.session.writes)

        with self.subTest(mode="webui_auth_false", state="empty"):
            self.runtime = _Runtime(self.source)
            self.runtime.namespace["WEBUI_AUTH"] = False
            request = SimpleNamespace(headers={}, cookies={})
            form = SimpleNamespace(email="", password="")
            with self.assertRaises(_HTTPException) as error:
                asyncio.run(
                    self.runtime.signin(
                        request, SimpleNamespace(), form, self.runtime.session
                    )
                )
            self.assertEqual(error.exception.status_code, 500)
            self.assertEqual(error.exception.detail, "create-user-error")
            self.assertIn(
                ("get_super_admin_user", self.runtime.session),
                self.runtime.users.calls,
            )
            self.assert_no_writes()

    def test_ldap_auto_registration_requires_active_admin(self):
        entry = _FakeLDAPEntry("alice", "alice@example.invalid", "Alice")
        for label, seed_users in (
            ("empty", ()),
            ("archived_admin_only", (("admin", True),)),
        ):
            with self.subTest(state=label):
                self.runtime = _Runtime(self.source)
                for role, archived in seed_users:
                    self.runtime.existing_user(role, archived=archived)
                self.runtime.namespace["Connection"] = mock.Mock(
                    side_effect=lambda *_a, **_kw: _FakeLDAPConnection(entry)
                )
                request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
                form = SimpleNamespace(user="alice", password="ldap-password")
                with self.assertRaises(_HTTPException) as error:
                    asyncio.run(
                        self.runtime.authenticate_ldap(request, form, self.runtime.session)
                    )
                self.assertEqual(error.exception.status_code, 500)
                self.assertEqual(error.exception.detail, "create-user-error")
                self.assertIn(
                    ("get_super_admin_user", self.runtime.session),
                    self.runtime.users.calls,
                )
                self.assert_no_writes()

        with self.subTest(state="active_admin_present"):
            self.runtime = _Runtime(self.source)
            self.runtime.existing_user("admin")
            self.runtime.namespace["Connection"] = mock.Mock(
                side_effect=lambda *_a, **_kw: _FakeLDAPConnection(entry)
            )
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
            form = SimpleNamespace(user="alice", password="ldap-password")
            user = asyncio.run(
                self.runtime.authenticate_ldap(request, form, self.runtime.session)
            )
            self.assertEqual((user.email, user.role), ("alice@example.invalid", "pending"))
            self.assertNotIn("user.promote", self.runtime.session.writes)

    def test_oauth_and_saml_callbacks_require_active_admin(self):
        for provider in ("oidc", "saml"):
            for label, seed_users, role_mgmt in (
                ("empty", (), False),
                ("archived_admin_only", (("admin", True),), False),
                ("archived_admin_with_admin_role_claim", (("admin", True),), True),
            ):
                with self.subTest(provider=provider, state=label):
                    self.runtime = _Runtime(self.source)
                    self.runtime.oauth_config.ENABLE_OAUTH_ROLE_MANAGEMENT = role_mgmt
                    for role, archived in seed_users:
                        self.runtime.existing_user(role, archived=archived)
                    redirect = self._run_oauth_callback(self.runtime, provider=provider)
                    self.assertIn("?error=create-user-error", redirect.url)
                    if provider == "saml":
                        self.assertEqual(redirect.status_code, 303)
                    self.assertIn(
                        ("get_super_admin_user", self.runtime.session),
                        self.runtime.users.calls,
                    )
                    self.runtime.create_signin_response.assert_not_awaited()
                    self.assert_no_writes()

            with self.subTest(provider=provider, state="active_admin_present"):
                self.runtime = _Runtime(self.source)
                self.runtime.existing_user("admin")
                redirect = self._run_oauth_callback(self.runtime, provider=provider)
                self.assertNotIn("?error=", redirect.url)
                self.assertEqual(
                    [user.role for user in self.runtime.session.users],
                    ["admin", "pending"],
                )
                self.assertNotIn("user.promote", self.runtime.session.writes)

    def test_admin_add_user_route_requires_active_admin_in_database(self):
        form = SimpleNamespace(
            email="added@example.invalid",
            password="added-password",
            name="Added User",
            profile_image_url="/user.png",
            role="admin",
        )
        actor = SimpleNamespace(id="actor-1", role="admin")
        for label, seed_users in (
            ("empty", ()),
            ("archived_admin_only", (("admin", True),)),
        ):
            with self.subTest(state=label):
                self.runtime = _Runtime(self.source)
                for role, archived in seed_users:
                    self.runtime.existing_user(role, archived=archived)
                with self.assertRaises(_HTTPException) as error:
                    asyncio.run(
                        self.runtime.add_user(
                            SimpleNamespace(), form, actor, self.runtime.session
                        )
                    )
                self.assertEqual(error.exception.status_code, 500)
                self.assertEqual(error.exception.detail, "create-user-error")
                self.assertIn(
                    ("get_super_admin_user", self.runtime.session),
                    self.runtime.users.calls,
                )
                self.assert_no_writes()

        with self.subTest(state="active_admin_present"):
            self.runtime = _Runtime(self.source)
            active_admin = self.runtime.existing_user("admin")
            created = asyncio.run(
                self.runtime.add_user(
                    SimpleNamespace(), form, active_admin, self.runtime.session
                )
            )
            self.assertEqual((created["email"], created["role"]), ("added@example.invalid", "admin"))
            self.assertEqual(
                [user.role for user in self.runtime.session.users], ["admin", "admin"]
            )

    def test_scim_user_creation_requires_active_admin(self):
        scim_payload = SimpleNamespace(
            externalId="ext-1",
            userName="scim@example.invalid",
            emails=[SimpleNamespace(value="scim@example.invalid", primary=True)],
            displayName="SCIM User",
            name=None,
            photos=None,
            active=True,
        )
        for label, seed_users in (
            ("empty", ()),
            ("archived_admin_only", (("admin", True),)),
        ):
            with self.subTest(state=label):
                self.runtime = _Runtime(self.source)
                for role, archived in seed_users:
                    self.runtime.existing_user(role, archived=archived)
                create_user = self.runtime.scim_create_user()
                with self.assertRaises(_HTTPException) as error:
                    asyncio.run(
                        create_user(
                            SimpleNamespace(), scim_payload, True, self.runtime.session
                        )
                    )
                self.assertEqual(error.exception.status_code, 500)
                self.assertEqual(error.exception.detail, "Failed to create user")
                self.assertIn(
                    ("get_super_admin_user", self.runtime.session),
                    self.runtime.users.calls,
                )
                self.assert_no_writes()

        with self.subTest(state="active_admin_present"):
            self.runtime = _Runtime(self.source)
            self.runtime.existing_user("admin")
            create_user = self.runtime.scim_create_user()
            created = asyncio.run(
                create_user(SimpleNamespace(), scim_payload, True, self.runtime.session)
            )
            self.assertEqual((created.email, created.role), ("scim@example.invalid", "user"))
            self.assertEqual(
                [user.role for user in self.runtime.session.users], ["admin", "user"]
            )

    def test_lifespan_stops_startup_without_unarchived_admin(self):
        cases = (
            ("empty", ()),
            ("pending_only", (("pending", False),)),
            ("user_only", (("user", False),)),
            ("archived_admin_only", (("admin", True),)),
            ("archived_admin_and_active_user", (("admin", True), ("user", False))),
        )
        for label, seed_users in cases:
            with self.subTest(state=label):
                self.runtime = _Runtime(self.source)
                for role, archived in seed_users:
                    self.runtime.existing_user(role, archived=archived)
                run, app, namespace = self.runtime.lifespan()
                with self.assertRaisesRegex(RuntimeError, "requires an administrator"):
                    asyncio.run(run())
                self.assertFalse(app.state.startup_complete)
                namespace["install_tool_and_function_dependencies"].assert_not_awaited()
                namespace["get_redis_client"].assert_not_called()
                self.assertFalse(hasattr(app.state, "scheduler_worker_loop"))
                self.assert_no_writes()

    def test_lifespan_admin_lookup_exception_stops_before_readiness(self):
        self.runtime.users.admin_lookup_error = RuntimeError("database lookup failed")
        run, app, namespace = self.runtime.lifespan()
        with self.assertRaisesRegex(RuntimeError, "database lookup failed"):
            asyncio.run(run())
        self.assertFalse(app.state.startup_complete)
        namespace["get_redis_client"].assert_not_called()
        self.assert_no_writes()

    def test_lifespan_starts_normally_with_existing_unarchived_admin(self):
        for include_archived in (False, True):
            with self.subTest(include_archived=include_archived):
                self.runtime = _Runtime(self.source)
                self.runtime.existing_user("admin")
                if include_archived:
                    self.runtime.existing_user("user", archived=True)
                run, app, _namespace = self.runtime.lifespan()
                asyncio.run(run())
                self.assertTrue(app.state.startup_complete)
                self.runtime.hash_password.assert_not_awaited()
                self.assertEqual(
                    self.runtime.users.calls, [("get_super_admin_user", None)]
                )
                self.assert_no_writes()

    def test_lifespan_bootstraps_before_guard_and_disables_signup(self):
        run, app, _namespace = self.runtime.lifespan(
            email="Admin@Example.invalid", password="protected-password"
        )
        asyncio.run(run())
        self.assertTrue(app.state.startup_complete)
        self.assertEqual([user.role for user in self.runtime.session.users], ["admin"])
        self.assertEqual(self.runtime.config.writes, [{"ui.enable_signup": False}])
        self.assertEqual(
            self.runtime.users.calls[-1], ("get_super_admin_user", None)
        )

    def test_lifespan_stops_on_incomplete_failed_or_nonempty_bootstrap(self):
        cases = (
            ("missing_password", "admin@example.invalid", "", None, ()),
            ("missing_email", "", "password", None, ()),
            ("whitespace_email", "   ", "password", None, ()),
            ("hash_error", "admin@example.invalid", "password", RuntimeError("hash failed"), ()),
            (
                "archived_admin_with_complete_credentials",
                "admin@example.invalid",
                "password",
                None,
                (("admin", True),),
            ),
        )
        for label, email, password, error, seed_users in cases:
            with self.subTest(case=label):
                self.runtime = _Runtime(self.source)
                for role, archived in seed_users:
                    self.runtime.existing_user(role, archived=archived)
                run, app, namespace = self.runtime.lifespan(
                    email=email, password=password, hash_error=error
                )
                with self.assertRaisesRegex(RuntimeError, "requires an administrator"):
                    asyncio.run(run())
                self.assertFalse(app.state.startup_complete)
                namespace["get_redis_client"].assert_not_called()
                self.assert_no_writes()

    def _tree_without_hunk(self, omitted_file: str) -> tuple[tempfile.TemporaryDirectory, Path]:
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name)
        shutil.copytree(self.before_0011, root, dirs_exist_ok=True)
        sections = _split_patch_by_file(PATCH.read_text(encoding="utf-8"))
        for file_path, diff_text in sections.items():
            if file_path == omitted_file:
                continue
            patch_file = root / "_subset.patch"
            patch_file.write_text(diff_text, encoding="utf-8")
            epoch_runtime.apply_patch(patch_file, root)
            patch_file.unlink()
        return temp, root

    def test_removing_each_hunk_breaks_its_required_behavior(self):
        # Hunk 1 (models/auths.py): gates insert_new_auth on an active admin.
        temp, root = self._tree_without_hunk("backend/open_webui/models/auths.py")
        self.addCleanup(temp.cleanup)
        runtime = _Runtime(root)
        form = SimpleNamespace(
            email="First@Example.invalid",
            password="first-secret",
            name="First",
            profile_image_url="/user.png",
        )
        result = asyncio.run(
            runtime.signup(SimpleNamespace(), SimpleNamespace(), form, runtime.session)
        )
        self.assertEqual(result, {"token": "synthetic-session"})
        self.assertEqual([user.role for user in runtime.session.users], ["admin"])

        # Hunk 2 (utils/auth.py): passes initial_admin=True from create_admin_user.
        temp, root = self._tree_without_hunk("backend/open_webui/utils/auth.py")
        self.addCleanup(temp.cleanup)
        runtime = _Runtime(root)
        run, app, _ns = runtime.lifespan(
            email="Admin@Example.invalid", password="protected-password"
        )
        with self.assertRaisesRegex(RuntimeError, "requires an administrator"):
            asyncio.run(run())
        self.assertFalse(app.state.startup_complete)
        self.assertEqual(runtime.session.users, [])

        # Hunk 3 (main.py): stops lifespan startup when no active admin exists.
        temp, root = self._tree_without_hunk("backend/open_webui/main.py")
        self.addCleanup(temp.cleanup)
        runtime = _Runtime(root)
        run, app, _ns = runtime.lifespan()
        asyncio.run(run())
        self.assertTrue(app.state.startup_complete)
        self.assertEqual(runtime.session.users, [])


class AdminBootstrapWrapperTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.credentials = self.root / "credentials"
        self.credentials.mkdir()
        for name, value in STABLE_CREDENTIALS.items():
            (self.credentials / name).write_text(value, encoding="utf-8")
        modules = self.root / "modules"
        modules.mkdir()
        (modules / "open_webui_service_tls.py").write_text(
            "def configure_or_exit(): pass\n", encoding="utf-8"
        )
        (modules / "open_webui.py").write_text(
            "import json, os\n"
            "def app():\n"
            f"    print(json.dumps({{name: os.environ.get(name) for name in {ADMIN_ENV!r}}}))\n",
            encoding="utf-8",
        )
        self.environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CREDENTIALS_DIRECTORY": str(self.credentials),
            "PYTHONPATH": str(modules),
            "VECTOR_DB": "qdrant",
        }
        # The test host need not provide Arch's /usr/bin/python. Redirect only
        # that final executable; the real POSIX wrapper's credential logic and
        # Python -c entrypoint are retained and run by /bin/sh.
        self.wrapper = self.root / "open-webui-wrapper"
        self.wrapper.write_text(
            (PACKAGE_DIR / "open-webui-wrapper")
            .read_text(encoding="utf-8")
            .replace("/usr/bin/python", shlex.quote(sys.executable)),
            encoding="utf-8",
        )

    def _snapshot(self):
        result = {}
        for path in self.credentials.iterdir():
            result[path.name] = (
                ("symlink", os.readlink(path))
                if path.is_symlink()
                else ("file", path.read_bytes())
            )
        return (
            result,
            (PACKAGE_DIR / "open-webui-wrapper").read_bytes(),
            PATCH.read_bytes(),
        )

    def _run(self, ambient=True):
        before = self._snapshot()
        environment = dict(self.environment)
        if ambient:
            environment.update(
                dict(
                    zip(
                        ADMIN_ENV,
                        ("Ambient@Example.invalid", "Ambient Admin", "ambient-secret"),
                    )
                )
            )
        result = subprocess.run(
            ["/bin/sh", str(self.wrapper)],
            env=environment,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            self._snapshot(),
            before,
            "wrapper rejection/launch must not modify sources or credentials",
        )
        return result

    def _assert_rejected(self, result):
        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertEqual(result.stdout, "", "Python app entrypoint must not be reached")
        for value in (
            *ADMIN_CREDENTIALS.values(),
            *STABLE_CREDENTIALS.values(),
            "ambient-secret",
        ):
            self.assertNotIn(value, result.stderr)

    def test_ambient_admin_values_are_removed_without_protected_bootstrap_credentials(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), dict.fromkeys(ADMIN_ENV))

    def test_complete_protected_credentials_replace_ambient_values(self):
        for name, value in ADMIN_CREDENTIALS.items():
            (self.credentials / name).write_text(value, encoding="utf-8")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout), dict(zip(ADMIN_ENV, ADMIN_CREDENTIALS.values()))
        )

    def test_any_partial_admin_credential_set_rejects_even_with_ambient_values(self):
        for name, value in ADMIN_CREDENTIALS.items():
            with self.subTest(credential=name):
                path = self.credentials / name
                path.write_text(value, encoding="utf-8")
                self._assert_rejected(self._run())
                path.unlink()

    def test_dangling_admin_credential_symlink_counts_as_partial_bootstrap(self):
        for name in ADMIN_CREDENTIALS:
            with self.subTest(credential=name):
                path = self.credentials / name
                path.symlink_to(self.credentials / "missing-target")
                self._assert_rejected(self._run())
                path.unlink()

    def test_empty_admin_credential_rejects_complete_bootstrap(self):
        for name, value in ADMIN_CREDENTIALS.items():
            (self.credentials / name).write_text(value, encoding="utf-8")
        (self.credentials / "admin-bootstrap-password").write_text("", encoding="utf-8")
        self._assert_rejected(self._run())


if __name__ == "__main__":
    unittest.main()
