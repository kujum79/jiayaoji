import subprocess

SSH_KEY = r"C:\Users\HUAWEI\.ssh\id_ed25519_jiayaoji"
def run(cmd, timeout=20):
    full = f'ssh -i "{SSH_KEY}" -o StrictHostKeyChecking=no admin@47.97.178.39 {cmd}'
    r = subprocess.run(full, shell=True, capture_output=True, text=True, timeout=timeout)
    return r.stdout + ("\nSTDERR: " + r.stderr if r.stderr else "")

# Python 方式 ALTER TABLE（服务器没 sqlite3 CLI）
print("=== 用 Python 修复 DB ===")
fix_sql = '''"python3 -c '
import sqlite3
conn = sqlite3.connect(\"/var/www/jiayaoji/backend/food_hall.db\")
cur = conn.execute(\"PRAGMA table_info(food_hall_scan_uploads)\")
cols = [r[1] for r in cur]
print(\"当前字段:\", cols)
try:
    conn.execute(\"ALTER TABLE food_hall_scan_uploads ADD COLUMN structured_data TEXT DEFAULT \\'\\'\")
    print(\"+ structured_data OK\")
except Exception as e:
    print(\"structured_data:\", e)
try:
    conn.execute(\"ALTER TABLE food_hall_scan_uploads ADD COLUMN article_type TEXT DEFAULT \\'\\'\")
    print(\"+ article_type OK\")
except Exception as e:
    print(\"article_type:\", e)
conn.commit()
conn.close()
print(\"完成\")
'"'''
print(run(fix_sql, 20))
