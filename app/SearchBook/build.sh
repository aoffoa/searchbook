#!/bin/bash
# SearchBook — build native macOS wrapper (WKWebView → localhost:8000)
# ใช้: bash build.sh  → ได้ SearchBook.app/ (ad-hoc signed)
set -e
cd "$(dirname "$0")"

echo "→ compiling main.swift (arm64)"
swiftc -O -o SearchBook main.swift -framework Cocoa -framework WebKit

echo "→ assembling SearchBook.app"
rm -rf SearchBook.app
mkdir -p SearchBook.app/Contents/MacOS SearchBook.app/Contents/Resources
cp SearchBook SearchBook.app/Contents/MacOS/SearchBook
cp Info.plist SearchBook.app/Contents/Info.plist
cp AppIcon.icns SearchBook.app/Contents/Resources/AppIcon.icns

echo "→ ad-hoc codesign"
codesign --force --deep -s - SearchBook.app

echo "✓ done → SearchBook.app  (รัน: open SearchBook.app)"
