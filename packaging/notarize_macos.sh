#!/usr/bin/env bash
# Sign, notarize, staple, and package dist/Synmich.app on macOS.
#
# Prerequisites (one-time):
#   1. Install a "Developer ID Application" certificate in your login Keychain
#      (Xcode -> Settings -> Accounts -> Manage Certificates -> + -> Developer ID Application).
#   2. Store notarytool credentials once:
#        xcrun notarytool store-credentials synmich-notary \
#          --apple-id "you@example.com" \
#          --team-id "YOUR_TEAM_ID" \
#          --password "xxxx-xxxx-xxxx-xxxx"
#
# Usage:
#   ./packaging/notarize_macos.sh [notarytool-profile]
set -euo pipefail

PROFILE="${1:-synmich-notary}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

ARCH="$(uname -m)"
APP="dist/Synmich.app"
ENTITLEMENTS="packaging/entitlements.plist"
OUT_ZIP="dist/Synmich-macos-${ARCH}.zip"

if [ ! -d "$APP" ]; then
  echo "Building $APP with PyInstaller..."
  PYINSTALLER_BIN="${PYINSTALLER_BIN:-.venv/bin/pyinstaller}"
  "$PYINSTALLER_BIN" --clean --noconfirm packaging/synmich.spec
fi

IDENTITY="${APPLE_SIGN_IDENTITY:-$(security find-identity -v -p codesigning | grep "Developer ID Application" | head -n 1 | sed -E 's/.*"([^"]+)".*/\1/' || true)}"
if [ -z "$IDENTITY" ]; then
  echo "ERROR: No 'Developer ID Application' certificate found in Keychain." >&2
  echo "Create one in Xcode -> Settings -> Accounts -> Manage Certificates -> + -> Developer ID Application." >&2
  exit 1
fi

echo "Signing $APP with: $IDENTITY"
# Sign inner Mach-O binaries, libraries, and nested frameworks first, then the top-level .app bundle.
find "$APP/Contents" -type f \( -name "*.so" -o -name "*.dylib" -o -perm -111 \) | while IFS= read -r bin; do
  if file "$bin" | grep -q "Mach-O"; then
    codesign --force --options runtime --timestamp --entitlements "$ENTITLEMENTS" --sign "$IDENTITY" "$bin"
  fi
done
find "$APP/Contents/Frameworks" -maxdepth 1 -name "*.framework" | while IFS= read -r fw; do
  codesign --force --options runtime --timestamp --entitlements "$ENTITLEMENTS" --sign "$IDENTITY" "$fw"
done
codesign --force --options runtime --timestamp --entitlements "$ENTITLEMENTS" --sign "$IDENTITY" "$APP"
codesign --verify --deep --strict --verbose=2 "$APP"

echo "Zipping for Apple notarization..."
rm -f "$OUT_ZIP"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$OUT_ZIP"

echo "Submitting to Apple Notary Service (profile: $PROFILE)..."
xcrun notarytool submit "$OUT_ZIP" --keychain-profile "$PROFILE" --wait

echo "Stapling notarization ticket to $APP..."
xcrun stapler staple "$APP"
spctl --assess --type execute --verbose=4 "$APP"

echo "Re-creating final stapled zip: $OUT_ZIP"
rm -f "$OUT_ZIP"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$OUT_ZIP"
echo "Done! Signed & notarized archive ready at: $OUT_ZIP"
