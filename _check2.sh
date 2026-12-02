#!/bin/bash
cd /var/www/jiayaoji
echo "=== charset ==="
head -5 frontend/index.html
echo ""
echo "=== viewport meta ==="
grep -i "viewport" frontend/index.html | head -2
echo ""
echo "=== emoji in source ==="
grep -o '📅\|🧊\|🥣\|❤️' frontend/index.html | head -10
echo ""
echo "=== check font-family on key elements ==="
grep -n "font-family" frontend/index.html | head -15
echo ""
echo "=== appRoot width ==="
grep -n "appRoot\|phone-frame" frontend/index.html | head -10
