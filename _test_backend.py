import urllib.request, json, time
payload = json.dumps({
    "target_date": "2026-12-12",
    "meal": "dinner",
    "dining_count": 2,
    "fridge_items": [],
    "dinner_mode": "light"
}).encode()
req = urllib.request.Request(
    'http://localhost:8000/api/quick_meal_plan',
    data=payload,
    headers={'Content-Type': 'application/json'}
)
t0 = time.time()
try:
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read())
        print(f"HTTP {r.status} ({time.time()-t0:.1f}s)")
        print(f"Plans: {len(data.get('plans',[]))}")
        for p in data.get('plans', []):
            print(f"  {p['name']}: {[d['name'] for d in p['dishes']]}")
except urllib.error.HTTPError as e:
    print(f"HTTP {e.code} ({time.time()-t0:.1f}s): {e.read().decode()[:500]}")
except Exception as e:
    print(f"FAIL ({time.time()-t0:.1f}s): {type(e).__name__}: {e}")
