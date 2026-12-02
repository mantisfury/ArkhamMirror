#!/bin/sh
# Called only if dh_auto_test fails in the disconnected Poppler builder.
# Keep the unmodified suite and fixtures. Allow exactly one known upstream
# failure, and only when the matching Debian library has the same behavior.
set -eu
cd obj-*
test "$(cut -d: -f2- Testing/Temporary/LastTestsFailed.log)" = check_qt6_signature_basics

# Independently require every other suite to pass.
ctest --no-tests=error --output-on-failure -E '^check_qt6_signature_basics$'
cd qt6/tests
test_program=./check_qt6_signature_basics
stock=/reference/usr/lib/$(dpkg-architecture -qDEB_HOST_MULTIARCH)
# Ensure the two checks genuinely load different libraries.
ldd "$test_program" | grep -F 'libpoppler.so.147 => /src/'
LD_LIBRARY_PATH="$stock" ldd "$test_program" | grep -F "libpoppler.so.147 => $stock/"

for variant in local debian; do
    if [ "$variant" = debian ]; then export LD_LIBRARY_PATH="$stock"; fi
    result=0
    "$test_program" >"$variant.out" || result=$?
    cat "$variant.out"
    test "$result" = 1
    grep -F 'FAIL!  : TestSignatureBasics::testPgp(gpg) Compared values are not the same' "$variant.out"
    grep -E '^ +Actual +\(siginfo0->getSignerName\(\)\) +: ""$' "$variant.out"
    grep -F 'Totals: 11 passed, 1 failed, 0 skipped, 0 blacklisted,' "$variant.out"
    sed '/^Totals:/d' "$variant.out" >"$variant.cases"
done
diff -u local.cases debian.cases
echo "Poppler warning: both libraries failed the same OpenPGP signer test. All other suites passed."
