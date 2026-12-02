#!/usr/bin/env bash
# Run against the fresh disposable release stack.
set -euo pipefail
base=http://127.0.0.1:8100
for url in "$base/" "$base/api/auth/setup-required"; do
    curl -fsS -o /dev/null -D - "$url" | grep -i "content-security-policy:.*connect-src 'self'"
    for header in 'Host: example.org' 'Origin: http://example.org' 'Sec-Fetch-Site: cross-site'; do
        test "$(curl -sS -H "$header" -o /dev/null -w '%{http_code}' "$url")" = 403
    done
done
# Check both the control case and absence of an in-process fallback.
docker compose exec -T app python - <<'PY'
from arkham_frame.file_worker import process_file, required
assert required()
result = process_file("packet", b'{"packet":{"name":"Demo"},"contents":[]}')
assert result["packet"]["name"] == "Demo"
PY
docker run --rm -i --network none --entrypoint python shattered:local - <<'PY'
from arkham_frame.file_worker import WorkerError, process_file, required
assert required()
try:
    process_file("packet", b'{"packet":{"name":"Demo"},"contents":[]}')
except WorkerError:
    pass
else:
    raise AssertionError("Expected refusal without an isolated worker")
PY
echo "Local browser policy and required worker checks passed."
# The worker's Python wheels can use different codecs from the system packages.
docker compose exec -T file-worker python - <<'PY'
from pathlib import Path
from shutil import which
from subprocess import STDOUT, check_output

from lxml import etree
from PIL import __version__ as pillow_version, features

for root in ("/usr/lib", "/usr/local/lib", "/opt/venv"):
    assert not any(Path(root).rglob("libcurl*.so*")), f"Unexpected curl library in {root}"
for tool in ("pdfinfo", "pdftoppm", "pdftocairo", "tesseract"):
    links = check_output(["ldd", which(tool)], text=True)
    assert "libcurl" not in links and "not found" not in links, tool
languages = check_output(["tesseract", "--list-langs"], text=True, stderr=STDOUT)
assert {"eng", "osd"}.issubset(languages.splitlines()), languages
ocr_build = check_output(["tesseract", "--version"], text=True, stderr=STDOUT)
assert "libarchive" in ocr_build and "libcurl" not in ocr_build
for package in ("poppler-utils", "libpoppler147", "tesseract-ocr", "libtesseract5"):
    version = check_output(["dpkg-query", "-W", "-f=${Version}", package], text=True)
    print("Worker", package, version)
    assert version.endswith("+arkham1"), package
print(f"Worker Pillow {pillow_version}, libtiff {features.version('libtiff')}")
print(f"Worker lxml {etree.LXML_VERSION}, libxml2 runtime {etree.LIBXML_VERSION}, "
      f"compiled {etree.LIBXML_COMPILED_VERSION}")
assert features.check("libtiff"), "Missing TIFF codec"
assert which("tiffcrop") is None, "Unexpected tiffcrop utility (CVE-2026-52490)"
assert min(etree.LIBXML_VERSION, etree.LIBXML_COMPILED_VERSION) >= (2, 11, 0), (
    "Office parser needs libxml2 with the CVE-2026-6653 fix"
)
PY
docker compose exec -T app python - < .github/tests/file_worker_smoke.py
python3 .github/tests/offline_model.py shattered:local
