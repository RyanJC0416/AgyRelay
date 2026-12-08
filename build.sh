#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="/Applications/AgyRelay.app"
BIN_LINK="$HOME/.local/bin/agy-relay"

echo "==> Building AgyRelay.app..."
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

swiftc -O -parse-as-library \
  -framework AppKit -framework SwiftUI \
  "$ROOT_DIR/AgyRelayApp.swift" \
  -o "$APP_DIR/Contents/MacOS/AgyRelay"

cp "$ROOT_DIR/agy_relay_core.py" "$APP_DIR/Contents/Resources/agy_relay_core.py"
chmod +x "$APP_DIR/Contents/Resources/agy_relay_core.py"

cat > "$APP_DIR/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleExecutable</key>
  <string>AgyRelay</string>
  <key>CFBundleIdentifier</key>
  <string>io.github.ryanjc0416.AgyRelay</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>AgyRelay</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
EOF

codesign --force --deep --sign - "$APP_DIR" >/dev/null 2>&1 || true

mkdir -p "$(dirname "$BIN_LINK")"
ln -sf "$APP_DIR/Contents/Resources/agy_relay_core.py" "$BIN_LINK"

echo "==> Installed: $APP_DIR"
echo "==> CLI / MCP: $BIN_LINK"
