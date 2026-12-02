"""Exercise the installed application against a fresh, disposable local Compose stack."""

import argparse
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def check_install(port):
    origin = f"http://127.0.0.1:{port}/api"

    def call(method, path, body=None, *, token=None, expected=200, form=False):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
            data = (urlencode(body) if form else json.dumps(body)).encode()
        request = Request(origin + path, data=data, method=method, headers=headers)
        try:
            response = urlopen(request, timeout=45)
        except HTTPError as exc:
            response = exc
        with response:
            if response.status != expected:
                raise AssertionError(f"{method} {path}: expected {expected}, received {response.status}")
            return json.load(response)

    if call("GET", "/auth/setup-required") != {"setup_required": True}:
        raise RuntimeError("This check requires an empty, disposable installation.")
    templates = "/templates/"
    sample = {"name": "Release fixture", "content": "Request for {{ recipient }}.", "template_type": "REPORT"}
    call("POST", templates, sample, expected=401)
    password = os.environ.get("ARKHAM_TEST_OWNER_PASSWORD") or secrets.token_urlsafe(24)
    admin_email = "release-admin@example.org"
    call("POST", "/auth/setup", {
        "setup_token": os.environ["ARKHAM_TEST_SETUP_TOKEN"],
        "tenant_name": "Release fixture", "tenant_slug": "release-fixture",
        "admin_email": admin_email, "admin_password": password,
    })

    def login(email):
        return call("POST", "/auth/jwt/login", {"username": email, "password": password}, form=True)["access_token"]

    admin = login(admin_email)
    tokens = {}
    for role in ("viewer", "analyst"):
        email = f"release-{role}@example.org"
        call("POST", "/auth/tenant/users", {"email": email, "password": password, "role": role}, token=admin)
        tokens[role] = login(email)

    call("GET", templates, expected=401)
    call("POST", templates, sample, token=tokens["viewer"], expected=403)
    blocked_source = "{% for item in items %}{{ loop._length }}{% endfor %}"
    error = call("POST", templates, {**sample, "content": blocked_source}, token=admin, expected=400)
    assert error["detail"] == "This template uses a restricted operation."
    values = {"recipient": "Casework Team"}
    for kind, consumer in (("REPORT", "reports"), ("LETTER", "letters")):
        template = call("POST", templates, {**sample, "template_type": kind}, token=tokens["analyst"], expected=201)
        path = templates + template["id"]
        error = call("PUT", path, {"content": blocked_source}, token=tokens["analyst"], expected=400)
        assert error["detail"] == "This template uses a restricted operation."
        assert call("GET", path, token=tokens["viewer"])["content"] == sample["content"]
        assert len(call("GET", path + "/versions", token=admin)) == 1
        call("POST", path + "/render", {"data": values}, expected=401)
        call("POST", path + "/preview", values, token=tokens["viewer"], expected=403)
        preview = call("POST", path + "/preview", values, token=tokens["analyst"])
        assert preview["rendered_content"] == "Request for Casework Team."
        assert call("POST", path + "/render", {"data": values}, token=admin)["rendered_content"] == preview["rendered_content"]

        listing = call("GET", f"/{consumer}/templates/shared", token=tokens["viewer"])
        assert template["id"] in {item["id"] for item in listing["templates"]}
        generate = f"/{consumer}/from-shared-template"
        body = {"template_id": template["id"], "title": "Release fixture", "placeholder_values": values}
        call("POST", generate, body, expected=401)
        call("POST", generate, body, token=tokens["viewer"], expected=403)
        output = call("POST", generate, body, token=tokens["analyst"])
        if kind == "REPORT":
            assert output["status"] == "completed"
            output = call("GET", f"/reports/{output['id']}/content", token=tokens["analyst"])
        assert "Request for Casework Team." in output["content"]

    restricted = call("POST", templates, {**sample, "content": "{{ items.append('entry') }}"}, token=admin, expected=201)
    for action, body in (("render", {"data": {"items": []}}), ("preview", {"items": []})):
        error = call("POST", templates + restricted["id"] + "/" + action, body, token=admin, expected=400)
        assert error["detail"] == "This template uses a restricted operation."
    print("Passed fresh setup, local logins, template permissions, source validation, sandbox, preview, report and letter generation.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8100)
    check_install(parser.parse_args().port)
