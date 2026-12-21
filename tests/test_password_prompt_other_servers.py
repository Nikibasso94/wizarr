"""After the Plex step, /j/<code>/password creates the accounts on the other
servers. Kavita, Komga, Navidrome, ... were skipped without any error, so an
invitee of Plex + Jellyfin + Kavita got no Kavita account and nobody knew.
"""

from unittest.mock import patch

import pytest

from app.extensions import db
from app.models import AccountCheck, Invitation, MediaServer, User
from app.services import account_check
from app.services.invites import is_invite_valid


class _KavitaFake:
    def __init__(self, server_id, *, refuse=None):
        self.server_id = server_id
        self.refuse = refuse
        self.calls = []

    def join(self, *, username, password, confirm, email, code):
        self.calls.append((username, email, code))
        ok, msg = is_invite_valid(code)
        if not ok:
            return False, msg
        if self.refuse:
            return False, self.refuse
        db.session.add(
            User(
                token="kav-1",
                username=username,
                email=email,
                code=code,
                server_id=self.server_id,
            )
        )
        db.session.commit()
        return True, ""


@pytest.fixture(autouse=True)
def _cleanup(session):
    yield
    AccountCheck.query.delete()
    session.commit()


@pytest.fixture(autouse=True)
def _no_background_check():
    with patch.object(account_check, "_start_background"):
        yield


def _setup(session):
    plex = MediaServer(name="Plex", server_type="plex", url="http://p", api_key="k")
    kavita = MediaServer(
        name="Kavita", server_type="kavita", url="http://k", api_key="k"
    )
    invitation = Invitation(code="PLXKAV1", unlimited=False)
    invitation.servers.extend([plex, kavita])
    session.add_all([plex, kavita, invitation])
    session.commit()
    session.add(
        User(
            token="plex-1",
            username="paola",
            email="paola@example.com",
            code="PLXKAV1",
            server_id=plex.id,
        )
    )
    # The Plex step marked the invite as used.
    invitation.used = True
    session.commit()
    return kavita


def _post(client, fake):
    with client.session_transaction() as sess:
        sess["invite_code"] = "PLXKAV1"
    with patch(
        "app.services.media.service.get_client_for_media_server", return_value=fake
    ):
        return client.post(
            "/j/PLXKAV1/password",
            data={"password": "Password123", "confirm": "Password123"},
        )


def test_kavita_account_is_created_after_plex(client, session):
    kavita = _setup(session)
    fake = _KavitaFake(kavita.id)

    resp = _post(client, fake)

    assert resp.status_code == 302
    assert fake.calls == [("paola", "paola@example.com", "PLXKAV1")]
    assert User.query.filter_by(server_id=kavita.id, code="PLXKAV1").count() == 1
    row = AccountCheck.query.one()
    assert (row.server_name, row.status) == ("Kavita", account_check.PENDING)


def test_kavita_failure_is_recorded(client, session):
    kavita = _setup(session)

    _post(client, _KavitaFake(kavita.id, refuse="Kavita refused: Email taken"))

    row = AccountCheck.query.one()
    assert row.status == account_check.JOIN_FAILED
    assert row.detail == "Kavita refused: Email taken"


def test_manual_check_finds_server_that_never_got_the_account(app, session):
    kavita = _setup(session)

    def _client_for(server):
        class _C:
            remote_errors = 0

            def list_users(self):
                return []

        return _C()

    with (
        app.test_request_context(),
        patch(
            "app.services.media.service.get_client_for_media_server",
            side_effect=_client_for,
        ),
    ):
        account_check.run_manual_check()

    row = AccountCheck.query.filter_by(server_id=kavita.id).one()
    assert row.status == account_check.MISSING_ON_SERVER
    assert row.username == "paola"
    assert "no account was ever created" in row.detail
