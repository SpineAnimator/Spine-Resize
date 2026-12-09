#!/bin/bash
# Legacy helper for manual/advanced ZIP users. The normal macOS flow is to open
# SpineMaskInstaller.app directly; no extension or agent installation is needed.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HERE/SpineMaskInstaller.app"

# Keep compatibility with the previous nested archive layout.
if [ ! -d "$APP" ] && [ -d "$HERE/macos/SpineMaskInstaller.app" ]; then
  APP="$HERE/macos/SpineMaskInstaller.app"
fi
EXEC="$APP/Contents/MacOS/SpineMaskInstaller"

if [ ! -f "$EXEC" ]; then
  echo "Spine Mask installer is missing: $EXEC" >&2
  exit 1
fi

# ZIP extraction and CI artifact transport can drop executable mode bits.
find "$APP" -type f \( -name "SpineMaskInstaller" -o -name "spinemaskbridge" \) -exec chmod u+x {} +

if [ ! -x "$EXEC" ]; then
  echo "Cannot make the Spine Mask installer executable: $EXEC" >&2
  exit 1
fi

exec "$EXEC" "$@"
