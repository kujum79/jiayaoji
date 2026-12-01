import requests, io

# 先从本地找 003伤寒.pdf 看看
# 让用户刚才可能上传的日志里看文件名
# 但先测 parse-file 接口本身
# 找个测试 PDF？暂时直接看接口返回空 content 的场景

# 让我看服务器上 12:46:38 那次 parse-file 到底返回了啥
# 写一个诊断脚本：上传一个小的文本 PDF 看看
print("=== 诊断 PDF 解析 ===")
print()

# 直接查服务器上有没有存储用户刚上传的文件
# 或者直接检查 parse-file 接口对文本 PDF 的返回
