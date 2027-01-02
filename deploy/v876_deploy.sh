#!/usr/bin/env bash
# ============================================================
# 家肴记 V876 公测订阅功能 · 服务器部署脚本
#
# 用法（在服务器上执行）：
#   bash deploy/v876_deploy.sh
#
# 本脚本完成：拉取最新代码 → 重启后端 → 健康检查 → 路由冒烟
# ============================================================
set -euo pipefail

REPO="${REPO:-/var/www/jiayaoji}"
BASE="${BASE:-https://jiayaoji.cn}"
EXPECTED_VER="V876"

echo "===== 家肴记 V876 部署脚本 ====="
echo ""

# ---------- 1. 拉取最新代码 ----------
echo "== 1/5 拉取最新代码（$REPO） =="
cd "$REPO"
git fetch --all
git reset --hard origin/main
echo ""

# 核对版本号
echo "== 2/5 核对版本号 =="
ver=$(grep -oE "APP_VER *= *'V[0-9]+" frontend/index.html | head -1 | grep -oE "V[0-9]+" || true)
echo "本地版本：$ver"
if [ "$ver" != "$EXPECTED_VER" ]; then
    echo "⚠️  版本号不匹配！期望 $EXPECTED_VER，实际 $ver"
    echo "请确认代码已推送成功。"
    exit 1
fi
echo "✅ 版本号正确（$EXPECTED_VER）"
echo ""

# ---------- 3. 重启后端服务 ----------
echo "== 3/5 重启后端服务 =="
sudo systemctl restart jiayaoji
sleep 3
echo "服务状态："
systemctl is-active jiayaoji
echo ""

# ---------- 4. 健康检查 ----------
echo "== 4/5 健康检查 =="
health=$(curl -sS -m 5 http://127.0.0.1:8000/health || echo "FAILED")
echo "健康检查：$health"
if [ "$health" = "FAILED" ]; then
    echo "❌ 后端健康检查失败！查看日志："
    echo "   sudo journalctl -u jiayaoji -n 50 --no-pager"
    exit 1
fi
echo ""

# ---------- 5. 新接口验证 ----------
echo "== 5/5 验证新接口 /api/beta-subscribe/list =="
resp=$(curl -sS -m 5 http://127.0.0.1:8000/api/beta-subscribe/list || echo "FAILED")
echo "响应：$resp"
if echo "$resp" | grep -q '"ok":true'; then
    echo "✅ 公测订阅接口正常"
else
    echo "⚠️  公测订阅接口异常，请检查后端日志"
fi
echo ""

echo "===== 部署完成 ====="
echo "线上版本应为 $EXPECTED_VER"
echo "浏览器访问 https://jiayaoji.cn/app ，按 Ctrl+Shift+R 强刷"
echo "控制台应输出：家肴记前端版本: $EXPECTED_VER-..."
echo ""
echo "验证清单："
echo "  1. 食养堂标题行右侧出现「🎁 订阅」按钮"
echo "  2. 食养家标题行右侧出现「🎁 订阅」按钮"
echo "  3. 点击订阅 → 弹窗 → 勾选协议 → 免费领取 → 成功页"
echo "  4. GET $BASE/api/beta-subscribe/list 返回 ok:true"
