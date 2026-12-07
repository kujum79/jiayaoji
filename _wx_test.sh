source /etc/jiayaoji/api-keys.env 2>/dev/null
echo "QWEATHER_API_KEY=${QWEATHER_API_KEY:0:8}..."
echo "QWEATHER_API_HOST=$QWEATHER_API_HOST"
echo "--- Test devapi (free) ---"
curl -s "https://devapi.qweather.com/geo/v2/city/lookup?location=北京&number=1&key=$QWEATHER_API_KEY" | head -c 300
echo ""
echo "--- Test 7d ---"
curl -s "https://devapi.qweather.com/v7/weather/7d?location=101010100&key=$QWEATHER_API_KEY" | head -c 300
