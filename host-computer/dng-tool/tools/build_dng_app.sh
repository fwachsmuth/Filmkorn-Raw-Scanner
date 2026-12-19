#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
work=build/dng-tool
app="build/Filmkorn DNG Tool.app"
mkdir -p "$work" "$app/Contents/MacOS" "$app/Contents/Resources"
export MACOSX_DEPLOYMENT_TARGET=14.0
for unit in profile engine; do
    xcrun clang++ -arch arm64 -std=c++17 -O2 -Wall -Wextra -Wpedantic -c "src/dng/$unit.cpp" -o "$work/$unit.o"
done
xcrun swiftc -target arm64-apple-macosx14.0 -swift-version 5 -parse-as-library -O \
    -module-cache-path "$work/modules" -import-objc-header src/dng/api.h \
    src/dng/Session.swift src/dng/Content.swift src/dng/App.swift "$work/profile.o" "$work/engine.o" -lc++ -o "$work/FilmkornDNG"
mkdir -p "$work/FilmkornDNG.iconset"
xcrun swiftc -module-cache-path "$work/modules" tools/dng_icon.swift -o "$work/icon"
"$work/icon" "$work/FilmkornDNG.iconset"
iconutil -c icns "$work/FilmkornDNG.iconset" -o "$app/Contents/Resources/FilmkornDNG.icns"
cp src/dng/Info.plist "$app/Contents/"
cp "$work/FilmkornDNG" "$app/Contents/MacOS/FilmkornDNG"
codesign --force --sign - "$app"
codesign --verify --strict "$app"
echo "$PWD/$app"
if [[ "${1:-}" == "--screenshots" ]]; then
    xcrun swiftc -target arm64-apple-macosx14.0 -swift-version 5 -parse-as-library \
        -module-cache-path "$work/modules" -import-objc-header src/dng/api.h \
        src/dng/Session.swift src/dng/Content.swift tests/dng_views.swift \
        "$work/profile.o" "$work/engine.o" -lc++ -o "$work/views"
    python3 -B tests/check_dng_app.py --demo > "$work/view-fixtures.log"
    "$work/views" "$(sed -n '1s/^Disposable fixtures //p' "$work/view-fixtures.log")"
fi
