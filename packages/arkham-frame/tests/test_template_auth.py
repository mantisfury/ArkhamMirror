from arkham_frame.auth.manager import _signing_secret
from arkham_frame.auth.schemas import UserUpdate


def test_unconfigured_and_example_keys_are_not_shared(monkeypatch):
    for example in (None, "", "CHANGE-ME-IN-PRODUCTION", "CHANGE-ME-generate-a-secure-random-key"):
        if example is None:
            monkeypatch.delenv("AUTH_SECRET_KEY", raising=False)
        else:
            monkeypatch.setenv("AUTH_SECRET_KEY", example)
        assert _signing_secret() != _signing_secret()


def test_operator_key_is_preserved(monkeypatch):
    secret = "operator-managed-secret-for-the-test"
    monkeypatch.setenv("AUTH_SECRET_KEY", secret)
    assert _signing_secret() == secret


def test_profile_update_cannot_grant_template_permissions():
    update = UserUpdate(role="admin", display_name="Case reader")
    assert update.create_update_dict() == {"display_name": "Case reader"}
    assert update.create_update_dict_superuser()["role"] == "admin"
