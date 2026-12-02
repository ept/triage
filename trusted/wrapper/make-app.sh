#!/bin/sh
# Builds the wrapper and puts it into an application bundle, "Email Triage.app", so that it
# can be started from the Finder, the Dock or Spotlight instead of a terminal.
#
#     ./make-app.sh [directory]        (default: ~/Applications)
#
# Run it in the reviewed copy of the repository (see README.md): what ends up in the bundle
# is the program built from the source next to this script, the icon, and Info.plist.
# Nothing is downloaded beyond what `cargo build --locked` needs.
set -eu

cd "$(dirname "$0")"
if [ "$(uname)" != Darwin ]; then
    echo "This makes a macOS application; run it on a Mac." >&2
    exit 1
fi
destination="${1:-$HOME/Applications}"
app="$destination/Email Triage.app"

cargo build --release --locked

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# The icon, in the sizes that macOS wants.
iconset="$work/icon.iconset"
mkdir "$iconset"
for size in 16 32 128 256 512; do
    double=$((size * 2))
    sips -z "$size" "$size" icon.png --out "$iconset/icon_${size}x${size}.png" >/dev/null
    sips -z "$double" "$double" icon.png --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil --convert icns --output "$work/icon.icns" "$iconset"

new="$work/Email Triage.app"
mkdir -p "$new/Contents/MacOS" "$new/Contents/Resources"
cp target/release/email-triage "$new/Contents/MacOS/email-triage"
cp Info.plist "$new/Contents/Info.plist"
cp "$work/icon.icns" "$new/Contents/Resources/icon.icns"
# A signature of its own making ("ad hoc"), which covers the bundle as a whole. It says
# nothing about who built it; macOS wants one before it runs a program on Apple silicon.
codesign --force --sign - "$new"

mkdir -p "$destination"
rm -rf "$app"
mv "$new" "$app"
echo "Made $app"
