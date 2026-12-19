# IMPORTS ################################################################################ IMPORTS #

# Standard library
import base64
import http
import datetime
import time
import unittest

# Installed
import flask
from flask import get_flashed_messages
import flask_mail
import pytest

# Own
import tests
import dds_web
from dds_web import db
import dds_web.security.project_user_keys
from dds_web.security.auth import (
    decrypt_and_verify_token_signature,
    extract_encrypted_token_sensitive_content,
)
from dds_web.security.tokens import encrypted_jwt_token
from tests.test_login_web import successful_web_login


# TESTS #################################################################################### TESTS #

# Partial Token #################################################################### Partial Token #


def test_auth_check_statuscode_401_missing_info(client):
    """
    Test that the token endpoint called without parameters returns 401/UNAUTHORIZED
    """

    # No params, no auth
    response = client.get(
        tests.DDSEndpoint.ENCRYPTED_TOKEN,
        headers=tests.DEFAULT_HEADER,
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Missing or incorrect credentials" in response_json.get("message")


def test_auth_no_username_check_statuscode_401_incorrect_info(client):
    """Test that the token endpoint called with blank username and password returns 401/UNAUTHORIZED."""

    response = client.get(
        tests.DDSEndpoint.ENCRYPTED_TOKEN,
        auth=tests.UserAuth(tests.USER_CREDENTIALS["nouser"]).as_tuple(),
        headers=tests.DEFAULT_HEADER,
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Missing or incorrect credentials" == response_json.get("message")


def test_auth_no_password_check_statuscode_401_incorrect_info(client):
    """Test that the token endpoint called with empty password returns 401/UNAUTHORIZED"""

    response = client.get(
        tests.DDSEndpoint.ENCRYPTED_TOKEN,
        auth=tests.UserAuth(tests.USER_CREDENTIALS["nopassword"]).as_tuple(),
        headers=tests.DEFAULT_HEADER,
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Missing or incorrect credentials" == response_json.get("message")


def test_auth_incorrect_username_check_statuscode_401_incorrect_info(client):
    """Test that the token endpoint called with incorrect username returns 401/UNAUTHORIZED"""

    response = client.get(
        tests.DDSEndpoint.ENCRYPTED_TOKEN,
        auth=("", "password"),
        headers=tests.DEFAULT_HEADER,
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Missing or incorrect credentials" == response_json.get("message")


def test_auth_correct_credentials(client):
    """Test that the token endpoint called correctly returns a token and sends an email."""

    with unittest.mock.patch.object(flask_mail.Mail, "send") as mock_mail_send:
        response = client.get(
            tests.DDSEndpoint.ENCRYPTED_TOKEN,
            auth=("researchuser", "password"),
            headers=tests.DEFAULT_HEADER,
        )
        assert mock_mail_send.call_count == 1
    assert response.status_code == http.HTTPStatus.OK

    # Shouldn't send an email shortly after the first
    with unittest.mock.patch.object(flask_mail.Mail, "send") as mock_mail_send:
        response = client.get(
            tests.DDSEndpoint.ENCRYPTED_TOKEN,
            auth=("researchuser", "password"),
            headers=tests.DEFAULT_HEADER,
        )
        assert mock_mail_send.call_count == 0


@pytest.mark.parametrize("encoding", ["latin-1", "utf-8"])
def test_auth_correct_credentials_non_ascii_password(client, encoding):
    """Users with non-ASCII passwords can get a token, whichever way the client encodes them.

    requests (used by the CLI) encodes Basic Auth credentials as Latin-1. Werkzeug's
    flask.request.authorization only accepts UTF-8 and is None for those, which used
    to cause a 500 after the password had been verified.
    """
    username = "nonasciiuser"
    password = "Lösenordet123!Åä"

    user = dds_web.database.models.ResearchUser(
        username=username, password=password, name="Non ASCII User"
    )
    user.emails.append(dds_web.database.models.Email(email="nonascii@example.com", primary=True))
    db.session.add(user)
    db.session.commit()

    credentials = base64.b64encode(f"{username}:{password}".encode(encoding)).decode("ascii")
    with unittest.mock.patch.object(flask_mail.Mail, "send") as mock_mail_send:
        response = client.get(
            tests.DDSEndpoint.ENCRYPTED_TOKEN,
            headers={"Authorization": f"Basic {credentials}", **tests.DEFAULT_HEADER},
        )
        assert mock_mail_send.call_count == 1
    assert response.status_code == http.HTTPStatus.OK

    # The password in the token must be the one that was verified, so that it
    # can unlock the user's private key later on.
    # Encrypted token (JWE) that the CLI stores and sends with every request.
    token = response.json["token"]
    # Decrypt the token and check that its sensitive content ("sen_con") is
    # exactly the password, non-ASCII characters included.
    assert extract_encrypted_token_sensitive_content(token, username) == password
    # Derive the user key from that password (Argon2 with the user's kd_salt) and
    # decrypt the user's private key with it (AES-GCM). Returns None on a wrong key.
    assert dds_web.security.project_user_keys.__decrypt_user_private_key_via_token(user, token)


def test_encrypted_token_returns_503_when_mail_dns_fails(client):
    """If sending the HOTP email fails (DNS / SMTP / socket layer), the
    /user/encrypted_token endpoint must return 503 with a clear message,
    not 500. Mirrors the behavior of the web /login redirect-with-flash
    fix on the API side.
    """
    import socket as _socket

    with unittest.mock.patch.object(
        flask_mail.Mail,
        "send",
        side_effect=_socket.gaierror(-3, "Try again"),
    ) as mock_mail_send:
        response = client.get(
            tests.DDSEndpoint.ENCRYPTED_TOKEN,
            auth=("researchuser", "password"),
            headers=tests.DEFAULT_HEADER,
        )
        assert mock_mail_send.call_count == 1

    assert response.status_code == http.HTTPStatus.SERVICE_UNAVAILABLE
    assert "one-time code" in (response.json or {}).get("message", "").lower()


def test_encrypted_token_returns_503_when_smtp_fails(client):
    """smtplib.SMTPException is also caught and surfaced as 503."""
    import smtplib as _smtplib

    with unittest.mock.patch.object(
        flask_mail.Mail,
        "send",
        side_effect=_smtplib.SMTPException("relay rejected"),
    ):
        response = client.get(
            tests.DDSEndpoint.ENCRYPTED_TOKEN,
            auth=("researchuser", "password"),
            headers=tests.DEFAULT_HEADER,
        )

    assert response.status_code == http.HTTPStatus.SERVICE_UNAVAILABLE


def test_encrypted_token_retry_after_mail_failure_actually_sends(client):
    """Regression: a failed mail.send on /user/encrypted_token must roll back
    the HOTP state so that an immediate retry reaches mail.send again, instead
    of being silenced by the 15-minute cooldown branch in send_hotp_email.
    """
    import socket as _socket

    # First call: mail.send fails -> 503, HOTP state must be rolled back.
    with unittest.mock.patch.object(
        flask_mail.Mail,
        "send",
        side_effect=_socket.gaierror(-3, "Try again"),
    ) as mock_first:
        response_1 = client.get(
            tests.DDSEndpoint.ENCRYPTED_TOKEN,
            auth=("researchuser", "password"),
            headers=tests.DEFAULT_HEADER,
        )
        assert mock_first.call_count == 1
    assert response_1.status_code == http.HTTPStatus.SERVICE_UNAVAILABLE

    # Immediate retry: mail.send must be called again (not silenced by cooldown).
    with unittest.mock.patch.object(flask_mail.Mail, "send") as mock_second:
        response_2 = client.get(
            tests.DDSEndpoint.ENCRYPTED_TOKEN,
            auth=("researchuser", "password"),
            headers=tests.DEFAULT_HEADER,
        )
        assert (
            mock_second.call_count == 1
        ), "Retry after mail failure must reach mail.send, not be silenced by cooldown"
    assert response_2.status_code == http.HTTPStatus.OK


# Second Factor ################################################################### Second Factor #


def test_auth_second_factor_empty(client):
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers={
            "Authorization": f"Bearer made.up.token.long.version",
            **tests.DEFAULT_HEADER,
        },
    )

    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert "Invalid token" == response_json.get("message")


# HOTP ##################################################################################### HOTP #


def test_auth_second_factor_incorrect_token(client):
    """
    Test that the two_factor endpoint called with incorrect partial token returns 401/UNAUTHORIZED
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])

    hotp_token = user_auth.fetch_hotp()

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers={
            "Authorization": f"Bearer made.up.token.long.version",
            **tests.DEFAULT_HEADER,
        },
        json={"HOTP": hotp_token.decode()},
    )

    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid token" == response_json.get("message")


def test_auth_second_factor_incorrect_hotp_counter_statuscode_401_unauthorized(client):
    """Test that the second_factor endpoint with wrong hotp counter returns 401/UNAUTHORIZED"""
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])

    hotp_token_old = user_auth.fetch_hotp()
    hotp_token_new = user_auth.fetch_hotp()

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"HOTP": hotp_token_old.decode()},
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid one-time authentication code." == response_json.get("message")


def test_auth_second_factor_incorrect_token(client):
    """
    Test that the two_factor endpoint called with a password_reset token returns 401/UNAUTHORIZED and
    does not send a mail.
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])

    hotp_token = user_auth.fetch_hotp()

    reset_token = encrypted_jwt_token(
        username="researchuser",
        sensitive_content=None,
        expires_in=datetime.timedelta(
            seconds=3600,
        ),
        additional_claims={"rst": "pwd"},
    )

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers={
            "Authorization": f"Bearer {reset_token}",
            **tests.DEFAULT_HEADER,
        },
        json={"HOTP": hotp_token.decode()},
    )

    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid token" == response_json.get("message")


