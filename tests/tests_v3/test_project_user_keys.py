import http
import uuid
import argon2
import itertools
import typing
import fcntl
import hashlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest.mock

import flask
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.padding import MGF1, OAEP
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from cryptography.hazmat.primitives.hashes import SHA256

import dds_web
import tests.tests_v3 as tests
from dds_web.database import models
from dds_web.errors import (
    KeySetupError,
    KeyOperationError,
    KeyNotFoundError,
    SensitiveContentMissingError,
)
from dds_web.security.project_user_keys import (
    generate_invite_key_pair,
    generate_user_key_pair,
    share_project_private_key,
    verify_and_transfer_invite_to_user,
    update_user_keys_for_password_change,
)
from dds_web.security.tokens import encrypted_jwt_token
from dds_web.utils import timestamp
from tests.test_user_delete import user_from_email


def __padding():
    return OAEP(
        mgf=MGF1(algorithm=SHA256()),
        algorithm=SHA256(),
        label=None,
    )


def verify_list_items_not_equal(lst: typing.List):
    """Confirm that none of the items matches another."""
    for a, b in itertools.combinations(lst, 2):
        assert a != b


def test_derive_key_ok(client):
    """Test the key derivation with the same settings for argon2."""
    from dds_web.security.project_user_keys import __derive_key
    from dds_web.config import Config

    # Get config
    config = Config()

    # Get user
    user = models.User.query.first()
    password = "password"

    # Derive key
    derived_key_1 = argon2.low_level.hash_secret_raw(
        secret=password.encode(),
        salt=user.kd_salt,
        time_cost=config.ARGON_TIME_COST_KD,
        memory_cost=config.ARGON_MEMORY_COST_KD,
        parallelism=config.ARGON_PARALLELISM_KD,
        hash_len=config.ARGON_HASH_LENGTH_KD,
        type=config.ARGON_TYPE_KD,
    )

    derived_key_2 = __derive_key(user, password)
    assert derived_key_1 == derived_key_2


def test_derive_key_changed_settings(client):
    """Test the key derivation with changed settings."""
    from dds_web.security.project_user_keys import __derive_key
    from dds_web.config import Config

    # Get config
    config = Config()

    # Get user
    user = models.User.query.first()
    password = "password"

    # Derive key - correct
    derived_key_1 = __derive_key(user, password)

    # Derive key - changed time cost
    derived_key_2 = argon2.low_level.hash_secret_raw(
        secret=password.encode(),
        salt=user.kd_salt,
        time_cost=3,
        memory_cost=config.ARGON_MEMORY_COST_KD,
        parallelism=config.ARGON_PARALLELISM_KD,
        hash_len=config.ARGON_HASH_LENGTH_KD,
        type=config.ARGON_TYPE_KD,
    )
    verify_list_items_not_equal(lst=[derived_key_1, derived_key_2])

    # Derive key - changed memory cost
    derived_key_3 = argon2.low_level.hash_secret_raw(
        secret=password.encode(),
        salt=user.kd_salt,
        time_cost=config.ARGON_TIME_COST_KD,
        memory_cost=0x40000,
        parallelism=config.ARGON_PARALLELISM_KD,
        hash_len=config.ARGON_HASH_LENGTH_KD,
        type=config.ARGON_TYPE_KD,
    )

    verify_list_items_not_equal(lst=[derived_key_1, derived_key_2, derived_key_3])

    # Derive key - changed parallelism
    derived_key_4 = argon2.low_level.hash_secret_raw(
        secret=password.encode(),
        salt=user.kd_salt,
        time_cost=config.ARGON_TIME_COST_KD,
        memory_cost=config.ARGON_MEMORY_COST_KD,
        parallelism=4,
        hash_len=config.ARGON_HASH_LENGTH_KD,
        type=config.ARGON_TYPE_KD,
    )

    verify_list_items_not_equal(lst=[derived_key_1, derived_key_2, derived_key_3, derived_key_4])

    # Derive key - changed hash len
    derived_key_5 = argon2.low_level.hash_secret_raw(
        secret=password.encode(),
        salt=user.kd_salt,
        time_cost=config.ARGON_TIME_COST_KD,
        memory_cost=config.ARGON_MEMORY_COST_KD,
        parallelism=config.ARGON_PARALLELISM_KD,
        hash_len=16,
        type=config.ARGON_TYPE_KD,
    )

    verify_list_items_not_equal(
        lst=[derived_key_1, derived_key_2, derived_key_3, derived_key_4, derived_key_5]
    )

    # Derive key - changed type
    derived_key_6 = argon2.low_level.hash_secret_raw(
        secret=password.encode(),
        salt=user.kd_salt,
        time_cost=config.ARGON_TIME_COST_KD,
        memory_cost=config.ARGON_MEMORY_COST_KD,
        parallelism=config.ARGON_PARALLELISM_KD,
        hash_len=config.ARGON_HASH_LENGTH_KD,
        type=argon2.Type.I,
    )

    verify_list_items_not_equal(
        lst=[
            derived_key_1,
            derived_key_2,
            derived_key_3,
            derived_key_4,
            derived_key_5,
            derived_key_6,
        ]
    )


