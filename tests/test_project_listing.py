# IMPORTS ################################################################################ IMPORTS #

# Standard library
import datetime
import http
import unittest

# Installed
import freezegun
import pytest
import sqlalchemy

# Own
from dds_web import db
from dds_web.database import models
import tests
from tests.test_project_creation import create_unit_admins
from tests.test_user_delete import create_delete_request, get_deletion_token, user_from_email

# CONFIG ################################################################################## CONFIG #

proj_data = {"pi": "piName", "title": "Test proj", "description": "A longer project description"}
proj_query = {"project": "public_project_id"}
proj_query_restricted = {"project": "restricted_project_id"}


#################################### UTILITY FUNCTIONS ##################################


def get_projects_user_is_creator(user):
    """get the projects where that user was the creator"""

    projects = models.Project.query.filter_by(created_by=user).all()
    return [project.public_id for project in projects]


# TESTS #################################################################################### TESTS #


def test_list_proj_no_token(client):
    """Token required to list projects"""

    response = client.get(tests.DDSEndpoint.LIST_PROJ, headers=tests.DEFAULT_HEADER)
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert response_json.get("message")
    assert "Missing or incorrect credentials" in response_json.get("message")


def test_deleted_user_when_listing_projects(client):
    """Deleted users that created a project should be listed as 'Former User'"""

    # user to delete
    email_to_delete = "unituser2@mailtrap.io"
    user_to_delete = user_from_email(email_to_delete).username

    # get the list of projects user was involved
    was_creator = get_projects_user_is_creator(user=user_to_delete)

    # create the delete request for said user
    create_delete_request(email_to_delete)
    token_delete = get_deletion_token(email_to_delete)
    client = tests.UserAuth(tests.USER_CREDENTIALS[user_to_delete]).fake_web_login(client)
    response = client.get(
        tests.DDSEndpoint.USER_CONFIRM_DELETE + token_delete,
        content_type="application/json",
        headers=tests.DEFAULT_HEADER,
    )
    assert response.status_code == http.HTTPStatus.OK

    # login again with a different user from the same unit to see the projects
    client = tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).fake_web_login(client)

    # requests to list all projects
    response = client.get(
        tests.DDSEndpoint.LIST_PROJ,
        headers=tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client),
    )
    assert response.status_code == http.HTTPStatus.OK

    # Compare the new list of projects and see if the creators name is different
    projects = response.json.get("project_info")
    for project in projects:
        if project.get("Project ID") in was_creator:
            # check that the name is Former User
            assert "Former User" == project.get("Created by")


def test_list_proj_access_granted_ls(client):
    """Researcher should be able to list, "Created by" should be the Unit name"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["researchuser"]).token(client)
    response = client.get(tests.DDSEndpoint.LIST_PROJ, headers=token)
    assert response.status_code == http.HTTPStatus.OK
    response_json = response.json
    list_of_projects = response_json.get("project_info")
    assert "public_project_id" == list_of_projects[0].get("Project ID")
    # check that Researcher gets Unit name as "Created by"
    assert "Display Name" == list_of_projects[0].get("Created by")


def test_list_proj_unit_admin(client):
    """Unit admin should be able to list projects, "Created by" should be the creators name"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["unitadmin"]).token(client)
    response = client.get(
        tests.DDSEndpoint.LIST_PROJ,
        headers=token,
        json={"usage": True},
        content_type="application/json",
    )

    assert response.status_code == http.HTTPStatus.OK
    public_project = response.json.get("project_info")[0]
    assert "public_project_id" == public_project.get("Project ID")
    assert "Cost" in public_project.keys() and public_project["Cost"] is not None
    assert "Usage" in public_project.keys() and public_project["Usage"] is not None
    # check that Unit admin gets personal name as "Created by"
    assert "Unit User" == public_project.get("Created by")


def test_list_proj_unit_user(client):
    """Unit user should be able to list projects, "Created by" should be the creators name"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client)
    response = client.get(
        tests.DDSEndpoint.LIST_PROJ,
        headers=token,
        json={"usage": True},
        content_type="application/json",
    )

    assert response.status_code == http.HTTPStatus.OK
    public_project = response.json.get("project_info")[0]
    assert "public_project_id" == public_project.get("Project ID")
    assert "Cost" in public_project.keys() and public_project["Cost"] is not None
    assert "Usage" in public_project.keys() and public_project["Usage"] is not None
    # check that Unit user gets personal name as "Created by"
    assert "Unit User" == public_project.get("Created by")


def test_list_proj_superadmin(client):
    """Super admin should be able to list projects, "Created by" should be the creators name"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["superadmin"]).token(client)
    response = client.get(
        tests.DDSEndpoint.LIST_PROJ,
        headers=token,
        json={"usage": True},
        content_type="application/json",
    )

    assert response.status_code == http.HTTPStatus.OK
    public_project = response.json.get("project_info")[0]
    assert "public_project_id" == public_project.get("Project ID")
    assert "Cost" in public_project.keys() and public_project["Cost"] is not None
    assert "Usage" in public_project.keys() and public_project["Usage"] is not None
    # check that Super admin gets personal name as "Created by"
    assert "Unit User" == public_project.get("Created by")


