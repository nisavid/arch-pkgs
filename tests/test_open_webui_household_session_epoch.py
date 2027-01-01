"""Tests for patch 0006 and the session-epoch ledger.

The patch stamps the session epoch into sessions, second-factor steps, and
reset tickets, and refuses any other value. These tests run the patched 0.14.3
code against a real SQLite file; see open_webui_session_epoch_runtime.py for
what is real and what is a stand-in.

Each property is a check function that takes a patched tree. The removal test
runs the same functions against a tree with one hunk taken back out.

OPEN_WEBUI_SOURCE_ROOT  an unpacked Open WebUI 0.14.3 source tree. The scan of
                        secret uses needs all of backend/open_webui and skips
                        without it.
"""

import ast
import collections
import contextlib
import datetime
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials

from tests import open_webui_session_epoch_runtime as runtime

LEDGER_HELPER = runtime.LEDGER_HELPER
SOURCE_PATCH = runtime.EPOCH_PATCH
SOURCE_ROOT = os.environ.get("OPEN_WEBUI_SOURCE_ROOT")

OPEN_WEBUI_COMMIT = "dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5"
OPEN_WEBUI_SDIST_SHA256 = (
    "2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89"
)
CLAIM = "owui_session_epoch"
# Zero and one are every installation's first two epochs.
EPOCHS = (0, 1, 41)
MISSING = object()
MFA_ON = {"auth.mfa.enable": True}
STEP_REFUSAL = (401, "This authentication step expired. Please start again.")
TICKET_REFUSAL = (401, "Invalid or expired operator recovery token.")
TOKEN_TYPES = (
    "session",
    "session_code",
    "device_cookie",
    "automation",
    "subagent",
    "browser_view",
    "artifact_view",
    "agent_session",
)
BAD_CREDENTIALS = ("unset", "missing", "malformed", "writable", "symlink")
PATCHED_FILES = {
    "open_webui/__init__.py",
    "open_webui/models/auths.py",
    "open_webui/utils/auth.py",
    "open_webui/utils/mfa.py",
    "open_webui/utils/session_epoch.py",
    "open_webui/utils/sessions.py",
}
HEADER = (
    "Require the root-controlled current epoch before the service imports the "
    "app or binds its listener.",
    "Stamp the epoch into every session token, second-factor step, and "
    "second-factor reset ticket, and refuse any value that is missing, of "
    "another type, lower, or higher.",
    "decode_token holds the check for tokens.",
    "The second-factor steps and the reset ticket are checked where they are "
    "accepted.",
    "API keys stay refused, whatever the administrator setting.",
    "The application only reads the epoch.",
    "The forward-only ledger writer stays outside the restored runtime.",
    "Sign-out clears its cookies whatever the token's epoch, and a token from "
    "another epoch revokes nothing.",
)

_TREES = []


def trees():
    if not _TREES:
        _TREES.append(runtime.Trees())
        unittest.addModuleCleanup(_TREES[0].close)
    return _TREES[0]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path.name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def refusal(call):
    """The HTTP refusal that a call ends in, as (status, detail)."""
    try:
        call()
    except HTTPException as error:
        return error.status_code, error.detail
    raise AssertionError("the call was not refused")


def failure(call):
    """The error that a call ends in, or None."""
    try:
        call()
    except Exception as error:  # noqa: BLE001 - the caller names what it expects
        return error
    return None


def is_epoch_error(error):
    return type(error).__name__ == "SessionEpochError"


def wrong_values(epoch):
    """Every value but the epoch itself, by name. MISSING leaves the key out."""
    return (
        ("missing", MISSING),
        ("null", None),
        ("false", False),
        ("true", True),
        ("string", str(epoch)),
        ("float", float(epoch)),
        ("lower", epoch - 1),
        ("higher", epoch + 1),
    )


def set_epoch(record, value):
    if value is MISSING:
        record.pop(CLAIM, None)
    else:
        record[CLAIM] = value


def bad_credential(kind, directory):
    """A credentials directory that the helper refuses, or None for no directory."""
    if kind == "unset":
        return None
    if kind == "missing":
        directory.mkdir()
        return directory
    if kind == "malformed":
        return runtime.write_credential(directory, b"01")
    if kind == "writable":
        return runtime.write_credential(directory, b"7", mode=0o600)
    target = directory.parent / "target"
    target.write_bytes(b"7")
    target.chmod(0o400)
    directory.mkdir()
    (directory / runtime.CREDENTIAL_NAME).symlink_to(target)
    return directory


def request(*, headers=None, cookies=None, state_token=None):
    state = SimpleNamespace(**({"token": state_token} if state_token else {}))
    return SimpleNamespace(
        state=state,
        headers=dict(headers or {}),
        cookies=dict(cookies or {}),
        scope={"path": "/api/v1/models"},
    )


def is_stamped(value, epoch):
    return type(value) is int and value == epoch


# The checks. Each takes the backend/ folder of a patched tree.


