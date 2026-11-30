import subprocess

SSH_KEY = r"C:\Users\HUAWEI\.ssh\id_ed25519_jiayaoji"
def run(cmd, timeout=30):
    full = f'ssh -i "{SSH_KEY}" -o StrictHostKeyChecking=no admin@47.97.178.39 {cmd}'
    r = subprocess.run(full, shell=True, capture_output=True, text=True, timeout=timeout)
    return r.stdout + " || STDERR: " + r.stderr

print("=== 1. DB ALTER TABLE ===")
print(run('"sqlite3 /var/www/jiayaoji/backend/food_hall.db \"ALTER TABLE food_hall_scan_uploads ADD COLUMN structured_data TEXT DEFAULT \'\'; ALTER TABLE food_hall_scan_uploads ADD COLUMN article_type TEXT DEFAULT \'\';\""', 15))

print("\n=== 2. 重启 ===")
print(run('"sudo systemctl restart jiayaoji && sleep 3 && sudo systemctl is-active jiayaoji"', 20))

print("\n=== 3. parse-diet 最近 10 条日志 ===")
print(run('"sudo journalctl -u jiayaoji --no-pager -g parse-diet -n 10"', 15))

print("\n=== 4. 通用 Python Error 日志 ===")
print(run('"sudo journalctl -u jiayaoji --no-pager | grep -i error | tail -10"', 15))
