import urllib.request, json
data = json.dumps({"city": "上海", "days": 3}).encode()
req = urllib.request.Request("http://127.0.0.1:8000/api/weather", data=data, headers={"Content-Type": "application/json"})
resp = urllib.request.urlopen(req, timeout=15)
print(json.dumps(json.loads(resp.read()), ensure_ascii=False, indent=2)[:800])
