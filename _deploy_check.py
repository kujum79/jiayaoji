import subprocess, sys, json

SSH_KEY = r"C:\Users\HUAWEI\.ssh\id_ed25519_jiayaoji"
SSH_OPTS = f'ssh -i "{SSH_KEY}" -o StrictHostKeyChecking=no admin@47.97.178.39'

def run(cmd):
    full = f"{SSH_OPTS} {cmd}"
    r = subprocess.run(full, shell=True, capture_output=True, text=True, timeout=20)
    return r.stdout.strip(), r.stderr.strip(), r.returncode

# 1. Check recent backend logs
print("=== 1. 后端日志 (最后 30 行) ===")
out, err, code = run('sudo journalctl -u jiayaoji --no-pager -n 30')
print(out[-1500:])
if err:
    print("STDERR:", err[-500:])

# 2. Check DB columns
print("\n=== 2. DB 表字段 ===")
out, err, code = run('sqlite3 /var/www/jiayaoji/backend/food_hall.db ".schema food_hall_scan_uploads"')
print(out)
if "structured_data" not in out or "article_type" not in out:
    print("!!! 缺少新字段！需要手动 ALTER TABLE !!!")

# 3. Restart and test parse-diet with a longer timeout in background
print("\n=== 3. 重启服务 ===")
out, err, code = run('sudo systemctl restart jiayaoji && sleep 2 && sudo systemctl is-active jiayaoji')
print("状态:", out)
