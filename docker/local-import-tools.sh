#!/bin/sh
# Use the signed Debian source and its normal hardened packaging. Only the
# optional HTTP client is disabled. Keep image formats, languages, compressed
# OCR models, fonts and all PDF utilities. Run once per clean builder.
set -eu
# Debian documentation tools import modules from Debian's system Python.
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
case "$1" in
    tesseract|poppler) name="$1" ;;
    *) exit 2 ;;
esac

# /src is populated in a separate, network-enabled Docker layer.
mkdir /packages /sources
cd /src
# Ship the exact corresponding source and rebuild recipe with the binaries.
cp ./*.dsc ./*.tar.* /sources/
cd "$name"-*/
version=$(dpkg-parsechangelog -S Version)
date=$(dpkg-parsechangelog -S Date)
{
    printf '%s (%s+arkham1) trixie; urgency=medium\n\n' "$name" "$version"
    printf '  * Disable optional libcurl support for local imports.\n\n'
    printf ' -- ArkhamMirror <build@localhost>  %s\n\n' "$date"
    cat debian/changelog
} > changelog.new
mv changelog.new debian/changelog

case "$name" in
    tesseract)
        test "$(grep -c '^[[:space:]]*\./configure --host=' debian/rules)" = 1
        sed -i 's#\./configure --host=#./configure --without-curl --host=#' debian/rules
        ;;
    poppler)
        # Debian ignores test failures because it lacks these files.
        # The Docker builder supplies the matching tree from upstream.
        test -f ../test/unittestcases/xr01.pdf
        test "$(grep -c '^[[:space:]]*-dh_auto_test$' debian/rules)" = 1
        sed -i 's#-dh_auto_test$#dh_auto_test || sh /check-poppler.sh#' debian/rules
        printf '\nCONFIGURE_ARGS += -DENABLE_LIBCURL=OFF\n' >> debian/rules
        ;;
esac
export DEB_BUILD_OPTIONS="parallel=3 noautodbgsym"
dpkg-buildpackage -B --no-sign
case "$name" in
    tesseract) cp ../tesseract-ocr_*.deb ../libtesseract5_*.deb /packages/ ;;
    poppler) cp ../poppler-utils_*.deb ../libpoppler147_*.deb /packages/ ;;
esac
# Avoid storing build objects in Docker's cache.
debian/rules clean
