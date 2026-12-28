# IMPORTS ################################################################################ IMPORTS #

# Standard library
import datetime
import http

# Installed
import freezegun
import pytest
import sqlalchemy

# Own
from dds_web import db
from dds_web.database import models
import tests.tests_v3 as tests

# TESTS #################################################################################### TESTS #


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
