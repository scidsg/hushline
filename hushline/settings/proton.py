import requests
from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    session,
    url_for,
)
from werkzeug.wrappers.response import Response

from hushline.auth import authentication_required
from hushline.crypto import can_encrypt_with_pgp_key, is_valid_pgp_key
from hushline.db import db
from hushline.model import NotificationRecipient, User
from hushline.settings.forms import PGPProtonForm

HTTP_OK = 200


def lookup_proton_pgp_key(email: str) -> tuple[str | None, str | None]:
    try:
        resp = requests.get(
            "https://mail-api.proton.me/pks/lookup",
            params={"op": "get", "search": email},
            timeout=5,
        )
    except requests.exceptions.RequestException as exc:
        current_app.logger.error("Error fetching PGP key from Proton Mail: %s", exc)
        return None, "⛔️ Error fetching PGP key from Proton Mail."

    if resp.status_code != HTTP_OK:
        return None, "⛔️ This isn't a Proton Mail email address."

    pgp_key = resp.text
    if not is_valid_pgp_key(pgp_key):
        return None, "⛔️ No PGP key found for the email address."
    if not can_encrypt_with_pgp_key(pgp_key):
        return (
            None,
            "⛔️ PGP key cannot be used for encryption. Please provide a key with an "
            "encryption subkey.",
        )

    return pgp_key, None


def register_proton_routes(bp: Blueprint) -> None:
    @bp.route("/update_pgp_key_proton", methods=["POST"])
    @authentication_required
    def update_pgp_key_proton() -> Response | str:
        form = PGPProtonForm()

        if not form.validate_on_submit():
            flash("⛔️ Invalid email address.")
            return redirect(url_for(".encryption"))

        email = form.email.data.strip()
        pgp_key, error_message = lookup_proton_pgp_key(email)
        if error_message or not pgp_key:
            flash(error_message or "⛔️ No PGP key found for the email address.")
            return redirect(url_for(".encryption"))

        # Serialize repeated imports before checking whether a recipient already exists.
        user = db.session.scalars(
            db.select(User)
            .filter_by(id=session["user_id"])
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        recipient = next(
            (
                r
                for r in user.notification_recipients
                if (r.email or "").casefold() == email.casefold()
            ),
            None,
        )
        if recipient is None:
            primary = user.primary_notification_recipient
            if primary is None or not primary.email:
                recipient = user.ensure_primary_notification_recipient()
            elif len(user.notification_recipients) < user.max_notification_recipients:
                recipient = NotificationRecipient(
                    position=user.next_notification_recipient_position
                )
                user.notification_recipients.append(recipient)

        if recipient is not None:
            recipient.email = email
            recipient.pgp_key = pgp_key
            recipient.enabled = True
            user.sync_legacy_notification_email()
            if user.enable_email_notifications:
                message = "Tip notifications are on for this Proton address."
            else:
                message = "Go to Notifications and turn on Tip Notifications for this address."
        else:
            message = "Recipient limit reached. Your notification addresses have not changed."
        # The normal setter also updates the primary recipient, which may be someone else.
        user.set_account_pgp_key(pgp_key)
        db.session.commit()
        flash(f"👍 PGP key updated successfully. {message}")
        return redirect(url_for(".encryption"))
