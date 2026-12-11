import requests, json
payload = {
    "target_date": "2026-12-11",
    "meal": "dinner",
    "dining_count": 2,
    "family_tags": ["有老人"],
    "season": "冬",
    "fridge_items": [
        {"name": "猪肉", "quantity": "1斤", "expiring": True},
        {"name": "菠菜", "quantity": "1把", "expiring": True},
    ],
}
try:
    r = requests.post("http://127.0.0.1:8000/api/quick_meal_plan", json=payload, timeout=90)
    print("STATUS:", r.status_code)
    print(json.dumps(r.json(), ensure_ascii=False, indent=2)[:1500])
except Exception as e:
    print("ERR:", e)