def test_list_only_active_projects_unit_user(client):
    """Unit admin should be able to list only active projects without --show-all flag"""

    # set one of the project as inactive
    inactive_project: models.Project = models.Project.query.first()
    inactive_project.is_active = False
    db.session.commit()

    token = tests.UserAuth(tests.USER_CREDENTIALS["unitadmin"]).token(client)
    response = client.get(
        tests.DDSEndpoint.LIST_PROJ,
        headers=token,
        json={"usage": True},
        content_type="application/json",
    )

    assert response.status_code == http.HTTPStatus.OK
    assert len(response.json.get("project_info")) == 4


def test_list_all_projects_unit_user(client):
    """Unit admin should be able to list inactive projects with the --show-all flag"""

    # set one of the project as inactive
    inactive_project: models.Project = models.Project.query.first()
    inactive_project.is_active = False
    db.session.commit()

    token = tests.UserAuth(tests.USER_CREDENTIALS["unitadmin"]).token(client)
    response = client.get(
        tests.DDSEndpoint.LIST_PROJ,
        headers=token,
        json={"usage": True, "show_all": True},
        content_type="application/json",
    )

    assert response.status_code == http.HTTPStatus.OK
    assert len(response.json.get("project_info")) == 5


def test_list_proj_size_and_usage(client):
    """The listing should sum up size and usage per project, without loading files or versions."""

    cost_gbhour = 0.09 / (30 * 24)
    now = datetime.datetime(2026, 11, 30, 12, 0, 0)
    hour = datetime.timedelta(hours=1)
    ids = {p.public_id: p.id for p in models.Project.query.all()}

    # Replace the demo versions with known ones, some deleted
    models.Version.query.delete()
    columns = ("project_id", "size_stored", "time_uploaded", "time_deleted")
    rows = [
        (ids["public_project_id"], 1000, now - 10 * hour, None),
        (ids["public_project_id"], 4000, now - 30 * hour, now - 20 * hour),
        (ids["second_public_project_id"], 3000, now - 48 * hour, now - 24 * hour),
    ]
    db.session.execute(sqlalchemy.insert(models.Version), [dict(zip(columns, r)) for r in rows])
    # Move one demo file (10000 bytes) to a project without versions
    models.File.query.filter_by(name="filename2").update({"project_id": ids["unused_project_id"]})
    db.session.commit()

    loaded = []

    def track_load(target, context):
        loaded.append(type(target).__name__)

    with freezegun.freeze_time(now):
        token = tests.UserAuth(tests.USER_CREDENTIALS["unitadmin"]).token(client)
        sqlalchemy.event.listen(models.File, "load", track_load)
        sqlalchemy.event.listen(models.Version, "load", track_load)
        response = client.get(
            tests.DDSEndpoint.LIST_PROJ,
            headers=token,
            json={"usage": True, "show_all": True},
            content_type="application/json",
        )
        sqlalchemy.event.remove(models.File, "load", track_load)
        sqlalchemy.event.remove(models.Version, "load", track_load)
    assert response.status_code == http.HTTPStatus.OK
    assert not loaded

    # The other demo files (59500 bytes) are in public_project_id, the remaining projects are empty
    expected = {
        "public_project_id": (59500, 1000 * 10 + 4000 * 10),
        "second_public_project_id": (0, 3000 * 24),
        "unused_project_id": (10000, 0),
    }
    for project in response.json.get("project_info"):
        size, bhours = expected.get(project["Project ID"], (0, 0))
        assert project["Size"] == size and type(project["Size"]) is int
        assert project["Usage"] == pytest.approx(bhours) and type(project["Usage"]) is float
        assert project["Cost"] == pytest.approx((bhours / 1e9) * cost_gbhour)
    assert response.json.get("total_size") == 69500
    assert response.json["total_usage"]["usage"] == pytest.approx(122000)
    assert response.json["total_usage"]["cost"] == pytest.approx((122000 / 1e9) * cost_gbhour)


