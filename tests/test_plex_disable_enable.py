"""Plex disable stops sharing the libraries; enable shares them again."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from plexapi.exceptions import NotFound

from app.extensions import db
from app.models import Invitation, MediaServer, User
from app.services import expiry
from app.services.media import plex as plex_module
from app.services.media.plex import PlexClient

MACHINE_ID = "machine-1"


def _client(users=(), server_id=None):
    client = PlexClient.__new__(PlexClient)
    client.token = None
    client.server_id = server_id
    client._server = SimpleNamespace(machineIdentifier=MACHINE_ID)
    admin = Mock(FRIENDSERVERS=plex_module.MyPlexAccount.FRIENDSERVERS)
    admin.users.return_value = list(users)
    admin.username = "admin"
    client._admin = admin
    return client, admin


def _plex_user(shares):
    return SimpleNamespace(
        id=7,
        email="sam@example.com",
        username="sam",
        title="sam",
        home=True,
        servers=[SimpleNamespace(machineIdentifier=m, id=i) for m, i in shares],
    )


def test_plex_can_be_disabled():
    assert expiry.get_server_disable_capabilities()["plex"] is True


def test_disable_removes_only_this_servers_share():
    client, admin = _client([_plex_user([(MACHINE_ID, 11), ("other", 12)])])

    assert client.disable_user("sam@example.com") is True

    admin.query.assert_called_once_with(
        f"https://plex.tv/api/servers/{MACHINE_ID}/shared_servers/11",
        admin._session.delete,
    )
    admin.removeHomeUser.assert_not_called()
    admin.removeFriend.assert_not_called()


def test_disable_of_user_without_share_is_fine():
    client, admin = _client([_plex_user([])])
    assert client.disable_user("sam@example.com") is True
    admin.query.assert_not_called()


def test_disable_treats_a_removed_share_as_done():
    client, admin = _client([_plex_user([(MACHINE_ID, 11)])])
    admin.query.side_effect = NotFound("gone")
    assert client.disable_user("sam@example.com") is True


def test_disable_fails_when_plex_fails():
    client, admin = _client([_plex_user([(MACHINE_ID, 11)])])
    admin.query.side_effect = RuntimeError("plex.tv down")
    assert client.disable_user("sam@example.com") is False


@pytest.fixture
def plex_user_row(session):
    server = MediaServer(
        name="Plex", server_type="plex", url="http://plex.local:32400", api_key="k"
    )
    session.add(server)
    session.commit()
    invitation = Invitation(code="PLEXRENEW1", plex_home=True, used=True)
    session.add(invitation)
    user = User(
        email="sam@example.com",
        username="sam",
        token="user-token",
        code="PLEXRENEW1",
        server_id=server.id,
        is_disabled=True,
    )
    session.add(user)
    session.commit()
    return user


def test_enable_shares_again_without_home_invite_and_accepts(
    plex_user_row, monkeypatch
):
    calls = {}

    def fake_invite(email, code, user_id, server, *, share_only=False):
        calls["invite"] = (email, code, user_id, server.id, share_only)

    accepted = Mock()
    monkeypatch.setattr(plex_module, "_invite_user", fake_invite)
    monkeypatch.setattr(
        plex_module, "MyPlexAccount", Mock(return_value=Mock(acceptInvite=accepted))
    )
    client, _admin = _client(server_id=plex_user_row.server_id)

    assert client.enable_user("sam@example.com") is True

    assert calls["invite"] == (
        "sam@example.com",
        "PLEXRENEW1",
        plex_user_row.id,
        plex_user_row.server_id,
        True,
    )
    plex_module.MyPlexAccount.assert_called_once_with(token="user-token")
    accepted.assert_called_once_with("admin")


def test_enable_ignores_a_missing_pending_invite(plex_user_row, monkeypatch):
    monkeypatch.setattr(plex_module, "_invite_user", Mock())
    monkeypatch.setattr(
        plex_module,
        "MyPlexAccount",
        Mock(
            return_value=Mock(acceptInvite=Mock(side_effect=ValueError("No pending")))
        ),
    )
    client, _admin = _client(server_id=plex_user_row.server_id)
    assert client.enable_user("sam@example.com") is True


def test_enable_fails_when_sharing_fails(plex_user_row, monkeypatch):
    monkeypatch.setattr(
        plex_module, "_invite_user", Mock(side_effect=RuntimeError("refused"))
    )
    client, _admin = _client(server_id=plex_user_row.server_id)
    assert client.enable_user("sam@example.com") is False


def test_enable_fails_without_invitation(plex_user_row):
    plex_user_row.code = "None"
    db.session.commit()
    client, _admin = _client(server_id=plex_user_row.server_id)
    assert client.enable_user("sam@example.com") is False


def test_share_only_invite_uses_friend_share_for_home_invitation(
    plex_user_row, monkeypatch
):
    fake = Mock()
    monkeypatch.setattr(plex_module, "get_client_for_media_server", lambda _s: fake)
    server = db.session.get(MediaServer, plex_user_row.server_id)

    plex_module._invite_user(
        "sam@example.com", "PLEXRENEW1", plex_user_row.id, server, share_only=True
    )

    fake.invite_friend.assert_called_once()
    fake.invite_home.assert_not_called()
