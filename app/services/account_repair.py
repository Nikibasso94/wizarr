"""Fix the problems the Account Check finds, from the admin side.

* ``force_create`` makes the account an invitee should have got. It runs the
  normal join of the server with the invitation, so the account gets the
  invite's libraries, permissions and expiry, even if the invite is used or
  expired. The admin never learns the invitee's password, so the account
  gets a random one, and the invitee gets an email:
    - Jellyfin/Emby: a link to choose a password (Wizarr's password reset);
    - other servers: the username and the temporary password.
  Plex accounts belong to the invitee, so for Plex the share invite of the
  invitation is sent again.
* ``link_to_invite`` connects an account that exists on the server, but not
  to its invitation in Wizarr, so guide links, expiry and reminders work.
"""

from __future__ import annotations

import logging
import secrets
import string
from dataclasses import dataclass

from flask_babel import gettext as _

from app.extensions import db
from app.models import AccountCheck, Invitation, MediaServer, User
from app.services import account_check

logger = logging.getLogger(__name__)

_PASSWORD_CHARS = string.ascii_letters + string.digits


@dataclass
class RepairResult:
    ok: bool
    message: str
    # Shown to the admin, so the account can be handed over by hand when the
    # email fails: the reset link or the temporary password.
    handover: str | None = None
    email_sent: bool = False


def _supports_password_reset(client) -> bool:
    from app.services.media.client_base import MediaClient

    method = getattr(type(client), "reset_password", None)
    return method is not None and method is not MediaClient.reset_password


def _invitation_for(check: AccountCheck) -> Invitation | None:
    if not check.invite_code:
        return None
    return Invitation.query.filter(
        db.func.lower(Invitation.code) == check.invite_code.lower()
    ).first()


def _send_account_email(
    user: User, subject: str, body: str, extra: dict[str, str]
) -> str | None:
    """Email *user*. Return an error message, or None when the email went out."""
    from app.services.custom_email import render_custom_email
    from app.services.email import EmailSendError, send_email
    from app.services.user_email import resolve_recipient_email

    to_email = resolve_recipient_email(user)
    if not to_email:
        return _("The account has no email address.")
    try:
        rendered_subject, html, text = render_custom_email(subject, body, user, extra)
        send_email(to_email, rendered_subject, html, text, kind="account")
    except EmailSendError as exc:
        return str(exc)
    return None


def force_create(
    check: AccountCheck, *, username: str, email: str, base_url: str
) -> RepairResult:
    """Create the account of *check* now. See the module docstring."""
    invitation = _invitation_for(check)
    server = db.session.get(MediaServer, check.server_id) if check.server_id else None
    if invitation is None:
        return RepairResult(False, _("The invitation no longer exists."))
    if server is None:
        return RepairResult(False, _("The media server no longer exists."))

    username = username.strip()
    email = email.strip()
    code = invitation.code

    if server.server_type == "plex":
        return _resend_plex_invite(invitation, server, email)

    if not username:
        return RepairResult(False, _("Enter a username."))

    from app.services.invites import find_joined_user, forced_invite, mark_server_used
    from app.services.media.service import get_client_for_media_server

    password = "".join(secrets.choice(_PASSWORD_CHARS) for _ in range(16))
    client = get_client_for_media_server(server)
    try:
        with forced_invite(code):
            ok, msg = client.join(
                username=username,
                password=password,
                confirm=password,
                email=email,
                code=code,
            )
    except Exception as exc:
        logger.exception("Forced account creation failed")
        ok, msg = False, str(exc)

    if not ok:
        account_check.record_join_failure(
            code, server, username=username, email=email, error=msg
        )
        return RepairResult(False, _("The server refused: %(error)s", error=msg))

    db.session.commit()
    user = find_joined_user(code, server.id, username=username, email=email)
    if user is None:
        return RepairResult(
            False,
            _(
                "The server created the account, but Wizarr cannot find it. "
                'Run "Check now" and use "Link to invite".'
            ),
        )
    if not invitation.used_by:
        invitation.used_by = user  # type: ignore[assignment]
    mark_server_used(invitation, server.id, user)
    db.session.commit()
    account_check.after_join(
        code, server, username=username, email=email, source="forced"
    )

    from app.services.guide_link import guide_url

    extra = {"guide_link": guide_url(user, base_url), "server_name": server.name}
    if _supports_password_reset(client):
        from app.services.password_reset import TOKEN_EXPIRY_HOURS, create_reset_token

        token = create_reset_token(user.id)
        if token is None:
            return RepairResult(
                True,
                _("Account created, but the password link could not be made."),
            )
        handover = f"{base_url.rstrip('/')}/reset/{token.code}"
        extra["password_link"] = handover
        body = _(
            "Hi {{username}},\n\n"
            "your account on {{server_name}} is ready. Your username is "
            "**{{username}}**.\n\n"
            "[Choose your password]({{password_link}}). The link works for "
            "%(hours)d hours.\n\n"
            "Then follow the [setup guide]({{guide_link}}).",
            hours=TOKEN_EXPIRY_HOURS,
        )
    else:
        handover = _(
            "Username: %(username)s / temporary password: %(password)s",
            username=username,
            password=password,
        )
        extra["password"] = password
        body = _(
            "Hi {{username}},\n\n"
            "your account on {{server_name}} is ready.\n\n"
            "- Username: **{{username}}**\n"
            "- Temporary password: **{{password}}**\n\n"
            "Please change the password after your first login, then follow "
            "the [setup guide]({{guide_link}})."
        )

    error = _send_account_email(user, _("Your account is ready"), body, extra)
    if error:
        return RepairResult(
            True,
            _(
                "Account created, but the email could not be sent: %(error)s. "
                "Give the user this:",
                error=error,
            ),
            handover=handover,
        )
    return RepairResult(
        True,
        _("Account created and emailed to the user."),
        handover=handover,
        email_sent=True,
    )


