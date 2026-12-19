"""B108: landing targets the imported branch and has independent verification commands."""

import pytest

from test_land_main import (  # noqa: F401
    LAND_URL, anyio_backend, check_files_cmd, git, place_shop, project, server, wait_job,
)


LAND_VERIFICATION_URL = "/api/live/projects/shop/land-verification"
BRANCH = "release/1.2"


@pytest.mark.anyio
@pytest.mark.parametrize("project", [BRANCH], indirect=True)
@pytest.mark.parametrize("expected", ["land", "default", "post-merge"])
async def test_land_to_imported_branch_with_verification_precedence(project, expected):
    app, client, source, original, feature, set_default = project
    ok = check_files_cmd("feature.py")
    fail = check_files_cmd("absent.py")
    sched = app.state.scheduler
    sched.set_post_merge_verification("shop", {"commands": [
        {"name": "post-merge", "cmd": ok if expected == "post-merge" else fail, "required": True},
    ]})
    if expected == "post-merge":
        set_default()
    else:
        set_default(ok if expected == "default" else fail)
    if expected == "land":
        saved = await client.put(LAND_VERIFICATION_URL, json={"commands": [{"name": "land", "cmd": ok, "required": True}]})
        assert saved.status_code == 200, saved.text

    snapshot = (await client.get("/api/live/snapshot")).json()
    assert snapshot["projects"][0]["config"]["git"]["protected_branches"] == [BRANCH]

    git(source, "branch", "main", original)
    started = await client.post(LAND_URL)
    assert started.status_code == 200, started.text
    result = (await wait_job(client))["result"]
    assert result["outcome"] == "landed", result
    assert result["main_branch"] == BRANCH
    assert result["main_commit"] == git(source, "rev-parse", f"refs/heads/{BRANCH}")
    assert git(source, "rev-parse", f"{BRANCH}^2") == feature
    assert git(source, "rev-parse", "main") == original
    assert result["sync"]["ok"] is True, result["sync"]
    assert sched.get_project("shop")["integration_commit"] == result["main_commit"]
    for message in (result["message"], result["redeploy_hint"]):
        assert BRANCH in message and "main" not in message
    assert [check["name"] for check in result["verification"]] == [
        "check0" if expected == "default" else expected,
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("project", [BRANCH], indirect=True)
async def test_failed_and_missing_verification_name_the_target(project):
    _, client, source, original, _, set_default = project
    set_default(check_files_cmd("absent.py"))
    assert (await client.post(LAND_URL)).status_code == 200
    result = (await wait_job(client))["result"]
    assert result["outcome"] == "verification_failed", result
    assert BRANCH in result["message"] and "main" not in result["message"]
    assert git(source, "rev-parse", BRANCH) == original

    set_default()
    refused = await client.post(LAND_URL)
    assert refused.status_code == 400
    assert BRANCH in refused.json()["detail"] and "main" not in refused.json()["detail"]


@pytest.mark.anyio
async def test_land_verification_route_validates_saves_and_clears(project):
    app, client, *_ = project
    sched = app.state.scheduler
    original_defaults = sched.get_project("shop")["config"]["default_verification_commands"]
    commands = [{"name": "full", "cmd": "echo ok", "required": True, "timeout_sec": 30, "shell": True}]
    token = sched.create_brain("shop-brain", "Shop Brain", ["shop"])
    denied = await client.put(LAND_VERIFICATION_URL, json={"commands": commands}, headers={"Authorization": f"Bearer {token}"})
    assert denied.status_code == 401

    saved = await client.put(LAND_VERIFICATION_URL, json={"commands": commands})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"project_id": "shop", "land_verification_commands": commands}
    invalid = await client.put(LAND_VERIFICATION_URL, json={"commands": [{"name": "missing-cmd", "required": True}]})
    assert invalid.status_code == 400
    assert sched.get_project("shop")["config"]["land_verification_commands"] == commands

    cleared = await client.put(LAND_VERIFICATION_URL, json={"commands": []})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {"project_id": "shop", "land_verification_commands": None}
    config = sched.get_project("shop")["config"]
    assert "land_verification_commands" not in config
    assert config["default_verification_commands"] == original_defaults
