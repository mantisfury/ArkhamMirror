from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id


theme = {
    "key": "appearance.theme", "value": "light", "default_value": "light",
    "category": "appearance", "data_type": "select", "label": "Theme",
    "options": [{"value": "light"}, {"value": "dark"}],
}


@pytest.fixture(autouse=True)
def tenant():
    previous = get_current_tenant_id()
    set_current_tenant_id(uuid4())
    yield
    set_current_tenant_id(previous)


@pytest.fixture
def mock_frame():
    """Create a mock ArkhamFrame for testing."""
    frame = MagicMock()

    # Mock database service
    frame.db = MagicMock()
    frame.db.execute = AsyncMock()
    frame.db.execute_affected = AsyncMock(return_value=0)
    frame.db.fetch_one = AsyncMock(side_effect=lambda query, params: (
        theme if params.get("key") == "appearance.theme" else None
    ))
    frame.db.fetch_all = AsyncMock(side_effect=lambda query, params=None: (
        [theme] if "FROM arkham_settings WHERE" in query and "value !=" not in query else []
    ))
    conn = frame.db._engine.begin.return_value.__enter__.return_value
    conn.execute.return_value.first.return_value = ("light",)

    # Mock event bus
    frame.events = MagicMock()
    frame.events.subscribe = AsyncMock()
    frame.events.unsubscribe = AsyncMock()
    frame.events.emit = AsyncMock()

    # Mock storage service (optional)
    frame.storage = MagicMock()

    # Mock get_service method
    def get_service(name):
        services = {
            "database": frame.db,
            "events": frame.events,
            "storage": frame.storage,
        }
        return services.get(name)

    frame.get_service = MagicMock(side_effect=get_service)

    return frame