def test_derive_key_limits_concurrent_derivations(client, tmp_path, monkeypatch):
    """Test that no more than ARGON_MAX_CONCURRENT_KD keys are derived at the same time."""
    from dds_web.security.project_user_keys import __derive_key

    # Use separate slot files and allow two derivations at a time
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setitem(flask.current_app.config, "ARGON_MAX_CONCURRENT_KD", 2)
    app = flask.current_app._get_current_object()
    user = models.User.query.first()

    # Slow derivation that counts how many run at the same time
    lock = threading.Lock()
    running = []
    counts = []

    def slow_hash_secret_raw(secret, **kwargs):
        with lock:
            running.append(secret)
            counts.append(len(running))
        time.sleep(0.2)
        with lock:
            running.remove(secret)
        return hashlib.sha256(secret).digest()

    derived_keys = {}

    def derive(password):
        with app.app_context():
            derived_keys[password] = __derive_key(user, password)

    passwords = [f"password{number}" for number in range(6)]
    with unittest.mock.patch("argon2.low_level.hash_secret_raw", side_effect=slow_hash_secret_raw):
        threads = [threading.Thread(target=derive, args=(password,)) for password in passwords]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert max(counts) == 2
    assert derived_keys == {
        password: hashlib.sha256(password.encode()).digest() for password in passwords
    }


def test_derive_key_frees_slot_on_error(client, tmp_path, monkeypatch):
    """Test that a failed key derivation releases its slot."""
    from dds_web.security.project_user_keys import __derive_key

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setitem(flask.current_app.config, "ARGON_MAX_CONCURRENT_KD", 1)
    user = models.User.query.first()

    with unittest.mock.patch(
        "argon2.low_level.hash_secret_raw", side_effect=argon2.exceptions.HashingError
    ):
        with pytest.raises(argon2.exceptions.HashingError):
            __derive_key(user, "password")

    # The only slot is free again
    with open(tmp_path / "dds_kd_slot_0") as slot:
        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_derive_key_no_limit(client, tmp_path, monkeypatch):
    """Test that ARGON_MAX_CONCURRENT_KD 0 lets all key derivations run at the same time."""
    from dds_web.security.project_user_keys import __derive_key

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setitem(flask.current_app.config, "ARGON_MAX_CONCURRENT_KD", 0)
    app = flask.current_app._get_current_object()
    user = models.User.query.first()

    # Each derivation waits for all the others, so they only finish if they run at the same time
    barrier = threading.Barrier(4, timeout=10)
    derived_keys = []

    def barrier_hash_secret_raw(**kwargs):
        barrier.wait()
        return bytes(32)

    def derive():
        with app.app_context():
            derived_keys.append(__derive_key(user, "password"))

    with unittest.mock.patch(
        "argon2.low_level.hash_secret_raw", side_effect=barrier_hash_secret_raw
    ):
        threads = [threading.Thread(target=derive) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert len(derived_keys) == 4
    assert not list(tmp_path.iterdir())


def test_derive_key_repeated_waits_its_turn(client, tmp_path, monkeypatch):
    """Test that a request deriving keys in a loop doesn't skip ahead of one already waiting."""
    from dds_web.security.project_user_keys import __derive_key

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setitem(flask.current_app.config, "ARGON_MAX_CONCURRENT_KD", 1)
    app = flask.current_app._get_current_object()
    user = models.User.query.first()

    # Slow derivation that records the order
    order = []

    def slow_hash_secret_raw(secret, **kwargs):
        order.append(secret.decode())
        time.sleep(0.3)
        return bytes(32)

    def derive(*passwords):
        with app.app_context():
            for password in passwords:
                __derive_key(user, password)

    with unittest.mock.patch("argon2.low_level.hash_secret_raw", side_effect=slow_hash_secret_raw):
        # The first request derives twice in a row, the second starts waiting during the first
        looping = threading.Thread(target=derive, args=("first", "again"))
        looping.start()
        time.sleep(0.1)
        waiting = threading.Thread(target=derive, args=("waiting",))
        waiting.start()
        looping.join()
        waiting.join()

    assert order == ["first", "waiting", "again"]


def test_derive_key_waits_for_slot_in_other_process(client, tmp_path, monkeypatch):
    """Test that the key derivation slots are shared with other processes."""
    from dds_web.security.project_user_keys import __derive_key

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setitem(flask.current_app.config, "ARGON_MAX_CONCURRENT_KD", 1)
    user = models.User.query.first()

    # A separate Python process holds the only slot until its input is closed
    hold_slot = (
        "import fcntl, sys\n"
        "slot = open(sys.argv[1], 'a')\n"
        "fcntl.flock(slot, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\n"
        "sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", hold_slot, str(tmp_path / "dds_kd_slot_0")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other_process:
        assert other_process.stdout.readline() == "locked\n"

        # This derivation has to wait until the other process is done
        start = time.monotonic()
        threading.Timer(0.5, other_process.stdin.close).start()
        with unittest.mock.patch("argon2.low_level.hash_secret_raw", return_value=bytes(32)):
            __derive_key(user, "password")
        assert time.monotonic() - start >= 0.5

    assert other_process.returncode == 0


def test_user_key_setup_error_with_salt(client):
    # user is created without a password, so salt will be missing
    user = models.User(username="testuser")

    with pytest.raises(KeySetupError) as error:
        generate_user_key_pair(user, "password")

    assert "User keys are not properly setup!" in str(error.value)


def test_user_key_setup_error_with_private_key(client):
    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")
    unituser = models.User.query.filter_by(username="unituser").first()
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content="password",
    )

    # Somehow private key has disappeared
    unituser.private_key = None

    with pytest.raises(KeySetupError) as error:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=unituser.unit.projects[0],
        )

    assert "User keys are not properly setup!" in str(error.value)