def _resend_plex_invite(
    invitation: Invitation, server: MediaServer, email: str
) -> RepairResult:
    from app.services.media.client_base import EMAIL_RE
    from app.services.media.plex import PlexInvitationError, _invite_user

    if not EMAIL_RE.fullmatch(email):
        return RepairResult(False, _("Enter the email of the user's Plex account."))
    try:
        _invite_user(email, invitation.code, 0, server)
    except PlexInvitationError as exc:
        account_check.record_join_failure(
            invitation.code, server, email=email, error=exc.message
        )
        return RepairResult(False, _("Plex refused: %(error)s", error=exc.message))
    except Exception as exc:
        logger.exception("Plex invite resend failed")
        return RepairResult(False, str(exc))
    db.session.add(
        AccountCheck(
            source="forced",
            status=account_check.PENDING,
            invite_code=invitation.code,
            server_id=server.id,
            server_name=server.name,
            email=email,
            detail=_(
                "Plex share invite sent again. When the user accepts it, run "
                '"Check now" and use "Link to invite" on the account.'
            ),
        )
    )
    db.session.commit()
    return RepairResult(
        True,
        _(
            "Plex sent the share invite to %(email)s. The user must accept it "
            "from the Plex email.",
            email=email,
        ),
    )


def link_to_invite(check: AccountCheck) -> RepairResult:
    """Connect the server account of *check* to its invitation in Wizarr."""
    from app.services.expiry import calculate_user_expiry
    from app.services.invites import mark_server_used

    invitation = _invitation_for(check)
    if invitation is None:
        return RepairResult(False, _("The invitation no longer exists."))
    if not check.server_id:
        return RepairResult(False, _("The media server no longer exists."))

    matches = []
    if check.username:
        matches.append(db.func.lower(User.username) == check.username.lower())
    if check.email:
        matches.append(db.func.lower(User.email) == check.email.lower())
    if not matches:
        return RepairResult(False, _("No username or email to look for."))
    user = (
        User.query.filter(User.server_id == check.server_id, db.or_(*matches))
        .order_by(User.id.desc())
        .first()
    )
    if user is None:
        return RepairResult(
            False, _('Wizarr has no such account. Run "Check now" first.')
        )

    user.code = invitation.code
    user.expires = calculate_user_expiry(invitation, check.server_id)
    if check.email and user.email in ("", "empty", "None", None):
        user.email = check.email
    if not invitation.used_by:
        invitation.used_by = user  # type: ignore[assignment]
    mark_server_used(invitation, check.server_id, user)
    db.session.add(
        AccountCheck(
            source="forced",
            status=account_check.OK,
            invite_code=invitation.code,
            server_id=check.server_id,
            server_name=check.server_name,
            username=user.username,
            email=check.email or None,
            detail=_("Linked to the invitation by the admin."),
        )
    )
    db.session.commit()
    return RepairResult(True, _("Account linked to the invitation."))
