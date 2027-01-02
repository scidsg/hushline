import json
import smtplib
import socket
import ssl
from base64 import b64decode
from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import ANY, MagicMock, patch
from uuid import uuid4

import pytest
import requests
from bs4 import BeautifulSoup
from flask import Flask, url_for
from flask.testing import FlaskClient
from werkzeug.security import generate_password_hash

from hushline.config import PASSWORD_HASH_WRITE_USE_WERKZEUG_SCRYPT, AliasMode, FieldsMode
from hushline.db import db
from hushline.model import (
    AccountCategory,
    AuthenticationLog,
    ChatKey,
    FieldDefinition,
    FieldType,
    Message,
    NotificationRecipient,
    OrganizationSetting,
    SMTPEncryption,
    Tier,
    User,
    Username,
    WebAuthnCredential,
)
from hushline.password_hasher import PINNED_WERKZEUG_SCRYPT_METHOD
from hushline.routes.common import send_email_to_user_recipients
from hushline.settings import (
    ChangePasswordForm,
    ChangeUsernameForm,
    DeleteAliasForm,
    DeleteBrandLogoForm,
    DeleteSplashLogoForm,
    DisplayNameForm,
    EmailForwardingForm,
    NewAliasForm,
    PGPKeyForm,
    SetHomepageUsernameForm,
    UpdateBrandAppNameForm,
    UpdateBrandLogoForm,
    UpdateBrandPrimaryColorForm,
    UpdateDirectoryHeadingForm,
    UpdateDirectoryTextForm,
    UpdateProfileHeaderForm,
    UpdateSplashLogoForm,
    UserGuidanceAddPromptForm,
    UserGuidanceEmergencyExitForm,
    UserGuidanceForm,
    UserGuidancePromptContentForm,
)
from hushline.settings.branding import ToggleDonateButtonForm, ToggleSplashScreenForm
from hushline.settings.notifications import (
    ToggleEncryptEntireBodyForm,
    ToggleIncludeContentForm,
    ToggleNotificationsForm,
    ToggleRecipientEnabledForm,
)
from hushline.settings.notifications import (
    _business_tier_display_price as notifications_business_tier_display_price,
)
from hushline.settings.profile import _business_tier_display_price
from tests.helpers import form_to_data

ONE_PIXEL_WHITE_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAAC0lEQVQIW2P4DwQACfsD/Z8fLAAAAAAASUVORK5CYII="
)


def test_user_account_category_persists(user: User) -> None:
    user.account_category = AccountCategory.NONPROFIT.value
    db.session.commit()
    db.session.expire_all()

    updated_user = db.session.get(User, user.id)
    assert updated_user is not None
    assert updated_user.account_category == AccountCategory.NONPROFIT.value
    assert updated_user.account_category_label == "Nonprofit"


def test_user_location_persists(user: User) -> None:
    user.country = "United States"
    user.city = "Chicago"
    user.subdivision = "Illinois"
    db.session.commit()
    db.session.expire_all()

    updated_user = db.session.get(User, user.id)
    assert updated_user is not None
    assert updated_user.country == "United States"
    assert updated_user.city == "Chicago"
    assert updated_user.subdivision == "Illinois"


def test_notification_recipient_shadow_persists_from_legacy_fields(user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.pgp_key = pgp_key
    user.email = "primary@example.com"
    db.session.commit()
    db.session.expire_all()

    updated_user = db.session.get(User, user.id)
    assert updated_user is not None
    assert len(updated_user.notification_recipients) == 1
    assert updated_user.notification_recipients[0].email == "primary@example.com"
    assert updated_user.notification_recipients[0].pgp_key == pgp_key


def test_user_ensure_primary_notification_recipient_returns_existing_recipient(user: User) -> None:
    user.email = "primary@example.com"
    db.session.commit()

    recipient = user.primary_notification_recipient
    assert recipient is not None
    assert user.ensure_primary_notification_recipient() is recipient


@pytest.mark.usefixtures("_authenticated_user")
def test_settings_page_loads(client: FlaskClient, user: User) -> None:
    response = client.get(url_for("settings.profile"), follow_redirects=True)
    assert response.status_code == 200
    assert "Settings" in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_settings_profile_page_renders_updated_profile_copy(
    client: FlaskClient, user: User
) -> None:
    response = client.get(url_for("settings.profile"), follow_redirects=True)
    assert response.status_code == 200

    page_text = BeautifulSoup(response.text, "html.parser").get_text(" ", strip=True)

    assert "Profile Information" in page_text
    assert "Location Information" in page_text
    assert "Add Your Bio" in page_text
    assert "Custom Fields" in page_text
    assert "Customize Your Tip Line Form" in page_text
    assert "Profile Details" not in page_text
    assert "Message Fields" not in page_text


@pytest.mark.usefixtures("_authenticated_user")
def test_change_display_name(client: FlaskClient, user: User) -> None:
    new_display_name = (user.primary_username.display_name or "") + "_NEW"

    response = client.post(
        url_for("settings.profile"),
        data=form_to_data(
            DisplayNameForm(
                data={
                    "display_name": new_display_name,
                }
            )
        ),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Display name updated successfully" in response.text

    updated_user = db.session.scalars(
        db.select(Username).filter_by(_username=user.primary_username.username)
    ).one()
    assert updated_user.display_name == new_display_name


@pytest.mark.usefixtures("_authenticated_user")
def test_change_username(client: FlaskClient, user: User) -> None:
    new_username = user.primary_username.username + "-new"

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangeUsernameForm(
                data={
                    "new_username": new_username,
                }
            )
        ),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Username changed successfully" in response.text

    updated_user = db.session.scalars(db.select(Username).filter_by(_username=new_username)).one()
    assert updated_user.username == new_username
    assert not updated_user.is_verified


@pytest.mark.usefixtures("_authenticated_user")
def test_change_username_rejects_case_insensitive_duplicate(
    client: FlaskClient, user: User, user2: User
) -> None:
    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangeUsernameForm(
                data={
                    "new_username": user2.primary_username.username.upper(),
                }
            )
        ),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "This username is already taken." in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_auth_page_binds_chat_key_rewrap_to_password_form(
    client: FlaskClient,
    user: User,
) -> None:
    chat_key = ChatKey(
        user=user,
        key_version=1,
        public_key="public-chat-key",
        encrypted_private_key="wrapped-private-chat-key",
        kdf_algorithm="PBKDF2-SHA-256",
        kdf_params={"iterations": 310000},
        kdf_salt="salt",
        wrapping_algorithm="AES-GCM",
    )
    db.session.add(chat_key)
    db.session.commit()

    response = client.get(url_for("settings.auth"))

    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    rewrap_form = soup.find("form", id="change-password-form")
    assert rewrap_form is not None
    assert rewrap_form.get("data-chat-key-url") == url_for("settings.chat_key")
    assert rewrap_form.find(id="old_password") is not None
    assert rewrap_form.find(id="new_password") is not None
    assert rewrap_form.find(id="rewrapped_chat_key") is not None
    assert rewrap_form.find(id="new_username") is None


@pytest.mark.usefixtures("_authenticated_user")
def test_settings_auth_requires_csrf_token(app: Flask, client: FlaskClient, user: User) -> None:
    prior_setting = app.config.get("WTF_CSRF_ENABLED")
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        original_password_hash = user.password_hash
        original_username = user.primary_username.username

        response = client.post(
            url_for("settings.auth"),
            data={ChangeUsernameForm.submit.name: ""},
            follow_redirects=False,
        )

        assert response.status_code == 400
        db.session.refresh(user)
        assert user.password_hash == original_password_hash
        assert user.primary_username.username == original_username
    finally:
        app.config["WTF_CSRF_ENABLED"] = prior_setting


@pytest.mark.usefixtures("_authenticated_user")
def test_invalid_username_post_shows_only_username_errors_and_no_password_side_effect(
    client: FlaskClient, user: User
) -> None:
    original_password_hash = user.password_hash
    invalid_username = "x"

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(ChangeUsernameForm(data={"new_username": invalid_username})),
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text
    assert "Field must be between" in response.text
    assert "This field is required." not in response.text
    db.session.refresh(user)
    assert user.password_hash == original_password_hash

    soup = BeautifulSoup(response.data, "html.parser")
    username_input = soup.find("input", attrs={"id": "new_username"})
    assert username_input is not None
    assert username_input.get("value") == invalid_username


@pytest.mark.usefixtures("_authenticated_user")
def test_invalid_password_post_shows_only_password_errors_and_preserves_password_hash(
    client: FlaskClient, user: User, user_password: str
) -> None:
    original_password_hash = user.password_hash

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangePasswordForm(data={"old_password": user_password, "new_password": "short"})
        ),
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text
    assert "Field must be between" in response.text
    assert "This field is required." not in response.text
    db.session.refresh(user)
    assert user.password_hash == original_password_hash