def test_auth_second_factor_expired_hotp_statuscode_401_unauthorized(client):
    """Test that the second_factor endpoint with expired hotp returns 401/UNAUTHORIZED"""
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    hotp_token = user_auth.fetch_hotp()
    user = dds_web.database.models.User.query.filter_by(username=user_auth.username).first()
    user.hotp_issue_time = datetime.datetime.now() - datetime.timedelta(minutes=15, seconds=1)
    db.session.commit()

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"HOTP": hotp_token.decode()},
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid one-time authentication code." == response_json.get("message")


def test_auth_second_factor_correctauth_check_statuscode_200_correct_info(client):
    """Test that the second_factor endpoint called with everything correct returns 200/OK"""
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    hotp_token = user_auth.fetch_hotp()
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"HOTP": hotp_token.decode()},
    )
    assert response.status_code == http.HTTPStatus.OK
    response_json = response.json
    assert response_json.get("token")
    claims = decrypt_and_verify_token_signature(response_json.get("token"))
    print(claims)
    assert claims["sub"] == "researchuser"


def test_auth_second_factor_correctauth_reused_hotp_401_unauthorized(client):
    """Test that the token endpoint called with an already used hotp returns 401/UNAUTHORIZED"""
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    hotp_token = user_auth.fetch_hotp()
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"HOTP": hotp_token.decode()},
    )
    assert response.status_code == http.HTTPStatus.OK

    # Reuse the same hotp token
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"HOTP": hotp_token.decode()},
    )

    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid one-time authentication code." == response_json.get("message")


