"""Use only on the disposable internal network created by upgrade_casework.sh."""
import os
import sys

import httpx


def call(client, method, endpoint, expected=200, **kwargs):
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
    call(client, "POST", "team/enable", 403, headers=login(client, "admin"), json={"confirm": True})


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
    call(client, "PATCH", "auth/users/me", headers=viewer, json={"password": os.environ["ARKHAM_TEST_PASSWORD"]})
    call(client, "GET", "team/status", 401, headers=viewer)
    call(client, "GET", "team/status", headers=login(client, "viewer"))
    print("Installed team permission checks, account changes and restart passed.")


if __name__ == "__main__":
    with httpx.Client(base_url="http://127.0.0.1:8100/api/", timeout=45) as client:
        {"seed": seed, "verify": verify}[sys.argv[1]](client)
