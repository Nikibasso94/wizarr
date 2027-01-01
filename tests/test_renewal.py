"""Renewing an expired (disabled) account enables it again.

Before, moving the expiry of a disabled account into the future left it
disabled, and the admin had no button to enable it.
"""

import datetime
from unittest.mock import patch

from app.extensions import db
from app.models import ExpiredUser, Invitation, Library, MediaServer, User
from app.services.media.kavita import KavitaClient
from app.services.media.komga import KomgaClient
from app.services.renewal import enable_account

HX = {"HX-Request": "true"}
PAST = datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)


def _disabled_user(session, server_type="jellyfin", *, expires=PAST):
    server = MediaServer(
        name=f"Srv {server_type}", server_type=server_type, url="http://s", api_key="k"
    )
    session.add(server)
    session.commit()
    user = User(
        token="remote-1",
        username="rita",
        email="rita@example.com",
        code="RENEW1",
        server_id=server.id,
        expires=expires,
        is_disabled=True,
    )
    session.add(user)
    session.commit()
    session.add(
        ExpiredUser(
            original_user_id=user.id,
            username="rita",
            server_id=server.id,
            expired_at=PAST,
            deleted_at=PAST,
        )
    )
    session.commit()
    return user


def _enable_ok(ok=True):
    def fake(db_id, **_kw):
        if ok:
            db.session.get(User, db_id).is_disabled = False
            db.session.commit()
        return ok

    return patch("app.services.media.service.enable_user", side_effect=fake)


def test_future_expiry_enables_the_account(admin_client, session):
    user = _disabled_user(session)

    with _enable_ok() as enable:
        resp = admin_client.post(
            f"/user/{user.id}", data={"expires": "2099-01-01T00:00"}, headers=HX
        )

    enable.assert_called_once_with(user.id)
    assert "closeModal" in resp.headers["HX-Trigger"]
    assert not db.session.get(User, user.id).is_disabled
    # No longer listed as an expired user.
    assert ExpiredUser.query.count() == 0


def test_past_expiry_does_not_enable(admin_client, session):
    user = _disabled_user(session)

    with _enable_ok() as enable:
        admin_client.post(
            f"/user/{user.id}", data={"expires": "2021-01-01T00:00"}, headers=HX
        )

    enable.assert_not_called()


def test_failed_enable_keeps_modal_open_with_the_reason(admin_client, session):
    user = _disabled_user(session)

    with _enable_ok(False):
        resp = admin_client.post(
            f"/user/{user.id}", data={"expires": "2099-01-01T00:00"}, headers=HX
        )

    assert resp.headers["HX-Retarget"] == "#user-renew-error"
    assert "did not enable" in resp.get_data(as_text=True)
    # The new expiry is kept.
    assert db.session.get(User, user.id).expires.year == 2099


def test_enable_button_refuses_while_expiry_is_past(app, session):
    user = _disabled_user(session)

    with app.test_request_context(), _enable_ok() as enable:
        result = enable_account(user)

    assert not result.ok
    assert "Move the expiry first" in result.message
    enable.assert_not_called()


def test_enable_route_enables_current_account(admin_client, session):
    user = _disabled_user(session, expires=None)

    with _enable_ok():
        resp = admin_client.post(f"/users/{user.id}/enable", headers=HX)

    assert resp.headers["HX-Trigger"] == "refreshUserTable"
    assert not db.session.get(User, user.id).is_disabled


def test_card_shows_enable_button(admin_client, session):
    user = _disabled_user(session)

    html = admin_client.get("/users/table", headers=HX).get_data(as_text=True)

    assert f"/users/{user.id}/enable" in html


# ─── Kavita / Komga give the invitation's libraries back ───────────────────


def _with_invite_libraries(session, user, external_ids):
    libraries = [
        Library(name=f"L{i}", external_id=i, server_id=user.server_id)
        for i in external_ids
    ]
    session.add_all(libraries)
    session.add(Invitation(code="RENEW1", libraries=libraries))
    session.commit()


def test_kavita_enable_restores_invitation_libraries(app, session):
    user = _disabled_user(session, "kavita")
    _with_invite_libraries(session, user, ["3", "8"])
    client = KavitaClient.__new__(KavitaClient)
    client.server_id = user.server_id

    with (
        app.app_context(),
        patch.object(client, "_set_user_libraries", return_value=True) as setter,
    ):
        assert client.enable_user("remote-1")

    setter.assert_called_once_with("remote-1", [3, 8])


def test_komga_enable_and_disable_use_the_v2_field(app, session):
    user = _disabled_user(session, "komga")
    _with_invite_libraries(session, user, ["abc"])
    client = KomgaClient.__new__(KomgaClient)
    client.server_id = user.server_id
    sent = []

    class _Resp:
        status_code = 204

    def patch_call(path, json=None, **_kw):
        sent.append((path, json))
        return _Resp()

    client.patch = patch_call
    with app.app_context():
        assert client.enable_user("remote-1")
        assert client.disable_user("remote-1")

    assert sent == [
        (
            "/api/v2/users/remote-1",
            {"sharedLibraries": {"all": False, "libraryIds": ["abc"]}},
        ),
        (
            "/api/v2/users/remote-1",
            {"sharedLibraries": {"all": False, "libraryIds": []}},
        ),
    ]
