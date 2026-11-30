import urllib.request, sys

# 1. 检查线上 index.html 是否包含扫描件按钮
print("=== 1. 线上 HTML 检查 ===")
req = urllib.request.Request('https://jiayaoji.cn/frontend/index.html', headers={'Cache-Control': 'no-cache'})
try:
    r = urllib.request.urlopen(req, timeout=15)
    html = r.read().decode('utf-8', errors='ignore')
    has_scan = '📷 扫描件' in html
    has_v710u = 'V710u' in html
    has_fhscan = '_fhScanOpenOverlay' in html
    print(f'  HTTP {r.status}')
    print(f'  含"📷 扫描件": {has_scan}')
    print(f'  含"V710u": {has_v710u}')
    print(f'  含"_fhScanOpenOverlay": {has_fhscan}')
except Exception as e:
    print(f'  ❌ {e}')
    sys.exit(1)

# 2. 服务器直接 cat index.html 检查
print("\n=== 2. 服务器直接检查 ===")
import subprocess
key = r"C:\Users\HUAWEI\.ssh\id_ed25519_jiayaoji"
ssh = f'ssh -i "{key}" -o StrictHostKeyChecking=no admin@47.97.178.39'
out = subprocess.run(f'{ssh} "grep -c \\"V710u\\" /var/www/jiayaoji/frontend/index.html"', 
                     shell=True, capture_output=True, text=True, timeout=15)
print(f'  V710u 出现次数: {out.stdout.strip()}')

out2 = subprocess.run(f'{ssh} "stat -c \\"%y\\" /var/www/jiayaoji/frontend/index.html"', 
                      shell=True, capture_output=True, text=True, timeout=15)
print(f'  文件修改时间: {out2.stdout.strip()}')

# 3. 检查本地 vs 服务器行数
import subprocess
local_lines = sum(1 for _ in open(r'd:\jiayaoji\frontend\index.html', 'r', encoding='utf-8', errors='ignore'))
out3 = subprocess.run(f'{ssh} "wc -l /var/www/jiayaoji/frontend/index.html"', 
                      shell=True, capture_output=True, text=True, timeout=15)
server_lines = out3.stdout.strip()
print(f'\n=== 3. 行数对比 ===')
print(f'  本地: {local_lines} 行')
print(f'  服务器: {server_lines}')

# 4. 查按钮的条件渲染代码
print("\n=== 4. 按钮渲染上下文 ===")
idx = html.find('📷 扫描件')
if idx > 0:
    print(html[max(0, idx-300):idx+200])
else:
    print('  未找到按钮文本，看看附近有没有 _fhMgrScan')
    idx2 = html.find('_fhMgrScan')
    if idx2 > 0:
        print(html[max(0, idx2-200):idx2+300])