def test_user_key_setup_error_with_nonce(client):
    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")
    unituser = models.User.query.filter_by(username="unituser").first()
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content="password",
    )

    # Somehow nonce has disappeared
    unituser.nonce = None

    with pytest.raises(KeySetupError) as error:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=unituser.unit.projects[0],
        )

    assert "User keys are not properly setup!" in str(error.value)


def test_user_key_setup_error_with_public_key(client):
    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")

    # Somehow the key pair for the invite has not taken place or disappeared

    unituser = models.User.query.filter_by(username="unituser").first()
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content="password",
    )
    with pytest.raises(KeySetupError) as error:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=unituser.unit.projects[0],
        )

    assert "User keys are not properly setup!" in str(error.value)


def test_user_key_operation_error_with_load_user_public_key(client):
    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")
    generate_invite_key_pair(invite1)
    unituser = models.User.query.filter_by(username="unituser").first()
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content="password",
    )

    # Somehow the public key of the invite is not the expected public key
    invite1.public_key = b"useless_bytes"

    with pytest.raises(KeyOperationError) as error:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=unituser.unit.projects[0],
        )

    assert "User public key could not be loaded!" in str(error.value)


def test_user_key_operation_error_with_decrypt_user_private_key(client):
    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")
    unituser = models.User.query.filter_by(username="unituser").first()

    # Somehow a wrong password has ended up in the encrypted token
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content="passwor",
    )
    with pytest.raises(KeyOperationError) as error:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=unituser.unit.projects[0],
        )

    assert "User private key could not be decrypted!" in str(error.value)


def test_sensitive_content_missing_error(client):
    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")
    unituser = models.User.query.filter_by(username="unituser").first()

    # Somehow the password is missing in the encrypted token
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content=None,
    )
    with pytest.raises(SensitiveContentMissingError) as error:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=unituser.unit.projects[0],
        )

    assert "Sensitive content is missing in the encrypted token!" in str(error.value)


def test_user_key_not_found_error_for_project(client):
    project_without_keys = models.Project(
        public_id="random_project_id",
        title="random project_title",
        description="This is a random project. ",
        pi="PI",
        bucket=f"publicproj-{str(timestamp(ts_format='%Y%m%d%H%M%S'))}-{str(uuid.uuid4())}",
    )

    # Somehow the key pair for the project is not created or persisted to the database

    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")
    unituser = models.User.query.filter_by(username="unituser").first()
    unituser.unit.projects.append(project_without_keys)
    dds_web.db.session.commit()
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content="password",
    )
    with pytest.raises(KeyNotFoundError) as error:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=project_without_keys,
        )

    assert "Unrecoverable key error. Aborting." in str(error.value)


