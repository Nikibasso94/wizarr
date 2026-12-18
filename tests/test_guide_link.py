"""Tests for guide links: emailing existing users a way back to the
wizard guides after their invitation session is gone.
"""

import time
from unittest.mock import patch

from itsdangerous import URLSafeTimedSerializer

from app.models import Invitation, MediaServer, User, WizardStep
from app.services import guide_link
from app.services.guide_link import load_guide_user, make_guide_token

HX = {"HX-Request": "true"}


def _setup(session, *, code="GUIDE1", username="erin", email="erin@example.com"):
    """A Jellyfin server, its invitation and the user who accepted it."""
    server = MediaServer(
        name="Guide Jellyfin",
        server_type="jellyfin",
        url="http://localhost:8096",
        api_key="k",
        verified=True,
    )
    invitation = Invitation(code=code, unlimited=True, used=True)
    invitation.servers.append(server)
    session.add_all([server, invitation])
    session.commit()
    session.add(
        WizardStep(
            server_type="jellyfin",
            category="post_invite",
            position=0,
            markdown="# Install the app",
        )
    )
    user = User(
        token=f"tok-{id(object())}",
        username=username,
        email=email,
        code=code,
        server_id=server.id,
    )
    session.add(user)
    session.commit()
    return user


# ─── tokens ──────────────────────────────────────────────────────────────────


def test_token_round_trip(app, session):
    user = _setup(session)
    with app.test_request_context():
        assert load_guide_user(make_guide_token(user)).id == user.id


def test_forged_token_is_rejected(app, session):
    user = _setup(session)
    with app.test_request_context():
        forged = URLSafeTimedSerializer("other-secret", salt="wizard-guide-link")
        assert load_guide_user(forged.dumps({"u": user.id})) is None
        assert load_guide_user("garbage") is None


def test_expired_token_is_rejected(app, session):
    user = _setup(session)
    with app.test_request_context():
        token = make_guide_token(user)
        later = time.time() + guide_link.GUIDE_LINK_MAX_AGE + 60
        with patch("itsdangerous.timed.time.time", return_value=later):
            assert load_guide_user(token) is None


def test_token_of_deleted_user_is_rejected(app, session):
    user = _setup(session)
    with app.test_request_context():
        token = make_guide_token(user)
    session.delete(user)
    session.commit()
    with app.test_request_context():
        assert load_guide_user(token) is None


# ─── /wizard/guide/<token> ───────────────────────────────────────────────────


def test_guide_link_opens_post_invite_guides(app, client, session):
    user = _setup(session)
    with app.test_request_context():
        token = make_guide_token(user)

    response = client.get(f"/wizard/guide/{token}", follow_redirects=True)

    assert response.status_code == 200
    assert "Install the app" in response.get_data(as_text=True)
    with client.session_transaction() as sess:
        assert sess["wizard_access"] == "GUIDE1"


def test_invalid_guide_link_shows_help_page(client, session):
    response = client.get("/wizard/guide/not-a-token", follow_redirects=False)

    assert response.status_code == 400
    assert "invalid or has expired" in response.get_data(as_text=True)
    with client.session_transaction() as sess:
        assert "wizard_access" not in sess


# ─── admin: "Send guides" ────────────────────────────────────────────────────


def test_send_guides_modal_is_prefilled(admin_client, session):
    user = _setup(session)

    resp = admin_client.get(
        f"/users/email-modal?uids={user.id}&preset=guide", headers=HX
    )

    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Your setup guide" in html
    assert "{{guide_link}}" in html


def test_guide_link_placeholder_is_a_working_personal_link(admin_client, session):
    user = _setup(session)

    with patch("app.services.email.send_email") as send:
        admin_client.post(
            "/users/send-email",
            data={
                "uids": [str(user.id)],
                "subject": "Guide",
                "body": "Open {{guide_link}}",
            },
            headers={**HX, "HX-Current-URL": "https://wizarr.example.com/admin"},
        )

    text_body = send.call_args.args[3]
    prefix = "Open https://wizarr.example.com/wizard/guide/"
    assert text_body.startswith(prefix)
    token = text_body[len(prefix) :]
    with admin_client.application.test_request_context():
        assert load_guide_user(token).id == user.id
