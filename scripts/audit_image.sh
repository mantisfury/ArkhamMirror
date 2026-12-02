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
python3 - "$output/advisories.grype.json" <<'PY'
import json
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
print(f"{len(matches)} package/advisory matches; {len(blocking)} fixable High or Critical matches.")
sys.exit(bool(blocking))
PY
