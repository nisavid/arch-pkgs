"""Real ORM/SQLite coverage for the 0.14.3 administrator bootstrap boundary.

Import the complete, byte-bound 0.14.3 Users, AuthSessions, and Auths modules
patched with 0006 and 0011, plus the real session context managers from db.py
and create_admin_user from utils/auth.py. SQL queries, ORM models, archiving,
inserts, commits, and session contexts are real. Non-CI libraries and unrelated
app configuration are unconditionally stubbed.
"""

import ast
import contextlib
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import bcrypt
from sqlalchemy import JSON, Column, String, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

from tests import open_webui_session_epoch_runtime as epoch_runtime
from tests.test_open_webui_admin_bootstrap import PATCH, _function


def _module(name: str) -> types.ModuleType:
    return types.ModuleType(name)


def _load(name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


class AdminBootstrapSQLiteTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary, source = epoch_runtime.materialize_source()
        cls.addClassCleanup(cls.temporary.cleanup)
        epoch_runtime.apply_before_0006(source)
        epoch_runtime.apply_0006(source)
        epoch_runtime.apply_patch(PATCH, source)
        cls.source = source

        db = _module("open_webui.internal.db")
        db.Base = declarative_base()
        db.JSONField = JSON
        db.AsyncSession = AsyncSession
        db.asynccontextmanager = contextlib.asynccontextmanager
        # Execute the original session context implementations rather than
        # replacing their reuse/closure behavior with a test double.
        tree = ast.parse((source / "backend/open_webui/internal/db.py").read_text())
        nodes = [
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"get_async_db", "get_async_db_context"}
        ]
        assert len(nodes) == 2
        exec(
            compile(ast.Module(body=nodes, type_ignores=[]), "upstream-db-contexts", "exec"),
            db.__dict__,
        )

        # Minimal OAuthSession table so real Users.set_archived() executes cleanly.
        oauth_sessions = _module("open_webui.models.oauth_sessions")

        class OAuthSession(db.Base):
            __tablename__ = "oauth_session"
            id = Column(String, primary_key=True)
            user_id = Column(String, nullable=False)

        oauth_sessions.OAuthSession = OAuthSession

        env = _module("open_webui.env")
        env.DATABASE_USER_ACTIVE_STATUS_UPDATE_INTERVAL = 0
        misc = _module("open_webui.utils.misc")
        misc.throttle = lambda _interval: lambda function: function
        validate = _module("open_webui.utils.validate")
        validate.validate_image_url = lambda value: value
        isolated = {
            name: _module(name)
            for name in (
                "open_webui",
                "open_webui.models",
                "open_webui.internal",
                "open_webui.utils",
            )
        }
        isolated.update(
            {
                db.__name__: db,
                oauth_sessions.__name__: oauth_sessions,
                env.__name__: env,
                misc.__name__: misc,
                validate.__name__: validate,
            }
        )
        cls.modules = mock.patch.dict(sys.modules, isolated)
        cls.modules.start()
        cls.addClassCleanup(cls.modules.stop)
        cls.db = db
        cls.users = _load("open_webui.models.users", source / "backend/open_webui/models/users.py")
        cls.auth_sessions = _load(
            "open_webui.models.auth_sessions",
            source / "backend/open_webui/models/auth_sessions.py",
        )
        cls.auths = _load("open_webui.models.auths", source / "backend/open_webui/models/auths.py")

        # Real create_admin_user and bcrypt hashing/verification from patched utils/auth.py.
        auth_ns = {
            "asyncio": __import__("asyncio"),
            "bcrypt": bcrypt,
            "PASSWORD_HASH_ALGORITHM": "bcrypt",
            "PASSWORD_BCRYPT_MAX_BYTES": 72,
            "Users": cls.users.Users,
            "Auths": cls.auths.Auths,
            "log": mock.Mock(),
        }
        cls.get_password_hash = staticmethod(
            _function(
                source / "backend/open_webui/utils/auth.py", "get_password_hash", auth_ns
            )
        )
        cls.verify_password = staticmethod(
            _function(
                source / "backend/open_webui/utils/auth.py", "verify_password", auth_ns
            )
        )
        cls.create_admin_user = staticmethod(
            _function(
                source / "backend/open_webui/utils/auth.py", "create_admin_user", auth_ns
            )
        )

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///" + str(Path(self.directory.name) / "users.db")
        )
        self.db.AsyncSessionLocal = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            autoflush=False,
            expire_on_commit=False,
        )
        self.db.DATABASE_ENABLE_SESSION_SHARING = True
        async with self.engine.begin() as connection:
            await connection.run_sync(self.db.Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.directory.cleanup()

    async def counts(self) -> tuple[int, int]:
        # Observe persisted state from a separate session, not returned models.
        async with self.db.AsyncSessionLocal() as session:
            counts = []
            for table in (self.users.User, self.auths.Auth):
                result = await session.execute(select(func.count()).select_from(table))
                counts.append(result.scalar_one())
            return tuple(counts)

    async def seed_user(self, role: str, *, suffix: str = "1", archived: bool = False):
        user_id = f"seed-{role}-{suffix}"
        email = f"{role}-{suffix}@example.invalid"
        user = await self.users.Users.insert_new_user(user_id, "Existing", email, role=role)
        async with self.db.AsyncSessionLocal() as session:
            session.add(
                self.auths.Auth(
                    id=user_id, email=email, password="seeded-hash", session_stamp="seed-stamp"
                )
            )
            await session.commit()
        if archived:
            user = await self.users.Users.set_archived(user_id, "operator")
        return user

    async def test_empty_database_rejects_ordinary_insert_without_persisted_rows(self):
        for shared in (False, True):
            with self.subTest(session_sharing=shared):
                self.db.DATABASE_ENABLE_SESSION_SHARING = shared
                async with self.db.AsyncSessionLocal() as session:
                    result = await self.auths.Auths.insert_new_auth(
                        "account@example.invalid", "hash", "Account", db=session
                    )
                    self.assertIsNone(result)
                    self.assertEqual(list(session.new), [])
                self.assertEqual(await self.counts(), (0, 0))

    async def test_nonadmin_only_database_rejects_ordinary_insert_including_admin_role(self):
        await self.seed_user("pending")
        self.assertIsNone(await self.users.Users.get_super_admin_user())
        self.assertTrue(await self.users.Users.has_users())
        for shared in (False, True):
            with self.subTest(session_sharing=shared):
                self.db.DATABASE_ENABLE_SESSION_SHARING = shared
                async with self.db.AsyncSessionLocal() as session:
                    result = await self.auths.Auths.insert_new_auth(
                        "account@example.invalid", "hash", "Account", role="admin", db=session
                    )
                    self.assertIsNone(result)
                    self.assertEqual(list(session.new), [])
                self.assertEqual(await self.counts(), (1, 1))

    async def test_archived_admin_only_database_rejects_ordinary_insert(self):
        archived_admin = await self.seed_user("admin", archived=True)
        self.assertIsNotNone(archived_admin.archived_at)
        self.assertIsNone(await self.users.Users.get_super_admin_user())
        self.assertTrue(await self.users.Users.has_users())
        self.assertEqual(await self.users.Users.get_num_users(), 0)
        self.assertEqual(await self.users.Users.get_num_users(include_archived=True), 1)
        for shared in (False, True):
            for requested_role in ("pending", "admin"):
                with self.subTest(session_sharing=shared, role=requested_role):
                    self.db.DATABASE_ENABLE_SESSION_SHARING = shared
                    async with self.db.AsyncSessionLocal() as session:
                        result = await self.auths.Auths.insert_new_auth(
                            "new@example.invalid",
                            "hash",
                            "New",
                            role=requested_role,
                            db=session,
                        )
                        self.assertIsNone(result)
                        self.assertEqual(list(session.new), [])
                    self.assertEqual(await self.counts(), (1, 1))

    async def test_archived_admin_plus_active_user_rejects_ordinary_insert(self):
        await self.seed_user("admin", suffix="1", archived=True)
        await self.seed_user("user", suffix="2", archived=False)
        self.assertIsNone(await self.users.Users.get_super_admin_user())
        self.assertTrue(await self.users.Users.has_users())
        async with self.db.AsyncSessionLocal() as session:
            result = await self.auths.Auths.insert_new_auth(
                "new@example.invalid", "hash", "New", db=session
            )
            self.assertIsNone(result)
            self.assertEqual(list(session.new), [])
        self.assertEqual(await self.counts(), (2, 2))

    async def test_active_admin_present_preserves_normal_insert_and_auth_linkage(self):
        await self.seed_user("admin", suffix="1")
        await self.seed_user("user", suffix="archived", archived=True)
        for shared in (False, True):
            with self.subTest(session_sharing=shared):
                self.db.DATABASE_ENABLE_SESSION_SHARING = shared
                email = f"user-{shared}@example.invalid"
                async with self.db.AsyncSessionLocal() as session:
                    user = await self.auths.Auths.insert_new_auth(
                        email, "stored-hash", "Household", db=session
                    )
                self.assertEqual(user.role, "pending")
                async with self.db.AsyncSessionLocal() as observer:
                    stored_user = await observer.get(self.users.User, user.id)
                    stored_auth = await observer.get(self.auths.Auth, user.id)
                    self.assertEqual((stored_user.email, stored_user.role), (email, "pending"))
                    self.assertIsNone(stored_user.archived_at)
                    self.assertEqual((stored_auth.email, stored_auth.password), (email, "stored-hash"))
                    self.assertTrue(stored_auth.session_stamp)
        self.assertEqual(await self.counts(), (4, 4))

    async def test_initial_admin_requires_empty_database_and_persists_both_rows(self):
        self.assertIsNone(
            await self.auths.Auths.insert_new_auth(
                "wrong@example.invalid", "hash", "Wrong", role="pending", initial_admin=True
            )
        )
        self.assertEqual(await self.counts(), (0, 0))
        admin = await self.auths.Auths.insert_new_auth(
            "admin@example.invalid",
            "bootstrap-hash",
            "Administrator",
            role="admin",
            initial_admin=True,
        )
        self.assertEqual(await self.counts(), (1, 1))
        persisted = await self.users.Users.get_super_admin_user()
        self.assertEqual(
            (persisted.id, persisted.email, persisted.role, persisted.archived_at),
            (admin.id, "admin@example.invalid", "admin", None),
        )
        self.assertIsNone(
            await self.auths.Auths.insert_new_auth(
                "second@example.invalid", "hash", "Second", role="admin", initial_admin=True
            )
        )
        self.assertEqual(await self.counts(), (1, 1))

    async def test_initial_admin_rejects_nonempty_user_table_including_archived_rows(self):
        for role, archived in (
            ("pending", False),
            ("pending", True),
            ("admin", True),
        ):
            with self.subTest(role=role, archived=archived):
                await self.asyncTearDown()
                await self.asyncSetUp()
                await self.seed_user(role, archived=archived)
                self.assertTrue(await self.users.Users.has_users())
                self.assertIsNone(await self.users.Users.get_super_admin_user())
                self.assertIsNone(
                    await self.auths.Auths.insert_new_auth(
                        "admin@example.invalid",
                        "hash",
                        "Administrator",
                        role="admin",
                        initial_admin=True,
                    )
                )
                self.assertEqual(await self.counts(), (1, 1))

    async def test_create_admin_user_bootstraps_empty_sqlite_and_refuses_archived_admin(self):
        created = await self.create_admin_user(
            "  Admin@Example.invalid ", "synthetic-bootstrap-secret", "Administrator"
        )
        self.assertIsNotNone(created)
        self.assertEqual((created.email, created.role), ("admin@example.invalid", "admin"))
        self.assertEqual(await self.counts(), (1, 1))
        stored_auth = await self.auths.Auths.get_auth_by_id(created.id)
        self.assertTrue(
            await self.verify_password("synthetic-bootstrap-secret", stored_auth.password)
        )

        # Archiving the sole admin leaves no unarchived admin and a non-empty user table.
        await self.users.Users.set_archived(created.id, "operator")
        self.assertIsNone(await self.users.Users.get_super_admin_user())
        self.assertTrue(await self.users.Users.has_users())
        self.assertIsNone(
            await self.create_admin_user(
                "second@example.invalid", "synthetic-second-secret", "Second Admin"
            )
        )
        self.assertEqual(await self.counts(), (1, 1))


if __name__ == "__main__":
    unittest.main()
