import re
with open('/var/www/jiayaoji/frontend/index.html') as f:
    h = f.read()
blocks = re.findall(r'<script>(.*?)</script>', h, re.DOTALL)
big = max(blocks, key=len)

# 逐行找括号不平衡点
lines = big.split('\n')
depth = 0
paren_depth = 0
bracket_depth = 0
first_bad_paren = None
first_bad_brace = None
first_bad_bracket = None

for i, line in enumerate(lines, 1):
    # 忽略字符串内的括号（简单处理：去掉引号内容）
    clean = re.sub(r"'[^']*'", "''", line)
    clean = re.sub(r'"[^"]*"', '""', clean)
    clean = re.sub(r'`[^`]*`', '``', clean)
    # 忽略注释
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
        print(f'FIRST BAD ( depth at line {i}: {paren_depth}')
        print(f'  content: {line[:200]}')
    if depth < 0 and first_bad_brace is None:
        first_bad_brace = i
        print(f'FIRST BAD {{ depth at line {i}: {depth}')
    if bracket_depth < 0 and first_bad_bracket is None:
        first_bad_bracket = i
        print(f'FIRST BAD [ depth at line {i}: {bracket_depth}')

print(f'\nFinal: {{:{depth}  (:{paren_depth}  [:{bracket_depth}')
print(f'\nFirst bad (: line {first_bad_paren}')