# TOTP ##################################################################################### TOTP #


def test_request_totp_activation(client):
    """Request TOTP activation for a user and activate TOTP"""

    user = dds_web.database.models.User.query.filter_by(username="researchuser").first()
    assert not user.totp_enabled
    assert not user.totp_initiated

    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    token = tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client)
    response = client.post(
        tests.DDSEndpoint.TOTP_ACTIVATION,
        headers=token,
    )
    assert response.status_code == http.HTTPStatus.OK
    assert response.json.get("message")
    assert (
        "Please check your email and follow the attached link to activate two-factor with authenticator app."
        == response.json.get("message")
    )

    totp_token = encrypted_jwt_token(
        username="researchuser",
        sensitive_content=None,
        expires_in=datetime.timedelta(
            seconds=3600,
        ),
        additional_claims={"act": "totp"},
    )

    form_token = successful_web_login(client, user_auth)

    response = client.get(
        f"{tests.DDSEndpoint.ACTIVATE_TOTP_WEB}{totp_token}",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            **tests.DEFAULT_HEADER,
        },
        data={
            "csrf_token": form_token,
        },
        follow_redirects=True,
    )
    assert user.totp_initiated
    assert not user.totp_enabled
    response = client.post(
        f"{tests.DDSEndpoint.ACTIVATE_TOTP_WEB}{totp_token}",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            **tests.DEFAULT_HEADER,
        },
        data={
            "csrf_token": form_token,
            "totp": user.totp_object().generate(time.time()),
        },
        follow_redirects=True,
    )
    assert user.totp_enabled


