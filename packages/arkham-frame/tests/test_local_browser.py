"""Local Docker browser rules and bounded packet manifests."""
import io
import json
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from arkham_frame.middleware.local_browser import LocalBrowserMiddleware, local_request
from arkham_frame.packet_manifest import read_manifest, MAX_MANIFEST


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1:8100", "[::1]:8910"])
def test_same_origin(host):
    assert local_request(Headers({"host": host, "origin": "http://" + host}))
    assert local_request(Headers({"host": host}))
    assert not local_request(Headers({"host": host, "origin": "http://localhost:9001"}))
    assert not local_request(Headers({"host": host, "sec-fetch-site": "same-site"}))
    assert not local_request(Headers({"host": host, "sec-fetch-site": "cross-site"}))


def test_only_local_ui_can_use_packaged_api():
    app = FastAPI()
    app.add_middleware(LocalBrowserMiddleware)

    @app.get("/")
    def home():
        return "ready"

    with TestClient(app, base_url="http://127.0.0.1:8100") as client:
        assert client.get("/", headers={"host": "example.org"}).status_code == 403
        result = client.get("/")
        assert result.headers["Referrer-Policy"] == "no-referrer"
        assert "connect-src 'self'" in result.headers["Content-Security-Policy"]
    assert not local_request(Headers(raw=[(b"host", b"localhost"), (b"host", b"localhost")]))


def zipped(data):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("manifest.json", data)
    return stream.getvalue()


def test_manifest_only_keeps_bounded_references():
    data = {"packet": {"name": "Example"}, "contents": [
        {"content_type": "document", "content_id": "1", "data": {"extra": "ignored"}}]}
    plain = json.dumps(data).encode()
    expected = read_manifest(plain)
    assert expected == read_manifest(zipped(plain))
    assert "data" not in expected["contents"][0]
    with pytest.raises(ValueError):
        read_manifest(zipped(b" " * (MAX_MANIFEST + 1)))
    with pytest.raises(ValueError):
        read_manifest(b'{"contents": []}')
