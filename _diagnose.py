import requests, re

html = requests.get('https://jiayaoji.cn/?v=V710u', timeout=15).text

# 找 compressDef 函数
m = re.search(r'function compressDef[\s\S]{0,2000}', html)
print("=== compressDef 函数 ===")
print(m.group(0)[:1500] if m else "NOT FOUND")
print()

# 找 DEFAULT_CATEGORY_TREE 里 食方(shiyang) 下 内科食方 的 children
# 用正则粗略抓
import json

# 找 compressDef 后被改的叶子名列表
leaf_short = re.findall(r"_LEAF_SHORT\s*=\s*\{([^}]+)\}", html)
if leaf_short:
    print("=== _LEAF_SHORT (压缩映射表) ===")
    print(leaf_short[0][:800])
else:
    print("=== _LEAF_SHORT NOT FOUND ===")

# 看 compressDef 做了啥
if m:
    code = m.group(0)
    print("\n=== compressDef 完整代码 ===")
    print(code)
