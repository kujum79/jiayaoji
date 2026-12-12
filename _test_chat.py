import os, json, urllib.request
key = ''
with open('/etc/jiayaoji/api-keys.env') as f:
    for line in f:
        if line.startswith('SILICONFLOW_API_KEY='):
            key = line.strip().split('=', 1)[1].strip(); break

payload = json.dumps({
    "model": "deepseek-ai/DeepSeek-V4-Pro",
    "messages": [{"role":"user","content":"你好，一句话回答"}],
    "max_tokens": 50
}).encode()

req = urllib.request.Request(
    'https://api.siliconflow.cn/v1/chat/completions',
    data=payload,
    headers={
        'Authorization': f'Bearer {key}',
        'Content-Type': 'application/json'
    }
)
import time; t0=time.time()
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read())
        print(f"SUCCESS ({time.time()-t0:.1f}s)")
        print(f"Reply: {data['choices'][0]['message']['content'][:100]}")
except urllib.error.HTTPError as e:
    body = e.read().decode()[:500] if hasattr(e,'read') else ''
    print(f"HTTP {e.code} ({time.time()-t0:.1f}s): {body}")
except Exception as e:
    print(f"FAIL ({time.time()-t0:.1f}s): {type(e).__name__}: {e}")
