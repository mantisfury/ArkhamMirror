"""Use only on the disposable internal network created by upgrade_casework.sh."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sys
import time

import httpx


def call(client, method, endpoint, expected=200, **kwargs):
    response = client.request(method, endpoint, **kwargs)
    # The fixtures sign in multiple accounts from one address. Respect the
    # same production throttle as the browser. Retry a refused login once.
    if response.status_code == 429 and endpoint == "auth/jwt/login":
        delay = int(response.headers["Retry-After"])
        assert 0 < delay <= 60
        time.sleep(delay + 1)
        response = client.request(method, endpoint, **kwargs)
    assert response.status_code == expected, (method, endpoint, expected, response.status_code)
    if response.content:
        return response.json()


def login(client, name):
    data = {"username": f"{name}@example.org", "password": os.environ["ARKHAM_TEST_PASSWORD"]}
    return {"Authorization": "Bearer " + call(client, "POST", "auth/jwt/login", data=data)["access_token"]}


def seed(client):
    assert call(client, "GET", "auth/setup-required")["setup_required"]
    password = os.environ["ARKHAM_TEST_PASSWORD"]
    call(client, "POST", "auth/setup", json={
        "setup_token": os.environ["ARKHAM_TEST_SETUP_TOKEN"], "tenant_name": "Fixture",
        "tenant_slug": "fixture", "admin_email": "owner@example.org", "admin_password": password
    })
    owner = login(client, "owner")
    for role in ("admin", "analyst", "viewer"):
        call(client, "POST", "auth/tenant/users", headers=owner, json={
            "email": f"{role}@example.org", "password": password, "role": role
        })
    for name in ("Case A", "Case B"):
        client.post("projects/", headers=owner, json={"name": name}).raise_for_status()
    assert not call(client, "GET", "team/status", headers=owner)["enabled"]
    call(client, "POST", "team/enable", 400, headers=owner, json={"confirm": False})
    call(client, "POST", "team/enable", 403, headers=login(client, "admin"),
         json={"confirm": True, "current_password": password})
    call(client, "POST", "team/enable", 403, headers=owner, json={"confirm": True})
    call(client, "POST", "team/enable", 403, headers=owner,
         json={"confirm": True, "current_password": "different"})
    assert not call(client, "GET", "team/status", headers=owner)["enabled"]


def verify(client):
    owner, admin, analyst, viewer = [login(client, n) for n in ("owner", "admin", "analyst", "viewer")]
    assert call(client, "GET", "team/status", headers=owner)["enabled"]
    cases = {p["name"]: p["id"] for p in call(client, "GET", "team/projects", headers=owner)["items"]}
    a, b = cases["Case A"], cases["Case B"]
    aid = call(client, "GET", "auth/me", headers=analyst)["id"]
    vid = call(client, "GET", "auth/me", headers=viewer)["id"]
    case = f"team/projects/{a}/"
    docs = call(client, "GET", case + "documents", headers=owner)
    doc = docs["items"][0]["id"]
    for auth in (admin, analyst, viewer):
        for path in ("templates/", "projects/", "auth/tenant/users"):
            call(client, "GET", path, 403, headers=auth)
    for auth in (analyst, viewer):
        call(client, "GET", case + "documents", 404, headers=auth)
    call(client, "POST", f"team/assignments/{aid}/{a}", headers=admin)
    call(client, "GET", case + "documents", 404, headers=viewer)
    call(client, "POST", f"team/delegations/{aid}/{vid}/{a}", headers=analyst)
    call(client, "GET", case + "documents/" + doc, headers=viewer)
    call(client, "GET", f"team/projects/{b}/documents/{doc}", 404, headers=analyst)
    call(client, "GET", f"team/projects/{b}/documents", 404, headers=viewer)
    call(client, "POST", case + "upload", 403, headers=viewer, files={"file": ("sample.txt", b"sample")})
    call(client, "POST", case + "notes", 403, headers=viewer, json={"body": "viewer"})
    call(client, "PATCH", case + "notes/example", 403, headers=viewer, json={"body": "edit", "revision": 1})
    call(client, "POST", f"team/delegations/{aid}/{vid}/{b}", 403, headers=viewer)
    call(client, "GET", "team/audit", 403, headers=viewer)
    assert call(client, "GET", "team/audit", headers=admin)["items"][0]["action"] == "delegation.granted"
    call(client, "DELETE", f"team/supervisors/{aid}/{vid}", headers=admin)
    call(client, "GET", case + "documents/" + doc, 404, headers=viewer)
    assert call(client, "GET", "team/projects", headers=viewer)["items"] == []
    owner_id = call(client, "GET", "auth/me", headers=owner)["id"]
    call(client, "PATCH", f"auth/tenant/users/{owner_id}", 409, headers=owner, json={"role": "viewer"})
    call(client, "PATCH", f"auth/tenant/users/{aid}", headers=owner, json={"role": "viewer"})
    call(client, "GET", "team/projects", 401, headers=analyst)
    call(client, "PATCH", f"auth/tenant/users/{aid}", headers=owner, json={"role": "analyst"})
    call(client, "GET", "team/projects", 401, headers=analyst)
    assert not call(client, "GET", "team/projects", headers=login(client, "analyst"))["items"]
    password = os.environ["ARKHAM_TEST_PASSWORD"]
    call(client, "PATCH", "auth/users/me", 403, headers=viewer, json={"password": password})
    changed = password + "-changed"
    call(client, "PATCH", "auth/users/me", headers=viewer, json={
        "current_password": password, "password": changed,
    })
    call(client, "GET", "team/status", 401, headers=viewer)
    credentials = {"username": "viewer@example.org", "password": password}
    call(client, "POST", "auth/jwt/login", 400, data=credentials)
    credentials["password"] = changed
    token = call(client, "POST", "auth/jwt/login", data=credentials)["access_token"]
    call(client, "GET", "team/status", headers={"Authorization": "Bearer " + token})
    print("Installed team permission checks, account changes and restart passed.")


def seed_legacy(client):
    owner = login(client, "case-upgrade")
    for name, role in (("west", "analyst"), ("east", "analyst"), ("reader", "viewer")):
        call(client, "POST", "auth/tenant/users", headers=owner, json={
            "email": f"{name}@example.org", "password": os.environ["ARKHAM_TEST_PASSWORD"], "role": role
        })


def verify_upgrade(client):
    project = json.loads(os.environ["UPGRADE_STATE"])["project"]
    owner = login(client, "case-upgrade")
    previous = login(client, "reader")
    assert not call(client, "GET", "team/status", headers=previous)["enabled"]
    assert call(client, "POST", "team/enable", headers=owner, json={
        "confirm": True, "current_password": os.environ["ARKHAM_TEST_PASSWORD"],
    })["enabled"]
    call(client, "GET", "team/status", 401, headers=previous)

    accounts = {k: login(client, k) for k in ("west", "east", "reader")}
    ids = {k: call(client, "GET", "auth/me", headers=h)["id"] for k, h in accounts.items()}
    for name in ("west", "east"):
        call(client, "POST", f"team/assignments/{ids[name]}/{project}", headers=owner)
    pair = f"{ids['west']}/{ids['reader']}"
    call(client, "POST", f"team/supervisors/{pair}", headers=owner)
    call(client, "POST", f"team/delegations/{pair}/{project}", headers=accounts["west"])
    path = f"team/projects/{project}/"

    def write(i):
        author = accounts["west" if i % 2 else "east"]
        return call(client, "POST", path + "notes", 201, headers=author, json={"body": f"Entry {i}"})["id"]

    with ThreadPoolExecutor(max_workers=4) as workers:
        written = set(workers.map(write, range(8)))
    assert len(written) == 8
    seen = call(client, "GET", path + "notes", headers=accounts["reader"])
    assert written == {item["id"] for item in seen["items"]}
    assert call(client, "GET", path + "documents", headers=accounts["reader"])["total"] == 2
    call(client, "DELETE", f"team/assignments/{ids['west']}/{project}", headers=owner)
    assert call(client, "GET", "team/projects", headers=accounts["reader"])["items"] == []
    assert call(client, "GET", path + "notes", headers=accounts["east"])["total"] == 8
    print("Pre-existing accounts shared a recovered case, wrote concurrently and revoked access.")


def verify_restore(client):
    state = json.loads(os.environ["UPGRADE_STATE"])
    project = state["project"]
    owner = login(client, "case-upgrade")
    assert call(client, "GET", "team/status", headers=owner)["enabled"]
    case = f"team/projects/{project}/"
    east = login(client, "east")
    notes = call(client, "GET", case + "notes", headers=east)
    assert {n["body"] for n in notes["items"]} == {f"Entry {i}" for i in range(8)}
    assert call(client, "GET", case + "documents", headers=east)["total"] == 2
    for name in ("west", "reader"):
        denied = login(client, name)
        assert not call(client, "GET", "team/projects", headers=denied)["items"]
        call(client, "GET", case + "notes", 404, headers=denied)
        call(client, "GET", case + "documents", 404, headers=denied)
        call(client, "GET", "templates/", 403, headers=denied)
    print("Restored team mode, project access, revoked grants and eight notes.")


if __name__ == "__main__":
    with httpx.Client(base_url="http://127.0.0.1:8100/api/", timeout=45) as client:
        {"seed": seed, "verify": verify, "legacy": seed_legacy, "upgrade": verify_upgrade,
         "restore": verify_restore}[sys.argv[1]](client)
