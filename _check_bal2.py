import re
with open('/var/www/jiayaoji/frontend/index.html') as f:
    h = f.read()
blocks = re.findall(r'<script>(.*?)</script>', h, re.DOTALL)
big = max(blocks, key=len)

# 去掉正则字面量（简化：/.../g 形式）
lines = big.split('\n')
depth = 0
paren_depth = 0
bracket_depth = 0
first_bad_paren = None

for i, line in enumerate(lines, 1):
    # 1. 去掉正则字面量 /.../flags（简化处理）
    clean = re.sub(r'/[^/]*[gimsuy]*', '', line)
    # 2. 去掉字符串
    clean = re.sub(r"'[^']*'", "''", clean)
    clean = re.sub(r'"[^"]*"', '""', clean)
    # 3. 去掉注释
    clean = re.sub(r'//.*', '', clean)
    clean = re.sub(r'/\*.*?\*/', '', clean)
    
    for ch in clean:
        if ch == '{': depth += 1
        elif ch == '}': depth -= 1
        elif ch == '(': paren_depth += 1
        elif ch == ')': paren_depth -= 1
        elif ch == '[': bracket_depth += 1
        elif ch == ']': bracket_depth -= 1
    
    if paren_depth < 0 and first_bad_paren is None:
        first_bad_paren = i
        print(f'FIRST BAD paren depth at line {i}: {paren_depth}')
        print(f'  original: {line[:300]}')
    if bracket_depth < 0:
        print(f'BAD bracket depth at line {i}: {bracket_depth}  {line[:100]}')
        break

print(f'\nFinal: {{:{depth}  (:{paren_depth}  [:{bracket_depth}')
print(f'\nFirst bad paren: line {first_bad_paren}')
# 检查 L22539 附近
print('\n--- Around line 22539 ---')
for j in range(22535, min(22545, len(lines)+1)):
    print(f'  {j}: {lines[j-1][:200]}')
