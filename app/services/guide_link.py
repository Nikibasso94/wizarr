"""Signed links that reopen the wizard guides for an existing user.

A user sees the wizard guides once, right after accepting an invitation.
If the invitation email or that session is lost, the user has no way back
in when "Protect Wizard Access" is on. An admin can email a guide link
instead: it carries the user's id, signed with SECRET_KEY, and opening it
gives the browser the same wizard access the invitation gave.
"""

from __future__ import annotations

from urllib.parse import urlparse

from flask import current_app, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.extensions import db
from app.models import User

_SALT = "wizard-guide-link"

# The link stays valid this long. A new email gives a fresh link.
GUIDE_LINK_MAX_AGE = 60 * 60 * 24 * 30  # 30 days


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=_SALT)


def make_guide_token(user: User) -> str:
    return _serializer().dumps({"u": user.id})


def load_guide_user(token: str) -> User | None:
    """Return the user a guide token was made for.

    Return None if the token is forged, older than GUIDE_LINK_MAX_AGE, or
    names a user that no longer exists.
    """
    try:
        data = _serializer().loads(token, max_age=GUIDE_LINK_MAX_AGE)
    except BadSignature:  # SignatureExpired is a subclass
        return None
    user_id = data.get("u") if isinstance(data, dict) else None
    if not isinstance(user_id, int):
        return None
    return db.session.get(User, user_id)


def guide_url(user: User, base_url: str | None = None) -> str:
    """Return the absolute guide link for *user*.

    *base_url* (scheme and host, e.g. "https://wizarr.example.com") should
    be the address the admin opened Wizarr at, as invite links use it.
    Without it the link is built from the current request.
    """
    token = make_guide_token(user)
    if base_url:
        return base_url.rstrip("/") + url_for("wizard.guide_link", token=token)
    return url_for("wizard.guide_link", token=token, _external=True)


def admin_base_url() -> str:
    """Scheme and host the admin opened Wizarr at, for links in emails.

    Invite links use the same source: the HTMX current URL, which is right
    even behind a reverse proxy without ProxyFix.
    """
    current_url = request.headers.get("HX-Current-URL")
    if current_url:
        parsed = urlparse(current_url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return request.host_url.rstrip("/")
