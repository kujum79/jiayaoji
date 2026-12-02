#!/bin/bash
echo "=== APP_VER on server ==="
curl -s -H "Cache-Control: no-cache" https://jiayaoji.cn/ | grep -o "V710x-20261202[^\"']*" | head -1
echo ""
echo "=== font-family emoji chain ==="
curl -s -H "Cache-Control: no-cache" https://jiayaoji.cn/ | grep -o "Segoe UI Emoji\|Apple Color Emoji\|Noto Color Emoji\|Android Emoji" | sort -u
echo ""
echo "=== standalone media query ==="
curl -s -H "Cache-Control: no-cache" https://jiayaoji.cn/ | grep -c "display-mode: standalone"
echo ""
echo "=== SW v6 ==="
curl -s https://jiayaoji.cn/service-worker.js | grep CACHE_NAME
echo ""
echo "=== key CSS snippets ==="
curl -s -H "Cache-Control: no-cache" https://jiayaoji.cn/ | grep -o "text-size-adjust: 100% !important" | wc -l
curl -s -H "Cache-Control: no-cache" https://jiayaoji.cn/ | grep -o "zoom: 1" | head -1
