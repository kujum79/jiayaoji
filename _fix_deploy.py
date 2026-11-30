import subprocess

SSH_KEY = r"C:\Users\HUAWEI\.ssh\id_ed25519_jiayaoji"
def run(cmd):
    full = f'ssh -i "{SSH_KEY}" -o StrictHostKeyChecking=no admin@47.97.178.39 {cmd}'
    return subprocess.run(full, shell=True, capture_output=True, text=True, timeout=30).stdout

# 1. 看 parse-diet 附近的完整错误日志
print("=== 1. parse-diet 错误详情 ===")
print(run('sudo journalctl -u jiayaoji --no-pager --since "2025-11-30 13:30:00" --until "2025-11-30 13:35:00" 2>/dev/null'))

# 2. DB ALTER TABLE
print("\n=== 2. DB 手动加字段 ===")
print(run('sqlite3 /var/www/jiayaoji/backend/food_hall.db "ALTER TABLE food_hall_scan_uploads ADD COLUMN structured_data TEXT DEFAULT \'\'; ALTER TABLE food_hall_scan_uploads ADD COLUMN article_type TEXT DEFAULT \'\'; .schema food_hall_scan_uploads"'))

# 3. 重启验证
print("\n=== 3. 重启服务 ===")
print(run("sudo systemctl restart jiayaoji && sleep 2 && sudo systemctl is-active jiayaoji"))
