from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import BooleanField, SelectField, StringField
from wtforms.validators import DataRequired, Optional


class GeneralSettingsForm(FlaskForm):
    server_name = StringField(_l("Display Name"), validators=[DataRequired()])
    wizard_acl_enabled = BooleanField(
        _l("Protect Wizard Access"), default=True, validators=[Optional()]
    )
    expiry_action = SelectField(
        _l("Expiry Action"),
        choices=[
            ("delete", _l("Delete User")),
            ("disable", _l("Disable User (if supported)")),
        ],
        default="delete",
        validators=[DataRequired()],
    )
    cinema_posters_source = SelectField(
        _l("Join Page Posters"),
        choices=[],
        default="",
        validators=[Optional()],
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from app.models import MediaServer

        self.cinema_posters_source.choices = [
            ("", _l("First server (default)")),
            ("invite", _l("The server the invite is for")),
        ] + [
            (str(server.id), server.name)
            for server in MediaServer.query.order_by(MediaServer.name).all()
        ]