@pytest.mark.usefixtures("_authenticated_user")
def test_username_post_does_not_trigger_password_form_validation(
    client: FlaskClient, user: User
) -> None:
    new_username = user.primary_username.username + "-iso"

    def fail_password_validate(*args: object, **kwargs: object) -> bool:
        raise AssertionError("password form validated")

    with patch.object(ChangePasswordForm, "validate", new=fail_password_validate):
        response = client.post(
            url_for("settings.auth"),
            data=form_to_data(ChangeUsernameForm(data={"new_username": new_username})),
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "Username changed successfully" in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_password_post_does_not_trigger_username_form_validation(
    client: FlaskClient, user: User, user_password: str
) -> None:
    new_password = "ChangedPassword123!!"

    def fail_username_validate(*args: object, **kwargs: object) -> bool:
        raise AssertionError("username form validated")

    with patch.object(ChangeUsernameForm, "validate", new=fail_username_validate):
        response = client.post(
            url_for("settings.auth"),
            data=form_to_data(
                ChangePasswordForm(
                    data={"old_password": user_password, "new_password": new_password}
                )
            ),
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "Password successfully changed. Please log in again." in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password(app: Flask, client: FlaskClient, user: User, user_password: str) -> None:
    assert len(original_password_hash := user.password_hash) > 32
    assert original_password_hash.startswith("$scrypt$")
    assert user_password not in original_password_hash
    original_session_id = user.session_id
    original_password = user_password

    url = url_for("settings.auth")
    for new_password in [user_password, "", "aB!!", "aB3!", (33 * "aB3!")[:129], 5 * "aB3!"]:
        print(f"Testing: {new_password}")

        # have to use a test request context to "reset" the form fields
        with app.test_request_context():
            form = ChangePasswordForm(
                data={
                    "old_password": user_password,
                    "new_password": new_password,
                }
            )

        response = client.post(url, data=form_to_data(form), follow_redirects=True)
        if (
            user_password != new_password
            and 17 < len(user_password) < 129
            and 17 < len(new_password) < 129
        ):
            assert response.status_code == 200, response.text
            assert "Password successfully changed. Please log in again." in response.text
            assert len(new_password_hash := user.password_hash) > 32
            assert new_password_hash.startswith("$scrypt$")
            assert original_password_hash not in new_password_hash
            assert user_password not in new_password_hash
            assert new_password not in new_password_hash
            db.session.refresh(user)
            assert user.session_id != original_session_id
            user_password = new_password
            original_session_id = user.session_id
        elif user_password == new_password:
            assert "Cannot choose a repeat password." in response.text
            assert original_password_hash == user.password_hash
        else:
            assert "⛔️ Your submitted form could not be processed." in response.text
            assert original_password_hash == user.password_hash

    assert original_password_hash != user.password_hash

    # TODO simulate a log out?

    # Attempt to log in with the registered user's old password
    response = client.post(
        url_for("login"),
        data={
            "username": user.primary_username.username,
            "password": original_password,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "⛔️ Invalid username or password." in response.text
    assert "/login" in response.request.url

    # TODO simulate a log out?

    # Attempt to log in with the registered user's new password
    response = client.post(
        url_for("login"),
        data={
            "username": user.primary_username.username,
            "password": new_password,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Empty Inbox" in response.text
    assert "Invalid username or password" not in response.text
    assert "/inbox" in response.request.url


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_revokes_sibling_session(
    app: Flask, client: FlaskClient, user: User, user_password: str
) -> None:
    stolen_session_id = user.session_id
    new_password = "ChangedPassword123!!"
    credential = WebAuthnCredential(
        user_id=user.id,
        credential_id=b"password-change-key",
        public_key=b"password-change-public-key",
        algorithm=-7,
        sign_count=0,
        transports=[],
        device_type="single_device",
        backed_up=False,
        name="Password change key",
    )
    db.session.add(credential)
    db.session.commit()

    sibling_client = app.test_client()
    with sibling_client.session_transaction() as sess:
        sess["user_id"] = user.id
        sess["session_id"] = stolen_session_id
        sess["username"] = user.primary_username.username
        sess["is_authenticated"] = True

    response = sibling_client.get(url_for("inbox"))
    assert response.status_code == 200

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangePasswordForm(data={"old_password": user_password, "new_password": new_password})
        ),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Password successfully changed. Please log in again." in response.text

    db.session.refresh(user)
    db.session.refresh(credential)
    assert user.session_id != stolen_session_id
    assert credential.disabled_at is None

    response = sibling_client.get(url_for("inbox"), follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["Location"].endswith(url_for("login"))


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_requires_chat_key_rewrap_when_active_chat_key_exists(
    client: FlaskClient, user: User, user_password: str
) -> None:
    chat_key = ChatKey(
        user=user,
        key_version=1,
        public_key="public-chat-key",
        encrypted_private_key='{"algorithm":"AES-GCM","iv":"old","ciphertext":"old"}',
        kdf_algorithm="PBKDF2-SHA-256",
        kdf_params={"iterations": 310000, "hash": "SHA-256"},
        kdf_salt="old-salt",
        wrapping_algorithm="AES-GCM",
    )
    db.session.add(chat_key)
    db.session.commit()
    original_password_hash = user.password_hash

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangePasswordForm(
                data={
                    "old_password": user_password,
                    "new_password": "ChangedPassword123!!",
                }
            )
        ),
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "Unlock your chat key before changing your password." in response.text
    db.session.refresh(user)
    assert user.password_hash == original_password_hash
    db.session.refresh(chat_key)
    assert chat_key.disabled_at is None


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_rewraps_active_chat_key(
    client: FlaskClient, user: User, user_password: str
) -> None:
    chat_key = ChatKey(
        user=user,
        key_version=1,
        public_key="public-chat-key",
        encrypted_private_key='{"algorithm":"AES-GCM","iv":"old","ciphertext":"old"}',
        kdf_algorithm="PBKDF2-SHA-256",
        kdf_params={"iterations": 310000, "hash": "SHA-256"},
        kdf_salt="old-salt",
        wrapping_algorithm="AES-GCM",
    )
    db.session.add(chat_key)
    db.session.commit()
    new_password = "ChangedPassword123!!"
    data = form_to_data(
        ChangePasswordForm(
            data={
                "old_password": user_password,
                "new_password": new_password,
            }
        )
    )
    data["rewrapped_chat_key"] = json.dumps(
        {
            "public_key": '{"kty":"EC","crv":"P-256","x":"public-chat","y":"key"}',
            "public_signing_key": (
                '{"kty":"EC","crv":"P-256","x":"signing-public-chat","y":"signing-key"}'
            ),
            "encrypted_private_key": (
                '{"algorithm":"AES-GCM","iv":"bmV3LWl2LTEyMzQ1","ciphertext":"cmV3cmFwcGVk"}'
            ),
            "kdf_algorithm": "PBKDF2-SHA-256",
            "kdf_params": {"iterations": 310000, "hash": "SHA-256"},
            "kdf_salt": "bmV3LXNhbHQtMTIzNDU2Nw==",
            "wrapping_algorithm": "AES-GCM",
            "recovery_state": "available",
        }
    )

    response = client.post(
        url_for("settings.auth"),
        data=data,
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Password successfully changed. Please log in again." in response.text
    db.session.refresh(user)
    assert user.check_password(new_password)
    keys = db.session.scalars(
        db.select(ChatKey).filter_by(user_id=user.id).order_by(ChatKey.key_version.asc())
    ).all()
    assert [key.key_version for key in keys] == [1, 2]
    assert keys[0].disabled_at is not None
    assert keys[0].recovery_state == "rewrapped"
    assert keys[1].disabled_at is None
    assert keys[1].public_key == '{"kty":"EC","crv":"P-256","x":"public-chat","y":"key"}'
    assert keys[1].public_signing_key == (
        '{"kty":"EC","crv":"P-256","x":"signing-public-chat","y":"signing-key"}'
    )
    assert keys[1].encrypted_private_key == (
        '{"algorithm":"AES-GCM","iv":"bmV3LWl2LTEyMzQ1","ciphertext":"cmV3cmFwcGVk"}'
    )
    assert keys[1].kdf_salt == "bmV3LXNhbHQtMTIzNDU2Nw=="


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_rewrap_rejects_plaintext_chat_key_material(
    client: FlaskClient, user: User, user_password: str
) -> None:
    chat_key = ChatKey(
        user=user,
        key_version=1,
        public_key="public-chat-key",
        encrypted_private_key='{"algorithm":"AES-GCM","iv":"old","ciphertext":"old"}',
        kdf_algorithm="PBKDF2-SHA-256",
        kdf_params={"iterations": 310000, "hash": "SHA-256"},
        kdf_salt="old-salt",
        wrapping_algorithm="AES-GCM",
    )
    db.session.add(chat_key)
    db.session.commit()
    original_password_hash = user.password_hash
    data = form_to_data(
        ChangePasswordForm(
            data={
                "old_password": user_password,
                "new_password": "ChangedPassword123!!",
            }
        )
    )
    data["rewrapped_chat_key"] = json.dumps(
        {
            "public_key": '{"kty":"EC","crv":"P-256","x":"public-chat","y":"key"}',
            "encrypted_private_key": (
                '{"algorithm":"AES-GCM","iv":"bmV3LWl2LTEyMzQ1","ciphertext":"cmV3cmFwcGVk"}'
            ),
            "kdf_algorithm": "PBKDF2-SHA-256",
            "kdf_params": {"iterations": 310000, "hash": "SHA-256"},
            "kdf_salt": "bmV3LXNhbHQtMTIzNDU2Nw==",
            "private_key": "plaintext-private-key",
        }
    )

    response = client.post(url_for("settings.auth"), data=data, follow_redirects=True)

    assert response.status_code == 400
    assert "Plaintext chat key material is not accepted." in response.text
    db.session.refresh(user)
    assert user.password_hash == original_password_hash
    db.session.refresh(chat_key)
    assert chat_key.disabled_at is None


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_rewrap_rejects_malformed_json(
    client: FlaskClient, user: User, user_password: str
) -> None:
    chat_key = ChatKey(
        user=user,
        key_version=1,
        public_key="public-chat-key",
        encrypted_private_key='{"algorithm":"AES-GCM","iv":"old","ciphertext":"old"}',
        kdf_algorithm="PBKDF2-SHA-256",
        kdf_params={"iterations": 310000, "hash": "SHA-256"},
        kdf_salt="old-salt",
        wrapping_algorithm="AES-GCM",
    )
    db.session.add(chat_key)
    db.session.commit()
    original_password_hash = user.password_hash
    data = form_to_data(
        ChangePasswordForm(
            data={
                "old_password": user_password,
                "new_password": "ChangedPassword123!!",
            }
        )
    )
    data["rewrapped_chat_key"] = "{not-json"

    response = client.post(url_for("settings.auth"), data=data, follow_redirects=True)

    assert response.status_code == 400
    assert "Chat key rewrap payload is invalid." in response.text
    db.session.refresh(user)
    assert user.password_hash == original_password_hash
    db.session.refresh(chat_key)
    assert chat_key.disabled_at is None


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_rewrap_rejects_invalid_payload(
    client: FlaskClient, user: User, user_password: str
) -> None:
    chat_key = ChatKey(
        user=user,
        key_version=1,
        public_key="public-chat-key",
        encrypted_private_key='{"algorithm":"AES-GCM","iv":"old","ciphertext":"old"}',
        kdf_algorithm="PBKDF2-SHA-256",
        kdf_params={"iterations": 310000, "hash": "SHA-256"},
        kdf_salt="old-salt",
        wrapping_algorithm="AES-GCM",
    )
    db.session.add(chat_key)
    db.session.commit()
    original_password_hash = user.password_hash
    data = form_to_data(
        ChangePasswordForm(
            data={
                "old_password": user_password,
                "new_password": "ChangedPassword123!!",
            }
        )
    )
    data["rewrapped_chat_key"] = json.dumps({"public_key": "not-json"})

    response = client.post(url_for("settings.auth"), data=data, follow_redirects=True)

    assert response.status_code == 400
    assert "public_key must be a P-256 ECDH public JWK." in response.text
    db.session.refresh(user)
    assert user.password_hash == original_password_hash
    db.session.refresh(chat_key)
    assert chat_key.disabled_at is None


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_allows_account_access_when_chat_key_is_locked(
    client: FlaskClient, user: User, user_password: str
) -> None:
    chat_key = ChatKey(
        user=user,
        key_version=1,
        public_key="public-chat-key",
        encrypted_private_key='{"algorithm":"AES-GCM","iv":"old","ciphertext":"old"}',
        kdf_algorithm="PBKDF2-SHA-256",
        kdf_params={"iterations": 310000, "hash": "SHA-256"},
        kdf_salt="old-salt",
        wrapping_algorithm="AES-GCM",
        disabled_at=datetime.now(UTC),
        recovery_state="password_reset_locked",
    )
    db.session.add(chat_key)
    db.session.commit()
    new_password = "ChangedPassword123!!"

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangePasswordForm(
                data={
                    "old_password": user_password,
                    "new_password": new_password,
                }
            )
        ),
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Password successfully changed. Please log in again." in response.text
    db.session.refresh(user)
    assert user.check_password(new_password)
    db.session.refresh(chat_key)
    assert chat_key.recovery_state == "password_reset_locked"


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_from_native_werkzeug_scrypt_hash(
    client: FlaskClient, user: User, user_password: str
) -> None:
    original_password_hash = generate_password_hash(user_password, method="scrypt")
    new_password = "ChangedPassword123!!"

    user._password_hash = original_password_hash
    db.session.commit()

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangePasswordForm(
                data={
                    "old_password": user_password,
                    "new_password": new_password,
                }
            )
        ),
        follow_redirects=True,
    )

    db.session.refresh(user)
    assert response.status_code == 200
    assert "Password successfully changed. Please log in again." in response.text
    assert user.password_hash != original_password_hash
    assert user.password_hash.startswith("$scrypt$")

    response = client.post(
        url_for("login"),
        data={
            "username": user.primary_username.username,
            "password": user_password,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "⛔️ Invalid username or password." in response.text

    response = client.post(
        url_for("login"),
        data={
            "username": user.primary_username.username,
            "password": new_password,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Empty Inbox" in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_change_password_writes_pinned_werkzeug_scrypt_hash_when_enabled(
    app: Flask, client: FlaskClient, user: User, user_password: str
) -> None:
    app.config[PASSWORD_HASH_WRITE_USE_WERKZEUG_SCRYPT] = True
    new_password = "ChangedPassword123!!"

    response = client.post(
        url_for("settings.auth"),
        data=form_to_data(
            ChangePasswordForm(
                data={
                    "old_password": user_password,
                    "new_password": new_password,
                }
            )
        ),
        follow_redirects=True,
    )

    db.session.refresh(user)
    assert response.status_code == 200
    assert "Password successfully changed. Please log in again." in response.text
    assert user.password_hash.startswith(f"{PINNED_WERKZEUG_SCRYPT_METHOD}$")

    response = client.post(
        url_for("login"),
        data={
            "username": user.primary_username.username,
            "password": user_password,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "⛔️ Invalid username or password." in response.text

    response = client.post(
        url_for("login"),
        data={
            "username": user.primary_username.username,
            "password": new_password,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Empty Inbox" in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_add_pgp_key(client: FlaskClient, user: User, user_password: str) -> None:
    with open("tests/test_pgp_key.txt") as file:
        new_pgp_key = file.read().strip()

    response = client.post(
        url_for("settings.encryption"),
        data=form_to_data(PGPKeyForm(data={"pgp_key": new_pgp_key})),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "PGP key updated successfully" in response.text

    updated_user = db.session.scalars(
        db.select(Username).filter_by(_username=user.primary_username.username)
    ).one()
    assert updated_user.user.pgp_key == new_pgp_key


@pytest.mark.usefixtures("_authenticated_user")
def test_add_invalid_pgp_key(client: FlaskClient, user: User) -> None:
    invalid_pgp_key = "NOT A VALID PGP KEY BLOCK"

    response = client.post(
        url_for("settings.encryption"),
        data=form_to_data(PGPKeyForm(data={"pgp_key": invalid_pgp_key})),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Invalid PGP key format" in response.text

    updated_user = db.session.scalars(
        db.select(Username).filter_by(_username=user.primary_username.username)
    ).one()
    assert updated_user.user.pgp_key != invalid_pgp_key


@pytest.mark.usefixtures("_authenticated_user")
def test_encryption_invalid_manual_key_form_shows_only_manual_key_errors(
    client: FlaskClient, user: User
) -> None:
    oversized_pgp_key = "A" * 100001

    response = client.post(
        url_for("settings.encryption"),
        data=form_to_data(PGPKeyForm(data={"pgp_key": oversized_pgp_key})),
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text
    assert "Field cannot be longer than 100000 characters." in response.text
    assert "⛔️ Invalid email address." not in response.text

    db.session.refresh(user)
    assert user.pgp_key is None

    soup = BeautifulSoup(response.data, "html.parser")
    pgp_key_input = soup.find("textarea", attrs={"id": "pgp_key"})
    assert pgp_key_input is not None
    assert pgp_key_input.text.lstrip("\r\n") == oversized_pgp_key


@pytest.mark.usefixtures("_authenticated_user")
def test_add_pgp_key_without_encryption_subkey(client: FlaskClient, user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        new_pgp_key = file.read().strip()

    with patch("hushline.settings.common.can_encrypt_with_pgp_key", return_value=False):
        response = client.post(
            url_for("settings.encryption"),
            data=form_to_data(PGPKeyForm(data={"pgp_key": new_pgp_key})),
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "PGP key cannot be used for encryption" in response.text

    updated_user = db.session.scalars(
        db.select(Username).filter_by(_username=user.primary_username.username)
    ).one()
    assert updated_user.user.pgp_key != new_pgp_key


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.proton.can_encrypt_with_pgp_key", return_value=True)
@patch("hushline.settings.proton.is_valid_pgp_key", return_value=True)
@patch("hushline.settings.proton.requests.get")
def test_add_pgp_key_proton_redirects_to_encryption(
    requests_get: MagicMock,
    is_valid_pgp_key: MagicMock,
    can_encrypt_with_pgp_key: MagicMock,
    client: FlaskClient,
) -> None:
    requests_get.return_value = MagicMock(status_code=200, text="dummy-pgp-key")
    is_valid_pgp_key.return_value = True
    can_encrypt_with_pgp_key.return_value = True

    response = client.post(
        url_for("settings.update_pgp_key_proton"),
        data={"email": "user@proton.me"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith(url_for("settings.encryption"))


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.proton.requests.get")
def test_proton_import_prepares_delivery_with_one_toggle(
    lookup: MagicMock, app: Flask, client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        key = file.read().strip()
    lookup.return_value = MagicMock(status_code=200, text=key)
    email = "alerts@proton.me"
    for address in (email.upper(), email):
        result = client.post(
            url_for("settings.update_pgp_key_proton"),
            data={"email": address},
            follow_redirects=True,
        )
        assert result.status_code == 200
        assert "turn on Tip Notifications" in result.text
        assert "script-src 'self';" in result.headers["Content-Security-Policy"]

    db.session.refresh(user)
    assert len(user.notification_recipients) == 1
    assert user.email == email
    assert user.pgp_key == key
    assert not user.enable_email_notifications
    assert not user.email_include_message_content
    page = client.get(url_for("settings.notifications"))
    assert email in page.text
    assert "script-src 'self';" in page.headers["Content-Security-Policy"]

    app.config.update(
        SMTP_USERNAME="test",
        SMTP_SERVER="smtp.example.com",
        SMTP_PORT=587,
        SMTP_PASSWORD=uuid4().hex,
        NOTIFICATIONS_ADDRESS="test@example.com",
        SMTP_ENCRYPTION="StartTLS",
    )
    with patch("hushline.routes.common.send_email") as send:
        send_email_to_user_recipients(user, "test", "generic")
        send.assert_not_called()
        response = client.post(
            url_for("settings.notifications"),
            data={"toggle_notifications": "", "enable_email_notifications": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert email in response.text
        db.session.refresh(user)
        assert user.enable_email_notifications
        assert not user.email_include_message_content
        assert [r.pgp_key for r in user.enabled_notification_recipients] == [key]
        send_email_to_user_recipients(user, "test", "generic")
        send.assert_called_once_with(email, "test", "generic", ANY, ANY)
        client.post(url_for("settings.notifications"), data={"toggle_notifications": ""})
        db.session.refresh(user)
        send_email_to_user_recipients(user, "test", "generic")
        assert send.call_count == 1


@pytest.mark.usefixtures("_authenticated_user")
@pytest.mark.parametrize("matching", [True, False])
def test_proton_import_existing_recipient(client: FlaskClient, user: User, matching: bool) -> None:
    address = "existing@proton.me"
    user.email = address
    recipient = user.primary_notification_recipient
    assert recipient is not None
    recipient.enabled = False
    recipient.pgp_key = "separate-key"
    db.session.commit()
    with patch("hushline.settings.proton.lookup_proton_pgp_key", return_value=("new-key", None)):
        client.post(
            url_for("settings.update_pgp_key_proton"),
            data={"email": address if matching else "other@proton.me"},
        )
    db.session.refresh(user)
    assert not user.enable_email_notifications
    assert len(user.notification_recipients) == 1
    assert recipient.email == address
    assert recipient.enabled is matching
    assert recipient.pgp_key == ("new-key" if matching else "separate-key")


@pytest.mark.usefixtures("_authenticated_user")
def test_proton_import_enables_only_matching_address_when_alerts_are_on(
    client: FlaskClient, user: User
) -> None:
    user.set_business_tier()
    user.enable_email_notifications = True
    user.email = "other@example.com"
    user.pgp_key = "original-key"
    primary = user.primary_notification_recipient
    assert primary is not None
    primary.enabled = False
    db.session.commit()
    with patch("hushline.settings.proton.lookup_proton_pgp_key", return_value=("proton-key", None)):
        for _ in range(2):
            response = client.post(
                url_for("settings.update_pgp_key_proton"),
                data={"email": "alerts@proton.me"},
                follow_redirects=True,
            )
            assert "Tip notifications are on for this Proton address." in response.text
            db.session.refresh(user)
            assert user.enable_email_notifications
            assert len(user.notification_recipients) == 2
            assert [r.email for r in user.enabled_notification_recipients] == ["alerts@proton.me"]
            assert user.enabled_notification_recipients[0].pgp_key == "proton-key"
            assert primary.pgp_key == "original-key"
            assert not primary.enabled
            user.notification_recipients[1].enabled = False
            db.session.commit()


@pytest.mark.usefixtures("_authenticated_user")
def test_failed_proton_lookup_does_not_prepare_delivery(client: FlaskClient, user: User) -> None:
    with patch("hushline.settings.proton.lookup_proton_pgp_key", return_value=(None, "Failed")):
        client.post(url_for("settings.update_pgp_key_proton"), data={"email": "test@proton.me"})
    db.session.refresh(user)
    assert not user.notification_recipients
    assert not user.enable_email_notifications
    assert user.pgp_key is None


@pytest.mark.usefixtures("_authenticated_user")
def test_add_pgp_key_proton_invalid_form_redirects_index(client: FlaskClient) -> None:
    response = client.post(url_for("settings.update_pgp_key_proton"), data={"email": ""})
    assert response.status_code == 302
    assert response.location == url_for("settings.encryption")


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.proton.requests.get")
def test_add_pgp_key_proton_invalid_email_does_not_fetch_lookup(
    requests_get: MagicMock, client: FlaskClient
) -> None:
    response = client.post(
        url_for("settings.update_pgp_key_proton"),
        data={"email": "not-an-email"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "⛔️ Invalid email address." in response.text
    requests_get.assert_not_called()


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.proton.requests.get")
def test_add_pgp_key_proton_request_exception_redirects_encryption(
    requests_get: MagicMock, client: FlaskClient
) -> None:
    requests_get.side_effect = requests.exceptions.RequestException("network error")
    response = client.post(
        url_for("settings.update_pgp_key_proton"),
        data={"email": "user@proton.me"},
    )
    assert response.status_code == 302
    assert response.location == url_for("settings.encryption")


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.proton.can_encrypt_with_pgp_key", return_value=False)
@patch("hushline.settings.proton.is_valid_pgp_key", return_value=True)
@patch("hushline.settings.proton.requests.get")
def test_add_pgp_key_proton_non_encryptable_key_redirects_encryption(
    requests_get: MagicMock,
    is_valid_pgp_key: MagicMock,
    can_encrypt_with_pgp_key: MagicMock,
    client: FlaskClient,
) -> None:
    _ = (is_valid_pgp_key, can_encrypt_with_pgp_key)
    requests_get.return_value = MagicMock(status_code=200, text="dummy-pgp-key")
    response = client.post(
        url_for("settings.update_pgp_key_proton"),
        data={"email": "user@proton.me"},
    )
    assert response.status_code == 302
    assert response.location == url_for("settings.encryption")


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.proton.is_valid_pgp_key", return_value=False)
@patch("hushline.settings.proton.requests.get")
def test_add_pgp_key_proton_invalid_key_redirects_encryption(
    requests_get: MagicMock, is_valid_pgp_key: MagicMock, client: FlaskClient
) -> None:
    _ = is_valid_pgp_key
    requests_get.return_value = MagicMock(status_code=200, text="not-a-key")
    response = client.post(
        url_for("settings.update_pgp_key_proton"),
        data={"email": "user@proton.me"},
    )
    assert response.status_code == 302
    assert response.location == url_for("settings.encryption")


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.proton.requests.get")
def test_add_pgp_key_proton_non_200_redirects_encryption(
    requests_get: MagicMock, client: FlaskClient
) -> None:
    requests_get.return_value = MagicMock(status_code=404, text="")
    response = client.post(
        url_for("settings.update_pgp_key_proton"),
        data={"email": "user@proton.me"},
    )
    assert response.status_code == 302
    assert response.location == url_for("settings.encryption")


@pytest.mark.usefixtures("_authenticated_user")
def test_advanced_settings_page_loads(client: FlaskClient) -> None:
    response = client.get(url_for("settings.advanced"))
    assert response.status_code == 200
    assert "Download My Data" in response.text


@pytest.mark.usefixtures("_authenticated_user")
@pytest.mark.usefixtures("_pgp_user")
@patch("hushline.settings.notifications.is_safe_smtp_host", return_value=False)
def test_update_smtp_settings_reject_private_host(
    is_safe_smtp_host: MagicMock, client: FlaskClient, user: User
) -> None:
    is_safe_smtp_host.return_value = False
    new_smtp_settings = {
        "custom_smtp_settings": True,
        "smtp_settings-smtp_server": "localhost",
        "smtp_settings-smtp_port": 587,
        "smtp_settings-smtp_username": "user@example.com",
        "smtp_settings-smtp_password": "securepassword123",
        "smtp_settings-smtp_encryption": "StartTLS",
        "smtp_settings-smtp_sender": "sender@example.com",
        EmailForwardingForm.submit.name: "",
    }

    response = client.post(
        url_for("settings.notifications"),
        data=new_smtp_settings,
        follow_redirects=True,
    )
    assert response.status_code == 400
    assert "SMTP server must resolve to a public IP address" in response.text


@pytest.mark.usefixtures("_authenticated_user")
@pytest.mark.usefixtures("_pgp_user")
def test_notifications_invalid_email_forwarding_post_shows_only_forwarding_errors(
    client: FlaskClient, user: User
) -> None:
    user.enable_email_notifications = True
    user.email_include_message_content = False
    db.session.commit()

    response = client.post(
        url_for("settings.notifications"),
        data={
            "custom_smtp_settings": "y",
            "smtp_settings-smtp_encryption": "StartTLS",
            EmailForwardingForm.submit.name: "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text
    assert "SMTP Sender Address is required if custom SMTP settings are enabled." in response.text
    assert "SMTP Username is required if custom SMTP settings are enabled." in response.text
    assert "SMTP Server is required if custom SMTP settings are enabled." in response.text
    assert "SMTP Port is required if custom SMTP settings are enabled." in response.text
    assert "This field is required." not in response.text

    db.session.refresh(user)
    assert user.smtp_server is None


@pytest.mark.usefixtures("_authenticated_user")
def test_add_notification_recipient(client: FlaskClient, user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    db.session.commit()
    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "recipient_email": "primary@example.com",
            "recipient_pgp_key": pgp_key,
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Notification recipient updated successfully." in response.text
    db.session.refresh(user)
    assert user.enable_email_notifications
    assert len(user.notification_recipients) == 1
    assert user.notification_recipients[0].email == "primary@example.com"
    assert user.notification_recipients[0].pgp_key == pgp_key
    assert user.notification_recipients[0].enabled is True


@pytest.mark.usefixtures("_authenticated_user")
def test_free_user_cannot_add_second_notification_recipient(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()

    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "recipient_email": "secondary@example.com",
            "recipient_pgp_key": pgp_key,
            "recipient_enabled": "y",
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert (
        "Your current subscription level does not allow more than one notification "
        "destination." in response.text
    )
    db.session.refresh(user)
    assert len(user.notification_recipients) == 1


@pytest.mark.usefixtures("_authenticated_user")
def test_business_user_can_add_second_notification_recipient(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.set_business_tier()
    user.enable_email_notifications = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()

    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "recipient_email": "secondary@example.com",
            "recipient_pgp_key": pgp_key,
            "recipient_enabled": "y",
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Notification recipient updated successfully." in response.text
    db.session.refresh(user)
    assert len(user.notification_recipients) == 2
    assert user.notification_recipients[1].email == "secondary@example.com"


@pytest.mark.usefixtures("_authenticated_user")
def test_new_notification_recipient_page_renders_proton_lookup(
    client: FlaskClient,
) -> None:
    response = client.get(
        url_for("settings.new_notification_recipient"),
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Proton Key Import" in response.text
    assert "Search Proton" in response.text
    soup = BeautifulSoup(response.text, "html.parser")
    page_text = soup.get_text(" ", strip=True)
    assert "New recipients are enabled automatically" in page_text
    assert not soup.select("[name=recipient_enabled]")
    assert "script-src 'self';" in response.headers["Content-Security-Policy"]


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.notifications.lookup_proton_pgp_key")
def test_new_notification_recipient_proton_lookup_prefills_form(
    lookup_proton_pgp_key: MagicMock,
    client: FlaskClient,
) -> None:
    lookup_proton_pgp_key.return_value = ("dummy-pgp-key", None)

    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "email": "proton-user@proton.me",
            "search_notification_recipient_proton": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Proton PGP key imported. Review and save the recipient." in response.text
    assert 'value="proton-user@proton.me"' in response.text
    assert "dummy-pgp-key" in response.text
    lookup_proton_pgp_key.assert_called_once_with("proton-user@proton.me")


@pytest.mark.usefixtures("_authenticated_user")
def test_new_notification_recipient_proton_lookup_invalid_email_returns_400(
    client: FlaskClient,
) -> None:
    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "email": "invalid-email",
            "search_notification_recipient_proton": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Invalid email address." in response.text


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.notifications.lookup_proton_pgp_key")
def test_new_notification_recipient_proton_lookup_error_returns_400(
    lookup_proton_pgp_key: MagicMock,
    client: FlaskClient,
) -> None:
    lookup_proton_pgp_key.return_value = ("", "⛔️ Unable to import Proton PGP key.")

    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "email": "proton-user@proton.me",
            "search_notification_recipient_proton": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Unable to import Proton PGP key." in response.text


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.notifications.is_valid_pgp_key", return_value=False)
def test_add_notification_recipient_rejects_invalid_pgp_key(
    is_valid_pgp_key: MagicMock,
    client: FlaskClient,
) -> None:
    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "recipient_email": "primary@example.com",
            "recipient_pgp_key": "not-a-valid-key",
            "recipient_enabled": "y",
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "Invalid PGP key format or import failed." in response.text
    is_valid_pgp_key.assert_called_once_with("not-a-valid-key")


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.notifications.can_encrypt_with_pgp_key", return_value=False)
@patch("hushline.settings.notifications.is_valid_pgp_key", return_value=True)
def test_add_notification_recipient_rejects_non_encryptable_pgp_key(
    is_valid_pgp_key: MagicMock,
    can_encrypt_with_pgp_key: MagicMock,
    client: FlaskClient,
) -> None:
    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "recipient_email": "primary@example.com",
            "recipient_pgp_key": "valid-but-non-encryptable",
            "recipient_enabled": "y",
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "PGP key cannot be used for encryption." in response.text
    is_valid_pgp_key.assert_called_once_with("valid-but-non-encryptable")
    can_encrypt_with_pgp_key.assert_called_once_with("valid-but-non-encryptable")


@pytest.mark.usefixtures("_authenticated_user")
def test_edit_notification_recipient(client: FlaskClient, user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            "recipient_email": "secondary@example.com",
            "recipient_pgp_key": pgp_key,
            "recipient_enabled": "y",
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    db.session.refresh(user)
    assert user.primary_notification_recipient is not None
    assert user.primary_notification_recipient.email == "secondary@example.com"


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_missing_recipient_redirects_to_notifications(
    client: FlaskClient,
) -> None:
    response = client.get(
        url_for("settings.notification_recipient", recipient_id=999999),
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "⛔️ Notification recipient not found." in response.text
    assert "Notifications" in response.text


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.notifications.lookup_proton_pgp_key")
def test_edit_notification_recipient_proton_lookup_prefills_form(
    lookup_proton_pgp_key: MagicMock,
    client: FlaskClient,
    user: User,
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    lookup_proton_pgp_key.return_value = ("replacement-pgp-key", None)

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            "email": "secondary@proton.me",
            "search_notification_recipient_proton": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Proton PGP key imported. Review and save the recipient." in response.text
    assert 'value="secondary@proton.me"' in response.text
    assert "replacement-pgp-key" in response.text
    db.session.refresh(user)
    assert user.primary_notification_recipient is not None
    assert user.primary_notification_recipient.email == "primary@example.com"


@pytest.mark.usefixtures("_authenticated_user")
def test_edit_notification_recipient_syncs_legacy_pgp_key(client: FlaskClient, user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            "recipient_email": "primary@example.com",
            "recipient_pgp_key": "",
            "recipient_enabled": "y",
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    db.session.refresh(user)
    assert user.primary_notification_recipient is not None
    assert user.primary_notification_recipient.pgp_key is None
    assert user.pgp_key is None


@pytest.mark.usefixtures("_authenticated_user")
def test_disabling_last_notification_recipient_disables_delivery_settings(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    user.email_include_message_content = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleRecipientEnabledForm.submit.name: "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    db.session.refresh(user)
    assert user.notification_recipients[0].enabled is False
    assert user.enable_email_notifications is False
    assert user.email_include_message_content is False


@pytest.mark.usefixtures("_authenticated_user")
def test_delete_notification_recipient_removes_it(client: FlaskClient, user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    user.email_include_message_content = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.delete_notification_recipient", recipient_id=recipient.id),
        data={
            "delete_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    db.session.refresh(user)
    assert not user.notification_recipients
    assert user.enable_email_notifications is False
    assert user.email_include_message_content is False


@pytest.mark.usefixtures("_authenticated_user")
def test_delete_notification_recipient_returns_404_when_missing(client: FlaskClient) -> None:
    response = client.post(
        url_for("settings.delete_notification_recipient", recipient_id=999999),
        data={"delete_notification_recipient": ""},
    )

    assert response.status_code == 404


@pytest.mark.usefixtures("_authenticated_user")
def test_delete_notification_recipient_returns_400_for_invalid_form(
    client: FlaskClient, user: User
) -> None:
    user.email = "primary@example.com"
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.delete_notification_recipient", recipient_id=recipient.id),
        data={},
    )

    assert response.status_code == 400


@pytest.mark.usefixtures("_authenticated_user")
def test_enabled_recipient_requires_key_when_content_included(
    client: FlaskClient, user: User
) -> None:
    user.email_include_message_content = True
    db.session.commit()

    response = client.post(
        url_for("settings.new_notification_recipient"),
        data={
            "recipient_email": "primary@example.com",
            "recipient_pgp_key": "",
            "recipient_enabled": "y",
            "save_notification_recipient": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "encryptable PGP key is required" in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_notifications_page_rejects_content_toggle_without_encryptable_recipient(
    client: FlaskClient, user: User
) -> None:
    user.email_include_message_content = False
    db.session.commit()

    response = client.post(
        url_for("settings.notifications"),
        data={
            ToggleIncludeContentForm.submit.name: "",
            "include_content": "y",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "Add at least one enabled recipient with an encryptable PGP key" in response.text
    db.session.refresh(user)
    assert user.email_include_message_content is False


@pytest.mark.usefixtures("_authenticated_user")
def test_notifications_page_lists_recipient_drill_ins_for_business_user(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.set_business_tier()
    user.enable_email_notifications = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.get(url_for("settings.notifications"), follow_redirects=True)

    assert response.status_code == 200
    assert "Add Recipient" in response.text
    assert "primary@example.com" in response.text
    assert url_for("settings.notification_recipient", recipient_id=recipient.id) in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_notifications_page_uses_any_message_recipient_key_for_message_capable_warning(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    user.pgp_key = None
    user.notification_recipients.append(
        NotificationRecipient(
            position=1,
            enabled=True,
        )
    )
    user.notification_recipients[-1].email = "secondary@example.com"
    user.notification_recipients[-1].pgp_key = pgp_key
    db.session.commit()

    response = client.get(url_for("settings.notifications"), follow_redirects=True)

    assert response.status_code == 200
    assert "Add a public PGP key" not in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_notifications_page_shows_upgrade_when_free_user_reaches_recipient_limit(
    app: Flask, client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    app.config["STRIPE_SECRET_KEY"] = "sk_test_123"
    user.enable_email_notifications = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()

    response = client.get(url_for("settings.notifications"), follow_redirects=True)

    assert response.status_code == 200
    assert "Need more destinations?" in response.text
    assert "Upgrade to Super User" in response.text
    assert url_for("premium.index") in response.text
    assert "Add Recipient" not in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_renders_edit_form(client: FlaskClient, user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.get(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Edit Recipient" in response.text
    assert "Back to Notifications" in response.text
    assert "primary@example.com" in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_groups_toggles_together(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    user.email_include_message_content = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.get(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        follow_redirects=True,
    )

    assert response.status_code == 200
    soup = BeautifulSoup(response.data, "html.parser")
    toggle_labels = [
        label.get_text(" ", strip=True)
        for label in soup.select(".recipient-toggle-group .toggle-label")
    ]

    assert toggle_labels == [
        "Recipient Enabled",
        "Include Message Contents",
        (
            "Encrypt Entire Body Recommended for compatibility with email clients "
            "like Proton Mail or Thunderbird."
        ),
    ]


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_toggle_enabled_rejects_unencryptable_recipient(
    client: FlaskClient, user: User
) -> None:
    user.email_include_message_content = True
    user.email = "primary@example.com"
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None
    recipient.enabled = False
    db.session.commit()

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleRecipientEnabledForm.submit.name: "",
            "recipient_enabled": "y",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "Add an encryptable PGP key before enabling a recipient" in response.text
    assert "⛔️ Your submitted form could not be processed." in response.text
    db.session.refresh(recipient)
    assert recipient.enabled is False


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_toggle_enabled_can_enable_recipient(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None
    recipient.enabled = False
    db.session.commit()

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleRecipientEnabledForm.submit.name: "",
            "recipient_enabled": "y",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "👍 Notification recipient enabled." in response.text
    db.session.refresh(recipient)
    assert recipient.enabled is True


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_rejects_content_toggle_without_encryptable_recipient(
    client: FlaskClient, user: User
) -> None:
    user.email = "primary@example.com"
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleIncludeContentForm.submit.name: "",
            "include_content": "y",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "Add at least one enabled recipient with an encryptable PGP key" in response.text
    db.session.refresh(user)
    assert user.email_include_message_content is False


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_toggle_include_content_enables(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleIncludeContentForm.submit.name: "",
            "include_content": "y",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "👍 Email message content enabled." in response.text
    db.session.refresh(user)
    assert user.email_include_message_content is True


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_toggle_include_content_disables(
    client: FlaskClient, user: User
) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    user.email_include_message_content = True
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleIncludeContentForm.submit.name: "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "👍 Email message content disabled." in response.text
    db.session.refresh(user)
    assert user.email_include_message_content is False


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_toggle_encrypt_entire_body_enables(
    client: FlaskClient, user: User
) -> None:
    user.email = "primary@example.com"
    user.email_encrypt_entire_body = False
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleEncryptEntireBodyForm.submit.name: "",
            "encrypt_entire_body": "y",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "👍 The entire body of email messages will be encrypted." in response.text
    db.session.refresh(user)
    assert user.email_encrypt_entire_body is True


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_page_toggle_encrypt_entire_body_disables(
    client: FlaskClient, user: User
) -> None:
    user.email = "primary@example.com"
    user.email_encrypt_entire_body = True
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleEncryptEntireBodyForm.submit.name: "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "👍 Only encrypted fields of email messages will be encrypted." in response.text
    db.session.refresh(user)
    assert user.email_encrypt_entire_body is False


@pytest.mark.usefixtures("_authenticated_user")
def test_notification_recipient_invalid_post_returns_400(client: FlaskClient, user: User) -> None:
    user.email = "primary@example.com"
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={"not_a_real_form": "1"},
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text


def test_notifications_business_tier_display_price_handles_missing_and_decimal_tiers() -> None:
    with patch("hushline.settings.notifications.Tier.business_tier", return_value=None):
        assert notifications_business_tier_display_price() == ""

    business_tier = Tier(name="Business", monthly_amount=2550)
    with patch("hushline.settings.notifications.Tier.business_tier", return_value=business_tier):
        assert notifications_business_tier_display_price() == "25.50"


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.notifications.is_safe_smtp_host", return_value=True)
@patch("hushline.email._SMTP")
def test_update_smtp_settings_starttls(
    SMTP: MagicMock,
    is_safe_smtp_host: MagicMock,
    client: FlaskClient,
    user: User,
) -> None:
    is_safe_smtp_host.return_value = True
    new_smtp_settings = {
        "custom_smtp_settings": True,
        "smtp_settings-smtp_server": "smtp.example.com",
        "smtp_settings-smtp_port": 587,
        "smtp_settings-smtp_username": "user@example.com",
        "smtp_settings-smtp_password": "securepassword123",
        "smtp_settings-smtp_encryption": "StartTLS",
        "smtp_settings-smtp_sender": "sender@example.com",
        EmailForwardingForm.submit.name: "",
    }

    response = client.post(
        url_for("settings.notifications"),
        data=new_smtp_settings,
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "👍 SMTP settings updated successfully." in response.text

    SMTP.assert_called_with(user.smtp_server, user.smtp_port, timeout=ANY)
    SMTP.return_value.__enter__.return_value.starttls.assert_called_once_with(context=ANY)
    SMTP.return_value.__enter__.return_value.login.assert_called_once_with(
        user.smtp_username, user.smtp_password
    )

    updated_user = (
        db.session.scalars(db.select(Username).filter_by(_username=user.primary_username.username))
        .one()
        .user
    )
    assert updated_user.smtp_server == new_smtp_settings["smtp_settings-smtp_server"]
    assert updated_user.smtp_port == new_smtp_settings["smtp_settings-smtp_port"]
    assert updated_user.smtp_username == new_smtp_settings["smtp_settings-smtp_username"]
    assert updated_user.smtp_password == new_smtp_settings["smtp_settings-smtp_password"]
    assert updated_user.smtp_encryption.value == new_smtp_settings["smtp_settings-smtp_encryption"]
    assert updated_user.smtp_sender == new_smtp_settings["smtp_settings-smtp_sender"]


@pytest.mark.usefixtures("_authenticated_user")
@patch("hushline.settings.notifications.is_safe_smtp_host", return_value=True)
@patch("hushline.email._SMTP_SSL")
def test_update_smtp_settings_ssl(
    SMTP: MagicMock,
    is_safe_smtp_host: MagicMock,
    client: FlaskClient,
    user: User,
) -> None:
    is_safe_smtp_host.return_value = True
    new_smtp_settings = {
        "custom_smtp_settings": True,
        "smtp_settings-smtp_server": "smtp.example.com",
        "smtp_settings-smtp_port": 465,
        "smtp_settings-smtp_username": "user@example.com",
        "smtp_settings-smtp_password": "securepassword123",
        "smtp_settings-smtp_encryption": "SSL",
        "smtp_settings-smtp_sender": "sender@example.com",
        EmailForwardingForm.submit.name: "",
    }

    response = client.post(
        url_for("settings.notifications"),
        data=new_smtp_settings,
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "👍 SMTP settings updated successfully." in response.text

    SMTP.assert_called_with(user.smtp_server, user.smtp_port, timeout=ANY)
    SMTP.return_value.__enter__.return_value.starttls.assert_not_called()
    SMTP.return_value.__enter__.return_value.login.assert_called_once_with(
        user.smtp_username, user.smtp_password
    )

    updated_user = (
        db.session.scalars(db.select(Username).filter_by(_username=user.primary_username.username))
        .one()
        .user
    )
    assert updated_user.smtp_server == new_smtp_settings["smtp_settings-smtp_server"]
    assert updated_user.smtp_port == new_smtp_settings["smtp_settings-smtp_port"]
    assert updated_user.smtp_username == new_smtp_settings["smtp_settings-smtp_username"]
    assert updated_user.smtp_password == new_smtp_settings["smtp_settings-smtp_password"]
    assert updated_user.smtp_encryption.value == new_smtp_settings["smtp_settings-smtp_encryption"]
    assert updated_user.smtp_sender == new_smtp_settings["smtp_settings-smtp_sender"]


@pytest.mark.usefixtures("_authenticated_user")
@pytest.mark.usefixtures("_pgp_user")
@patch("hushline.settings.notifications.is_safe_smtp_host", return_value=True)
@patch("hushline.email._SMTP")
def test_update_smtp_settings_default_forwarding(
    SMTP: MagicMock,
    is_safe_smtp_host: MagicMock,
    client: FlaskClient,
    user: User,
) -> None:
    is_safe_smtp_host.return_value = True
    new_smtp_settings = {
        "smtp_settings-smtp_encryption": "StartTLS",
        EmailForwardingForm.submit.name: "",
    }

    response = client.post(
        url_for("settings.notifications"),
        data=new_smtp_settings,
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "👍 SMTP settings updated successfully." in response.text

    SMTP.assert_not_called()
    SMTP.return_value.__enter__.return_value.starttls.assert_not_called()
    SMTP.return_value.__enter__.return_value.login.assert_not_called()

    updated_user = (
        db.session.scalars(db.select(Username).filter_by(_username=user.primary_username.username))
        .one()
        .user
    )
    assert updated_user.smtp_server is None
    assert updated_user.smtp_port is None
    assert updated_user.smtp_username is None
    assert updated_user.smtp_password is None
    assert updated_user.smtp_encryption.value == SMTPEncryption.default().value
    assert updated_user.smtp_sender is None


@pytest.mark.usefixtures("_authenticated_user")
def test_toggle_notifications_setting(client: FlaskClient, user: User) -> None:
    user.enable_email_notifications = False
    db.session.commit()

    response = client.post(
        url_for("settings.notifications"),
        data={
            ToggleNotificationsForm.submit.name: "",
            "enable_email_notifications": "y",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "👍 Email notifications enabled." in response.text
    assert user.enable_email_notifications


@pytest.mark.usefixtures("_authenticated_user")
def test_toggle_include_content_setting(client: FlaskClient, user: User) -> None:
    user.email_include_message_content = True
    db.session.commit()

    response = client.post(
        url_for("settings.notifications"),
        data={
            ToggleIncludeContentForm.submit.name: "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "👍 Email message content disabled." in response.text
    assert not user.email_include_message_content


@pytest.mark.usefixtures("_authenticated_user")
def test_toggle_encrypt_entire_body_setting(client: FlaskClient, user: User) -> None:
    user.email_encrypt_entire_body = False
    db.session.commit()

    response = client.post(
        url_for("settings.notifications"),
        data={
            ToggleEncryptEntireBodyForm.submit.name: "",
            "encrypt_entire_body": "y",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "👍 The entire body of email messages will be encrypted." in response.text
    assert user.email_encrypt_entire_body


@pytest.mark.usefixtures("_authenticated_user")
def test_toggle_recipient_enabled_setting(client: FlaskClient, user: User) -> None:
    with open("tests/test_pgp_key.txt") as file:
        pgp_key = file.read().strip()

    user.enable_email_notifications = True
    user.email = "primary@example.com"
    user.pgp_key = pgp_key
    db.session.commit()
    recipient = user.primary_notification_recipient
    assert recipient is not None
    assert recipient.enabled

    response = client.post(
        url_for("settings.notification_recipient", recipient_id=recipient.id),
        data={
            ToggleRecipientEnabledForm.submit.name: "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "👍 Notification recipient disabled." in response.text
    assert not recipient.enabled


@pytest.mark.usefixtures("_authenticated_user")
def test_notifications_invalid_post_returns_400(client: FlaskClient) -> None:
    response = client.post(
        url_for("settings.notifications"),
        data={"not_a_real_form": "1"},
        follow_redirects=True,
    )
    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_add_alias(app: Flask, client: FlaskClient, user: User) -> None:
    app.config["ALIAS_MODE"] = AliasMode.ALWAYS

    alias_username = str(uuid4())[0:12]
    response = client.post(
        url_for("settings.aliases"),
        data=form_to_data(
            NewAliasForm(
                data={
                    "username": alias_username,
                }
            )
        ),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Alias created successfully" in response.text

    alias = db.session.scalars(db.select(Username).filter_by(_username=alias_username)).one()
    assert not alias.is_primary
    assert alias.user_id == user.id


@pytest.mark.usefixtures("_authenticated_user")
def test_add_alias_fails_when_alias_mode_is_never(
    app: Flask, client: FlaskClient, user: User
) -> None:
    app.config["ALIAS_MODE"] = AliasMode.NEVER

    alias_username = str(uuid4())[0:12]
    response = client.post(
        url_for("settings.aliases"),
        data=form_to_data(
            NewAliasForm(
                data={
                    "username": alias_username,
                }
            )
        ),
        follow_redirects=True,
    )
    assert response.status_code == 400
    assert not db.session.scalars(
        db.select(Username).filter_by(_username=alias_username)
    ).one_or_none()


@pytest.mark.usefixtures("_authenticated_user")
def test_add_alias_not_exceed_max(
    app: Flask, client: FlaskClient, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    # patch to a small number for faster tests
    monkeypatch.setattr(User, "_PREMIUM_ALIAS_COUNT", 2)

    app.config["ALIAS_MODE"] = AliasMode.PREMIUM
    user.set_business_tier()

    # add up to the max number
    max_alises = user.max_aliases
    for _ in range(max_alises):
        alias_username = str(uuid4())[0:12]
        with app.test_request_context():
            form = NewAliasForm(
                data={
                    "username": alias_username,
                }
            )

        response = client.post(
            url_for("settings.aliases"),
            data=form_to_data(form),
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert db.session.scalars(
            db.select(Username).filter_by(_username=alias_username)
        ).one_or_none()

    # try adding one more
    alias_username = str(uuid4())[0:12]
    response = client.post(
        url_for("settings.aliases"),
        data=form_to_data(
            NewAliasForm(
                data={
                    "username": alias_username,
                }
            )
        ),
        follow_redirects=True,
    )
    assert response.status_code == 400
    assert (
        "⛔️ Your current subscription level does not allow the creation of more aliases."
        in response.text
    )
    assert not db.session.scalars(
        db.select(Username).filter_by(_username=alias_username)
    ).one_or_none()


@pytest.mark.usefixtures("_authenticated_user")
def test_add_alias_duplicate(client: FlaskClient, user: User) -> None:
    response = client.post(
        url_for("settings.aliases"),
        data=form_to_data(
            NewAliasForm(
                data={
                    "username": user.primary_username.username,
                }
            )
        ),
        follow_redirects=True,
    )
    assert "This username is already taken." in response.text
    assert db.session.scalar(db.func.count(Username.id)) == 1


@pytest.mark.usefixtures("_authenticated_user")
def test_add_alias_duplicate_case_insensitive(client: FlaskClient, user: User) -> None:
    response = client.post(
        url_for("settings.aliases"),
        data=form_to_data(
            NewAliasForm(
                data={
                    "username": user.primary_username.username.upper(),
                }
            )
        ),
        follow_redirects=True,
    )
    assert "This username is already taken." in response.text
    assert db.session.scalar(db.func.count(Username.id)) == 1


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_page_loads(client: FlaskClient, user: User, user_alias: Username) -> None:
    response = client.get(
        url_for("settings.alias", username_id=user_alias.id), follow_redirects=True
    )
    assert response.status_code == 200
    assert f"Alias: @{user_alias.username}" in response.text


@pytest.mark.usefixtures("_authenticated_user")
def test_delete_alias(client: FlaskClient, user: User, user_alias: Username) -> None:
    response = client.post(
        url_for("settings.delete_alias", username_id=user_alias.id),
        data=form_to_data(DeleteAliasForm()),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Alias deleted successfully" in response.text

    alias_row = db.session.scalars(db.select(Username).filter_by(id=user_alias.id)).one_or_none()
    assert alias_row is None


@pytest.mark.usefixtures("_authenticated_user")
def test_delete_alias_requires_csrf_token(
    app: Flask, client: FlaskClient, user_alias: Username
) -> None:
    prior_setting = app.config.get("WTF_CSRF_ENABLED")
    app.config["WTF_CSRF_ENABLED"] = True

    response = client.post(
        url_for("settings.delete_alias", username_id=user_alias.id),
        data={DeleteAliasForm.submit.name: ""},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert db.session.get(Username, user_alias.id) is not None

    app.config["WTF_CSRF_ENABLED"] = prior_setting


@pytest.mark.usefixtures("_authenticated_user")
def test_delete_account(
    client: FlaskClient, user: User, message: Message, authentication_log: AuthenticationLog
) -> None:
    # save these because SqlAlchemy is too smart about nullifying them on deletion
    user_id = user.id
    username_id = user.primary_username.id
    msg_id = message.id

    resp = client.post(url_for("settings.delete_account"), follow_redirects=True)
    assert resp.status_code == 200
    assert "Your account and all related information have been deleted." in resp.text
    assert db.session.scalars(db.select(User).filter_by(id=user_id)).one_or_none() is None
    assert db.session.scalars(db.select(Username).filter_by(id=username_id)).one_or_none() is None
    assert db.session.scalars(db.select(Message).filter_by(id=msg_id)).one_or_none() is None


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_change_display_name(client: FlaskClient, user: User, user_alias: Username) -> None:
    new_display_name = (user_alias.display_name or "") + "_NEW"

    response = client.post(
        url_for("settings.alias", username_id=user_alias.id),
        data={
            "display_name": new_display_name,
            "update_display_name": "",  # html form
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Display name updated successfully" in response.text

    updated_user = db.session.scalars(
        db.select(Username).filter_by(_username=user_alias.username)
    ).one()
    assert updated_user.display_name == new_display_name


@pytest.mark.usefixtures("_authenticated_user")
def test_change_bio(client: FlaskClient, user: User) -> None:
    data = {
        "bio": str(uuid4()),
        "update_bio": "",  # html form
    }

    for i in range(1, 5):
        data[f"extra_field_label{i}"] = str(uuid4())
        data[f"extra_field_value{i}"] = str(uuid4())

    response = client.post(
        url_for("settings.profile"),
        data=data,
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Bio and fields updated successfully" in response.text

    updated_user = db.session.scalars(
        db.select(Username).filter_by(_username=user.primary_username.username)
    ).one()
    assert updated_user.bio == data["bio"]

    for i in range(1, 5):
        label = f"extra_field_label{i}"
        value = f"extra_field_value{i}"
        assert getattr(updated_user, label) == data[label]
        assert getattr(updated_user, value) == data[value]


@pytest.mark.usefixtures("_authenticated_user")
def test_change_bio_invalid_post_renders_error_and_preserves_submitted_bio(
    client: FlaskClient, user: User
) -> None:
    oversized_bio = "x" * 251
    original_bio = user.primary_username.bio

    response = client.post(
        url_for("settings.profile"),
        data={"bio": oversized_bio, "update_bio": ""},
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text
    assert "Field cannot be longer than 250 characters." in response.text

    db.session.refresh(user.primary_username)
    assert user.primary_username.bio == original_bio

    soup = BeautifulSoup(response.data, "html.parser")
    bio_input = soup.find("textarea", attrs={"id": "bio"})
    assert bio_input is not None
    assert bio_input.text == oversized_bio


@pytest.mark.usefixtures("_authenticated_user")
def test_change_account_category(client: FlaskClient, user: User) -> None:
    response = client.post(
        url_for("settings.profile"),
        data={
            "account_category": AccountCategory.DEVELOPER.value,
            "bio": user.primary_username.bio or "",
            "update_bio": "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Bio and fields updated successfully" in response.text

    db.session.refresh(user)
    assert user.account_category == AccountCategory.DEVELOPER.value


@pytest.mark.usefixtures("_authenticated_user")
def test_change_account_category_rejects_invalid_value(client: FlaskClient, user: User) -> None:
    response = client.post(
        url_for("settings.profile"),
        data={
            "account_category": "not-a-real-category",
            "bio": user.primary_username.bio or "",
            "update_bio": "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 400
    assert "Invalid account category." in response.text

    db.session.refresh(user)
    assert user.account_category is None


@pytest.mark.usefixtures("_authenticated_user")
def test_change_profile_location(client: FlaskClient, user: User) -> None:
    response = client.post(
        url_for("settings.profile"),
        data={
            "country": "US",
            "city": "Chicago",
            "subdivision": "IL",
            "bio": user.primary_username.bio or "",
            "update_bio": "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Bio and fields updated successfully" in response.text

    db.session.refresh(user)
    assert user.country == "United States"
    assert user.city == "Chicago"
    assert user.subdivision == "Illinois"


@pytest.mark.usefixtures("_authenticated_user")
def test_change_profile_location_clears_incomplete_dependency_chain(
    client: FlaskClient, user: User
) -> None:
    user.country = "United States"
    user.city = "Chicago"
    user.subdivision = "Illinois"
    db.session.commit()

    response = client.post(
        url_for("settings.profile"),
        data={
            "country": "",
            "bio": user.primary_username.bio or "",
            "update_bio": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Bio and fields updated successfully" in response.text

    db.session.refresh(user)
    assert user.country is None
    assert user.city is None
    assert user.subdivision is None


@pytest.mark.usefixtures("_authenticated_user")
def test_change_profile_location_clears_city_when_city_field_is_omitted(
    client: FlaskClient, user: User
) -> None:
    user.country = "United States"
    user.city = "Chicago"
    user.subdivision = "Illinois"
    db.session.commit()

    response = client.post(
        url_for("settings.profile"),
        data={
            "country": "US",
            "subdivision": "IL",
            "bio": user.primary_username.bio or "",
            "update_bio": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Bio and fields updated successfully" in response.text

    db.session.refresh(user)
    assert user.country == "United States"
    assert user.subdivision == "Illinois"
    assert user.city is None


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_states_endpoint_returns_country_scoped_options(client: FlaskClient) -> None:
    response = client.get(
        url_for("settings.profile_states"),
        query_string={"country": "US"},
    )
    assert response.status_code == 200
    assert response.is_json

    payload = response.get_json()
    assert payload is not None
    assert any(
        option["value"] == "IL" and option["label"] == "Illinois" for option in payload["states"]
    )


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_cities_endpoint_returns_state_scoped_options(client: FlaskClient) -> None:
    response = client.get(
        url_for("settings.profile_cities"),
        query_string={"country": "US", "subdivision": "IL"},
    )
    assert response.status_code == 200
    assert response.is_json

    payload = response.get_json()
    assert payload is not None
    assert any(option["label"] == "Chicago" for option in payload["cities"])


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_change_bio(client: FlaskClient, user: User, user_alias: Username) -> None:
    data = {
        "bio": str(uuid4()),
        "update_bio": "",  # html form
    }

    for i in range(1, 5):
        data[f"extra_field_label{i}"] = str(uuid4())
        data[f"extra_field_value{i}"] = str(uuid4())

    response = client.post(
        url_for("settings.alias", username_id=user_alias.id),
        data=data,
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Bio and fields updated successfully" in response.text

    updated_user = db.session.scalars(
        db.select(Username).filter_by(_username=user_alias.username)
    ).one()
    assert updated_user.bio == data["bio"]

    for i in range(1, 5):
        label = f"extra_field_label{i}"
        value = f"extra_field_value{i}"
        assert getattr(updated_user, label) == data[label]
        assert getattr(updated_user, value) == data[value]


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_change_bio_invalid_post_renders_error_and_preserves_submitted_bio(
    client: FlaskClient, user_alias: Username
) -> None:
    oversized_bio = "x" * 251
    original_bio = user_alias.bio

    response = client.post(
        url_for("settings.alias", username_id=user_alias.id),
        data={"bio": oversized_bio, "update_bio": ""},
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text
    assert "Field cannot be longer than 250 characters." in response.text

    db.session.refresh(user_alias)
    assert user_alias.bio == original_bio

    soup = BeautifulSoup(response.data, "html.parser")
    bio_input = soup.find("textarea", attrs={"id": "bio"})
    assert bio_input is not None
    assert bio_input.text == oversized_bio


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_change_bio_preserves_account_category(
    client: FlaskClient, user: User, user_alias: Username
) -> None:
    user.account_category = AccountCategory.JOURNALIST.value
    db.session.commit()

    response = client.post(
        url_for("settings.alias", username_id=user_alias.id),
        data={
            "bio": str(uuid4()),
            "update_bio": "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200

    db.session.refresh(user)
    assert user.account_category == AccountCategory.JOURNALIST.value


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_change_bio_preserves_account_location(
    client: FlaskClient, user: User, user_alias: Username
) -> None:
    user.country = "United States"
    user.city = "Chicago"
    user.subdivision = "Illinois"
    db.session.commit()

    response = client.post(
        url_for("settings.alias", username_id=user_alias.id),
        data={
            "bio": str(uuid4()),
            "update_bio": "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200

    db.session.refresh(user)
    assert user.country == "United States"
    assert user.city == "Chicago"
    assert user.subdivision == "Illinois"


@pytest.mark.usefixtures("_authenticated_user")
def test_change_directory_visibility(client: FlaskClient, user: User) -> None:
    original_visibility = user.primary_username.show_in_directory
    resp = client.post(
        url_for("settings.profile"),
        data={
            "show_in_directory": not original_visibility,
            "update_directory_visibility": "",  # html form
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Directory visibility updated successfully" in resp.text
    assert db.session.scalar(
        db.select(Username.show_in_directory).filter_by(id=user.primary_username.id)
    )


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_change_directory_visibility(
    client: FlaskClient, user: User, user_alias: Username
) -> None:
    original_visibility = user_alias.show_in_directory
    resp = client.post(
        url_for("settings.alias", username_id=user_alias.id),
        data={
            "show_in_directory": not original_visibility,
            "update_directory_visibility": "",  # html form
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Directory visibility updated successfully" in resp.text
    assert db.session.scalar(db.select(Username.show_in_directory).filter_by(id=user_alias.id))


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_brand_primary_color(client: FlaskClient, admin: User) -> None:
    color = "#acab00"
    resp = client.post(
        url_for("settings.branding"),
        data=form_to_data(UpdateBrandPrimaryColorForm(data={"brand_primary_hex_color": color})),
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Brand primary color updated successfully" in resp.text

    soup = BeautifulSoup(resp.text, "html.parser")
    styles = soup.find_all("style")
    assert styles  # sensibility check
    for style in styles:
        style_text = style.get_text()
        if (
            f"--color-brand: {color};" in style_text
            and f"--color-brand: oklch(from {color} l c h);" in style_text
        ):
            break
    else:
        pytest.fail("Brand color CSS not updated in response <style>")

    setting = db.session.get(OrganizationSetting, OrganizationSetting.BRAND_PRIMARY_COLOR)
    assert setting is not None
    assert setting.value == color


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_brand_app_name(client: FlaskClient, admin: User) -> None:
    name = "h4cK3rZ"
    resp = client.post(
        url_for("settings.branding"),
        data=form_to_data(UpdateBrandAppNameForm(data={"brand_app_name": name})),
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Brand app name updated successfully" in resp.text

    soup = BeautifulSoup(resp.text, "html.parser")
    h1s = soup.select("header h1")
    assert h1s  # sensibility check
    for h1 in h1s:
        if name in h1.string:
            break
    else:
        pytest.fail("Brand name not updated in header <h1>")

    setting = db.session.get(OrganizationSetting, OrganizationSetting.BRAND_NAME)
    assert setting is not None
    assert setting.value == name


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_brand_logo(client: FlaskClient, admin: User) -> None:
    # 1x1 pixel white png
    png = ONE_PIXEL_WHITE_PNG

    resp = client.post(
        url_for("settings.branding"),
        data={
            "logo": (BytesIO(png), "wat.png"),
            UpdateBrandLogoForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert "Brand logo updated successfully" in resp.text

    soup = BeautifulSoup(resp.text, "html.parser")
    imgs = soup.select("header img")
    assert imgs  # sensibility check
    logo_url = url_for("storage.public", path=OrganizationSetting.BRAND_LOGO_VALUE)
    for img in imgs:
        if img.attrs.get("src") == logo_url:
            break
    else:
        pytest.fail("Brand logo not updated in header <img>")

    setting = db.session.get(OrganizationSetting, OrganizationSetting.BRAND_LOGO)
    assert setting is not None
    assert setting.value == OrganizationSetting.BRAND_LOGO_VALUE

    # check the file got uploaded and is accessible
    resp = client.get(logo_url, follow_redirects=True)
    assert resp.status_code == 200
    assert resp.data == png

    resp = client.post(
        url_for("settings.branding"),
        data=form_to_data(DeleteBrandLogoForm()),
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Brand logo deleted" in resp.text

    # check the file is not accessible
    resp = client.get(logo_url, follow_redirects=True)
    assert resp.status_code == 404


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_brand_logo_requires_file(client: FlaskClient) -> None:
    resp = client.post(
        url_for("settings.branding"),
        data={UpdateBrandLogoForm.submit.name: ""},
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    assert resp.status_code == 400
    assert "This field is required" in resp.text
    assert db.session.get(OrganizationSetting, OrganizationSetting.BRAND_LOGO) is None


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_splash_logo_does_not_change_brand_logo(client: FlaskClient, admin: User) -> None:
    # 1x1 pixel white png
    png = ONE_PIXEL_WHITE_PNG
    OrganizationSetting.upsert(OrganizationSetting.BRAND_SPLASH_SCREEN_ENABLED, True)
    db.session.commit()

    brand_resp = client.post(
        url_for("settings.branding"),
        data={
            "logo": (BytesIO(png), "brand.png"),
            UpdateBrandLogoForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert brand_resp.status_code == 200
    assert "Brand logo updated successfully" in brand_resp.text

    resp = client.post(
        url_for("settings.branding"),
        data={
            "logo": (BytesIO(png), "splash.png"),
            UpdateSplashLogoForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert "Splash logo updated successfully" in resp.text

    brand_logo_url = url_for("storage.public", path=OrganizationSetting.BRAND_LOGO_VALUE)
    splash_logo_url = url_for("storage.public", path=OrganizationSetting.BRAND_SPLASH_LOGO_VALUE)
    soup = BeautifulSoup(resp.text, "html.parser")
    assert soup.select_one(f'header img[src="{brand_logo_url}"]')
    splash = soup.find(id="first-load-splash")
    assert splash is not None
    assert splash.get("data-splash-skip-seen-mark") == "true"
    splash_logo = splash.find("img", class_="first-load-splash-logo")
    assert splash_logo is not None
    splash_logo_src = splash_logo.get("src")
    assert splash_logo_src is not None
    assert splash_logo_src.startswith(f"{splash_logo_url}?v=")

    brand_setting = db.session.get(OrganizationSetting, OrganizationSetting.BRAND_LOGO)
    splash_setting = db.session.get(OrganizationSetting, OrganizationSetting.BRAND_SPLASH_LOGO)
    splash_cache_buster = db.session.get(
        OrganizationSetting, OrganizationSetting.BRAND_SPLASH_LOGO_CACHE_BUSTER
    )
    assert brand_setting is not None
    assert brand_setting.value == OrganizationSetting.BRAND_LOGO_VALUE
    assert splash_setting is not None
    assert splash_setting.value == OrganizationSetting.BRAND_SPLASH_LOGO_VALUE
    assert splash_cache_buster is not None
    assert splash_cache_buster.value

    resp = client.get(splash_logo_src, follow_redirects=True)
    assert resp.status_code == 200
    assert resp.data == png

    resp = client.get(url_for("settings.branding"))
    assert resp.status_code == 200
    soup = BeautifulSoup(resp.text, "html.parser")
    splash = soup.find(id="first-load-splash")
    assert splash is not None
    assert splash.get("data-splash-skip-seen-mark") == "false"

    resp = client.post(
        url_for("settings.branding"),
        data=form_to_data(DeleteSplashLogoForm()),
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Splash logo deleted" in resp.text
    soup = BeautifulSoup(resp.text, "html.parser")
    assert soup.select_one(f'header img[src="{brand_logo_url}"]')
    splash = soup.find(id="first-load-splash")
    assert splash is not None
    assert splash.find("img", src=brand_logo_url)
    assert db.session.get(OrganizationSetting, OrganizationSetting.BRAND_LOGO) is not None
    assert db.session.get(OrganizationSetting, OrganizationSetting.BRAND_SPLASH_LOGO) is None
    assert (
        db.session.get(OrganizationSetting, OrganizationSetting.BRAND_SPLASH_LOGO_CACHE_BUSTER)
        is None
    )

    resp = client.get(brand_logo_url, follow_redirects=True)
    assert resp.status_code == 200
    resp = client.get(splash_logo_url, follow_redirects=True)
    assert resp.status_code == 404


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_splash_logo_requires_file(client: FlaskClient) -> None:
    resp = client.post(
        url_for("settings.branding"),
        data={UpdateSplashLogoForm.submit.name: ""},
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    assert resp.status_code == 400
    assert "This field is required" in resp.text
    assert db.session.get(OrganizationSetting, OrganizationSetting.BRAND_SPLASH_LOGO) is None
    assert (
        db.session.get(OrganizationSetting, OrganizationSetting.BRAND_SPLASH_LOGO_CACHE_BUSTER)
        is None
    )


@pytest.mark.usefixtures("_authenticated_admin")
def test_toggle_splash_screen(client: FlaskClient) -> None:
    assert OrganizationSetting.fetch_one(OrganizationSetting.BRAND_SPLASH_SCREEN_ENABLED) is False

    resp = client.post(
        url_for("settings.branding"),
        data={
            "splash_screen_enabled": True,
            ToggleSplashScreenForm.submit.name: "",
        },
    )
    assert resp.status_code == 200
    assert "Splash screen enabled" in resp.text
    assert 'data-splash-skip-seen-mark="true"' in resp.text

    setting = db.session.get(OrganizationSetting, OrganizationSetting.BRAND_SPLASH_SCREEN_ENABLED)
    assert setting is not None
    assert setting.value is True

    resp = client.get(url_for("settings.branding"))
    assert resp.status_code == 200
    assert 'id="first-load-splash"' in resp.text
    assert 'data-splash-skip-seen-mark="false"' in resp.text
    assert 'id="splash-logo"' in resp.text

    resp = client.post(
        url_for("settings.branding"),
        data={ToggleSplashScreenForm.submit.name: ""},
    )
    assert resp.status_code == 200
    assert "Splash screen disabled" in resp.text

    setting = db.session.get(OrganizationSetting, OrganizationSetting.BRAND_SPLASH_SCREEN_ENABLED)
    assert setting is not None
    assert setting.value is False
    assert 'id="splash-logo"' not in resp.text


@pytest.mark.usefixtures("_authenticated_admin")
def test_enable_disable_guidance(client: FlaskClient, admin: User) -> None:
    # Enable guidance
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "show_user_guidance": True,
            UserGuidanceForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert "User guidance enabled" in resp.text

    # Check that it's enabled in org settings
    assert OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_ENABLED) is True

    # Check that the guidance settings are show
    resp = client.get(url_for("settings.guidance"))
    assert resp.status_code == 200
    assert "Prompt Content" in resp.text

    # Disable guidance
    resp = client.post(
        url_for("settings.guidance"),
        data={
            UserGuidanceForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert "User guidance disabled" in resp.text

    # Check that it's disabled in org settings
    assert OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_ENABLED) is False

    # Check that the guidance settings are not shown
    resp = client.get(url_for("settings.guidance"))
    assert resp.status_code == 200
    assert "Prompt Content" not in resp.text


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_guidance_emergency_exit(client: FlaskClient, admin: User) -> None:
    # Enable guidance
    client.post(
        url_for("settings.guidance"),
        data={
            "show_user_guidance": True,
            UserGuidanceForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    # Update exit button
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "exit_button_text": "wikipedia!",
            "exit_button_link": "https://wikipedia.org",
            UserGuidanceEmergencyExitForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert "Emergency exit button updated successfully" in resp.text

    # Check that it's updated in org settings
    assert (
        OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_EXIT_BUTTON_TEXT) == "wikipedia!"
    )
    assert (
        OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_EXIT_BUTTON_LINK)
        == "https://wikipedia.org"
    )


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_guidance_emergency_exit_requires_url(client: FlaskClient, admin: User) -> None:
    # Enable guidance
    client.post(
        url_for("settings.guidance"),
        data={
            "show_user_guidance": True,
            UserGuidanceForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    # Update exit button with invalid link
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "exit_button_text": "foo",
            "exit_button_link": "bar",
            UserGuidanceEmergencyExitForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400

    # Check that it's not updated in org settings
    assert OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_EXIT_BUTTON_TEXT) != "foo"
    assert OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_EXIT_BUTTON_LINK) != "bar"


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_guidance_prompts(client: FlaskClient, admin: User) -> None:
    # Enable guidance
    client.post(
        url_for("settings.guidance"),
        data={
            "show_user_guidance": True,
            UserGuidanceForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    # Update the first prompt
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "heading_text": "prompt 1",
            "prompt_text": "prompt 1",
            "index": 0,
            UserGuidancePromptContentForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200

    # Check that it's updated in org settings
    assert len(OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_PROMPTS)) == 1

    # Add a new prompt
    resp = client.post(
        url_for("settings.guidance"),
        data={
            UserGuidanceAddPromptForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    # Check that it's updated in org settings
    assert len(OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_PROMPTS)) == 2

    # Update the second prompt
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "heading_text": "prompt 2",
            "prompt_text": "prompt 2",
            "index": 1,
            UserGuidancePromptContentForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200

    # Add a new prompt
    resp = client.post(
        url_for("settings.guidance"),
        data={
            UserGuidanceAddPromptForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    # Update the third prompt
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "heading_text": "prompt 3",
            "prompt_text": "prompt 3",
            "index": 2,
            UserGuidancePromptContentForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200

    # Check that it's updated in org settings
    prompts = OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_PROMPTS)
    assert len(prompts) == 3
    assert prompts[0]["heading_text"] == "prompt 1"
    assert prompts[1]["heading_text"] == "prompt 2"
    assert prompts[2]["heading_text"] == "prompt 3"

    # Delete the second prompt
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "index": 1,
            UserGuidancePromptContentForm.delete_submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    # Check that it's updated in org settings
    prompts = OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_PROMPTS)
    assert len(prompts) == 2
    assert prompts[0]["heading_text"] == "prompt 1"
    assert prompts[1]["heading_text"] == "prompt 3"


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_guidance_prompt_accepts_expanded_length(client: FlaskClient, admin: User) -> None:
    client.post(
        url_for("settings.guidance"),
        data={
            "show_user_guidance": True,
            UserGuidanceForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    prompt_text = "x" * 1280
    resp = client.post(
        url_for("settings.guidance"),
        data={
            "heading_text": "prompt 1",
            "prompt_text": prompt_text,
            "index": 0,
            UserGuidancePromptContentForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200

    prompts = OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_PROMPTS)
    assert prompts[0]["prompt_text"] == prompt_text

    resp = client.get(url_for("settings.guidance"))
    assert resp.status_code == 200

    soup = BeautifulSoup(resp.data, "html.parser")
    prompt_field = soup.find("textarea", attrs={"name": "prompt_text"})
    assert prompt_field is not None
    assert prompt_field.get("maxlength") == "1280"


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_guidance_prompt_rejects_text_over_expanded_length(
    client: FlaskClient, admin: User
) -> None:
    client.post(
        url_for("settings.guidance"),
        data={
            "show_user_guidance": True,
            UserGuidanceForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    original_prompt_text = "safe prompt"
    client.post(
        url_for("settings.guidance"),
        data={
            "heading_text": "prompt 1",
            "prompt_text": original_prompt_text,
            "index": 0,
            UserGuidancePromptContentForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )

    resp = client.post(
        url_for("settings.guidance"),
        data={
            "heading_text": "prompt 1",
            "prompt_text": "x" * 1281,
            "index": 0,
            UserGuidancePromptContentForm.submit.name: "",
        },
        follow_redirects=True,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in resp.text

    prompts = OrganizationSetting.fetch_one(OrganizationSetting.GUIDANCE_PROMPTS)
    assert prompts[0]["prompt_text"] == original_prompt_text


@pytest.mark.usefixtures("_authenticated_admin")
def test_directory_heading(client: FlaskClient, admin: User) -> None:
    settings_resp = client.get(url_for("settings.branding"))
    assert settings_resp.status_code == 200
    settings_soup = BeautifulSoup(settings_resp.text, "html.parser")
    heading_field = settings_soup.find("input", attrs={"name": "heading"})
    assert heading_field is not None
    assert heading_field["value"] == "Directory"

    alert = "<script>alert(1)</script>"
    uuid = str(uuid4())
    custom_heading = f"Secure Contact Directory & {alert} {uuid}"
    resp = client.post(
        url_for("settings.branding"),
        data={
            "heading": f"  {custom_heading}  ",
            UpdateDirectoryHeadingForm.submit.name: "",
        },
    )
    assert resp.status_code == 200
    assert "Directory heading updated" in resp.text

    val = OrganizationSetting.fetch_one(OrganizationSetting.DIRECTORY_HEADING)
    assert val == custom_heading

    resp = client.get(url_for("directory"))
    assert resp.status_code == 200
    assert uuid in resp.text
    assert alert not in resp.text
    assert "Secure Contact Directory &amp;" in resp.text
    assert "&lt;script&gt;" in resp.text


@pytest.mark.usefixtures("_authenticated_admin")
def test_directory_heading_reset_to_default(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hushline.settings.branding.UpdateDirectoryHeadingForm.validate",
        lambda *_a, **_k: True,
    )
    OrganizationSetting.upsert(OrganizationSetting.DIRECTORY_HEADING, "to be cleared")
    db.session.commit()

    resp = client.post(
        url_for("settings.branding"),
        data={"heading": "   ", UpdateDirectoryHeadingForm.submit.name: ""},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Directory heading was reset to defaults" in resp.text
    assert OrganizationSetting.fetch_one(OrganizationSetting.DIRECTORY_HEADING) == "Directory"


@pytest.mark.usefixtures("_authenticated_admin")
def test_directory_heading_reset_aborts_when_multiple_rows_would_delete(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hushline.settings.branding.UpdateDirectoryHeadingForm.validate",
        lambda *_a, **_k: True,
    )

    class _Result:
        rowcount = 2

    monkeypatch.setattr(
        "hushline.settings.branding.db.session.execute", lambda *_a, **_k: _Result()
    )

    resp = client.post(
        url_for("settings.branding"),
        data={"heading": "", UpdateDirectoryHeadingForm.submit.name: ""},
        follow_redirects=False,
    )
    assert resp.status_code == 503


@pytest.mark.usefixtures("_authenticated_admin")
def test_directory_intro_text(client: FlaskClient, admin: User) -> None:
    alert = "<script>alert(1)</stript>"
    uuid = str(uuid4())
    data = alert + " " + uuid
    resp = client.post(
        url_for("settings.branding"),
        data={
            "markdown": data,
            UpdateDirectoryTextForm.submit.name: "",
        },
    )
    assert resp.status_code == 200
    assert "Directory intro text updated" in resp.text

    val = OrganizationSetting.fetch_one(OrganizationSetting.DIRECTORY_INTRO_TEXT)
    assert val == data

    resp = client.get(url_for("directory"))
    assert resp.status_code == 200
    assert uuid in resp.text
    assert alert not in resp.text
    assert "&lt;script&gt;" in resp.text


@pytest.mark.usefixtures("_authenticated_admin")
def test_directory_intro_text_reset_to_default(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hushline.settings.branding.UpdateDirectoryTextForm.validate",
        lambda *_a, **_k: True,
    )
    OrganizationSetting.upsert(OrganizationSetting.DIRECTORY_INTRO_TEXT, "to be cleared")
    db.session.commit()

    resp = client.post(
        url_for("settings.branding"),
        data={"markdown": "   ", UpdateDirectoryTextForm.submit.name: ""},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Directory intro text was reset to defaults" in resp.text
    assert OrganizationSetting.fetch_one(OrganizationSetting.DIRECTORY_INTRO_TEXT) is None


@pytest.mark.usefixtures("_authenticated_admin")
def test_directory_intro_text_reset_aborts_when_multiple_rows_would_delete(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hushline.settings.branding.UpdateDirectoryTextForm.validate",
        lambda *_a, **_k: True,
    )

    class _Result:
        rowcount = 2

    monkeypatch.setattr(
        "hushline.settings.branding.db.session.execute", lambda *_a, **_k: _Result()
    )

    resp = client.post(
        url_for("settings.branding"),
        data={"markdown": "", UpdateDirectoryTextForm.submit.name: ""},
        follow_redirects=False,
    )
    assert resp.status_code == 503


@pytest.mark.usefixtures("_authenticated_admin")
def test_homepage_user(client: FlaskClient, user: User, admin: User) -> None:
    resp = client.post(
        url_for("settings.branding"),
        data={
            "username": user.primary_username.username,
            SetHomepageUsernameForm.submit.name: "",
        },
    )
    assert resp.status_code == 200
    assert "Homepage set to user " in resp.text

    assert (
        OrganizationSetting.fetch_one(OrganizationSetting.HOMEPAGE_USER_NAME)
        == user.primary_username.username
    )

    # "log out" the user
    with client.session_transaction() as session:
        session.clear()

    resp = client.get(url_for("index"))
    assert resp.status_code == 302
    assert resp.headers["Location"] == url_for("profile", username=user.primary_username.username)

    # "log in" the user to make the change
    with client.session_transaction() as session:
        session["user_id"] = admin.id
        session["session_id"] = admin.session_id
        session["username"] = admin.primary_username.username
        session["is_authenticated"] = True

    resp = client.post(
        url_for("settings.branding"),
        data={
            SetHomepageUsernameForm.delete_submit.name: "",
        },
    )
    assert resp.status_code == 200, resp.text
    assert "Homepage reset to default" in resp.text

    assert OrganizationSetting.fetch_one(OrganizationSetting.HOMEPAGE_USER_NAME) is None

    # "log out" the user
    with client.session_transaction() as session:
        session.clear()

    resp = client.get(url_for("index"))
    assert resp.status_code == 302
    assert resp.headers["Location"] == url_for("directory")


@pytest.mark.usefixtures("_authenticated_admin")
def test_homepage_reset_when_already_default(client: FlaskClient) -> None:
    resp = client.post(
        url_for("settings.branding"),
        data={SetHomepageUsernameForm.delete_submit.name: ""},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Homepage reset to default" in resp.text


@pytest.mark.usefixtures("_authenticated_admin")
def test_homepage_reset_multiple_rows_error(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Result:
        rowcount = 2

    monkeypatch.setattr(
        "hushline.settings.branding.db.session.execute", lambda *_a, **_k: _Result()
    )

    resp = client.post(
        url_for("settings.branding"),
        data={SetHomepageUsernameForm.delete_submit.name: ""},
        follow_redirects=True,
    )
    assert resp.status_code == 500
    assert "setting could not reset" in resp.text


@pytest.mark.usefixtures("_authenticated_user")
def test_index_clears_invalid_session_user(client: FlaskClient) -> None:
    with client.session_transaction() as session:
        session["user_id"] = 999999
        session["session_id"] = "invalid-session-id"
        session["is_authenticated"] = True

    resp = client.get(url_for("index"), follow_redirects=True)
    assert resp.status_code == 200
    assert "🫥 User not found. Please log in again." in resp.text


def test_index_warns_when_homepage_username_missing(client: FlaskClient, user: User) -> None:
    OrganizationSetting.upsert(OrganizationSetting.HOMEPAGE_USER_NAME, "missing-user")
    db.session.commit()

    resp = client.get(url_for("index"))
    assert resp.status_code == 302
    assert resp.headers["Location"] == url_for("directory")


@pytest.mark.usefixtures("_authenticated_user")
def test_index_redirects_authenticated_user_to_inbox(client: FlaskClient) -> None:
    resp = client.get(url_for("index"))
    assert resp.status_code == 302
    assert resp.headers["Location"] == url_for("inbox")


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_profile_header(client: FlaskClient, admin: User) -> None:
    template_str = "{{ display_name_or_username }} {{ display_name }} {{ username }}"
    resp = client.post(
        url_for("settings.branding"),
        data={
            "template": template_str,
            UpdateProfileHeaderForm.submit.name: "",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Profile header template updated successfully" in resp.text
    assert (
        OrganizationSetting.fetch_one(OrganizationSetting.BRAND_PROFILE_HEADER_TEMPLATE)
        == template_str
    )

    resp = client.post(
        url_for("settings.branding"),
        data={
            "template": "{{ INVALID SYNAX AHHHH !!!! }}",
            UpdateProfileHeaderForm.submit.name: "",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in resp.text
    assert (
        OrganizationSetting.fetch_one(OrganizationSetting.BRAND_PROFILE_HEADER_TEMPLATE)
        == template_str
    )

    resp = client.post(
        url_for("settings.branding"),
        data={
            "template": "",
            UpdateProfileHeaderForm.submit.name: "",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Profile header template reset to default" in resp.text
    assert (
        db.session.scalars(
            db.select(OrganizationSetting).filter_by(
                key=OrganizationSetting.BRAND_PROFILE_HEADER_TEMPLATE
            )
        ).one_or_none()
        is None
    )


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_profile_header_reset_when_already_default(client: FlaskClient) -> None:
    resp = client.post(
        url_for("settings.branding"),
        data={"template": "", UpdateProfileHeaderForm.submit.name: ""},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Profile header template reset to default" in resp.text


@pytest.mark.usefixtures("_authenticated_admin")
def test_update_profile_header_reset_multiple_rows_error(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Result:
        rowcount = 2

    monkeypatch.setattr(
        "hushline.settings.branding.db.session.execute", lambda *_a, **_k: _Result()
    )

    resp = client.post(
        url_for("settings.branding"),
        data={"template": "", UpdateProfileHeaderForm.submit.name: ""},
        follow_redirects=False,
    )
    assert resp.status_code == 302


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_fields_enabled(client: FlaskClient, app: Flask, user: User) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    resp = client.get(url_for("settings.profile_fields"))
    assert resp.status_code == 302


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_fields_disabled(client: FlaskClient, app: Flask, user: User) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.PREMIUM
    resp = client.get(url_for("settings.profile_fields"))
    assert resp.status_code == 401


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_fields_enabled(
    client: FlaskClient, app: Flask, user: User, user_alias: Username
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    resp = client.get(url_for("settings.alias_fields", username_id=user_alias.id))
    assert resp.status_code == 302


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_fields_disabled(
    client: FlaskClient, app: Flask, user: User, user_alias: Username
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.PREMIUM
    resp = client.get(url_for("settings.alias_fields", username_id=user_alias.id))
    assert resp.status_code == 401


@pytest.mark.usefixtures("_authenticated_admin")
def test_hide_donate_button(client: FlaskClient, app: Flask, admin: User) -> None:
    # precondition
    setting = OrganizationSetting.query.filter_by(
        key=OrganizationSetting.HIDE_DONATE_BUTTON
    ).one_or_none()
    assert setting is None or setting.value is False

    resp = client.post(
        url_for("settings.branding"),
        data={"hide_button": True, ToggleDonateButtonForm.submit.name: ""},
    )
    assert resp.status_code == 200
    assert "Donate button set to hidden" in resp.text, resp.text

    setting = OrganizationSetting.query.filter_by(key=OrganizationSetting.HIDE_DONATE_BUTTON).one()
    assert setting.value is True

    resp = client.post(url_for("settings.branding"), data={ToggleDonateButtonForm.submit.name: ""})
    assert resp.status_code == 200
    assert "Donate button set to visible" in resp.text, resp.text

    setting = OrganizationSetting.query.filter_by(key=OrganizationSetting.HIDE_DONATE_BUTTON).one()
    assert setting.value is False


@pytest.mark.usefixtures("_authenticated_user")
def test_encryption_post_invalid_form_returns_400(client: FlaskClient, app: Flask) -> None:
    app.config["WTF_CSRF_ENABLED"] = True
    response = client.post(url_for("settings.encryption"), data={}, follow_redirects=False)
    assert response.status_code == 400


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_route_missing_alias_returns_404(client: FlaskClient) -> None:
    response = client.get(url_for("settings.alias", username_id=999999), follow_redirects=False)
    assert response.status_code == 404


@pytest.mark.usefixtures("_authenticated_user")
def test_delete_alias_missing_alias_returns_404(client: FlaskClient) -> None:
    response = client.post(
        url_for("settings.delete_alias", username_id=999999),
        data=form_to_data(DeleteAliasForm()),
        follow_redirects=False,
    )
    assert response.status_code == 404


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_fields_missing_alias_redirects_index(client: FlaskClient) -> None:
    response = client.post(
        url_for("settings.alias_fields", username_id=999999), follow_redirects=False
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith(url_for("settings.aliases"))


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_route_invalid_post_returns_400(
    client: FlaskClient, app: Flask, user_alias: Username
) -> None:
    app.config["WTF_CSRF_ENABLED"] = True
    response = client.post(
        url_for("settings.alias", username_id=user_alias.id),
        data={},
        follow_redirects=False,
    )
    assert response.status_code == 400


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_fields_post_uses_handle_field_post_result(
    client: FlaskClient, app: Flask, user_alias: Username, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    monkeypatch.setattr(
        "hushline.settings.aliases.handle_field_post",
        lambda _alias, _field_form=None: ("handled", 201),
    )
    response = client.post(
        url_for("settings.alias_fields", username_id=user_alias.id),
        data={"any": "value"},
        follow_redirects=False,
    )
    assert response.status_code == 201


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_route_raises_if_primary_username_missing(client: FlaskClient, user: User) -> None:
    user.primary_username.is_primary = False
    db.session.commit()

    response = client.get(url_for("settings.profile"), follow_redirects=False)
    assert response.status_code == 500


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_fields_raises_if_primary_username_missing(client: FlaskClient, user: User) -> None:
    user.primary_username.is_primary = False
    db.session.commit()

    response = client.get(url_for("settings.profile_fields"), follow_redirects=False)
    assert response.status_code == 500


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_invalid_post_returns_400(client: FlaskClient, app: Flask) -> None:
    app.config["WTF_CSRF_ENABLED"] = True
    response = client.post(url_for("settings.profile"), data={}, follow_redirects=False)
    assert response.status_code == 400


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_renders_business_price_with_two_decimals(client: FlaskClient) -> None:
    business_tier = db.session.scalars(db.select(Tier).filter_by(name="Business")).one()
    business_tier.monthly_amount = 2055
    db.session.commit()
    response = client.get(url_for("settings.profile"), follow_redirects=False)
    assert response.status_code == 200
    assert "$20.55/mo to unlock more features!" in response.text


def test_business_tier_display_price_returns_empty_when_tier_missing() -> None:
    with patch("hushline.settings.profile.Tier.business_tier", return_value=None):
        assert _business_tier_display_price() == ""


def test_business_tier_display_price_omits_decimal_for_whole_dollars() -> None:
    with patch(
        "hushline.settings.profile.Tier.business_tier",
        return_value=type("TierStub", (), {"monthly_amount": 2000})(),
    ):
        assert _business_tier_display_price() == "20"


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_fields_post_uses_handle_field_post_result(
    client: FlaskClient, app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    monkeypatch.setattr(
        "hushline.settings.profile.handle_field_post",
        lambda _username, _field_form=None: ("handled", 202),
    )
    response = client.post(
        url_for("settings.profile_fields"),
        data={"any": "value"},
        follow_redirects=False,
    )
    assert response.status_code == 202


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_fields_invalid_add_post_renders_errors_without_creating_field(
    client: FlaskClient, app: Flask, user: User
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    user.primary_username.create_default_field_defs()
    original_count = len(user.primary_username.message_fields)

    response = client.post(
        url_for("settings.profile_fields"),
        data={"label": "", "field_type": FieldType.TEXT.value, "add_field": ""},
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text

    db.session.refresh(user.primary_username)
    assert len(user.primary_username.message_fields) == original_count

    soup = BeautifulSoup(response.data, "html.parser")
    new_field_form = soup.select_one(".field-form-new form")
    assert new_field_form is not None
    assert "This field is required." in new_field_form.text

    profile_action = url_for("settings.profile")
    display_name_input = soup.select_one("input[name='display_name']")
    assert display_name_input is not None
    assert display_name_input.find_parent("form")["action"] == profile_action

    directory_toggle = soup.select_one("input[name='show_in_directory']")
    assert directory_toggle is not None
    assert directory_toggle.find_parent("form")["action"] == profile_action

    bio_input = soup.select_one("textarea[name='bio']")
    assert bio_input is not None
    assert bio_input.find_parent("form")["action"] == profile_action


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_fields_invalid_update_post_renders_errors_without_updating_field(
    client: FlaskClient, app: Flask, user: User
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    user.primary_username.create_default_field_defs()
    field = user.primary_username.message_fields[0]
    original_label = field.label

    response = client.post(
        url_for("settings.profile_fields"),
        data={
            "id": str(field.id),
            "label": "",
            "field_type": field.field_type.value,
            "update_field": "",
        },
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text

    db.session.refresh(field)
    assert field.label == original_label

    soup = BeautifulSoup(response.data, "html.parser")
    existing_field_form = soup.select_one(f".field-form-{field.id} form")
    assert existing_field_form is not None
    assert "This field is required." in existing_field_form.text


@pytest.mark.usefixtures("_authenticated_user")
def test_profile_fields_invalid_delete_post_renders_errors_without_deleting_field(
    client: FlaskClient, app: Flask, user: User
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    user.primary_username.create_default_field_defs()
    field = user.primary_username.message_fields[0]

    response = client.post(
        url_for("settings.profile_fields"),
        data={"id": str(field.id), "delete_field": ""},
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text
    assert db.session.get(FieldDefinition, field.id) is not None

    soup = BeautifulSoup(response.data, "html.parser")
    existing_field_form = soup.select_one(f".field-form-{field.id} form")
    assert existing_field_form is not None
    assert "This field is required." in existing_field_form.text


@pytest.mark.usefixtures("_authenticated_user")
def test_alias_fields_invalid_add_post_renders_errors_without_creating_field(
    client: FlaskClient, app: Flask, user_alias: Username
) -> None:
    app.config["FIELDS_MODE"] = FieldsMode.ALWAYS
    user_alias.create_default_field_defs()
    original_count = len(user_alias.message_fields)

    response = client.post(
        url_for("settings.alias_fields", username_id=user_alias.id),
        data={"label": "", "field_type": FieldType.TEXT.value, "add_field": ""},
        follow_redirects=True,
    )

    assert response.status_code == 400
    assert "⛔️ Your submitted form could not be processed." in response.text

    db.session.refresh(user_alias)
    assert len(user_alias.message_fields) == original_count

    soup = BeautifulSoup(response.data, "html.parser")
    new_field_form = soup.select_one(".field-form-new form")
    assert new_field_form is not None
    assert "This field is required." in new_field_form.text


@pytest.mark.usefixtures("_authenticated_user")
@pytest.mark.parametrize(("protocol", "port"), [("StartTLS", 587), ("SSL", 465)])
@pytest.mark.parametrize(
    "failure",
    [
        smtplib.SMTPAuthenticationError(535, b"Authentication failed"),
        smtplib.SMTPNotSupportedError("Authentication is not supported"),
        smtplib.SMTPServerDisconnected("Server disconnected"),
        ssl.SSLCertVerificationError("Certificate verification failed"),
        ConnectionRefusedError("Connection refused"),
        TimeoutError("Connection timed out"),
    ],
)
def test_new_account_custom_smtp_connection_failure_preserves_settings(
    client: FlaskClient,
    user: User,
    protocol: str,
    port: int,
    failure: Exception,
) -> None:
    assert user.smtp_server is None
    assert user.pgp_key is None
    with (
        patch("hushline.settings.notifications.is_safe_smtp_host", return_value=True),
        patch("hushline.settings.notifications.create_smtp_config") as create_config,
    ):
        create_config.return_value.smtp_login.return_value.__enter__.side_effect = failure
        response = client.post(
            url_for("settings.notifications"),
            data={
                "custom_smtp_settings": "y",
                "smtp_settings-smtp_server": "smtp.example.com",
                "smtp_settings-smtp_port": port,
                "smtp_settings-smtp_username": "user@example.com",
                "smtp_settings-smtp_password": "synthetic-password",
                "smtp_settings-smtp_sender": "sender@example.com",
                "smtp_settings-smtp_encryption": protocol,
                EmailForwardingForm.submit.name: "",
            },
        )
    assert response.status_code == 400
    assert "Unable to validate SMTP connection settings." in response.text
    assert "synthetic-password" not in response.text
    db.session.refresh(user)
    assert user.smtp_server is None
    assert user.smtp_password is None


@pytest.mark.usefixtures("_authenticated_user")
@pytest.mark.parametrize(("protocol", "port"), [("SSL", 465), ("StartTLS", 587)])
def test_custom_smtp_multiple_unreachable_addresses_do_not_kill_worker(
    client: FlaskClient,
    user: User,
    protocol: str,
    port: int,
) -> None:
    elapsed = 0.0
    sockets = []

    def make_socket(*args: object) -> MagicMock:
        sock = MagicMock()
        sock.gettimeout.return_value = 10.0
        sock.settimeout.side_effect = lambda value: setattr(sock.gettimeout, "return_value", value)

        def connect(address: object) -> None:
            nonlocal elapsed
            elapsed += sock.gettimeout()
            if elapsed >= 30:
                raise SystemExit("simulated Gunicorn worker timeout")
            raise TimeoutError("TCP connect timed out")

        sock.connect.side_effect = connect
        sockets.append(sock)
        return sock

    addresses = [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port))
    ] * 4
    with (
        patch("hushline.email.socket.getaddrinfo", return_value=addresses),
        patch("hushline.email.socket.socket", side_effect=make_socket),
        patch("hushline.email.time.monotonic", side_effect=lambda: elapsed),
    ):
        response = client.post(
            url_for("settings.notifications"),
            data={
                "custom_smtp_settings": "y",
                "smtp_settings-smtp_server": "smtp.example.com",
                "smtp_settings-smtp_port": port,
                "smtp_settings-smtp_username": "user@example.com",
                "smtp_settings-smtp_password": "synthetic-password",
                "smtp_settings-smtp_sender": "sender@example.com",
                "smtp_settings-smtp_encryption": protocol,
                EmailForwardingForm.submit.name: "",
            },
        )
    assert response.status_code == 400
    assert "Unable to validate SMTP connection settings." in response.text
    assert elapsed <= 10
    assert all(sock.close.called for sock in sockets)
    db.session.refresh(user)
    assert user.smtp_server is None
