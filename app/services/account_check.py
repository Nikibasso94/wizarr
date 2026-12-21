"""Check that the accounts invitations should create really exist.

When someone accepts an invitation, Wizarr creates an account on each media
server of the invite. Before this module, a failure there was only shown to
the invitee, and nothing told the admin. Now:

* each join attempt writes an AccountCheck row (``record_join_failure`` or
  ``after_join``). After a successful join, a background check syncs the
  users of the server and confirms that the account is there;
* the Account Check page runs ``run_manual_check``: it syncs every server
  once and checks every account that came from an invitation.

The rows keep the error text, so a problem can be analyzed afterwards.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from flask import current_app
from sqlalchemy import and_, func, or_

from app.extensions import db
from app.models import AccountCheck, Invitation, MediaServer, User, invitation_servers

logger = logging.getLogger(__name__)

# Status values of AccountCheck.status
OK = "ok"
PENDING = "pending"  # join done, the server check is still running
JOIN_FAILED = "join_failed"  # the media server refused or the call failed
MISSING_ON_SERVER = "missing_on_server"  # no such account on the server
MISSING_IN_WIZARR = "missing_in_wizarr"  # on the server, not linked to the invite
CHECK_FAILED = "check_failed"  # the server could not be asked

PROBLEM_STATUSES = (JOIN_FAILED, MISSING_ON_SERVER, MISSING_IN_WIZARR, CHECK_FAILED)

# Seconds to wait after a join before the server check. Plex accepts the
# share in a background thread after the join; before that the new user is
# not in the server's user list yet.
JOIN_CHECK_DELAY = 60

# Synced users get this code: they did not come from an invitation.
_NO_INVITE_CODES = ("", "empty", "None")


@dataclass(frozen=True)
class _Target:
    """One account to check, as plain values (rows can vanish in the sync)."""

    code: str
    username: str
    email: str
    token: str | None  # the media server's id of the account, if known
    linked_in_wizarr: bool
    # The invite was used on another server, but nothing shows it ever
    # reached this one (e.g. a step of the invite flow skipped the server).
    never_created: bool = False


# ─── recording join attempts ────────────────────────────────────────────────


def _clean(value: str | None) -> str:
    value = (value or "").strip()
    return "" if value in _NO_INVITE_CODES else value


def _add_row(**fields) -> AccountCheck | None:
    """Write one AccountCheck row. Never raise: a join must not fail here."""
    try:
        row = AccountCheck(**fields)
        db.session.add(row)
        db.session.commit()
        return row
    except Exception:
        logger.exception("Could not record an account check")
        db.session.rollback()
        return None


def record_join_failure(
    code: str,
    server: MediaServer | None,
    *,
    username: str = "",
    email: str = "",
    error: str = "",
) -> None:
    """Record that creating the account on *server* failed."""
    logger.warning(
        "Invite %s: account creation failed on %s for %r: %s",
        code,
        server.name if server else "?",
        username or email,
        error,
    )
    _add_row(
        source="join",
        status=JOIN_FAILED,
        invite_code=code,
        server_id=server.id if server else None,
        server_name=server.name if server else None,
        username=username or None,
        email=email or None,
        detail=error or None,
    )


def after_join(
    code: str,
    server: MediaServer,
    *,
    username: str = "",
    email: str = "",
    source: str = "join",
) -> None:
    """Record a successful join, then confirm the account in the background.

    *source* is "join" for an invitee, "forced" for an admin's forced creation.
    """
    row = _add_row(
        source=source,
        status=PENDING,
        invite_code=code,
        server_id=server.id,
        server_name=server.name,
        username=username or None,
        email=email or None,
    )
    if row is None:
        return
    try:
        app = current_app._get_current_object()  # type: ignore[attr-defined]
        _start_background(_verify_join_row, app, row.id)
    except Exception:
        logger.exception("Could not start the account check of invite %s", code)


def _start_background(func, *args) -> None:
    """Run *func* in a daemon thread, off the invitee's request. Tests patch it."""
    threading.Thread(target=func, args=args, daemon=True).start()


def _verify_join_row(app, row_id: int) -> None:
    time.sleep(JOIN_CHECK_DELAY)
    with app.app_context():
        try:
            row = db.session.get(AccountCheck, row_id)
            if row is None:
                return
            server = (
                db.session.get(MediaServer, row.server_id) if row.server_id else None
            )
            if server is None:
                row.status = CHECK_FAILED
                row.detail = "The media server no longer exists."
                db.session.commit()
                return
            target = _target_for(
                row.invite_code or "", server.id, row.username or "", row.email or ""
            )
            status, detail = _check_server(server, [target])[0]
            row = db.session.get(AccountCheck, row_id)
            if row is not None:
                row.status = status
                row.detail = detail
                db.session.commit()
        except Exception as exc:
            logger.exception("Account check %s failed", row_id)
            db.session.rollback()
            row = db.session.get(AccountCheck, row_id)
            if row is not None:
                row.status = CHECK_FAILED
                row.detail = str(exc)
                db.session.commit()


# ─── checking accounts against the media server ─────────────────────────────


def _match(server_id: int, username: str, email: str, token: str | None):
    """Filter for a user of *server_id* with this token, username or email."""
    matches = []
    if token:
        matches.append(User.token == token)
    if username:
        matches.append(func.lower(User.username) == username.lower())
    if email:
        matches.append(func.lower(User.email) == email.lower())
    if not matches:
        return None
    return and_(User.server_id == server_id, or_(*matches))