def test_request_totp_activation_error(client):
    """Request TOTP activation - fails to verify"""

    user = dds_web.database.models.User.query.filter_by(username="researchuser").first()
    assert not user.totp_enabled
    assert not user.totp_initiated

    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    token = tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client)
    response = client.post(
        tests.DDSEndpoint.TOTP_ACTIVATION,
        headers=token,
    )
    assert response.status_code == http.HTTPStatus.OK
    assert response.json.get("message")
    assert (
        "Please check your email and follow the attached link to activate two-factor with authenticator app."
        == response.json.get("message")
    )

    totp_token = encrypted_jwt_token(
        username="researchuser",
        sensitive_content=None,
        expires_in=datetime.timedelta(
            seconds=3600,
        ),
        additional_claims={"act": "totp"},
    )

    form_token = successful_web_login(client, user_auth)

    response = client.get(
        f"{tests.DDSEndpoint.ACTIVATE_TOTP_WEB}{totp_token}",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            **tests.DEFAULT_HEADER,
        },
        data={
            "csrf_token": form_token,
        },
        follow_redirects=True,
    )
    assert user.totp_initiated
    assert not user.totp_enabled

    # user.verify_TOTP raises
    # 1st -> Authentication error
    # 2nd -> AccessDeniedError
    with unittest.mock.patch.object(
        dds_web.database.models.User,
        "verify_TOTP",
        side_effect=(
            dds_web.security.auth.AuthenticationError(),
            dds_web.security.auth.AccessDeniedError(),
        ),
    ):
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            **tests.DEFAULT_HEADER,
        }
        data = {
            "csrf_token": form_token,
            "totp": user.totp_object().generate(time.time()),
        }

        # auth error
        response = client.post(
            f"{tests.DDSEndpoint.ACTIVATE_TOTP_WEB}{totp_token}",
            headers=headers,
            data=data,
            follow_redirects=True,
        )

        assert "Invalid two-factor authentication code." in get_flashed_messages()

        # access denied error
        response = client.post(
            f"{tests.DDSEndpoint.ACTIVATE_TOTP_WEB}{totp_token}",
            headers=headers,
            data=data,
            follow_redirects=True,
        )
        assert (
            "Your account has been deactivated. You cannot use the DDS." in get_flashed_messages()
        )

    assert not user.totp_enabled


@pytest.fixture()
def totp_for_user(client):
    """Create a user with TOTP enabled and return TOTP object"""
    user = dds_web.database.models.User.query.filter_by(username="researchuser").first()
    user.setup_totp_secret()
    user.activate_totp()
    return user.totp_object()


def test_auth_second_factor_TOTP_incorrect_token(client, totp_for_user):
    """
    Test that the two_factor endpoint called with incorrect partial token returns 401/UNAUTHORIZED
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])

    totp_token = totp_for_user.generate(time.time())

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers={"Authorization": f"Bearer made.up.token.long.version", **tests.DEFAULT_HEADER},
        json={"TOTP": totp_token.decode()},
    )

    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid token" == response_json.get("message")


def test_auth_second_factor_TOTP_correct_token(client, totp_for_user):
    """
    Test that the two_factor endpoint called with correct token returns 200/OK
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])

    totp_token = totp_for_user.generate(time.time())

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"TOTP": totp_token.decode()},
    )

    assert response.status_code == http.HTTPStatus.OK
    response_json = response.json
    assert response_json.get("token")
    claims = decrypt_and_verify_token_signature(response_json.get("token"))
    print(claims)
    assert claims["sub"] == "researchuser"


def test_auth_second_factor_TOTP_reused_token(client, totp_for_user):
    """
    Test that the two_factor endpoint called with a reused token returns 401/UNAUTHORIZED
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    totp_token = totp_for_user.generate(time.time())
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"TOTP": totp_token.decode()},
    )

    # Reuse the same totp token
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"TOTP": totp_token.decode()},
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert (
        "Authentications with time-based token need to be at least 90 seconds apart."
        == response_json.get("message")
    )


def test_auth_second_factor_TOTP_expired_token(client, totp_for_user):
    """
    Test that the two_factor endpoint called with an expired token returns 401/UNAUTHORIZED
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    # Token from one hour ago
    totp_token = totp_for_user.generate(time.time() - 3600)
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"TOTP": totp_token.decode()},
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid time-based token." == response_json.get("message")