def test_proj_private_successful(client):
    """Successfully get the private key"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client)
    response = client.get(tests.DDSEndpoint.PROJ_PRIVATE, query_string=proj_query, headers=token)
    assert response.status_code == http.HTTPStatus.OK
    response_json = response.json
    assert response_json.get("private")


def test_proj_private_without_project(client):
    """Attempting to get the private key without specifying a project"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client)
    response = client.get(tests.DDSEndpoint.PROJ_PRIVATE, headers=token)
    response_json = response.json
    assert "project" in response_json
    assert "Project ID required." in response_json["project"].get("message")


def test_proj_public_no_token(client):
    """Attempting to get the public key without a token should not work"""

    response = client.get(
        tests.DDSEndpoint.PROJ_PUBLIC,
        headers=tests.DEFAULT_HEADER,
    )
    assert response.status_code == http.HTTPStatus.UNAUTHORIZED
    response_json = response.json
    assert "Missing or incorrect credentials" in response_json.get("message")


def test_proj_public_insufficient_credentials(client):
    """If the project access has not been granted, the public key should not be provided."""

    token = tests.UserAuth(tests.USER_CREDENTIALS["researchuser"]).token(client)
    response = client.get(
        tests.DDSEndpoint.PROJ_PUBLIC, query_string=proj_query_restricted, headers=token
    )
    assert response.status_code == http.HTTPStatus.FORBIDDEN
    response_json = response.json
    assert "Project access denied" in response_json.get("message")


def test_list_researchusers_in_proj_by_researchuser(client):
    """Researchuser in project should be able to list researchusers"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["researchuser"]).token(client)
    response = client.get(tests.DDSEndpoint.LIST_PROJ_USERS, query_string=proj_query, headers=token)
    assert response.status_code == http.HTTPStatus.OK
    response_list = response.json.get("research_users")
    assert response_list
    proj = models.Project.query.filter_by(public_id=proj_query["project"]).one_or_none()
    actual_user_list = []
    for user in proj.researchusers:
        info = {"User Name": "", "Primary email": "", "Role": ""}
        info["User Name"] = user.researchuser.username
        info["Role"] = "Owner" if user.owner else "Researcher"
        for user_email in user.researchuser.emails:
            if user_email.primary:
                info["Primary email"] = user_email.email
        actual_user_list.append(info)
    for invitee in proj.project_invite_keys:
        info = {"User Name": "", "Primary email": "", "Role": ""}
        role = "Owner" if invitee.owner else "Researcher"
        info["User Name"] = "NA (Pending)"
        info["Primary email"] = f"{invitee.invite.email} (Pending)"
        info["Role"] = f"{role} (Pending)"
        actual_user_list.append(info)

    case = unittest.TestCase()
    case.assertCountEqual(response_list, actual_user_list)


def test_list_researchusers_in_proj_by_unituser(client):
    """Unituser in project in unit should be able to list researchusers"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["unituser"]).token(client)
    response = client.get(tests.DDSEndpoint.LIST_PROJ_USERS, query_string=proj_query, headers=token)
    assert response.status_code == http.HTTPStatus.OK
    response_list = response.json.get("research_users")
    assert response_list
    proj = models.Project.query.filter_by(public_id=proj_query["project"]).one_or_none()
    actual_user_list = []
    for user in proj.researchusers:
        info = {"User Name": "", "Primary email": "", "Role": ""}
        info["User Name"] = user.researchuser.username
        info["Role"] = "Owner" if user.owner else "Researcher"
        for user_email in user.researchuser.emails:
            if user_email.primary:
                info["Primary email"] = user_email.email
        actual_user_list.append(info)
    for invitee in proj.project_invite_keys:
        info = {"User Name": "", "Primary email": "", "Role": ""}
        role = "Owner" if invitee.owner else "Researcher"
        info["User Name"] = "NA (Pending)"
        info["Primary email"] = f"{invitee.invite.email} (Pending)"
        info["Role"] = f"{role} (Pending)"
        actual_user_list.append(info)

    case = unittest.TestCase()
    case.assertCountEqual(response_list, actual_user_list)


def test_list_researchusers_not_in_proj_by_researchuser(client):
    """Researchuser not in project should not be able to list researchusers"""

    token = tests.UserAuth(tests.USER_CREDENTIALS["researchuser2"]).token(client)
    response = client.get(tests.DDSEndpoint.LIST_PROJ_USERS, query_string=proj_query, headers=token)
    assert response.status_code == http.HTTPStatus.FORBIDDEN
