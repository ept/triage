#!/bin/sh
# Builds the wrapper and puts it into an application bundle, "Email Triage.app", so that it
# can be started from the Finder, the Dock or Spotlight instead of a terminal.
#
#     ./make-app.sh [directory]        (default: ~/Applications)
#
# Run it in the reviewed copy of the repository (see README.md): what ends up in the bundle
# is the program built from the source next to this script, the icon, and Info.plist.
# Nothing is downloaded beyond what `cargo build --locked` needs.
#
# The new program's self-test runs here, as part of the build (a window opens and closes by
# itself, for about half a minute), so that the application does not have to run it when it
# is first started. If it does not pass, the application is not installed, and the one that
# was there stays.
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

# The self-test, with the program exactly as it will be installed (signing changes the
# file, and a pass is remembered for the file). The wrapper looks at what is remembered when
# it starts, and runs the self-test itself only if the system's web view has changed since.
if ! "$new/Contents/MacOS/email-triage" --check; then
    echo "The self-test did not pass, so the application was not installed." >&2
    exit 1
fi

mkdir -p "$destination"
rm -rf "$app"
mv "$new" "$app"
echo "Made $app"