def test_user_key_generation(client):
    user = models.User(username="testuser", password="password")
    assert user.public_key
    assert isinstance(serialization.load_der_public_key(user.public_key), RSAPublicKey)
    assert user.nonce
    assert user.private_key


def test_project_key_generation(client):
    # Setup is done in conftest.py
    project = models.Project.query.filter_by(public_id="public_project_id").first()
    assert project.public_key
    assert isinstance(X25519PublicKey.from_public_bytes(project.public_key), X25519PublicKey)
    number_of_unitusers_with_project_key = 0
    project_user_keys = project.project_user_keys
    for project_user_key in project_user_keys:
        if (
            project_user_key.user_id == "unituser"
            or project_user_key.user_id == "unituser2"
            or project_user_key.user_id == "unitadmin"
        ):
            number_of_unitusers_with_project_key += 1
    assert number_of_unitusers_with_project_key == 3
    user = project_user_keys[0].user
    assert user.nonce
    assert user.private_key


def test_project_key_sharing(client):
    # Setup is done in conftest.py
    project = models.Project.query.filter_by(public_id="public_project_id").first()
    researchuser = models.User.query.filter_by(username="researchuser").first()
    project_researchuser_key = models.ProjectUserKeys.query.filter_by(
        project_id=project.id, user_id=researchuser.username
    ).first()
    assert project_researchuser_key
    assert researchuser.nonce
    assert researchuser.private_key

    unituser = models.User.query.filter_by(username="unituser").first()
    project_unituser_key = models.ProjectUserKeys.query.filter_by(
        project_id=project.id, user_id=unituser.username
    ).first()
    assert project_unituser_key
    assert unituser.nonce
    assert unituser.private_key


def test_delete_user_deletes_project_user_keys(client):
    """Unit Admin deletes unit user"""

    email_to_delete = "unituser2@mailtrap.io"

    project_unituser2_keys_before_delete = models.ProjectUserKeys.query.filter_by(
        user_id="unituser2"
    ).all()
    assert len(project_unituser2_keys_before_delete) == 5

    response = client.delete(
        tests.DDSEndpoint.USER_DELETE,
        headers=tests.UserAuth(tests.USER_CREDENTIALS["unitadmin"]).token(client),
        query_string={"email": email_to_delete},
    )
    assert response.status_code == http.HTTPStatus.OK

    # Make sure that user was deleted
    exists = user_from_email(email_to_delete)
    assert exists is None
    assert dds_web.utils.email_in_db(email_to_delete) is False

    project_unituser2_keys_after_delete = models.ProjectUserKeys.query.filter_by(
        user_id="unituser2"
    ).all()
    assert len(project_unituser2_keys_after_delete) == 0


def test_remove_user_from_project_deletes_project_user_keys(client):
    """Remove an associated user from a project"""

    username = "researchuser2"
    email = "researchuser2@mailtrap.io"
    public_id = "second_public_project_id"
    user_to_remove = {"email": email}
    project = models.Project.query.filter_by(public_id=public_id).first()
    assert project
    researchuser = models.User.query.filter_by(username=username).first()
    assert researchuser
    project_user_keys = models.ProjectUserKeys.query.filter_by(
        project_id=project.id, user_id=researchuser.username
    ).all()
    assert len(project_user_keys) == 1

    response = client.post(
        tests.DDSEndpoint.REMOVE_USER_FROM_PROJ,
        headers=tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client),
        query_string={"project": project.public_id},
        json=user_to_remove,
    )
    assert response.status_code == http.HTTPStatus.OK
    assert (
        f"User with email {email} no longer associated with {project.public_id}."
        in response.json["message"]
    )
    project_user_key = models.ProjectUserKeys.query.filter_by(
        project_id=project.id, user_id=researchuser.username
    ).first()
    assert not project_user_key