def _target_for(code: str, server_id: int, username: str, email: str) -> _Target:
    """Describe the account a join with these values should have made."""
    user = None
    condition = _match(server_id, username, email, None)
    if condition is not None and code:
        user = (
            User.query.filter(condition, User.code == code)
            .order_by(User.id.desc())
            .first()
        )
    return _Target(
        code=code,
        username=username,
        email=email,
        token=user.token if user else None,
        linked_in_wizarr=user is not None,
    )


def _sync_server(server: MediaServer) -> str | None:
    """Read the users of *server* into the database. Return an error or None.

    This is the same sync the Users page runs, under the same lock.
    """
    from app.services.media.service import (
        _record_user_sync,
        _user_sync_fingerprint,
        _user_sync_lock,
        get_client_for_media_server,
    )

    # Read these before the sync. The sync commits, and that expires the row.
    server_id = server.id
    fingerprint = _user_sync_fingerprint(server)
    with _user_sync_lock(server_id):
        try:
            client = get_client_for_media_server(server)
            client.list_users()
        except Exception as exc:
            db.session.rollback()
            return f"Could not read the users of the server: {exc}"
        if getattr(client, "remote_errors", 0):
            return (
                "The server did not answer or returned an error while listing "
                "users. See the Wizarr log for the details."
            )
        _record_user_sync(server_id, fingerprint)
    return None


def _check_server(
    server: MediaServer, targets: list[_Target]
) -> list[tuple[str, str | None]]:
    """Return (status, detail) for each target, after one sync of *server*."""
    server_id = server.id
    error = _sync_server(server)
    if error:
        return [(CHECK_FAILED, error)] * len(targets)

    results = []
    for target in targets:
        condition = _match(server_id, target.username, target.email, target.token)
        on_server = condition is not None and User.query.filter(condition).first()
        if not on_server:
            who = target.username or target.email or "?"
            detail = f"No account '{who}' on the media server."
            if target.linked_in_wizarr:
                detail += (
                    " Wizarr had the account, so it was deleted on the server"
                    " or never really created there."
                )
            results.append((MISSING_ON_SERVER, detail))
        elif not target.linked_in_wizarr:
            results.append(
                (
                    MISSING_IN_WIZARR,
                    "The account exists on the media server, but Wizarr has no "
                    "account linked to this invitation. The guide link, expiry "
                    "and reminders do not work for it.",
                )
            )
        else:
            results.append((OK, None))
    return results


def _manual_targets() -> dict[int, list[_Target]]:
    """Every account that should exist because of an invitation, by server."""
    targets: dict[int, list[_Target]] = {}
    seen: set[tuple[int, str]] = set()

    invite_codes = {code for (code,) in db.session.query(Invitation.code).all()}

    # 1. Accounts Wizarr has, that came from an invitation.
    for user in User.query.filter(User.server_id.isnot(None)).all():
        code = _clean(user.code)
        if not code or code not in invite_codes:
            continue
        seen.add((user.server_id, code))
        targets.setdefault(user.server_id, []).append(
            _Target(
                code=code,
                username=_clean(user.username),
                email=_clean(user.email),
                token=user.token,
                linked_in_wizarr=True,
            )
        )

    # 2. Invites used on a server, without any account for that server.
    used = db.session.query(
        invitation_servers.c.invite_id, invitation_servers.c.server_id
    ).filter(invitation_servers.c.used.is_(True))
    for invite_id, server_id in used.all():
        invitation = db.session.get(Invitation, invite_id)
        if invitation is None or (server_id, invitation.code) in seen:
            continue
        seen.add((server_id, invitation.code))
        used_by = invitation.used_by
        targets.setdefault(server_id, []).append(
            _Target(
                code=invitation.code,
                username=_clean(used_by.username) if used_by else "",
                email=_clean(used_by.email) if used_by else "",
                token=None,
                linked_in_wizarr=False,
            )
        )

    # 3. Invites used on some server, with another of their servers that has
    #    neither an account nor a "used" mark: the account was never made.
    for invitation in Invitation.query.all():
        someone = invitation.used_by or (
            User.query.filter(func.lower(User.code) == invitation.code.lower())
            .order_by(User.id)
            .first()
        )
        if someone is None:
            continue
        for server in invitation.servers:
            if (server.id, invitation.code) in seen:
                continue
            seen.add((server.id, invitation.code))
            targets.setdefault(server.id, []).append(
                _Target(
                    code=invitation.code,
                    username=_clean(someone.username),
                    email=_clean(someone.email),
                    token=None,
                    linked_in_wizarr=False,
                    never_created=True,
                )
            )
    return targets


def run_manual_check() -> dict[str, int]:
    """Check every invited account on every server. Return counts by status."""
    counts: dict[str, int] = {}
    for server_id, targets in _manual_targets().items():
        server = db.session.get(MediaServer, server_id)
        if server is None:
            continue
        server_name = server.name
        results = _check_server(server, targets)
        for target, (status, detail) in zip(targets, results, strict=True):
            if status == MISSING_ON_SERVER and target.never_created:
                detail = (
                    "The invitation was used, but no account was ever created "
                    "on this server, and no error was recorded."
                )
            elif status == MISSING_ON_SERVER and not (target.username or target.email):
                detail = (
                    "The invitation is marked as used on this server, but "
                    "Wizarr has no account for it and no name to look for."
                )
            db.session.add(
                AccountCheck(
                    source="manual",
                    status=status,
                    invite_code=target.code,
                    server_id=server_id,
                    server_name=server_name,
                    username=target.username or None,
                    email=target.email or None,
                    detail=detail,
                )
            )
            counts[status] = counts.get(status, 0) + 1
        db.session.commit()
    return counts
