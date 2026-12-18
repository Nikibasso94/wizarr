"""Tests for the account check: were the accounts of invitations created?"""

from unittest.mock import patch

import pytest

from app.extensions import db
from app.models import AccountCheck, Invitation, MediaServer, User, invitation_servers
from app.services import account_check
from app.services.invitation_manager import InvitationManager

HX = {"HX-Request": "true"}


class FakeClient:
    """A media client whose user sync keeps only the given remote accounts."""

    def __init__(self, server_id, remote_usernames=(), *, fail=False):
        self.server_id = server_id
        self.remote = set(remote_usernames)
        self.fail = fail
        self.remote_errors = 0

    def list_users(self):
        if self.fail:
            self.remote_errors += 1
            return []
        for user in User.query.filter_by(server_id=self.server_id).all():
            if user.username not in self.remote:
                db.session.delete(user)
        known = {u.username for u in User.query.filter_by(server_id=self.server_id)}
        for name in self.remote - known:
            db.session.add(
                User(
                    token=f"remote-{name}",
                    username=name,
                    email="empty",
                    code="empty",
                    server_id=self.server_id,
                )
            )
        db.session.commit()
        return User.query.filter_by(server_id=self.server_id).all()


@pytest.fixture(autouse=True)
def _cleanup(session):
    yield
    AccountCheck.query.delete()
    session.commit()


@pytest.fixture(autouse=True)
def _run_checks_inline(app):
    """Run the post-join check at once, in the test thread."""
    with (
        patch.object(account_check, "JOIN_CHECK_DELAY", 0),
        patch.object(
            account_check, "_start_background", side_effect=lambda f, *a: f(*a)
        ),
    ):
        yield


def _server(session, name="Check Jellyfin"):
    server = MediaServer(
        name=name, server_type="jellyfin", url="http://jf", api_key="k", verified=True
    )
    session.add(server)
    session.commit()
    return server


def _invite(session, server, code="CHK1", *, used=False):
    invitation = Invitation(code=code, unlimited=False, used=used)
    invitation.servers.append(server)
    session.add(invitation)
    session.commit()
    if used:
        session.execute(
            invitation_servers.update()
            .where(invitation_servers.c.invite_id == invitation.id)
            .values(used=True)
        )
        session.commit()
    return invitation


def _user(session, server, username, code="CHK1", email=None):
    user = User(
        token=f"tok-{username}",
        username=username,
        email=email or f"{username}@example.com",
        code=code,
        server_id=server.id,
    )
    session.add(user)
    session.commit()
    return user


def _fake(client):
    return patch(
        "app.services.media.service.get_client_for_media_server",
        return_value=client,
    )


def _rows():
    return AccountCheck.query.order_by(AccountCheck.id).all()


# ─── join recording ──────────────────────────────────────────────────────────


def test_failed_join_is_recorded_with_its_error(app, session):
    server = _server(session)
    _invite(session, server)
    client = FakeClient(server.id)
    client.join = lambda **_kw: (False, "Username already taken")

    with (
        app.test_request_context(),
        patch(
            "app.services.invitation_manager.get_client_for_media_server",
            return_value=client,
        ),
    ):
        ok, _code, errors = InvitationManager.process_invitation(
            "CHK1", "frank", "pw123456", "pw123456", "frank@example.com"
        )

    assert not ok
    [row] = _rows()
    assert row.status == account_check.JOIN_FAILED
    assert row.source == "join"
    assert row.username == "frank"
    assert row.server_name == "Check Jellyfin"
    assert row.detail == "Username already taken"


def test_join_that_raises_is_recorded(app, session):
    server = _server(session)
    _invite(session, server)

    def _boom(**_kw):
        raise ConnectionError("server unreachable")

    client = FakeClient(server.id)
    client.join = _boom
    with (
        app.test_request_context(),
        patch(
            "app.services.invitation_manager.get_client_for_media_server",
            return_value=client,
        ),
    ):
        InvitationManager.process_invitation(
            "CHK1", "gina", "pw123456", "pw123456", "gina@example.com"
        )

    [row] = _rows()
    assert row.status == account_check.JOIN_FAILED
    assert "server unreachable" in row.detail