def check_tokens(backend):
    for epoch in EPOCHS:
        with runtime.Installation(backend) as site:
            with site.start(epoch) as service:
                auth, sessions = service["utils.auth"], service["utils.sessions"]
                expect(
                    service["utils.session_epoch"].SESSION_EPOCH_CLAIM == CLAIM,
                    "the claim has its settled name",
                )
                user_id = service.account()
                signed_in = service.sign_in(user_id)
                for name in ("token", "refresh_token"):
                    stamped = runtime.token_claims(signed_in[name]).get(CLAIM)
                    expect(
                        is_stamped(stamped, epoch),
                        f"epoch {epoch}: the {name} carries the epoch as an integer",
                    )

                base = {"id": user_id, "typ": "session", "exp": int(time.time()) + 300}
                exact = runtime.sign_token({**base, CLAIM: epoch})
                expect(
                    auth.decode_token(exact) is not None,
                    f"epoch {epoch}: a token with the exact epoch is read",
                )
                for label, value in wrong_values(epoch):
                    claims = dict(base)
                    set_epoch(claims, value)
                    expect(
                        auth.decode_token(runtime.sign_token(claims)) is None,
                        f"epoch {epoch}: a token with a {label} epoch is refused",
                    )

                # Callers such as the socket re-mint and the agent-state mint spread
                # other data into the payload. The stamp replaces what that holds.
                for held in (epoch + 5, str(epoch), True, None):
                    for payload in (
                        {"typ": "session", "id": user_id, CLAIM: held},
                        {"typ": "agent_session", "user": user_id, CLAIM: held},
                    ):
                        minted = runtime.token_claims(auth.create_token(payload))
                        expect(
                            is_stamped(minted.get(CLAIM), epoch),
                            f"epoch {epoch}: a {payload['typ']} token minted over "
                            f"{held!r} carries the epoch",
                        )

                # The socket re-mint, through upstream's own rotation.
                request_id = uuid.uuid4()
                short = auth.create_token(
                    {
                        "id": user_id,
                        "sid": signed_in["session_id"],
                        "typ": "session",
                        "exp": int(time.time()) + 60,
                        **service.proof(user_id),
                    }
                )
                rotated = service.rotate(
                    signed_in["refresh_token"], request_id, "socket-1"
                )
                reminted = service.run(
                    sessions.refresh_socket_token("socket-1", short, str(request_id))
                )
                expect(
                    reminted not in (None, short)
                    and is_stamped(runtime.token_claims(reminted).get(CLAIM), epoch),
                    f"epoch {epoch}: the socket re-mint carries the epoch",
                )

                minted = {
                    kind: auth.create_token(
                        {"typ": kind, "id": user_id}, datetime.timedelta(minutes=5)
                    )
                    for kind in TOKEN_TYPES
                }
                minted["refresh"] = rotated["refresh_token"]
                for kind, token in minted.items():
                    expect(
                        auth.decode_token(token) is not None,
                        f"epoch {epoch}: a {kind} token is read at its own epoch",
                    )
            with site.start(epoch) as service:
                for kind, token in minted.items():
                    expect(
                        service["utils.auth"].decode_token(token) is not None,
                        f"epoch {epoch}: a {kind} token is read after a restart",
                    )
            with site.start(epoch + 1) as service:
                for kind, token in minted.items():
                    expect(
                        service["utils.auth"].decode_token(token) is None,
                        f"a {kind} token from epoch {epoch} is refused at the next",
                    )


def check_restore(backend):
    ledger_module = load_module(
        "open_webui_session_epoch_ledger_for_restore", LEDGER_HELPER
    )
    with (
        tempfile.TemporaryDirectory() as temporary,
        runtime.Installation(backend) as site,
    ):
        ledger = Path(temporary) / "current"

        def reserve():
            return ledger_module.reserve_next_epoch(ledger, required_owner_uid=None)

        epoch = ledger_module.initialize_epoch_ledger(ledger, required_owner_uid=None)
        with site.start(epoch) as service:
            user_id = service.account()
            signed_in = service.sign_in(user_id)
            views = service.view_tokens(user_id, signed_in["session_id"])
            backup = site.backup()

        # An ordinary restart reads the same epoch and keeps the session.
        with site.start(epoch) as service:
            expect(
                service.user_for(signed_in["token"]) is not None,
                "a restart at the same epoch keeps the access token",
            )
            expect(
                all(service.view_accepted(view) for view in views),
                "a restart at the same epoch keeps the page tokens",
            )
            expect(
                service.rotate(signed_in["refresh_token"])["refresh_token"],
                "a restart at the same epoch keeps the refresh token",
            )

        # The control: a restore at the same epoch. Only the epoch differs in the next block.
        site.restore(backup)
        with site.start(epoch) as service:
            expect(
                service.user_for(signed_in["token"]) is not None
                and all(service.view_accepted(view) for view in views)
                and service.rotate(signed_in["refresh_token"])["refresh_token"],
                "a restore at the same epoch keeps the session",
            )

        # Stop, reserve, restore, start.
        epoch = reserve()
        site.restore(backup)
        with site.start(epoch) as service:
            expect(
                service.user_for(signed_in["token"]) is None,
                "the access token from before the restore is refused",
            )
            expect(
                refusal(lambda: service.rotate(signed_in["refresh_token"]))
                == (401, "Invalid refresh token."),
                "the refresh token from before the restore is refused",
            )
            expect(
                not any(service.view_accepted(view) for view in views),
                "page tokens from before the restore are refused",
            )
            fresh = service.sign_in(user_id)
            expect(
                service.user_for(fresh["token"]) is not None
                and service.rotate(fresh["refresh_token"])["refresh_token"],
                "a new sign-in works after the restore",
            )

        # The service ran before a restore was complete: reserve once more.
        epoch = reserve()
        with site.start(epoch) as service:
            early_run = service.run_token(user_id)
            early_view = service.view_tokens(user_id, None)[1]
        site.restore(backup)
        with site.start(epoch) as service:
            expect(
                service.user_for(early_run, via_cookie=False) is not None
                and service.view_accepted(early_view),
                "tokens issued at the current epoch are read after the restore",
            )
        epoch = reserve()
        with site.start(epoch) as service:
            expect(
                service.user_for(early_run, via_cookie=False) is None
                and not service.view_accepted(early_view),
                "reserving another epoch refuses them",
            )


def check_api_keys(backend):
    settings = {"auth.enable_api_keys": True}
    with (
        runtime.Installation(backend, settings=settings) as site,
        site.start(0) as service,
    ):
        auth = service["utils.auth"]
        user_id = service.account(role="admin")
        key = "sk-fixture0123456789abcdef"
        service.run(auth.Users.update_user_api_key_by_id(user_id, key))
        expect(
            service.run(auth.Users.get_user_by_api_key(key)) is not None,
            "the stored key is valid",
        )
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=key)
        transports = {
            "bearer header": (
                request(headers={"Authorization": f"Bearer {key}"}),
                bearer,
            ),
            "token cookie": (request(cookies={"token": key}), None),
            # utils/asgi_middleware.py puts an x-api-key header here.
            "x-api-key header": (request(state_token=bearer), None),
        }
        with mock.patch.object(
            auth.Users, "get_user_by_api_key", wraps=auth.Users.get_user_by_api_key
        ) as lookup:
            for name, (incoming, credentials) in transports.items():
                answer = refusal(
                    lambda: service.run(
                        auth.get_current_user(
                            incoming, Response(), None, auth_token=credentials
                        )
                    )
                )
                expect(
                    answer == (403, runtime.ERROR_MESSAGES.API_KEY_NOT_ALLOWED),
                    f"an API key in the {name} is refused, not {answer}",
                )
                optional = auth.get_optional_verified_user_from_request(incoming)
                expect(
                    service.run(optional) is None,
                    f"an API key in the {name} names no user on the optional path",
                )
            expect(not lookup.called, "no API key is looked up")


