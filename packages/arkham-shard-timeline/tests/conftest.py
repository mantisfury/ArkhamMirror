import pytest


@pytest.fixture(autouse=True)
def tenant_context():
    from uuid import uuid4

    from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id

    previous = get_current_tenant_id()
    set_current_tenant_id(uuid4())
    try:
        yield
    finally:
        set_current_tenant_id(previous)
