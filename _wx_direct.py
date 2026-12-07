import urllib.request, json

# 直接测 Open-Meteo 链路
import urllib.parse
# 1. Nominatim
geo_resp = urllib.request.urlopen("https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({"q": "上海", "format": "json", "limit": 1, "accept-language": "zh-CN"}), timeout=15)
geo_data = json.loads(geo_resp.read())
print("Geo result:", geo_data[0] if geo_data else "EMPTY")
lat = float(geo_data[0]["lat"])
lon = float(geo_data[0]["lon"])
print(f"lat={lat}, lon={lon}")

# 2. Open-Meteo
wx_url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
    "latitude": lat, "longitude": lon,
    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,relative_humidity_2m_mean",
    "timezone": "auto", "forecast_days": 3,
})
print(f"Fetching: {wx_url[:80]}...")
wx_resp = urllib.request.urlopen(wx_url, timeout=15)
wx_data = json.loads(wx_resp.read())
print("Meteo result:", json.dumps(wx_data, ensure_ascii=False)[:400])
