import re, sys
with open('/var/www/jiayaoji/frontend/index.html') as f:
    h = f.read()
blocks = re.findall(r'<script>(.*?)</script>', h, re.DOTALL)
print('total blocks:', len(blocks))
big = max(blocks, key=len)
print('biggest:', len(big), 'chars')
funcs = re.findall(r'^function\s+\w+', big, re.MULTILINE)
print('top-level function decls:', len(funcs))
print('first 20:', funcs[:20])
opens = big.count('{')
closes = big.count('}')
print('{:', opens, '}:', closes, 'diff:', opens-closes)
print('(:', big.count('('), '):', big.count(')'), 'diff:', big.count('(')-big.count(')'))
print('[:', big.count('['), ']:', big.count(']'), 'diff:', big.count('[')-big.count(']'))
# 检查 showAppRoot 定义位置
m = re.search(r'function showAppRoot', big)
if m: print('showAppRoot at char', m.start(), 'line approx', big[:m.start()].count('\n'))
# 检查 showAppRoot 调用位置
for m2 in re.finditer(r'showAppRoot\(', big):
    print('  showAppRoot( call at char', m2.start(), 'line approx', big[:m2.start()].count('\n'))
