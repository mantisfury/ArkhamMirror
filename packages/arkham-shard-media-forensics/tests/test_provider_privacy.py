"""No external providers or real credentials are used in these checks."""
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from arkham_shard_media_forensics.shard import MediaForensicsShard


@pytest.mark.asyncio
@pytest.mark.parametrize("method,url,header", [
    ("_google_vision_search", "https://vision.googleapis.com/v1/images:annotate", "x-goog-api-key"),
    ("_tineye_search", "https://api.tineye.com/rest/search/", "x-api-key"),
])
async def test_media_search_uses_fixed_destination_and_key_header(tmp_path, monkeypatch, method, url, header):
    image = tmp_path / "fixture"
    image.write_bytes(b"sample")
    session = MagicMock()
    session.__aenter__.return_value = session
    session.post.return_value.__aenter__.return_value.status = 400
    monkeypatch.setitem(sys.modules, "aiohttp", SimpleNamespace(
        ClientSession=lambda: session, ClientTimeout=lambda **kwargs: None,
    ))
    await getattr(MediaForensicsShard(), method)(str(image), "dummy-value")
    session.post.assert_called_once()
    args, kwargs = session.post.call_args
    assert args == (url,)
    assert not kwargs.get("params")
    assert kwargs["headers"][header] == "dummy-value"
    assert kwargs["allow_redirects"] is False
