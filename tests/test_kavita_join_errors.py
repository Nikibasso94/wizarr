"""Kavita join errors reach the invitee and Account Check with Kavita's reason.

Before, every failure became "An unexpected error occurred.", and even the
log had only "400 Bad Request": ``_request`` raises before the caller can
read the body with Kavita's reason.
"""

import requests

from app.models import Invitation, MediaServer
from app.services.media.kavita import KavitaClient, _kavita_reason

INVITE_LINK = "http://kavita.local/registration/confirm-email?token=tok"


class _Resp:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else str(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)


def _http_error(status, payload=None, text=None):
    return requests.HTTPError(
        f"{status} Client Error", response=_Resp(status, payload, text)
    )


def _setup(session):
    server = MediaServer(
        name="Kavita", server_type="kavita", url="http://kavita.local", api_key="k"
    )
    session.add(server)
    session.commit()
    session.add(Invitation(code="KAVERR1"))
    session.commit()
    client = KavitaClient.__new__(KavitaClient)
    client.url = "http://kavita.local"
    client.token = "api-key"
    client.server_id = server.id
    client.get = lambda *_a, **_kw: _Resp(200, [])
    return client


def _join(client):
    return client._do_join(
        "sam", "Password1", "Password1", "sam@example.com", "KAVERR1"
    )


def test_reason_reads_identity_errors():
    exc = _http_error(400, [{"code": "DuplicateEmail", "description": "Email taken"}])
    assert _kavita_reason(exc) == "HTTP 400: Email taken"


def test_reason_reads_problem_details_and_plain_text():
    problem = _http_error(400, {"title": "Bad", "errors": {"Password": ["Too short"]}})
    assert _kavita_reason(problem) == "HTTP 400: Password: Too short"
    assert _kavita_reason(_http_error(500, text="boom")) == "HTTP 500: boom"


def test_refused_invite_returns_kavita_reason(session):
    client = _setup(session)

    def post(path, **_kw):
        raise _http_error(400, text="User is already invited under this email")

    client.post = post

    ok, msg = _join(client)

    assert not ok
    assert "User is already invited under this email" in msg
    assert "sam@example.com" in msg


def test_refused_confirmation_explains_the_pending_user(session):
    client = _setup(session)

    def post(path, **_kw):
        if path == "/api/Account/invite":
            return _Resp(200, {"emailLink": INVITE_LINK})
        raise _http_error(
            400, [{"code": "PasswordRequiresDigit", "description": "Needs a digit"}]
        )

    client.post = post

    ok, msg = _join(client)

    assert not ok
    assert "Needs a digit" in msg
    assert "pending invited user" in msg