def test_share_project_keys_via_two_invites(client):
    # this test focuses only on the secure parts related to the following scenario

    # unituser invites a new Unit Personnel
    invite1 = models.Invite(email="new_unit_user@mailtrap.io", role="Unit Personnel")
    temporary_key = generate_invite_key_pair(invite1)
    invite_token1 = encrypted_jwt_token(
        username="",
        sensitive_content=temporary_key.hex(),
        additional_claims={"inv": invite1.email},
    )
    unituser = models.User.query.filter_by(username="unituser").first()
    unituser.unit.invites.append(invite1)
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content="password",
    )
    for project in unituser.unit.projects:
        share_project_private_key(
            from_user=unituser,
            to_another=invite1,
            from_user_token=unituser_token,
            project=project,
        )
    dds_web.db.session.commit()

    # ************************************

    # invited Unit Personnel follows the link and registers itself
    common_user_fields = {
        "username": "user_not_existing",
        "password": "Password123",
        "name": "Test User",
    }
    new_user = models.UnitUser(**common_user_fields)
    invite1.unit.users.append(new_user)
    new_email = models.Email(email=invite1.email, primary=True)
    new_user.emails.append(new_email)
    new_user.active = True
    dds_web.db.session.add(new_user)
    verify_and_transfer_invite_to_user(invite_token1, new_user, common_user_fields["password"])
    for project_invite_key in invite1.project_invite_keys:
        project_user_key = models.ProjectUserKeys(
            project_id=project_invite_key.project_id,
            user_id=new_user.username,
            key=project_invite_key.key,
        )
        dds_web.db.session.add(project_user_key)
        dds_web.db.session.delete(project_invite_key)

    assert invite1.nonce != new_user.nonce
    assert invite1.public_key == new_user.public_key
    assert invite1.private_key != new_user.private_key

    dds_web.db.session.delete(invite1)
    dds_web.db.session.commit()

    # ************************************

    # new Unit Personnel invites another new Unit Personnel
    invite2 = models.Invite(email="another_unit_user@mailtrap.io", role="Unit Personnel")
    invite_token2 = encrypted_jwt_token(
        username="",
        sensitive_content=generate_invite_key_pair(invite2).hex(),
        additional_claims={"inv": invite2.email},
    )
    unituser = models.User.query.filter_by(username="user_not_existing").first()
    unituser.unit.invites.append(invite2)
    unituser_token = encrypted_jwt_token(
        username=unituser.username,
        sensitive_content=common_user_fields["password"],
    )
    for project in unituser.unit.projects:
        share_project_private_key(
            from_user=unituser,
            to_another=invite2,
            from_user_token=unituser_token,
            project=project,
        )
    dds_web.db.session.commit()

    project_invite_keys = invite2.project_invite_keys
    number_of_asserted_projects = 0
    for project_invite_key in project_invite_keys:
        if (
            project_invite_key.project.public_id == "public_project_id"
            or project_invite_key.project.public_id == "unused_project_id"
            or project_invite_key.project.public_id == "restricted_project_id"
            or project_invite_key.project.public_id == "second_public_project_id"
            or project_invite_key.project.public_id == "file_testing_project"
        ):
            number_of_asserted_projects += 1
    assert len(project_invite_keys) == number_of_asserted_projects
    assert len(project_invite_keys) == 5


def test_update_user_keys_for_password_change(client):
    user = models.User(username="randomtestuser", password="password")

    public_key_initial = user.public_key
    nonce_initial = user.nonce
    private_key_initial = user.private_key
    kd_salt_initial = user.kd_salt

    assert public_key_initial
    assert nonce_initial
    assert private_key_initial
    assert kd_salt_initial

    update_user_keys_for_password_change(user, "password", "bogus")
    user.password = "bogus"

    public_key_after_password_change = user.public_key
    nonce_after_password_change = user.nonce
    private_key_after_password_change = user.private_key
    kd_salt_after_password_change = user.kd_salt

    assert public_key_after_password_change
    assert nonce_after_password_change
    assert private_key_after_password_change
    assert kd_salt_after_password_change

    assert public_key_after_password_change == public_key_initial
    assert nonce_after_password_change != nonce_initial
    assert private_key_after_password_change != private_key_initial
    assert kd_salt_after_password_change != kd_salt_initial

    # It shouldn't matter whichever comes first between set password
    # and update user keys as the password is not stored in database

    user.password = "password"
    update_user_keys_for_password_change(user, "bogus", "password")

    public_key_final = user.public_key
    nonce_final = user.nonce
    private_key_final = user.private_key
    kd_salt_final = user.kd_salt

    assert public_key_final
    assert nonce_final
    assert private_key_final
    assert kd_salt_final

    assert public_key_final == public_key_initial
    assert nonce_final != nonce_initial
    assert private_key_final != private_key_initial
    assert kd_salt_final != kd_salt_initial

    assert public_key_after_password_change == public_key_final
    assert nonce_after_password_change != nonce_final
    assert private_key_after_password_change != private_key_final
    assert kd_salt_after_password_change != kd_salt_final
