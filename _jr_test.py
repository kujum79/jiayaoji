#!/usr/bin/env python3
import urllib.request, json

# Test all new endpoints
tests = [
    ('GET', '/api/recipes', None, {'x-family-id':'testfamily'}),
    ('POST', '/api/recipes/save', json.dumps({'recipe':{'dish_name':'测试','ingredients':[{'name':'水','amount':'1杯'}],'steps':[]},'familyId':'testfamily'}).encode(), {'Content-Type':'application/json','x-family-id':'testfamily'}),
    ('GET', '/api/recipes/rcp_test', None, {'x-family-id':'testfamily'}),
]
for m, p, body, h in tests:
    try:
        req = urllib.request.Request('http://127.0.0.1:8000' + p, data=body, headers=h, method=m)
        r = urllib.request.urlopen(req, timeout=10)
        print(f'{m} {p}: {r.status} {r.read().decode()[:200]}')
    except Exception as e:
        print(f'{m} {p}: FAIL {e}')

# list all routes - hit /openapi.json
try:
    r = urllib.request.urlopen('http://127.0.0.1:8000/openapi.json', timeout=10)
    data = json.loads(r.read())
    paths = [p for p in data.get('paths',{}) if 'recipe' in p.lower()]
    print('\nAll recipe paths:', paths)
except Exception as e:
    print('openapi FAIL:', e)