def test_auth_second_factor_TOTP_incorrect_token(client, totp_for_user):
    """
    Test that the two_factor endpoint called with a password_reset token returns 401/UNAUTHORIZED and
    does not send a mail.
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])

    totp_token = totp_for_user.generate(time.time())

    reset_token = encrypted_jwt_token(
        username="researchuser",
        sensitive_content=None,
        expires_in=datetime.timedelta(
            seconds=3600,
        ),
        additional_claims={"rst": "pwd"},
    )

    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers={"Authorization": f"Bearer {reset_token}", **tests.DEFAULT_HEADER},
        json={"TOTP": totp_token.decode()},
    )

    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid token" == response_json.get("message")


def test_auth_second_factor_TOTP_use_invalid_HOTP_token(client, totp_for_user):
    """
    Test that the two_factor endpoint for a TOTP activated user called with a HOTP token returns 400/BAD REQUEST
    """
    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    hotp_token = user_auth.fetch_hotp()
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"HOTP": hotp_token.decode()},
    )

    assert response.status_code == http.HTTPStatus.BAD_REQUEST
    assert (
        "Your account is setup to use time-based one-time authentication codes, but you entered a one-time authentication code from email."
        == response.json
    )


def test_hotp_activation(client, totp_for_user):
    """Test hotp reactivation for a user using TOTP and activate HOTP"""

    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    user = dds_web.database.models.User.query.filter_by(username="researchuser").first()
    assert user.totp_enabled

    user_auth = tests.UserAuth(tests.USER_CREDENTIALS["researcher"])
    response = client.post(
        tests.DDSEndpoint.HOTP_ACTIVATION,
        headers=tests.DEFAULT_HEADER,
        auth=user_auth.as_tuple(),
    )
    assert response.status_code == http.HTTPStatus.OK
    assert response.json.get("message")
    assert (
        "Please check your email and follow the attached link to activate two-factor with email."
        == response.json.get("message")
    )

    # Activation on web
    token = encrypted_jwt_token(
        username="researchuser",
        sensitive_content=None,
        expires_in=datetime.timedelta(
            seconds=3600,
        ),
        additional_claims={"act": "hotp"},
    )

    response = client.post(
        f"{tests.DDSEndpoint.ACTIVATE_HOTP_WEB}{token}",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
        },
        follow_redirects=True,
    )
    assert response.status_code == http.HTTPStatus.OK
    assert not user.totp_enabled

    # Try logging in with hotp
    hotp_token = user_auth.fetch_hotp()
    response = client.get(
        tests.DDSEndpoint.SECOND_FACTOR,
        headers=user_auth.partial_token(client),
        json={"HOTP": hotp_token.decode()},
    )
    assert response.status_code == http.HTTPStatus.OK


# Token Authentication ##################################################### Token Authentication #


def test_auth_incorrect_token_without_periods(client):
    """Test that a malformatted token returns unauthorized"""

    # Fetch the project public key as an example
    response = client.get(
        tests.DDSEndpoint.PROJ_PUBLIC,
        query_string={"project": "public_project_id"},
        headers={
            "Authorization": "Bearer " + "madeuptoken",
            **tests.DEFAULT_HEADER,
        },
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid token" == response_json.get("message")


def test_auth_incorrect_token_with_periods(client):
    """Test that a made up token returns 401/UNAUTHORIZED"""

    # Fetch the project public key as an example
    response = client.get(
        tests.DDSEndpoint.PROJ_PUBLIC,
        query_string={"project": "public_project_id"},
        headers={
            "Authorization": "Bearer made.up.token.long.version",
            **tests.DEFAULT_HEADER,
        },
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid token" == response_json.get("message")


def test_auth_expired_encrypted_token(client):
    """Test that an encrypted expired token returns 401/UNAUTHORIZED"""

    token = dds_web.api.user.encrypted_jwt_token(
        username="researchuser", sensitive_content=None, expires_in=datetime.timedelta(hours=-2)
    )
    # Fetch the project public key as an example
    response = client.get(
        tests.DDSEndpoint.PROJ_PUBLIC,
        query_string={"project": "public_project_id"},
        headers={
            "Authorization": f"Bearer {token}",
            **tests.DEFAULT_HEADER,
        },
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Expired token" == response_json.get("message")


def test_auth_token_wrong_secret_key_encrypted_token(client):
    """Test that an encrypted token signed with the wrong key returns 401/UNAUTHORIZED"""

    old_secret = flask.current_app.config.get("SECRET_KEY")
    flask.current_app.config["SECRET_KEY"] = "XX" * 16
    token = dds_web.api.user.encrypted_jwt_token(
        username="researchuser", sensitive_content=None, expires_in=datetime.timedelta(hours=-2)
    )
    # reset secret key
    flask.current_app.config["SECRET_KEY"] = old_secret

    # Fetch the project public key as an example
    response = client.get(
        tests.DDSEndpoint.PROJ_PUBLIC,
        query_string={"project": "public_project_id"},
        headers={
            "Authorization": f"Bearer {token}",
            **tests.DEFAULT_HEADER,
        },
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Invalid token" == response_json.get("message")
