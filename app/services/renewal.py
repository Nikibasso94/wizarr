"""Enable again an account that expired, once its access is renewed.

The expiry job disables an expired account (Settings > expiry action
"disable"). Moving the expiry date into the future did not enable it again,
and the admin had no button for it. ``reenable_renewed`` does it after an
expiry change, and ``enable_account`` backs the "Enable" button.
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass

from flask_babel import gettext as _

from app.extensions import db
from app.models import ExpiredUser, User

logger = logging.getLogger(__name__)


@dataclass
class EnableResult:
    ok: bool
    message: str


def _is_current(user: User) -> bool:
    """True if *user* has no expiry, or one in the future."""
    if user.expires is None:
        return True
    expires = user.expires
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=datetime.UTC)
    return expires > datetime.datetime.now(datetime.UTC)


def _enable(user: User) -> EnableResult:
    from app.services.media.service import enable_user

    server_name = user.server.name if user.server else "?"
    if enable_user(user.id):
        # The account is back: it is no longer an "expired user".
        ExpiredUser.query.filter_by(original_user_id=user.id).delete()
        db.session.commit()
        logger.info("Enabled renewed user %s on %s", user.username, server_name)
        return EnableResult(
            True,
            _(
                "%(user)s is enabled again on %(server)s.",
                user=user.username,
                server=server_name,
            ),
        )
    logger.warning("Could not enable user %s on %s", user.username, server_name)
    return EnableResult(
        False,
        _(
            "%(server)s did not enable %(user)s. Enable the account on the "
            "server itself; see the Wizarr log for the details.",
            user=user.username,
            server=server_name,
        ),
    )


def enable_account(user: User) -> EnableResult:
    """Enable a disabled account now (the "Enable" button)."""
    if not user.is_disabled:
        return EnableResult(True, _("%(user)s is already enabled.", user=user.username))
    if not _is_current(user):
        return EnableResult(
            False,
            _(
                "The expiry of %(user)s is in the past, so the account would be "
                "disabled again at the next check. Move the expiry first.",
                user=user.username,
            ),
        )
    return _enable(user)


def reenable_renewed(users: list[User]) -> list[EnableResult]:
    """Enable each disabled account of *users* whose expiry is now current.

    Call it after the expiry changed and was committed. Returns one result for
    each account it tried to enable.
    """
    return [_enable(user) for user in users if user.is_disabled and _is_current(user)]