def check_import_needs_the_epoch(backend):
    for kind in BAD_CREDENTIALS:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            credentials = bad_credential(kind, root / "credentials")
            error = failure(
                lambda: runtime.Process(backend, credentials, root / "webui.db").close()
            )
            expect(
                is_epoch_error(error),
                f"{kind} credential: importing the app ends in the helper's error, "
                f"not {error!r}",
            )


def check_serve_reads_the_epoch_first(backend):
    def serve(credentials, root):
        with runtime.Process(
            backend, credentials, root / "webui.db", modules=()
        ) as service:
            cli = service.load_cli()
            key_file = mock.MagicMock(wraps=root / ".webui_secret_key")
            with (
                mock.patch.object(cli, "KEY_FILE", key_file),
                mock.patch.object(cli.uvicorn, "run") as listen,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                error = failure(lambda: cli.serve(host=None, port=None, uds=None))
            return error, key_file.mock_calls, listen.called

    for kind in BAD_CREDENTIALS:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            error, key_file_calls, listened = serve(
                bad_credential(kind, root / "credentials"), root
            )
            expect(
                is_epoch_error(error),
                f"{kind} credential: serve ends in the helper's error, not {error!r}",
            )
            expect(
                not key_file_calls and not listened,
                f"{kind} credential: serve stops before the key file and the listener",
            )
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        error, key_file_calls, listened = serve(
            runtime.write_credential(root / "credentials", b"3"), root
        )
        expect(
            error is None and key_file_calls and listened,
            "with a valid epoch, serve goes on to the key file and the listener",
        )


def check_steps_across_an_epoch_change(backend):
    with runtime.Installation(backend, settings=MFA_ON) as site:
        with site.start(4) as service:
            steps = {kind: service.step(kind)[1] for kind in runtime.STEP_KINDS}
            deadline = min(
                service.accept_step(token, kind).expires_at
                for kind, token in steps.items()
            )
            for kind, token in steps.items():
                expect(
                    service.accept_step(token, kind).type == kind,
                    f"a {kind} step is accepted at its own epoch",
                )
        with site.start(4) as service:
            for kind, token in steps.items():
                expect(
                    service.accept_step(token, kind).type == kind,
                    f"a {kind} step is accepted after a restart at its epoch",
                )
        with site.start(5) as service:
            for kind, token in steps.items():
                answer = refusal(lambda: service.accept_step(token, kind))
                expect(
                    answer == STEP_REFUSAL,
                    f"a {kind} step from another epoch is refused as expired, "
                    f"not {answer}",
                )
            expect(time.time() < deadline, "the steps were inside their time limit")


def check_ticket_across_an_epoch_change(backend):
    with runtime.Installation(backend, settings=MFA_ON) as site:
        with site.start(4) as service:
            user_id = service.account()
            ticket = service.reset(user_id)
            backup = site.backup()
            expect(
                service.redeem(user_id, ticket)["next_step"] == "enroll",
                "a reset ticket is accepted at its own epoch",
            )
        site.restore(backup)
        with site.start(4) as service:
            expect(
                service.redeem(user_id, ticket)["next_step"] == "enroll",
                "a reset ticket is accepted after a restart at its epoch",
            )
        site.restore(backup)
        with site.start(5) as service:
            answer = refusal(lambda: service.redeem(user_id, ticket))
            expect(
                answer == TICKET_REFUSAL,
                f"a reset ticket from another epoch is refused, not {answer}",
            )
            expect(
                service.redeem(user_id, service.reset(user_id))["next_step"]
                == "enroll",
                "a newly issued reset ticket is accepted",
            )


def check_wrong_step_values(backend):
    slots = {"enroll": "login_challenge", "replace": "manage_challenge"}
    for epoch in EPOCHS:
        with (
            runtime.Installation(backend, settings=MFA_ON) as site,
            site.start(epoch) as service,
        ):
            for kind, slot in slots.items():
                for label, value in wrong_values(epoch):
                    user_id, token = service.step(kind)
                    runtime.rewrite_mfa(
                        site.database,
                        user_id,
                        lambda record: set_epoch(record[slot], value),
                    )
                    answer = refusal(lambda: service.accept_step(token, kind))
                    expect(
                        answer == STEP_REFUSAL,
                        f"epoch {epoch}: a {kind} step with a {label} epoch is "
                        f"refused as expired, not {answer}",
                    )
                    stored = service.run(service["utils.mfa"].get_auth(user_id))
                    expect(stored.mfa is not None, "the account's record still loads")
                    _, again = service.step(kind, user_id)
                    expect(
                        service.accept_step(again, kind).type == kind,
                        f"epoch {epoch}: the account can start a new {kind} step",
                    )


def check_wrong_ticket_values(backend):
    for epoch in EPOCHS:
        with (
            runtime.Installation(backend, settings=MFA_ON) as site,
            site.start(epoch) as service,
        ):
            for label, value in wrong_values(epoch):
                user_id = service.account()
                ticket = service.reset(user_id)
                runtime.rewrite_mfa(
                    site.database,
                    user_id,
                    lambda record: set_epoch(record["reset_ticket"], value),
                )
                # The recovery step it is presented with carries the current epoch.
                answer = refusal(lambda: service.redeem(user_id, ticket))
                expect(
                    answer == TICKET_REFUSAL,
                    f"epoch {epoch}: a reset ticket with a {label} epoch is "
                    f"refused, not {answer}",
                )
                stored = service.run(service["utils.mfa"].get_auth(user_id))
                expect(stored.mfa.reset_required, "the account's record still loads")
                expect(
                    service.redeem(user_id, service.reset(user_id))["next_step"]
                    == "enroll",
                    f"epoch {epoch}: a newly issued reset ticket is accepted",
                )


def check_reset_command(backend):
    with runtime.Installation(backend, settings=MFA_ON) as site:
        with site.start(7) as service:
            user_id = service.account()
            service.give_factor(user_id)
            email = service.email(user_id)
        stored = runtime.stored_auth(site.database, user_id)

        for kind in BAD_CREDENTIALS:
            with tempfile.TemporaryDirectory() as temporary:
                credentials = bad_credential(kind, Path(temporary) / "credentials")
                with runtime.Process(
                    backend,
                    credentials,
                    site.database,
                    settings=MFA_ON,
                    modules=runtime.MODEL_MODULES,
                ) as service:
                    status, _ = service.reset_command(email)
                    mfa = service["utils.mfa"]
                    with mock.patch.object(
                        mfa, "record_mfa_event", new=runtime.nothing
                    ):
                        error = failure(
                            lambda: service.run(mfa.reset_mfa(email, "fixture"))
                        )
            expect(status == 1, f"{kind} credential: the reset command fails")
            expect(
                is_epoch_error(error),
                f"{kind} credential: the reset ends in the helper's error, "
                f"not {error!r}",
            )
            expect(
                runtime.stored_auth(site.database, user_id) == stored,
                f"{kind} credential: the account's record is unchanged",
            )

        with site.start(7) as service:
            status, output = service.reset_command(email)
            expect(status == 0, "with a valid epoch the reset command issues a ticket")
            ticket = output.strip().splitlines()[-1]
            record = json.loads(runtime.stored_auth(site.database, user_id)[0])
            expect(
                is_stamped(record["reset_ticket"].get(CLAIM), 7),
                "the stored reset ticket carries the epoch as an integer",
            )
            expect(
                service.redeem(user_id, ticket)["next_step"] == "enroll",
                "the command's ticket is accepted at its epoch",
            )


def check_sign_out(backend):
    with runtime.Installation(backend) as site:
        with site.start(2) as service:
            user_id = service.account()
            signed_in = service.sign_in(user_id)
            backup = site.backup()
            revoked, cleared = service.sign_out(signed_in)
            expect(
                revoked == [(signed_in["session_id"], user_id)],
                "sign-out with current tokens revokes their session",
            )
            expect(
                {"token", "refresh_token"} <= cleared,
                "sign-out with current tokens clears its cookies",
            )
        site.restore(backup)
        with site.start(3) as service:
            revoked, cleared = service.sign_out(signed_in)
            expect(revoked == [], "a token from another epoch revokes nothing")
            expect(
                {"token", "refresh_token"} <= cleared,
                "sign-out clears its cookies whatever the token's epoch",
            )


def check_agent_session(backend):
    with runtime.Installation(backend) as site:
        with site.start(8) as service:
            user_id = service.account()
            saved = service["utils.auth"].create_token(
                {
                    "typ": "agent_session",
                    "user": user_id,
                    "chat": "chat-1",
                    "machine_id": "machine",
                    "provider": "codex",
                    "model": "model",
                    "cwd": "/work",
                    "session_id": "native-1",
                }
            )
            state, branched, copied = service.agent_resume(user_id, saved)
            expect(
                state is not None
                and state.get("session_id") == "native-1"
                and not branched
                and not copied,
                "saved agent state is read at its own epoch",
            )
            answer = service.agent_approve(user_id, saved)
            expect(
                answer["output"][0]["status"] == "queued",
                "a pending approval is taken at its own epoch",
            )
        with site.start(9) as service:
            first_message = service.agent_resume(user_id, None)
            expect(
                service.agent_resume(user_id, saved)
                == first_message
                == (None, False, False),
                "after the epoch advances, the lookup answers as it does for a "
                "chat with no saved agent state, so the next message starts a "
                "new conversation",
            )
            answer = refusal(lambda: service.agent_approve(user_id, saved))
            expect(
                answer == (403, "Invalid agent conversation"),
                f"a pending approval gets the ordinary refusal, not {answer}",
            )


def check_record_compatibility(backend, before):
    with runtime.Installation(backend, settings=MFA_ON) as site:
        with site.start(6) as service:
            new_user = service.account()
            service.reset(new_user)
            service.step("recover", new_user)
            record = json.loads(runtime.stored_auth(site.database, new_user)[0])
            expect(
                is_stamped(record["login_challenge"].get(CLAIM), 6)
                and is_stamped(record["reset_ticket"].get(CLAIM), 6),
                "the stored step and ticket carry the epoch",
            )
        with runtime.Process(
            before,
            None,
            site.database,
            settings=MFA_ON,
            modules=runtime.MODULES_BEFORE_0006,
        ) as earlier:
            models = earlier["models.auths"]
            expect(
                models.MfaData.model_validate(record).login_challenge.type == "recover",
                "a record with the new key validates under the models before 0006",
            )
            loaded = earlier.run(models.Auths.get_auth_by_id(new_user))
            expect(loaded.mfa.reset_required, "and its row loads there")
            old_user, old_step = earlier.step("enroll")
        with site.start(6) as service:
            loaded = service.run(service["utils.mfa"].get_auth(old_user))
            expect(
                getattr(loaded.mfa.login_challenge, CLAIM) is None,
                "a record without the key validates under the patched models",
            )
            expect(
                refusal(lambda: service.accept_step(old_step, "enroll"))
                == STEP_REFUSAL,
                "a step without the key is refused as expired",
            )


CHECKS = {
    "tokens": check_tokens,
    "restore": check_restore,
    "api keys": check_api_keys,
    "import": check_import_needs_the_epoch,
    "serve": check_serve_reads_the_epoch_first,
    "steps": check_steps_across_an_epoch_change,
    "ticket": check_ticket_across_an_epoch_change,
    "wrong steps": check_wrong_step_values,
    "wrong tickets": check_wrong_ticket_values,
    "reset command": check_reset_command,
    "sign-out": check_sign_out,
    "agent": check_agent_session,
}
# Each hunk of the patch, by one line that it adds, and the checks that need it.
REMOVALS = (
    ("open_webui/__init__.py", "+    current_session_epoch()", ("serve",)),
    (
        "open_webui/utils/auth.py",
        "+from open_webui.utils.session_epoch import (",
        ("tokens",),
    ),
    (
        "open_webui/utils/auth.py",
        "+CURRENT_SESSION_EPOCH = current_session_epoch()",
        ("import",),
    ),
    (
        "open_webui/utils/auth.py",
        "+    payload = with_current_session_epoch(payload)",
        ("tokens",),
    ),
    (
        "open_webui/utils/auth.py",
        "+        if not session_epoch_is_current(decoded.get(SESSION_EPOCH_CLAIM)):",
        ("tokens", "restore", "sign-out", "agent"),
    ),
    (
        "open_webui/utils/auth.py",
        "+    raise HTTPException(status.HTTP_403_FORBIDDEN, "
        "detail=ERROR_MESSAGES.API_KEY_NOT_ALLOWED)",
        ("api keys",),
    ),
    (
        "open_webui/utils/sessions.py",
        "+from open_webui.utils.session_epoch import with_current_session_epoch",
        ("tokens",),
    ),
    (
        "open_webui/utils/sessions.py",
        "+        with_current_session_epoch(",
        ("tokens", "restore"),
    ),
    ("open_webui/models/auths.py", "+from typing import Any, Literal", ("steps",)),
    (
        "open_webui/models/auths.py",
        "+    owui_session_epoch: Any = None"
        "  # the session epoch the ticket was issued at",
        ("ticket",),
    ),
    (
        "open_webui/models/auths.py",
        "+    owui_session_epoch: Any = None"
        "  # the session epoch the step was issued at",
        ("steps",),
    ),
    (
        "open_webui/utils/mfa.py",
        "+from open_webui.utils.session_epoch import "
        "current_session_epoch, session_epoch_is_current",
        ("steps",),
    ),
    (
        "open_webui/utils/mfa.py",
        "+        owui_session_epoch=current_session_epoch(),",
        ("steps",),
    ),
    (
        "open_webui/utils/mfa.py",
        "+            or not session_epoch_is_current(challenge.owui_session_epoch)",
        ("steps", "wrong steps"),
    ),
    (
        "open_webui/utils/mfa.py",
        "+        or not session_epoch_is_current(ticket.owui_session_epoch)",
        ("ticket", "wrong tickets"),
    ),
    (
        "open_webui/utils/mfa.py",
        "+    epoch = current_session_epoch()",
        ("reset command",),
    ),
    (
        "open_webui/utils/mfa.py",
        "+        token_hash=token_hash(ticket), "
        "expires_at=int(time.time()) + 1800, owui_session_epoch=epoch",
        ("reset command", "ticket"),
    ),
)
# Every line of the patched backend/open_webui that names the service secret or
# a key that defaults to it, by file. A change in a file's count fails the scan.
SECRET_NAMES = (
    "WEBUI_SECRET_KEY",
    "SESSION_SECRET",
    "WEBUI_JWT_SECRET_KEY",
    "OAUTH_CLIENT_INFO_ENCRYPTION_KEY",
    "OAUTH_SESSION_TOKEN_ENCRYPTION_KEY",
)
SECRET_NAME_LINES = {
    "__init__.py": 9,
    "env.py": 9,
    "main.py": 2,
    "models/oauth_sessions.py": 3,
    "utils/apps.py": 5,
    "utils/auth.py": 4,
    "utils/calendar.py": 2,
    "utils/machines/local.py": 1,
    "utils/machines/ssh.py": 2,
    "utils/mcp/apps.py": 5,
    "utils/mfa.py": 5,
    "utils/oauth.py": 7,
    "utils/session_binding.py": 2,
    "utils/sessions.py": 2,
    "utils/valves.py": 3,
}
COMPARE_DIGEST_CALLS = {
    "routers/automations.py": 1,
    "routers/calendar.py": 1,
    "routers/scim.py": 1,
    "routers/sessions.py": 2,
    "utils/apps.py": 1,
    "utils/auth.py": 1,
    "utils/mcp/apps.py": 1,
    "utils/mfa.py": 4,
    "utils/sessions.py": 3,
}
RANDOM_TOKEN_CALLS = {
    "__init__.py": 1,
    "models/automations.py": 1,
    "models/channels.py": 1,
    "routers/calendar.py": 1,
    "utils/agents/runner.py": 1,
    "utils/machines/managed.py": 2,
    "utils/machines/ssh.py": 1,
    "utils/machines/tunnel.py": 1,
    "utils/mfa.py": 3,
}
SESSION_SECRET_SIGNERS = ["utils/auth.py", "utils/sessions.py"]
SESSION_SECRET_VERIFIERS = ["utils/auth.py"]
# The acceptors that the runtime restates by hand, as (file, function). Each
# reads its token through decode_token in the patched source.
RESTATED_TOKEN_READERS = {("utils/artifacts.py", "get_artifact_page")}


class SessionEpochHelperTests(unittest.TestCase):
    def setUp(self):
        self.helper = runtime.load_helper(trees().patched)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.credentials = self.root / "credentials"
        environment = mock.patch.dict(
            os.environ,
            {self.helper.CREDENTIALS_DIRECTORY_ENV: str(self.credentials)},
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_service_credential_accepts_only_canonical_bounded_decimal(self):
        largest = self.helper.MAX_SESSION_EPOCH
        valid = {b"0": 0, b"1": 1, str(largest).encode("ascii"): largest}
        for raw, expected in valid.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.helper.parse_session_epoch(raw), expected)

        invalid = (
            b"",
            b"00",
            b"01",
            b"-1",
            b"+1",
            b"1\n",
            b" 1",
            b"1 ",
            b"1.0",
            b"true",
            b"\xff",
            str(largest + 1).encode("ascii"),
        )
        for raw in invalid:
            with (
                self.subTest(raw=raw),
                self.assertRaises(self.helper.SessionEpochError),
            ):
                self.helper.parse_session_epoch(raw)

    def test_service_start_requires_a_read_only_regular_systemd_credential(self):
        variable = self.helper.CREDENTIALS_DIRECTORY_ENV
        for value in (None, "relative"):
            with self.subTest(directory=value), mock.patch.dict(os.environ):
                os.environ.pop(variable, None)
                if value is not None:
                    os.environ[variable] = value
                with self.assertRaises(self.helper.SessionEpochError):
                    self.helper.read_current_session_epoch()

        self.credentials.mkdir()
        with self.assertRaises(self.helper.SessionEpochError):
            self.helper.read_current_session_epoch()

        runtime.write_credential(self.credentials, b"7", mode=0o600)
        with self.assertRaises(self.helper.SessionEpochError):
            self.helper.read_current_session_epoch()

        runtime.write_credential(self.credentials, b"7")
        self.assertEqual(self.helper.read_current_session_epoch(), 7)

        (self.credentials / self.helper.CREDENTIAL_NAME).unlink()
        (self.credentials / self.helper.CREDENTIAL_NAME).mkdir()
        with self.assertRaises(self.helper.SessionEpochError):
            self.helper.read_current_session_epoch()

    def test_service_credential_rejects_symlinks_and_unreadable_files(self):
        bad_credential("symlink", self.credentials)
        with self.assertRaises(self.helper.SessionEpochError):
            self.helper.read_current_session_epoch()

        runtime.write_credential(self.credentials, b"3")
        with (
            mock.patch.object(self.helper.os, "open", side_effect=PermissionError),
            self.assertRaises(self.helper.SessionEpochError),
        ):
            self.helper.read_current_session_epoch()

    def test_the_process_reads_the_credential_once_and_keeps_the_value(self):
        for epoch in EPOCHS:
            with self.subTest(epoch=epoch):
                helper = runtime.load_helper(trees().patched)
                runtime.write_credential(
                    self.credentials, str(epoch).encode("ascii")
                )
                with mock.patch.object(
                    helper,
                    "read_current_session_epoch",
                    wraps=helper.read_current_session_epoch,
                ) as read:
                    self.assertEqual(helper.current_session_epoch(), epoch)
                    runtime.write_credential(
                        self.credentials, str(epoch + 1).encode("ascii")
                    )
                    self.assertEqual(helper.current_session_epoch(), epoch)
                    self.assertTrue(helper.session_epoch_is_current(epoch))
                    self.assertFalse(helper.session_epoch_is_current(epoch + 1))
                    stamped = helper.with_current_session_epoch({"id": "user"})
                    self.assertEqual(stamped[helper.SESSION_EPOCH_CLAIM], epoch)
                self.assertEqual(read.call_count, 1)

    def test_a_failed_read_is_not_kept(self):
        with self.assertRaises(self.helper.SessionEpochError):
            self.helper.current_session_epoch()
        runtime.write_credential(self.credentials, b"5")
        self.assertEqual(self.helper.current_session_epoch(), 5)

    def test_only_the_exact_integer_epoch_matches(self):
        matches = self.helper.session_epoch_matches
        for epoch in EPOCHS:
            self.assertTrue(matches(epoch, epoch))
            for label, value in wrong_values(epoch):
                with self.subTest(epoch=epoch, value=label):
                    value = None if value is MISSING else value
                    self.assertFalse(matches(value, epoch))
        # The cases that a loose comparison passes.
        self.assertFalse(matches(None, 0))
        self.assertFalse(matches(False, 0))
        self.assertFalse(matches(True, 1))
        for epoch in EPOCHS:
            self.assertFalse(matches(str(epoch), epoch))
            self.assertFalse(matches(float(epoch), epoch))
        for current in (True, "1", 1.0, -1, self.helper.MAX_SESSION_EPOCH + 1):
            with self.subTest(current=current):
                self.assertFalse(matches(current, current))

    def test_the_stamp_replaces_a_supplied_value_and_copies_the_payload(self):
        runtime.write_credential(self.credentials, b"41")
        claim = self.helper.SESSION_EPOCH_CLAIM
        for supplied in (40, "41", True, None):
            with self.subTest(supplied=supplied):
                payload = {"id": "user", claim: supplied}
                stamped = self.helper.with_current_session_epoch(payload)
                self.assertIs(type(stamped[claim]), int)
                self.assertEqual(stamped[claim], 41)
                self.assertEqual(payload[claim], supplied)

    def test_the_helper_has_no_ledger_write_authority(self):
        source = (trees().patched / runtime.HELPER_PATH).read_text(encoding="utf-8")
        for forbidden in ("flock", "replace(", "reserve", "O_WRONLY", "O_RDWR"):
            self.assertNotIn(forbidden, source)
        self.assertTrue(
            source.startswith(
                '"""Session-epoch check for the packaged Open WebUI.\n'
            )
        )


class SessionEpochLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ledger = load_module("open_webui_session_epoch_ledger", LEDGER_HELPER)

    def test_initialize_is_explicit_and_ordinary_reads_do_not_advance(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "current"
            self.assertEqual(
                self.ledger.initialize_epoch_ledger(path, required_owner_uid=None),
                0,
            )
            self.assertEqual(path.read_bytes(), b"0")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(
                self.ledger.read_epoch_ledger(path, required_owner_uid=None), 0
            )
            self.assertEqual(
                self.ledger.read_epoch_ledger(path, required_owner_uid=None), 0
            )
            self.assertEqual(path.read_bytes(), b"0")

    def test_reserve_is_forward_only_atomic_and_bounded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "current"
            self.ledger.initialize_epoch_ledger(path, required_owner_uid=None)
            self.assertEqual(
                self.ledger.reserve_next_epoch(path, required_owner_uid=None), 1
            )
            self.assertEqual(path.read_bytes(), b"1")

            path.write_bytes(str(self.ledger.MAX_SESSION_EPOCH).encode("ascii"))
            path.chmod(0o600)
            with self.assertRaises(self.ledger.SessionEpochLedgerError):
                self.ledger.reserve_next_epoch(path, required_owner_uid=None)
            self.assertEqual(
                path.read_bytes(),
                str(self.ledger.MAX_SESSION_EPOCH).encode("ascii"),
            )

    def test_a_reserved_epoch_matches_only_values_stamped_after_it(self):
        helper = runtime.load_helper(trees().patched)
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "current"
            old_epoch = self.ledger.initialize_epoch_ledger(
                path,
                required_owner_uid=None,
            )
            restored_epoch = self.ledger.reserve_next_epoch(
                path,
                required_owner_uid=None,
            )
            self.assertFalse(helper.session_epoch_matches(old_epoch, restored_epoch))
            self.assertTrue(
                helper.session_epoch_matches(restored_epoch, restored_epoch)
            )

    def test_reserve_detects_torn_or_malformed_state_without_repairing_it(self):
        malformed_values = (b"", b"01", b"2\n", b"-1", b"garbage")
        for raw in malformed_values:
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "current"
                path.write_bytes(raw)
                path.chmod(0o600)
                with self.assertRaises(self.ledger.SessionEpochLedgerError):
                    self.ledger.initialize_epoch_ledger(
                        path,
                        required_owner_uid=None,
                    )
                with self.assertRaises(self.ledger.SessionEpochLedgerError):
                    self.ledger.reserve_next_epoch(path, required_owner_uid=None)
                self.assertEqual(path.read_bytes(), raw)

    def test_failed_atomic_replace_keeps_the_previous_epoch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "current"
            self.ledger.initialize_epoch_ledger(path, required_owner_uid=None)
            with (
                mock.patch.object(
                    self.ledger.os,
                    "replace",
                    side_effect=OSError("fixture failure"),
                ),
                self.assertRaises(OSError),
            ):
                self.ledger.reserve_next_epoch(path, required_owner_uid=None)
            self.assertEqual(path.read_bytes(), b"0")
            self.assertEqual(list(path.parent.glob(".current.*")), [])

    def test_concurrent_reservations_are_serialized_without_lost_updates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "current"
            self.ledger.initialize_epoch_ledger(path, required_owner_uid=None)
            reservations = 24
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(
                    pool.map(
                        lambda _: self.ledger.reserve_next_epoch(
                            path,
                            required_owner_uid=None,
                        ),
                        range(reservations),
                    )
                )
            self.assertEqual(sorted(results), list(range(1, reservations + 1)))
            self.assertEqual(
                self.ledger.read_epoch_ledger(path, required_owner_uid=None),
                reservations,
            )

    def test_mutating_cli_is_root_only_and_defaults_outside_runtime_restore_state(self):
        self.assertEqual(
            self.ledger.DEFAULT_LEDGER_PATH,
            Path("/var/lib/open-webui-session-epoch/current"),
        )
        with (
            mock.patch.object(self.ledger.os, "geteuid", return_value=1000),
            self.assertRaises(self.ledger.SessionEpochLedgerError),
        ):
            self.ledger.require_root_mutation_authority()

    def test_ledger_rejects_relative_unsafe_wrong_owner_or_symlinked_parent(self):
        with self.assertRaises(self.ledger.SessionEpochLedgerError):
            self.ledger.initialize_epoch_ledger(
                Path("relative/current"),
                required_owner_uid=None,
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            unsafe = root / "unsafe"
            unsafe.mkdir(mode=0o700)
            unsafe.chmod(0o770)
            with self.assertRaises(self.ledger.SessionEpochLedgerError):
                self.ledger.initialize_epoch_ledger(
                    unsafe / "current",
                    required_owner_uid=None,
                )

            wrong_owner = root / "wrong-owner"
            wrong_owner.mkdir(mode=0o700)
            with self.assertRaises(self.ledger.SessionEpochLedgerError):
                self.ledger.initialize_epoch_ledger(
                    wrong_owner / "current",
                    required_owner_uid=wrong_owner.stat().st_uid + 1,
                )

            real = root / "real"
            real.mkdir(mode=0o700)
            linked = root / "linked"
            linked.symlink_to(real, target_is_directory=True)
            with self.assertRaises(self.ledger.SessionEpochLedgerError):
                self.ledger.initialize_epoch_ledger(
                    linked / "current",
                    required_owner_uid=None,
                )


class SessionEpochPatchContractTests(unittest.TestCase):
    def test_patch_is_bound_to_the_exact_open_webui_subject(self):
        patch = SOURCE_PATCH.read_text(encoding="utf-8")
        self.assertIn(f"X-Open-WebUI-Commit: {OPEN_WEBUI_COMMIT}", patch)
        self.assertIn(f"X-Open-WebUI-Sdist-SHA256: {OPEN_WEBUI_SDIST_SHA256}", patch)
        for trailer, relative in runtime.BOUND_FILES.items():
            with self.subTest(trailer=trailer):
                digest = trees().pristine_digests[relative]
                self.assertIn(f"X-Open-WebUI-{trailer}-SHA256: {digest}", patch)

    def test_header_says_what_the_patch_does(self):
        text = SOURCE_PATCH.read_text(encoding="utf-8")
        header = " ".join(text.split("\ndiff --git ", 1)[0].split())
        for sentence in HEADER:
            with self.subTest(sentence=sentence):
                self.assertIn(sentence, header)

    def test_recipe_applies_the_patch_inside_backend_after_0004_and_0005(self):
        recipe = (runtime.PACKAGE_DIR / "PKGBUILD").read_text(encoding="utf-8")
        steps = re.findall(
            r'^  patch --fuzz=0 (.*)-i "\$\{srcdir\}/([^"]+)"$', recipe, re.MULTILINE
        )
        names = [name for _, name in steps]
        self.assertIn(("-d backend -Np1 ", SOURCE_PATCH.name), steps)
        for earlier in (runtime.UDS_PATCH, runtime.RAG_PATCH):
            self.assertLess(
                names.index(earlier.name), names.index(SOURCE_PATCH.name)
            )
        # The trees these tests use were made with the same commands, at fuzz 0.
        self.assertTrue((trees().patched / runtime.HELPER_PATH).is_file())
        self.assertFalse((trees().before / runtime.HELPER_PATH).exists())

    def test_patch_changes_only_its_six_files_with_paths_under_backend(self):
        hunks = runtime.patch_hunks(SOURCE_PATCH.read_text(encoding="utf-8"))
        self.assertEqual({path for path, _ in hunks}, PATCHED_FILES)

    def test_the_stored_field_is_named_like_the_claim(self):
        with (
            runtime.Installation(trees().patched) as site,
            site.start(0) as service,
        ):
            models = service["models.auths"]
            self.assertEqual(service["utils.session_epoch"].SESSION_EPOCH_CLAIM, CLAIM)
            for model in (models.MfaChallenge, models.MfaResetTicket):
                self.assertIn(CLAIM, model.model_fields)
            self.assertNotIn(CLAIM, models.MfaData.model_fields)


class SessionEpochBehaviorTests(unittest.TestCase):
    def test_tokens_carry_the_epoch_and_any_other_value_is_refused(self):
        check_tokens(trees().patched)

    def test_restore_in_the_documented_order_refuses_earlier_sessions(self):
        check_restore(trees().patched)

    def test_api_keys_are_refused_on_every_transport_before_any_lookup(self):
        check_api_keys(trees().patched)

    def test_the_app_does_not_import_without_a_valid_epoch(self):
        check_import_needs_the_epoch(trees().patched)

    def test_serve_reads_the_epoch_before_the_key_file_and_the_listener(self):
        check_serve_reads_the_epoch_first(trees().patched)

    def test_second_factor_steps_are_accepted_only_at_their_epoch(self):
        check_steps_across_an_epoch_change(trees().patched)

    def test_reset_tickets_are_accepted_only_at_their_epoch(self):
        check_ticket_across_an_epoch_change(trees().patched)

    def test_a_step_with_any_other_stored_value_is_refused_and_the_row_loads(self):
        check_wrong_step_values(trees().patched)

    def test_a_ticket_with_any_other_stored_value_is_refused_and_the_row_loads(self):
        check_wrong_ticket_values(trees().patched)

    def test_the_reset_command_needs_the_epoch_and_stamps_its_ticket(self):
        check_reset_command(trees().patched)

    def test_sign_out_clears_cookies_and_revokes_only_at_the_tokens_epoch(self):
        check_sign_out(trees().patched)

    def test_agent_state_from_another_epoch_starts_anew_and_refuses_approvals(self):
        check_agent_session(trees().patched)

    def test_records_validate_with_and_without_the_new_key(self):
        check_record_compatibility(trees().patched, trees().before)


class SessionEpochRemovalTests(unittest.TestCase):
    def test_each_hunk_of_the_patch_has_a_check_that_needs_it(self):
        text = SOURCE_PATCH.read_text(encoding="utf-8")
        hunks = [
            (path, lines)
            for path, lines in runtime.patch_hunks(text)
            if path != runtime.HELPER_PATH
        ]
        claimed = set()
        for path, lines in hunks:
            needed = [
                (marker, checks)
                for marker_path, marker, checks in REMOVALS
                if marker_path == path and marker in lines
            ]
            self.assertTrue(
                needed, f"a hunk of {path} has no removal check:\n" + "\n".join(lines)
            )
            claimed.update(marker for marker, _ in needed)
            backend = trees().without(path, lines)
            for name in sorted({name for _, checks in needed for name in checks}):
                with self.subTest(path=path, hunk=needed[0][0], check=name):
                    self.assertIsNotNone(
                        failure(lambda: CHECKS[name](backend)),
                        "the check passes without this hunk",
                    )
        self.assertEqual(claimed, {marker for _, marker, _ in REMOVALS})


@unittest.skipUnless(
    SOURCE_ROOT, "OPEN_WEBUI_SOURCE_ROOT names no unpacked Open WebUI 0.14.3 source"
)
class SessionEpochSourceScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        root = Path(temporary.name)
        shutil.copytree(
            Path(SOURCE_ROOT) / "backend" / "open_webui",
            root / "backend" / "open_webui",
        )
        runtime.apply_before_0006(root)
        runtime.apply_0006(root)
        names = re.compile("|".join(SECRET_NAMES))
        cls.name_lines = collections.Counter()
        cls.compare_digest = collections.Counter()
        cls.random_tokens = collections.Counter()
        cls.signers, cls.verifiers = [], []
        cls.token_readers = set()
        package = root / "backend" / "open_webui"
        for path in sorted(package.rglob("*.py")):
            relative = path.relative_to(package).as_posix()
            source = path.read_text(encoding="utf-8")
            lines = sum(1 for line in source.splitlines() if names.search(line))
            if lines:
                cls.name_lines[relative] = lines
            tree = ast.parse(source)
            for outer in ast.walk(tree):
                if not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for inner in ast.walk(outer):
                    if (
                        isinstance(inner, ast.Call)
                        and getattr(inner.func, "id", None) == "decode_token"
                    ):
                        cls.token_readers.add((relative, outer.name))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                function = node.func
                name = getattr(function, "attr", None) or getattr(function, "id", None)
                if name == "compare_digest":
                    cls.compare_digest[relative] += 1
                elif name in {"token_bytes", "token_hex", "token_urlsafe"}:
                    cls.random_tokens[relative] += 1
                elif (
                    name in {"encode", "decode"}
                    and isinstance(function, ast.Attribute)
                    and isinstance(function.value, ast.Name)
                    and function.value.id == "jwt"
                    and any(
                        isinstance(argument, ast.Name)
                        and argument.id == "SESSION_SECRET"
                        for argument in node.args
                    )
                ):
                    (cls.signers if name == "encode" else cls.verifiers).append(
                        relative
                    )

    def test_every_line_that_names_the_service_secret_is_listed(self):
        self.assertEqual(dict(self.name_lines), SECRET_NAME_LINES)

    def test_every_constant_time_comparison_is_listed(self):
        self.assertEqual(dict(self.compare_digest), COMPARE_DIGEST_CALLS)

    def test_every_random_token_is_listed(self):
        self.assertEqual(dict(self.random_tokens), RANDOM_TOKEN_CALLS)

    def test_the_restated_page_acceptor_calls_decode_token(self):
        self.assertLessEqual(RESTATED_TOKEN_READERS, self.token_readers)

    def test_session_tokens_are_signed_in_two_places_and_verified_in_one(self):
        self.assertEqual(sorted(self.signers), SESSION_SECRET_SIGNERS)
        self.assertEqual(self.verifiers, SESSION_SECRET_VERIFIERS)


if __name__ == "__main__":
    unittest.main()
