#!/bin/bash
# Double-click in Finder. Run the embedded installer directly so Launch Services
# cannot reject an app whose executable bit was normalized by ZIP/artifact tools.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HERE/macos/SpineMaskInstaller.app"
EXEC="$APP/Contents/MacOS/SpineMaskInstaller"

if [ ! -f "$EXEC" ]; then
  echo "Spine Mask installer is missing: $EXEC" >&2
  exit 1
fi

# ZIP extraction and CI artifact transport can drop executable mode bits.
# Restore the app entrypoint and the bundled native host before launching.
find "$APP" -type f \( -name "SpineMaskInstaller" -o -name "spinemaskbridge" \) -exec chmod u+x {} +

if [ ! -x "$EXEC" ]; then
  echo "Cannot make the Spine Mask installer executable: $EXEC" >&2
  exit 1
fi

exec "$EXEC" "$@"