def test_successful_join_is_confirmed_on_the_server(app, session):
    server = _server(session)
    _invite(session, server)
    _user(session, server, "hana")

    with app.test_request_context(), _fake(FakeClient(server.id, ["hana"])):
        account_check.after_join(
            "CHK1", server, username="hana", email="hana@example.com"
        )

    [row] = _rows()
    assert row.status == account_check.OK
    assert row.detail is None


def test_join_without_account_on_server_is_flagged(app, session):
    server = _server(session)
    _invite(session, server)
    _user(session, server, "ivan")

    with app.test_request_context(), _fake(FakeClient(server.id, [])):
        account_check.after_join("CHK1", server, username="ivan")

    [row] = _rows()
    assert row.status == account_check.MISSING_ON_SERVER
    assert "ivan" in row.detail


def test_join_on_server_but_not_in_wizarr_is_flagged(app, session):
    server = _server(session)
    _invite(session, server)

    with app.test_request_context(), _fake(FakeClient(server.id, ["jo"])):
        account_check.after_join("CHK1", server, username="jo")

    [row] = _rows()
    assert row.status == account_check.MISSING_IN_WIZARR


def test_unreachable_server_gives_check_failed(app, session):
    server = _server(session)
    _invite(session, server)
    _user(session, server, "kim")

    with app.test_request_context(), _fake(FakeClient(server.id, fail=True)):
        account_check.after_join("CHK1", server, username="kim")

    [row] = _rows()
    assert row.status == account_check.CHECK_FAILED
    # A failed check must not delete the account in Wizarr.
    assert User.query.filter_by(username="kim").count() == 1


# ─── manual check ────────────────────────────────────────────────────────────


def test_manual_check_reports_each_invited_account(app, session):
    server = _server(session)
    _invite(session, server, "CHK1")
    _invite(session, server, "CHK2")
    _user(session, server, "lena", code="CHK1")
    _user(session, server, "milo", code="CHK2")
    # Synced from the server, not from an invitation: not checked.
    _user(session, server, "synced", code="empty")

    with app.test_request_context(), _fake(FakeClient(server.id, ["lena", "synced"])):
        counts = account_check.run_manual_check()

    assert counts == {account_check.OK: 1, account_check.MISSING_ON_SERVER: 1}
    by_name = {row.username: row for row in _rows()}
    assert set(by_name) == {"lena", "milo"}
    assert by_name["lena"].status == account_check.OK
    assert by_name["milo"].status == account_check.MISSING_ON_SERVER
    assert all(row.source == "manual" for row in by_name.values())


def test_manual_check_flags_used_invite_without_account(app, session):
    server = _server(session)
    _invite(session, server, "CHK3", used=True)

    with app.test_request_context(), _fake(FakeClient(server.id, [])):
        counts = account_check.run_manual_check()

    assert counts == {account_check.MISSING_ON_SERVER: 1}
    [row] = _rows()
    assert row.invite_code == "CHK3"
    assert "marked as used" in row.detail


# ─── admin page ──────────────────────────────────────────────────────────────


def test_account_check_page_and_run(admin_client, session):
    server = _server(session)
    _invite(session, server)
    _user(session, server, "nora")

    page = admin_client.get("/settings/account-check", headers=HX)
    assert page.status_code == 200
    assert "Check now" in page.get_data(as_text=True)

    with _fake(FakeClient(server.id, [])):
        resp = admin_client.post("/settings/account-check/run", headers=HX)

    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Check finished" in html
    assert "nora" in html
    assert "Missing on server" in html


def test_problems_filter_hides_ok_rows(admin_client, session):
    session.add_all(
        [
            AccountCheck(source="join", status="ok", username="okuser"),
            AccountCheck(source="join", status="join_failed", username="baduser"),
        ]
    )
    session.commit()

    resp = admin_client.get("/settings/account-check/table?status=problems", headers=HX)

    html = resp.get_data(as_text=True)
    assert "baduser" in html
    assert "okuser" not in html
