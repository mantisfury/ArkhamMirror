#!/bin/sh
# Scan an already-built local release image. Retain the complete advisory report.
set -eu

if [ "$#" -ne 2 ]; then
    echo "Usage: sh scripts/audit_image.sh LOCAL_IMAGE OUTPUT_DIRECTORY" >&2
    exit 2
fi

image=$1
output=$2
mkdir -p "$output"
image_id=$(docker image inspect --format '{{.Id}}' "$image")
"${SYFT:-syft}" "docker:$image_id" --quiet -o "syft-json=$output/sbom.syft.json"
"${GRYPE:-grype}" "sbom:$output/sbom.syft.json" --quiet -o json --file "$output/advisories.grype.json"
"${GRYPE:-grype}" db status > "$output/advisory-db.txt"

# Preserve all findings in the JSON; fail the release job for vendor-fixable High/Critical matches.
python3 - "$output/advisories.grype.json" "$image" <<'PY'
from collections import Counter
import json
import os
import sys

with open(sys.argv[1], encoding="utf-8") as report:
    matches = json.load(report)["matches"]
blocking = set()
for match in matches:
    vuln = match["vulnerability"]
    if vuln["severity"] in {"High", "Critical"} and vuln["fix"]["state"] == "fixed":
        package = match["artifact"]
        blocking.add((vuln["severity"], vuln["id"], package["name"], package["version"]))
for item in sorted(blocking):
    print(" ".join(item))
counts = Counter(m["vulnerability"]["severity"] for m in matches)
summary = (
    f"{sys.argv[2]} has {len(matches)} package/advisory matches, "
    f"including {counts['Critical']} Critical and {counts['High']} High. "
    f"{len(blocking)} fixable Critical or High matches block this build."
)
print(summary)
if os.getenv("GITHUB_STEP_SUMMARY"):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(summary + "\n", file=out)
sys.exit(bool(blocking))
PY
