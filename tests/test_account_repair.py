"""Tests for fixing Account Check problems: forced creation and linking."""

import datetime
from unittest.mock import patch

import pytest

from app.extensions import db
from app.models import AccountCheck, Invitation, MediaServer, User
from app.services import account_check
from app.services.account_repair import force_create, link_to_invite
from app.services.email import EmailSendError
from app.services.invites import forced_invite, is_invite_valid

HX = {"HX-Request": "true"}
BASE = "https://wizarr.example.com"


class _JoinClient:
    """Creates the Wizarr row like a real join, and checks the invite."""

    def __init__(self, server_id, *, refuse=None):
        self.server_id = server_id
        self.refuse = refuse
        self.calls = []

    def join(self, *, username, password, confirm, email, code):
        self.calls.append((username, password, email, code))
        ok, msg = is_invite_valid(code)
        if not ok:
            return False, msg
        if self.refuse:
            return False, self.refuse
        db.session.add(
            User(
                token=f"srv-{username}",
                username=username,
                email=email,
                code=code,
                server_id=self.server_id,
            )
        )
        db.session.commit()
        return True, ""


class _ResettableClient(_JoinClient):
    def reset_password(self, user_identifier, new_password):  # pragma: no cover
        return True


@pytest.fixture(autouse=True)
def _cleanup(session):
    yield
    AccountCheck.query.delete()
    session.commit()


@pytest.fixture(autouse=True)
def _no_background_check():
    with patch.object(account_check, "_start_background"):
        yield


def _setup(session, server_type="jellyfin", *, used=True, code="FIX123"):
    server = MediaServer(
        name="Fix Server", server_type=server_type, url="http://srv", api_key="k"
    )
    invitation = Invitation(
        code=code,
        used=used,
        unlimited=False,
        expires=datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC),  # long expired
        duration="30",
    )
    invitation.servers.append(server)
    session.add_all([server, invitation])
    session.commit()
    check = AccountCheck(
        source="join",
        status=account_check.JOIN_FAILED,
        invite_code=code,
        server_id=server.id,
        server_name=server.name,
        username="olga",
        email="olga@example.com",
        detail="Server timeout",
    )
    session.add(check)
    session.commit()
    return server, invitation, check


def _client(client):
    return patch(
        "app.services.media.service.get_client_for_media_server", return_value=client
    )


def test_forced_invite_makes_used_invite_valid(session):
    _setup(session)
    assert not is_invite_valid("FIX123")[0]
    with forced_invite("fix123"):
        assert is_invite_valid("FIX123") == (True, "okay")
    assert not is_invite_valid("FIX123")[0]


def test_force_create_on_jellyfin_emails_a_password_link(app, session):
    server, invitation, check = _setup(session)
    client = _ResettableClient(server.id)

    with (
        app.test_request_context(),
        _client(client),
        patch("app.services.email.send_email") as send,
    ):
        result = force_create(
            check, username="olga", email="olga@example.com", base_url=BASE
        )

    assert result.ok, result.message
    assert result.email_sent
    assert result.handover.startswith(f"{BASE}/reset/")
    user = User.query.filter_by(username="olga", server_id=server.id).one()
    assert user.code == "FIX123"
    # The email has the password link and the guide link, not the password.
    to_email, _subject, _html, text = send.call_args.args
    assert to_email == "olga@example.com"
    assert result.handover in text
    assert f"{BASE}/wizard/guide/" in text
    password = client.calls[0][1]
    assert password not in text
    forced = AccountCheck.query.filter_by(source="forced").one()
    assert forced.status == account_check.PENDING


def test_force_create_without_reset_support_emails_the_password(app, session):
    server, _invitation, check = _setup(session, server_type="navidrome")
    client = _JoinClient(server.id)

    with (
        app.test_request_context(),
        _client(client),
        patch("app.services.email.send_email") as send,
    ):
        result = force_create(
            check, username="olga", email="olga@example.com", base_url=BASE
        )

    assert result.ok
    password = client.calls[0][1]
    assert len(password) == 16
    assert password in send.call_args.args[3]
    assert password in result.handover


def test_refused_creation_is_reported_and_recorded(app, session):
    server, _invitation, check = _setup(session)

    with app.test_request_context(), _client(_JoinClient(server.id, refuse="Taken")):
        result = force_create(
            check, username="olga", email="olga@example.com", base_url=BASE
        )

    assert not result.ok
    assert "Taken" in result.message
    assert AccountCheck.query.filter_by(status="join_failed").count() == 2


def test_email_failure_still_shows_the_handover(app, session):
    server, _invitation, check = _setup(session)

    with (
        app.test_request_context(),
        _client(_ResettableClient(server.id)),
        patch("app.services.email.send_email", side_effect=EmailSendError("no SMTP")),
    ):
        result = force_create(
            check, username="olga", email="olga@example.com", base_url=BASE
        )

    assert result.ok
    assert not result.email_sent
    assert "no SMTP" in result.message
    assert result.handover


def test_plex_resends_the_share_invite(app, session):
    server, _invitation, check = _setup(session, server_type="plex")

    with (
        app.test_request_context(),
        patch("app.services.media.plex._invite_user") as invite,
    ):
        result = force_create(check, username="", email="olga@plex.tv", base_url=BASE)

    assert result.ok
    invite.assert_called_once_with("olga@plex.tv", "FIX123", 0, server)
    assert AccountCheck.query.filter_by(source="forced").one().status == "pending"


def test_link_to_invite_connects_a_synced_account(app, session):
    server, _invitation, check = _setup(session)
    check.status = account_check.MISSING_IN_WIZARR
    session.add(
        User(
            token="srv-olga",
            username="Olga",
            email="empty",
            code="empty",
            server_id=server.id,
        )
    )
    session.commit()

    with app.test_request_context():
        result = link_to_invite(check)

    assert result.ok
    user = User.query.filter_by(token="srv-olga").one()
    assert user.code == "FIX123"
    assert user.email == "olga@example.com"
    assert user.expires is not None


def test_create_route_returns_the_result(admin_client, session):
    server, _invitation, check = _setup(session)

    with (
        _client(_ResettableClient(server.id)),
        patch("app.services.email.send_email"),
    ):
        resp = admin_client.post(
            f"/settings/account-check/{check.id}/create",
            data={"username": "olga", "email": "olga@example.com"},
            headers={**HX, "HX-Current-URL": f"{BASE}/settings"},
        )

    assert resp.status_code == 200
    assert "Account created and emailed" in resp.get_data(as_text=True)


def test_table_offers_the_fix_buttons(admin_client, session):
    _server, _invitation, check = _setup(session)

    html = admin_client.get("/settings/account-check/table", headers=HX).get_data(
        as_text=True
    )

    assert f"/settings/account-check/{check.id}/create" in html
    assert "Create account" in html
