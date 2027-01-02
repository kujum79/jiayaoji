"""
家肴记 Jiayaoji 后端服务（适配阿里云通义千问）

运行 README：
1. 建议使用 Python 3.9+。
2. 安装依赖（如果已有则跳过）：
   pip install fastapi uvicorn httpx
3. 获取阿里云 DashScope API Key：
   - 登录 `https://dashscope.console.aliyun.com/`
   - 进入 API-KEY 管理，创建新 Key，复制保存。
4. 将 Key 配置到环境变量（禁止写进源码）：
   Windows PowerShell:
   $env:DASHSCOPE_API_KEY="sk-你的阿里云Key"
   或写入 backend/.env：DASHSCOPE_API_KEY=sk-你的阿里云Key（.env 已被 gitignore）
5. 在项目根目录运行：
   uvicorn backend.main:app --reload
6. 前端双击 frontend/index.html 或使用 Live Server 打开。
"""

import base64
import asyncio
import json
import os
import random
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse

import httpx
import requests
from bs4 import BeautifulSoup
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ========== 阿里云通义千问配置 ==========
# V335: 移除源码内置 Key，统一从环境变量 / backend/.env 读取（避免 Key 再次随代码泄露）
# 轮换 Key：控制台创建新 Key → 写入 backend/.env 的 DASHSCOPE_API_KEY → 重启服务 → 禁用旧 Key
ALIYUN_API_KEY = ""
ALIYUN_API_URL = "https://dashscope.aliyuncs.com/api/v1/services/aigc/text-generation/generation"
ALIYUN_MODEL = "qwen-turbo"  # 可选 qwen-plus, qwen-max, qwen-turbo（免费额度多）
# ========================================

# ========== 多模型路由层（model_config.py） ==========
try:
    from backend.model_config import call_ai, route_vision, AIServiceBusy, is_leaked_api_key  # 包形式导入（项目根目录启动 / Render 部署）
except ImportError:  # 直接从 backend 目录启动时按同级模块导入
    from model_config import call_ai, route_vision, AIServiceBusy, is_leaked_api_key  # noqa: E402

# model_config 导入时已加载 backend/.env（已有环境变量优先），这里再解析一次 Key
ALIYUN_API_KEY = os.getenv("DASHSCOPE_API_KEY", "") or os.getenv("ALIYUN_API_KEY", "")
# P0-4: 已泄漏 Key 拒绝使用（黑名单只存 sha256；误配回来也不会直连 dashscope）
if ALIYUN_API_KEY and is_leaked_api_key(ALIYUN_API_KEY):
    print("[安全] 检测到已泄漏的 DashScope Key，已拒绝使用；请先在阿里云控制台轮换", flush=True)
    ALIYUN_API_KEY = ""


def _require_dashscope_key() -> None:
    """V374: 未配置 DashScope Key 时不发起任何阿里百炼请求（避免无意义的失败与日志）。"""
    if not ALIYUN_API_KEY:
        raise HTTPException(status_code=503, detail="阿里百炼（通义千问）未配置 API Key，该功能暂不可用")
# ===================================================

app = FastAPI(
    title="家肴记 - AI家庭膳食助理",
    description="Jiayaoji backend powered by FastAPI and Aliyun Qwen.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==================== V363: AI 接口限流与配额防刷 ====================
# 轻量实现：进程内字典 + 日期重置（单机部署足够；多实例需换 Redis）
_ai_usage_records: Dict[str, Dict[str, Any]] = {}
_usage_lock = threading.Lock()
# 免费/会员当前统一 150 次/天，可用环境变量覆盖
AI_DAILY_QUOTA = int(os.getenv("AI_DAILY_QUOTA", "150") or 150)
# V565: 全局异常告警——群机器人 Webhook（飞书/钉钉/企业微信），在 /etc/jiayaoji/api-keys.env 配置；
# 留空则整个告警链路静默跳过，不影响任何业务
ALERT_WEBHOOK_URL = os.getenv("ALERT_WEBHOOK_URL", "").strip()

# 这些路径会消耗大模型算力，统一挂 check_ai_quota（见各路由 dependencies）
AI_QUOTA_EXEMPT_IPS = {"127.0.0.1", "::1"}


def _quota_identity(request: Request) -> str:
    """提取限流标识：Bearer JWT 里的用户/家庭 ID → 家庭请求头 → 客户端 IP。"""
    try:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth.split(" ", 1)[1].strip()
            parts = token.split(".")
            if len(parts) >= 2 and parts[1]:
                pad = "=" * (-len(parts[1]) % 4)
                payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8", "ignore"))
                for k in ("family_id", "familyId", "sub", "user_id"):
                    v = payload.get(k)
                    if v:
                        return "user:%s" % v
    except Exception:
        pass
    fam = (request.headers.get("x-family-id") or "").strip()
    if fam:
        return "family:%s" % fam
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    ip = fwd or (request.client.host if request.client else "unknown")
    return "ip:%s" % ip


def check_ai_quota(request: Request) -> str:
    """FastAPI 依赖：按标识累计当日 AI 调用次数，超限返回 429。"""
    ident = _quota_identity(request)
    today = time.strftime("%Y-%m-%d")
    with _usage_lock:
        rec = _ai_usage_records.get(ident)
        if not rec or rec.get("date") != today:
            rec = {"date": today, "count": 0}
            _ai_usage_records[ident] = rec
        if rec["count"] >= AI_DAILY_QUOTA:
            raise HTTPException(status_code=429, detail="今日 AI 额度已用完，请明天再来或开通会员")
        rec["count"] += 1
        # 防内存膨胀：记录过多时清掉非今日条目
        if len(_ai_usage_records) > 5000:
            for k in [k for k, v in list(_ai_usage_records.items()) if v.get("date") != today]:
                _ai_usage_records.pop(k, None)
        snapshot = {"ident": ident, "count": rec["count"], "limit": AI_DAILY_QUOTA, "date": today}
    try:
        request.state.ai_quota = snapshot
    except Exception:
        pass
    return ident


class FamilyMember(BaseModel):
    name: str
    age: Optional[int] = None
    place: Optional[str] = None
    taste: Optional[str] = None


class ChatRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    family: List[FamilyMember] = Field(default_factory=list)
    mode: str = "seasonal"  # 推荐模式：seasonal/diet/fridge/preference/nutrition，默认当季推荐


class PlanRequest(BaseModel):
    system_prompt: str = Field(..., min_length=1)
    user_prompt: str = Field(..., min_length=1)
    max_tokens: int = Field(default=8192, ge=100, le=32768)
    mode: Optional[str] = "seasonal"  # AI推荐模式（由前端 RECOMMEND_MODES 传入），缺省当季推荐
    task_type: Optional[str] = None  # V119: 功能标识（plan/audit…），审核评分等走强档模型并计入用量统计
    # V140: json_mode 显式开关（缺省关）。/plan 是多任务统一代理入口（周计划/聊天回复/食材估算等均经此路由），
    # V139 曾无条件强制 JSON 导致聊天回复也输出原始 JSON（用户不可读）——现仅周计划等明确要 JSON 的调用方传 true
    json_mode: bool = False
    subscriptionPlan: Optional[str] = None  # V199/V202: 订阅 tier（basic/premium），后端追加专属 Prompt 指令
    meal_scene: Optional[str] = None  # V373: 餐次场景（dinner 时追加「晚餐减负」规则，早午餐不受影响）


class RecommendRestaurantsRequest(BaseModel):
    """V132: 外出就餐·选餐厅推荐入参（前端同源调用）"""
    scene: str = ""      # 场景（家庭聚餐/朋友聚会…）
    people: str = ""     # 人数
    budget: str = ""     # 人均预算（如 50-100）
    cuisine: str = ""    # 菜系偏好
    location: str = ""   # 位置/地理范围
    taste: str = ""      # 口味偏好
    history: str = ""    # 历史就餐记录摘要


class DishRestaurantInfo(BaseModel):
    """V133: AI点菜引擎·餐厅信息"""
    name: str = ""
    cuisine: str = ""
    city: str = ""
    signatureDishes: List[Any] = Field(default_factory=list)


class DishMenuItem(BaseModel):
    """V133: AI点菜引擎·菜单项"""
    name: str
    price: float = 0
    category: str = ""


class DishDinerProfile(BaseModel):
    """V133: AI点菜引擎·就餐人员"""
    name: str = ""
    age: int = 0
    taste: str = ""
    constitution: str = ""
    tags: List[str] = Field(default_factory=list)


class DishHistoryInfo(BaseModel):
    """V133: AI点菜引擎·历史偏好；V136: 增加点菜历史学习字段"""
    lastVisit: Dict[str, Any] = Field(default_factory=dict)
    ratings: Dict[str, Any] = Field(default_factory=dict)
    lastCombos: List[Any] = Field(default_factory=list)   # 同批就餐者上次点菜组合
    historyText: str = ""                                  # 历史点菜记录文本摘要（注入Prompt）


class RecommendDishesRequest(BaseModel):
    """V133: AI点菜引擎·点菜推荐入参"""
    restaurant: DishRestaurantInfo = Field(default_factory=DishRestaurantInfo)
    menu: List[DishMenuItem] = Field(default_factory=list)
    people: int = 0
    budget: float = 0
    scene: str = ""
    diners: List[DishDinerProfile] = Field(default_factory=list)
    allergens: List[str] = Field(default_factory=list)
    history: DishHistoryInfo = Field(default_factory=DishHistoryInfo)


class ChatResponse(BaseModel):
    response: str


class ParseRequest(BaseModel):
    text: str = Field(..., min_length=1)


class ParseResponse(BaseModel):
    dish_name: str
    ingredients: List[str]
    steps: List[str]
    tags: List[str]


class ParseLinkRequest(BaseModel):
    url: str


class ParseLinkResponse(BaseModel):
    title: str
    content: str
    tags: List[str]
    mainCategory: str  # 食材/食谱/节气/食养/对症
    subCategory: str   # 对应的子分类
    images: List[str] = []  # base64编码的图片列表


class ParseVoiceRequest(BaseModel):
    text: str
    context: str = "食材"  # "食材" 或 "食记"


@app.get("/")
def root(request: Request) -> RedirectResponse:
    # 根路径直接进入家肴记应用，避免浏览器裸显 JSON（健康检查见 /health）
    # V195: 保留查询参数（如 ?demo=铁岭之家 的演示模式入口）
    q = request.url.query
    return RedirectResponse(url="/app" + (("?" + q) if q else ""))


@app.get("/health")
def health() -> Dict[str, str]:
    return {"ping": "pong"}


# ========== V986: 城市→菜系映射表（30 城，可热更新） ==========
CITY_CUISINE_MAP = {
    "武汉": "鄂菜", "黄石": "鄂菜", "宜昌": "鄂菜",
    "铁岭": "东北菜", "沈阳": "东北菜", "哈尔滨": "东北菜", "长春": "东北菜", "大连": "东北菜",
    "上海": "本帮菜", "杭州": "杭帮菜", "宁波": "浙菜", "苏州": "苏帮菜", "南京": "金陵菜",
    "成都": "川菜", "重庆": "川菜", "贵阳": "贵州菜",
    "广州": "粤菜", "深圳": "粤菜", "佛山": "粤菜", "汕头": "潮汕菜", "厦门": "闽南菜",
    "北京": "京菜", "天津": "津菜", "济南": "鲁菜", "青岛": "鲁菜", "西安": "陕菜",
    "长沙": "湘菜", "武汉": "鄂菜", "合肥": "徽菜", "福州": "闽菜", "昆明": "云南菜",
}

@app.get("/api/cuisine-map")
def get_cuisine_map() -> Dict[str, str]:
    return CITY_CUISINE_MAP


# ========== V879: 自动部署 webhook（Gitee push 触发）==========
# 安全：必须带正确的 X-Deploy-Token 头；未设置环境变量则接口禁用
# 用法：Gitee → 仓库 → 管理 → WebHook → 填 https://jiayaoji.cn/api/deploy + 密钥
@app.post("/api/deploy")
async def auto_deploy(request: Request) -> Dict[str, Any]:
    secret = os.environ.get("DEPLOY_SECRET", "")
    if not secret:
        return {"ok": False, "error": "deploy disabled (DEPLOY_SECRET not set)"}
    # 验证密钥：支持三种方式——
    # 1. Gitee WebHook 密码走请求头 X-Gitee-Token
    # 2. 手动调用走请求头 X-Deploy-Token
    # 3. URL 参数 ?password=xxx（兜底）
    token = request.headers.get("X-Deploy-Token", "")
    gitee_token = request.headers.get("X-Gitee-Token", "")
    query_token = request.query_params.get("password", "")
    if token != secret and gitee_token != secret and query_token != secret:
        return {"ok": False, "error": "unauthorized"}, 401
    # 异步执行：立即返回，后台完成 git pull + 重启
    def _do_deploy():
        try:
            repo_dir = "/var/www/jiayaoji"
            subprocess.run(["git", "fetch", "--all"], cwd=repo_dir, timeout=30)
            subprocess.run(["git", "reset", "--hard", "origin/main"], cwd=repo_dir, timeout=30)
            # 重启服务：优先用 systemctl（需免密 sudo），失败则用 kill 自重启
            # 方案A：sudo systemctl restart（需要 admin 免密 sudo）
            r1 = subprocess.run(["sudo", "-n", "systemctl", "restart", "jiayaoji"], timeout=30, capture_output=True, text=True)
            if r1.returncode == 0:
                print("[deploy] systemctl restart ok")
                return
            print(f"[deploy] sudo systemctl failed (rc={r1.returncode}): {r1.stderr}")
            # 方案B：kill 自己，systemd 会自动拉起（需 systemd 配置 Restart=always）
            print("[deploy] falling back to kill self for auto-restart")
            os.kill(os.getpid(), 15)  # SIGTERM，systemd 自动拉起
        except Exception as e:
            print(f"[deploy] error: {e}")
    threading.Thread(target=_do_deploy, daemon=True).start()
    return {"ok": True, "message": "deploy started"}


# ========== V740d5: 天气预报代理（服务器 fetch wttr.in，前端不受 CORS 限制）==========
# wttr.in 响应头没有 Access-Control-Allow-Origin，浏览器直接 fetch 会被拦截
# 这里代理一下，前端走 /api/weather?city=Shanghai 即可
# 前端英→中翻译仍在 _fetchWeatherForSimpleCard() 里做，后端只返回原始 wttr.in JSON
@app.get("/api/weather")
async def api_weather(city: str = "auto") -> Dict[str, Any]:
    try:
        # city=auto 时 wttr.in 不指定城市，从服务器 IP 推断位置
        # 服务器 IP 在阿里云杭州节点，auto 会返回杭州天气——比硬编码某个城市更合理
        # 如果用户有家庭住址，前端会从 familyData.address 提取城市传给这里
        city_param = "" if city == "auto" else city
        url = f"https://wttr.in/{city_param}?format=j1&lang=zh-cn"
        # wttr.in 根据 UA 判断返回 JSON 还是 HTML——如果 UA 是 Python/httpx 它会返回 HTML
        # 必须加浏览器 UA 头确保返回 JSON
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        cur = (data.get("current_condition") or [{}])[0]
        tmr = (data.get("weather") or [{}])[0]
        return {
            "ok": True,
            "desc_en": (cur.get("weatherDesc") or [{}])[0].get("value", ""),
            "temp_c": cur.get("temp_C"),
            "feels_like": cur.get("FeelsLikeC"),
            "humidity": cur.get("humidity"),
            "mintemp_c": tmr.get("mintempC"),
            "maxtemp_c": tmr.get("maxtempC"),
            "city": ((data.get("nearest_area") or [{}])[0].get("areaName") or [{}])[0].get("value", ""),
        }
    except Exception as exc:
        print(f"[weather] 代理失败: {exc}")
        return {"ok": False, "error": str(exc)}


# ========== V695: 讯飞实时语音听写（IAT）转写接口 ==========
# 密钥从 backend/.env 读取：XFYUN_APPID / XFYUN_API_KEY / XFYUN_API_SECRET（禁止写进源码）
XFYUN_APPID = os.getenv("XFYUN_APPID", "").strip()
XFYUN_API_KEY = os.getenv("XFYUN_API_KEY", "").strip()
XFYUN_API_SECRET = os.getenv("XFYUN_API_SECRET", "").strip()
_asr_last_ts: Dict[str, float] = {}  # 简单 IP 限速，防刷


def _xfyun_iat_url() -> str:
    """按讯飞规范生成带签名的 wss 地址（host/date/request-line 做 hmac-sha256）"""
    import hmac
    import hashlib
    from email.utils import formatdate
    from urllib.parse import urlencode
    host = "iat-api.xfyun.cn"
    path = "/v2/iat"
    date = formatdate(usegmt=True)
    origin = f"host: {host}\ndate: {date}\nGET {path} HTTP/1.1"
    signature = base64.b64encode(
        hmac.new(XFYUN_API_SECRET.encode(), origin.encode(), hashlib.sha256).digest()
    ).decode()
    auth = (f'api_key="{XFYUN_API_KEY}", algorithm="hmac-sha256", '
            f'headers="host date request-line", signature="{signature}"')
    # V702 修复：authorization 参数本身需要 base64 编码（官方示例 auth 字段就是 base64 后的字符串）
    auth_b64 = base64.b64encode(auth.encode()).decode()
    return f"wss://{host}{path}?" + urlencode({"authorization": auth_b64, "host": host, "date": date})


@app.post("/api/asr")
async def api_asr(request: Request) -> JSONResponse:
    """V695: 语音转文字。请求体=16kHz/16bit/单声道 PCM 原始字节；返回 {ok, text|error}
    微信内置浏览器无法用浏览器语音（依赖 Google 服务），前端改录音送这里走讯飞。
    V710s: 加总超时 20s 防止 websockets.connect 卡死前端"""
    if not (XFYUN_APPID and XFYUN_API_KEY and XFYUN_API_SECRET):
        return JSONResponse({"ok": False, "error": "语音服务未配置"}, status_code=503)
    ip = request.client.host if request.client else "?"
    now = time.time()
    if now - _asr_last_ts.get(ip, 0) < 2:
        return JSONResponse({"ok": False, "error": "请缓一缓再说一次"}, status_code=429)
    _asr_last_ts[ip] = now
    pcm = await request.body()
    if len(pcm) < 6400:  # <0.2s
        return JSONResponse({"ok": False, "error": "说话太短了，请按住多说几个字"})
    pcm = pcm[: 16000 * 2 * 60]  # 上限 60 秒
    try:
        import websockets
        frame = 320  # 20ms/帧
        total = (len(pcm) + frame - 1) // frame
        text_parts: List[str] = []
        # V710s: 总超时 20s（覆盖 connect + 发送 + 接收全流程）
        async with asyncio.wait_for(websockets.connect(_xfyun_iat_url(), max_size=10 * 1024 * 1024, open_timeout=8, close_timeout=5), timeout=20) as ws:
            for i in range(total):
                chunk = pcm[i * frame:(i + 1) * frame]
                status = 0 if i == 0 else (2 if i == total - 1 else 1)
                await ws.send(json.dumps({
                    "common": {"app_id": XFYUN_APPID},
                    "business": {"language": "zh_cn", "domain": "iat", "accent": "mandarin", "ptt": 1},
                    "data": {"status": status, "format": "audio/L16;rate=16000",
                             "encoding": "raw", "audio": base64.b64encode(chunk).decode()},
                }))
                if i < total - 1:
                    await asyncio.sleep(0.02)  # 约 2 倍速发送，正常语句几秒内完成
            while True:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                except Exception:
                    break
                if msg.get("code") != 0:
                    return JSONResponse({"ok": False, "error": f"语音服务返回异常（{msg.get('code')}）"})
                data = msg.get("data", {}) or {}
                for ws_item in (data.get("result", {}) or {}).get("ws", []):
                    for cw in ws_item.get("cw", []):
                        text_parts.append(cw.get("w", ""))
                if data.get("status") == 2:
                    break
    except asyncio.TimeoutError:
        return JSONResponse({"ok": False, "error": "语音服务响应超时，请再说一次"}, status_code=504)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"语音服务连接失败：{str(e)[:80]}"}, status_code=502)
    text = "".join(text_parts).strip()
    if not text:
        return JSONResponse({"ok": False, "error": "没听清，请再说一次"})
    return JSONResponse({"ok": True, "text": text})


# ========== 语音指令解析接口 ==========
@app.post("/parse_voice", dependencies=[Depends(check_ai_quota)])
async def parse_voice(req: ParseVoiceRequest) -> Dict[str, Any]:
    """
    统一处理食材和食记的语音意图解析。
    请求体: { "text": "用户语音转文字", "context": "食材" 或 "食记" }
    返回: 结构化JSON指令
    """
    context = req.context.strip()
    voice_text = req.text.strip()

    if context == "食记":
        system_prompt = """你是一个语音指令解析助手，专门解析"食记"（三餐计划与记录）场景的语音指令。

用户可能说的话及对应的指令类型：
1. 增加菜谱："明天晚餐加个紫菜蛋花汤"、"后天午餐加个番茄炒蛋"
2. 替换菜谱："明天午餐改成番茄炒蛋"、"今天晚餐换成红烧肉"
3. 删除菜谱："删掉明天早餐的鸡蛋"、"去掉后天午餐的排骨"
4. 清空餐次："明天午餐不要了"、"后天早餐清空"
5. 确认计划："确认明天的午餐"、"确认今天的早餐"
6. 记录实际："今天午餐吃了红烧肉，好吃"、"昨天晚餐吃了鱼汤，味道不错"

请将用户的语音文字解析为以下JSON格式（只返回JSON，不要其他文字）：
{
  "action": "add_plan" / "replace_plan" / "delete_plan" / "clear_plan" / "confirm_plan" / "record_actual",
  "date": "今天" / "明天" / "昨天" / "后天",
  "meal": "breakfast" / "lunch" / "dinner",
  "dish": "菜品名称",
  "rating": "😋" / "🙂" / "😐" / "😞"
}

规则：
- date: 从文字中提取日期关键词，默认"今天"
- meal: 早餐→breakfast, 午餐→lunch, 晚餐→dinner
- dish: 提取菜品名称，去掉量词和动词
- rating: 仅record_actual需要。根据评价语气判断：好吃/赞/棒→😋，不错/还行→🙂，一般→😐，难吃/不好→😞。其他action留空字符串""
- 如果无法识别指令，返回 {"action": "unknown"}
""".strip()
    else:
        system_prompt = """你是一个语音指令解析助手，专门解析"食材"（冰箱食材管理）场景的语音指令。

用户可能说的话及对应的指令类型：
1. 增加："番茄加2个"、"再加两个鸡蛋"、"牛肉加500克"
2. 减少："鸡蛋用掉3个"、"用了两个番茄"、"牛肉减少100克"
3. 设置："牛肉改成500克"、"鸡蛋设为10个"、"番茄改成3个"
4. 清空："鸡蛋用完了"、"番茄没了"、"牛奶清空"
5. 查询："还有多少番茄"、"鸡蛋剩多少"、"牛肉还有多少"
6. 采购计划："看看要买什么"、"采购计划"、"要买什么"
7. 确认采购："就按这个买"、"确认采购"、"按这个买"
8. 移除采购项："番茄不用买了"、"鸡蛋不用买"
9. 添加采购项："要买莴苣"、"买2斤土豆"、"需要买牛肉"、"今天要买西红柿"

请将用户的语音文字解析为以下JSON格式（只返回JSON，不要其他文字）：
{
  "action": "increase" / "decrease" / "set" / "clear" / "query" / "view_shopping" / "confirm_shopping" / "remove_shopping" / "add_to_shopping",
  "name": "食材名称",
  "quantity": 数量(数字),
  "unit": "单位"
}

规则：
- name: 提取食材名称，去掉数字、单位和动词
- quantity: 提取数字（中文数字"两"=2，"十"=10等需转换为阿拉伯数字），无数量时为0
- unit: 克/个/只/条/瓶/包/袋/盒/把/根/块/颗/斤/两/升/毫升等，默认"个"
- view_shopping/confirm_shopping: name/quantity/unit可为空
- add_to_shopping: name必填，quantity无则为0
- 如果无法识别指令，返回 {"action": "unknown"}
""".strip()

    try:
        content = await call_qwen(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": voice_text},
            ],
            json_mode=True,
            task_type="parse_voice",
        )
        result = extract_json_object(content)
        # 确保返回的字段完整
        if context == "食记":
            result.setdefault("action", "unknown")
            result.setdefault("date", "今天")
            result.setdefault("meal", "")
            result.setdefault("dish", "")
            result.setdefault("rating", "")
        else:
            result.setdefault("action", "unknown")
            result.setdefault("name", "")
            result.setdefault("quantity", 0)
            result.setdefault("unit", "个")
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"语音解析失败: {str(e)}")



def build_family_context(family: List[FamilyMember]) -> str:
    if not family:
        return "暂无家庭档案，请按普通家庭口味给出建议。"

    lines = []
    for member in family:
        parts = [
            f"姓名：{member.name}",
            f"年龄：{member.age if member.age is not None else '未知'}",
            f"所在地：{member.place or '未知'}",
            f"口味：{member.taste or '未知'}",
        ]
        lines.append("；".join(parts))
    return "\n".join(lines)


# ========== AI推荐模式 System Prompt 模板 ==========
DEFAULT_RECOMMEND_MODE = "seasonal"

RECOMMEND_MODE_PROMPTS = {
    "seasonal": "你是家庭膳食顾问，擅长顺时养生。请根据当前节气推荐时令菜谱，优先选用当季蔬菜、水果与水产，兼顾口感、营养与家常易做程度。",
    "diet": "你是中医食养顾问。请根据家庭成员的年龄、体质与健康状态推荐调理菜谱，结合温和的中医食养原则，食材搭配与禁忌说明要清晰；不要编造医疗诊断。",
    "fridge": "你是家庭膳食顾问，擅长清空冰箱。请优先消耗家中现有食材推荐菜谱，尽量减少需要额外采购的食材，并对缺少的关键食材给出“缺啥补啥”建议。",
    "preference": "你是家庭膳食顾问，熟悉全家人的口味偏好。请根据用户历史好评、籍贯口味、爱吃与忌口推荐菜品，避免重复近期常吃的菜，让全家都爱吃。",
    "nutrition": "你是营养师。请根据本周饮食结构的营养缺口（如深色蔬菜、优质蛋白、奶类、豆制品、粗粮摄入不足）推荐补充菜谱，参照《中国居民膳食指南》做到荤素搭配、均衡多样。",
}

# 各模式给 /plan 接口的前置侧重指令（/chat 使用完整模板，/plan 前端自带详细上下文，仅追加侧重）
RECOMMEND_MODE_DIRECTIVES = {
    "diet": "【推荐模式：食养调理】请以成员体质与健康状态的食养调理为首要侧重，",
    "fridge": "【推荐模式：消耗家中食材】请以优先消耗家中现有食材、减少额外采购为首要侧重，",
    "preference": "【推荐模式：家庭偏好】请以贴合家人历史好评与口味偏好、避免近期重复为首要侧重，",
    "nutrition": "【推荐模式：营养均衡】请以补齐近期营养缺口、参照《中国居民膳食指南》均衡搭配为首要侧重，",
}


def get_system_prompt(mode: str, family: list) -> str:
    """根据推荐模式返回对应的 System Prompt 模板，并附带家庭档案与通用回答要求。"""
    base = RECOMMEND_MODE_PROMPTS.get((mode or "").strip(), RECOMMEND_MODE_PROMPTS[DEFAULT_RECOMMEND_MODE])
    family_context = build_family_context(family or [])
    return f"""
你是“家肴记”的 AI 家庭膳食助理，也是一位熟悉武汉家常菜、济南长辈饮食和青少年口味的家庭厨师。
{base}

家庭档案：
{family_context}

回答要求：
1. 使用中文，语气亲切实用。
2. 推荐菜谱时优先给出菜名、适合谁、推荐理由、主要食材、简要步骤。
3. 如果用户在清理冰箱或提供食材，请必须用 Markdown 返回，并包含“菜名”“理由”“缺啥补啥”三个部分。
4. 不要编造医疗诊断；涉及老人或孩子时只给温和饮食建议。
""".strip()


def get_mode_directive(mode: Optional[str]) -> str:
    """/plan 接口用：返回模式侧重指令前缀；默认(seasonal)或未知模式返回空串，保持前端 prompt 原样。"""
    key = (mode or "").strip()
    directive = RECOMMEND_MODE_DIRECTIVES.get(key)
    return f"{directive}并与下列要求保持一致。\n\n" if directive else ""


# V373: 晚餐减负——仅对晚餐生效的柔性引导；早午餐规则不变
DINNER_LIGHT_RULE = """【晚餐减负规则（仅作用于晚餐，早/午餐照常）】
1. 晚餐优先推荐低脂、低碳水、易消化的轻食或汤品，避免油炸、干锅、红烧、糖醋等重油重盐做法。
2. 晚餐主菜以鱼、虾、鸡胸、豆腐、蛋类等易消化蛋白为主，红肉控制在少量；主食可用杂粮/薯类小份替代白米饭。
3. 晚餐至少一道深色蔬菜或菌菇，保证膳食纤维；汤品清淡少盐。
4. 如用户就餐时间偏晚（19:00 以后），严格避免重油重盐与大量精制碳水，可提醒「晚吃减负、七分饱」。
"""


def get_meal_scene_directive(scene: Optional[str]) -> str:
    """/plan 接口用：按餐次场景追加规则；当前仅支持 dinner（晚餐减负）。"""
    if (scene or "").strip() == "dinner":
        return DINNER_LIGHT_RULE + "\n"
    return ""


# ========== AI 调用核心（V113 起走多模型路由层，失败自动降级下一家服务商；V115 起带 task_type 记录调用日志） ==========
async def call_qwen(
    messages: List[Dict[str, str]],
    *,
    json_mode: bool = False,
    max_tokens: int = 8192,
    task_type: str = "chat",
    timeout: float = 60.0,
) -> str:
    """按 model_config.PROVIDERS 优先级路由调用（失败自动降级），每次调用记录成本日志。

    task_type 为端点名（chat/plan/parse/parse_voice/parse_link），写入 ai_logs.jsonl 便于按功能统计。
    保留原语义：json_mode 低温度、max_tokens 透传、失败抛 HTTPException(502) 中文详情。
    """
    try:
        result = await call_ai("text", {
            "task_type": task_type,
            "messages": messages,
            "json_mode": json_mode,
            "max_tokens": max_tokens,
            "temperature": 0.2 if json_mode else 0.7,
            "timeout": timeout,
        })
        _ai_chain_note(True)
        return result["content"].strip()
    except AIServiceBusy as exc:
        # D5-01: 并发闸门排队超时——返回 503 + 明确提示，前端据此展示「服务繁忙」而非笼统失败
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        _ai_chain_note(False, str(exc))
        raise HTTPException(status_code=502, detail=f"AI 服务调用失败：{exc}") from exc


class VisionRequest(BaseModel):
    user_prompt: str
    image_data_url: str
    system_prompt: str = ""
    max_tokens: int = Field(default=2000, ge=100, le=8192)  # V710s: 4096→8192，支持长食养书 OCR
    task_type: Optional[str] = None  # V131: 功能标识（flyer_ocr…），写入用量统计


@app.post("/ai/vision", response_model=ChatResponse, dependencies=[Depends(check_ai_quota)])
async def ai_vision(req: VisionRequest) -> ChatResponse:
    """V131: 视觉理解（图片输入）统一入口——Agnes 免费视觉模型优先，qwen-vl-plus 兜底。

    前端宣传单 OCR 等多模态任务由此走多服务商自动降级链，不再受单一服务商欠费影响。
    """
    content_parts: List[Dict[str, Any]] = []
    if req.image_data_url:
        content_parts.append({"type": "image_url", "image_url": {"url": req.image_data_url}})
    content_parts.append({"type": "text", "text": req.user_prompt})
    messages: List[Dict[str, Any]] = []
    if req.system_prompt:
        messages.append({"role": "system", "content": req.system_prompt})
    messages.append({"role": "user", "content": content_parts})
    task_type = req.task_type if (req.task_type and re.fullmatch(r"[a-z_]{1,24}", req.task_type)) else "vision"
    try:
        content, _provider = await route_vision(messages, max_tokens=req.max_tokens, task_type=task_type)
        _ai_chain_note(True)
    except AIServiceBusy as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        _ai_chain_note(False, str(exc))
        raise HTTPException(status_code=502, detail=f"AI 视觉服务调用失败：{exc}") from exc
    return ChatResponse(response=content.strip())
# ============================================


# ========== V135: 菜单截图/链接识别 ==========
MENU_CATEGORIES = ["荤菜", "素菜", "凉菜", "汤", "主食", "饮品", "其他"]
_MENU_CAT_ALIAS = {
    "荤": "荤菜", "荤菜": "荤菜", "肉": "荤菜", "热菜": "其他",
    "素": "素菜", "素菜": "素菜", "蔬": "素菜",
    "凉": "凉菜", "凉菜": "凉菜", "凉菜/素": "凉菜",
    "汤": "汤", "汤羹": "汤",
    "主食": "主食", "小吃": "其他",
    "饮品": "饮品", "饮料": "饮品", "酒水": "饮品",
    "其他": "其他",
}


class ParseMenuImageRequest(BaseModel):
    """V135: 菜单截图识别入参（前端压缩后的单张 base64 图）"""
    image: str = ""            # base64 图片（可带 data:image/...;base64, 前缀）
    restaurantName: str = ""   # 已知餐厅名（辅助识别）
    cuisine: str = ""          # 已知菜系


def _normalize_menu_parse(parsed: Dict[str, Any], req_name: str, req_cuisine: str) -> Dict[str, Any]:
    """归一化识别结果：餐厅信息用已知入参补齐、菜品去重、价格/置信度/分类归一。"""
    rest = parsed.get("restaurant") if isinstance(parsed.get("restaurant"), dict) else {}
    restaurant = {
        "name": (rest.get("name") or req_name or "").strip(),
        "cuisine": (rest.get("cuisine") or req_cuisine or "").strip(),
        "address": (rest.get("address") or "").strip(),
    }
    dishes, seen = [], set()
    for d in parsed.get("dishes") or []:
        if not isinstance(d, dict):
            continue
        name = str(d.get("name") or "").strip()
        if not name or name in seen:
            continue
        try:
            price = float(d.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        try:
            conf = float(d.get("confidence", 0.8))
        except (TypeError, ValueError):
            conf = 0.8
        if conf > 1:  # 兼容 0-100 置信度口径
            conf = conf / 100
        conf = max(0.0, min(1.0, conf))
        cat = str(d.get("category") or "").strip()
        cat = _MENU_CAT_ALIAS.get(cat, "其他")
        seen.add(name)
        dishes.append({
            "name": name,
            "price": round(price, 2),
            "category": cat,
            "confidence": round(conf, 2),
        })
    return {"restaurant": restaurant, "dishes": dishes}


@app.post("/parse-menu-image", dependencies=[Depends(check_ai_quota)])
async def parse_menu_image(req: ParseMenuImageRequest) -> Dict[str, Any]:
    """V135: 菜单截图识别——多模态模型提取餐厅信息与菜品（名称/价格/分类/置信度）。"""
    image = req.image.strip()
    if image.startswith("data:"):
        image = image.split(",", 1)[-1]
    if not image:
        raise HTTPException(status_code=400, detail="缺少图片数据")
    try:
        base64.b64decode(image, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="图片数据格式无效")

    system_prompt = (
        "你是菜单截图识别专家。请识别以下菜单截图中的信息：\n"
        "1. 餐厅名称、菜系、地址\n"
        "2. 所有菜品名称、价格、描述\n"
        "3. 菜品分类（荤菜/素菜/凉菜/汤/主食，饮品归 饮品，无法判断归 其他）\n"
        "4. 每道菜给出识别置信度 confidence（0到1的小数，字迹模糊或需要推测的给低分）\n\n"
        "注意：\n"
        "- 价格只保留数字（单位元）\n"
        "- 每道菜单一分类，不要合并\n"
        "- 只提取图中真实存在的菜品，不要编造\n"
        "- 返回严格 JSON 格式，不要任何额外文字或 Markdown 包裹\n\n"
        'JSON 格式：{"restaurant":{"name":"餐厅名","cuisine":"菜系","address":"地址"},'
        '"dishes":[{"name":"菜名","price":38,"category":"荤菜","confidence":0.95}]}'
    )
    hint = ""
    if req.restaurantName or req.cuisine:
        hint = f"\n\n已知信息参考：餐厅名「{req.restaurantName}」菜系「{req.cuisine}」。图中未显示的信息留空字符串，不要编造地址。"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}},
            {"type": "text", "text": "请识别这张菜单截图，返回严格 JSON。" + hint},
        ]},
    ]
    try:
        content, _provider = await route_vision(messages, max_tokens=3000, task_type="parse_menu")
        parsed = extract_json_object(content)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"菜单识别失败：{exc}") from exc
    return _normalize_menu_parse(parsed, req.restaurantName, req.cuisine)


class ParseMenuUrlRequest(BaseModel):
    """V135: 菜单链接解析入参（美团/点评等页面链接）"""
    url: str = ""
    restaurantName: str = ""
    cuisine: str = ""


@app.post("/parse-menu-url", dependencies=[Depends(check_ai_quota)])
async def parse_menu_url(req: ParseMenuUrlRequest) -> Dict[str, Any]:
    """V135: 粘贴美团链接解析菜单——抓取页面文本交给文本模型提取菜品。

    页面需登录/动态渲染/反爬导致抓取不到有效菜单内容时，返回 422 提示改用截图识别。
    """
    url = (req.url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="请输入有效的网页链接")
    headers = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"}
    text = ""
    try:
        resp = requests.get(url, headers=headers, timeout=12)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:6000]
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"链接抓取失败（{type(exc).__name__}），建议使用截图识别")
    if len(text) < 50 or not re.search(r"(¥|\d+(\.\d+)?\s*元)", text):
        raise HTTPException(status_code=422, detail="该链接页面未能提取到菜单内容（可能需要登录或为动态页面），建议使用截图识别")

    system_prompt = (
        "你是菜单信息提取专家。从网页文本中提取菜品列表。\n"
        "分类归入：荤菜/素菜/凉菜/汤/主食/饮品/其他；每道菜给出置信度 confidence（0-1）。\n"
        "返回严格 JSON，不要任何额外文字：\n"
        '{"restaurant":{"name":"餐厅名","cuisine":"菜系","address":"地址"},'
        '"dishes":[{"name":"菜名","price":38,"category":"荤菜","confidence":0.9}]}'
    )
    try:
        content = await call_qwen(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": (
                    f"网页文本：\n{text}\n\n"
                    f"已知餐厅名：「{req.restaurantName}」菜系「{req.cuisine}」。"
                    "提取文本中出现的所有菜品及价格，返回严格 JSON。"
                )},
            ],
            json_mode=True,
            max_tokens=3000,
            task_type="parse_menu_url",
        )
        parsed = extract_json_object(content)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"菜单解析失败：{exc}") from exc
    return _normalize_menu_parse(parsed, req.restaurantName, req.cuisine)
# ========== V135 菜单识别结束 ==========


def extract_json_object(text: str) -> Dict[str, Any]:
    """从 AI 返回的文本中提取第一个完整的 JSON 对象"""
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", cleaned)
        if not match:
            raise HTTPException(status_code=502, detail="AI 未返回可解析的 JSON")
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=502, detail="AI 返回的 JSON 格式不合法") from exc


def normalize_parse_result(raw: Dict[str, Any]) -> Dict[str, Any]:
    dish_name = str(raw.get("dish_name") or raw.get("菜名") or "未命名菜谱").strip()
    ingredients = raw.get("ingredients") or raw.get("主料") or raw.get("食材") or []
    steps = raw.get("steps") or raw.get("步骤") or []
    tags = raw.get("tags") or raw.get("标签") or []

    if isinstance(ingredients, str):
        ingredients = [item.strip() for item in re.split(r"[，,、\n]", ingredients) if item.strip()]
    if isinstance(steps, str):
        steps = [item.strip() for item in re.split(r"\n+|(?:\d+[.、])", steps) if item.strip()]
    if isinstance(tags, str):
        tags = [item.strip() for item in re.split(r"[，,、\n]", tags) if item.strip()]

    return {
        "dish_name": dish_name,
        "ingredients": [str(item).strip() for item in ingredients if str(item).strip()],
        "steps": [str(item).strip() for item in steps if str(item).strip()],
        "tags": [str(item).strip() for item in tags if str(item).strip()],
    }


@app.post("/chat", response_model=ChatResponse, dependencies=[Depends(check_ai_quota)])
async def chat(req: ChatRequest) -> Dict[str, str]:
    # 根据推荐模式（seasonal/diet/fridge/preference/nutrition）切换 System Prompt 模板
    system_prompt = get_system_prompt(req.mode, req.family)

    content = await call_qwen(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": req.prompt},
        ],
        task_type="chat",
    )
    return {"response": content}


@app.post("/plan", dependencies=[Depends(check_ai_quota)])
async def plan(req: PlanRequest) -> Dict[str, str]:
    """食谱计划生成接口（前端同源调用，避免 CORS）"""
    # V119: 功能标识白名单（只允许小写字母/下划线，防日志污染），缺省 plan
    task_type = (req.task_type or "plan").strip()
    if not re.fullmatch(r"[a-z_]{1,24}", task_type):
        task_type = "plan"
    # 前端已构建详细的五维上下文 system_prompt；mode 非默认时在其最前面追加模式侧重指令
    system_content = get_mode_directive(req.mode)
    # V373: 晚餐场景追加「晚餐减负」规则（只影响晚餐菜品，早午餐保持原样）
    system_content += get_meal_scene_directive(req.meal_scene)
    # V424: 三餐计划注入服务端现算的日期/节气硬规则，杜绝「立冬还排霜降菜」
    # 仅作用于 plan 类任务（三餐计划/食材用量），不污染聊天回复与审核评分
    if task_type == "plan":
        _plan_today = _dt_cls.now().strftime("%Y-%m-%d")
        _plan_term = _fh_current_term(_plan_today)
        system_content += (
            f"\n【今日真实日期】{_plan_today}\n【当前真实节气】{_plan_term}\n"
            f"注意：当前不是其他节气，请严格围绕【{_plan_term}】来安排三餐。"
            "禁止提及已经过去的节气（如霜降、寒露）作为当前季节。\n"
            "【价格硬规则】菜品只输出食材名称与用量（如「猪肉 200g」），"
            "禁止输出任何价格、金额、成本数字或字段，价格由前端按本地基准价计算。\n\n"
        )
    # V143: 仅对食谱规划类任务注入食养堂上下文（近7天已选主题防重复 + 近3天未选候选池），
    # 绝不作用于聊天回复，避免重蹈 V139 无差别污染输出格式的覆辙
    if "plan" in task_type:
        foodhall_ctx = _foodhall_plan_context()
        if foodhall_ctx:
            system_content += foodhall_ctx + "\n\n"
        # V199: 订阅用户的食谱计划——追加专属 Prompt 指令（必须是 plan 类任务，聊天回复不污染）
        sub_plan = (req.subscriptionPlan or "").strip()
        if sub_plan and sub_plan in _SUBSCRIPTION_PROMPT_SEGMENTS:
            system_content += _SUBSCRIPTION_PROMPT_SEGMENTS[sub_plan] + "\n\n"
    system_content += req.system_prompt
    # V711r: 统一放宽 /plan timeout——小 token（标题类）45s，大 token（改写/长文）180s
    # 之前小 token 只给 35s，豆包偶发慢 + agnes 兜底全挂 → 直接 504
    _max_tok = int(req.max_tokens or 8000)
    _plan_timeout = 45.0 if _max_tok <= 3000 else 180.0
    content = await call_qwen(
        [
            {"role": "system", "content": system_content},
            {"role": "user", "content": req.user_prompt},
        ],
        # V140: json_mode 改为请求级开关（req.json_mode）——V139 无条件强制 JSON 曾导致
        # 经 /plan 代理的聊天回复（如"今天吃什么？"）输出原始 JSON；
        # 仅前端周计划等明确要 JSON 的调用方传 true，其余任务回归提示词驱动
        json_mode=req.json_mode,
        max_tokens=req.max_tokens,
        task_type=task_type,
        timeout=_plan_timeout,
    )
    return {"response": content}


@app.post("/recommend-restaurants", dependencies=[Depends(check_ai_quota)])
async def recommend_restaurants(req: RecommendRestaurantsRequest) -> Dict[str, Any]:
    """V132: 外出就餐·选餐厅推荐，返回1-3家（名称/理由/人均/推荐菜）。

    入参为结构化字段，由后端统一组装提示词；json_mode 低温度保证稳定 JSON 输出。
    """
    system_prompt = (
        "你是家庭外出就餐顾问，根据就餐信息推荐合适的餐厅。"
        "必须只返回 JSON，不要任何额外文字或 Markdown 包裹。"
        'JSON 格式：{"restaurants":[{"name":"餐厅名","reason":"50字内推荐理由（结合场景/预算/口味）",'
        '"location":"大致位置（区/街道/商圈级别，如：海淀区中关村商圈；不确定则留空）",'
        '"avg_price":"人均约XX元","dishes":[{"name":"招牌菜","price":价格数字}]}]}。'
        "要求：1) 推荐1-3家，按匹配度排序；2) dishes 为该店3-5道招牌或推荐菜，price 为人均消费下的合理估值数字；"
        "3) 综合考虑预算、场景、菜系、口味偏好与历史就餐记录；"
        "4) location 只写到商圈/街道级别，禁止编造精确门牌地址与电话。"
    )
    user_lines = [
        f"就餐场景：{req.scene or '未指定'}",
        f"人数：{req.people or '未指定'}",
        f"人均预算：{req.budget or '不限'}（元/人）",
        f"菜系偏好：{req.cuisine or '不限'}",
        f"位置范围：{req.location or '不限'}",
        f"口味偏好：{req.taste or '不限'}",
    ]
    if req.history.strip():
        user_lines.append("历史就餐记录：\n" + req.history.strip()[:800])
    content = await call_qwen(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n".join(user_lines)},
        ],
        json_mode=True,
        max_tokens=2000,
        task_type="dining_out",
    )
    parsed = extract_json_object(content)
    raw_list = None
    if isinstance(parsed, dict):
        raw_list = parsed.get("restaurants") or parsed.get("recommendations")
    result = []
    for item in (raw_list or [])[:3]:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        dishes = []
        for d in (item.get("dishes") or []):
            if isinstance(d, dict) and d.get("name"):
                try:
                    price = float(d.get("price") or 0)
                except (TypeError, ValueError):
                    price = 0.0
                dishes.append({"name": str(d["name"]), "price": price})
        # V137: 地址冗余进 reason 文本——即使前端是旧缓存代码（无📍行渲染）也能看到地址
        _reason = str(item.get("reason") or "")
        _loc = str(item.get("location") or "")
        if _loc and _loc not in _reason:
            _reason = (_reason + " （📍" + _loc + "）").strip()
        result.append({
            "name": str(item["name"]),
            "reason": _reason,
            "location": _loc,
            "avg_price": str(item.get("avg_price") or item.get("avgPrice") or ""),
            "dishes": dishes,
        })
    return {"restaurants": result}


# ========== V140: 食养堂·AI 每日草稿生成 ==========
class FoodHallDraftRequest(BaseModel):
    date: str = ""
    city: str = ""
    solarTerm: str = ""
    weather: dict = Field(default_factory=dict)
    # V402: diet_article 饮食文章 / recipe_article 新奇特食谱；留空=两类各生成 3 篇
    contentType: str = ""


class FoodHallAuditRequest(BaseModel):
    articleId: str = ""
    title: str = ""
    summary: str = ""
    content: str = ""
    tips: List[str] = Field(default_factory=list)
    category: str = ""  # V425: 分类用于「节气食养」过期节气校验


# 规格 Prompt：三篇主题分散 + 口语化 + 严格禁词（医疗/功效承诺类）
_FOODHALL_SYSTEM = (
    '请为家肴记"食养堂"栏目生成 3 篇候选内容。\n'
    "【今日真实日期】{date}\n"
    "【当前真实节气】{solar_term}\n"
    "注意：当前不是其他节气，请严格围绕【{solar_term}】来撰写。禁止提及已经过去的节气（如霜降、寒露）作为当前季节。\n"
    "\n"
    "生成要求：\n"
    "1. 3 篇必须全部围绕【{solar_term}】展开，只换角度、不换主题：\n"
    '   - 1 篇讲该节气的饮食习俗与气候特点（category 用"节气食养"）；\n'
    '   - 1 篇讲该节气当令的 1-2 种食材与挑选/处理（category 用"当季食材"）；\n'
    '   - 1 篇讲家常做法或节气饮食文化（category 用"烹饪技巧"或"饮食文化"），同样必须落在该节气；\n'
    "   禁止换成与本节气无关的泛季节话题，标题、摘要与正文不得出现其他节气名称；\n"
    "2. 每篇摘要必须出现当前节气名，让三篇一眼看出是同一批节气内容；\n"
    "3. 每篇：标题 15 字内、摘要 60 字内、正文 200-300 字、小贴士 2 条（每条 25 字内）\n"
    "4. 语言口语化，像和朋友聊天\n"
    '5. 主题必须全国通用，不得指定或暗示某座城市/地区，不得绑定某地天气（如"杭州降温""北京下雪"等都被禁止）；'
    "可结合该节气全国性的饮食话题\n"
    "6. 正文与贴士里禁止出现任何价格、金额、成本数字（如「约 15 元」「成本 30 块」），只写食材与做法；\n"
    "\n"
    "严格禁止出现这些词：治疗、治愈、改善、降低、预防、功效、食养、润肺、止咳、降三高、祛湿、排毒。"
    "禁止提及疾病名称，禁止承诺任何功效。\n"
    "\n"
    '返回严格 JSON：{{"articles":[{{"category":"...","title":"...","summary":"...","content":"...","tips":["...","..."]}}]}}，'
    "articles 必须恰好 3 个元素。"
)

# V405: 食谱类 Prompt——「🌍 寻味天下」轨道，散文写地方美食，并结构化输出 2-4 道菜品（dishes）
_FOODHALL_RECIPE_SYSTEM = (
    '请为家肴记"食养堂"栏目生成 3 篇「🌍 寻味天下」候选内容。\n'
    "【今日真实日期】{date}\n"
    "【当前真实节气】{solar_term}\n"
    "注意：当前不是其他节气，请严格围绕【{solar_term}】来撰写。禁止提及已经过去的节气（如霜降、寒露）作为当前季节。\n"
    "\n"
    "请推荐一个地方的美食（或新奇特美食）。正文以散文形式展开。\n"
    "同时，请提取文章中提到的 2-4 道核心美食，结构化为 dishes 数组，包含菜名、AI绘图提示词（用于生成单品图）"
    "和精简做法步骤。\n"
    "\n"
    "生成要求：\n"
    "1. 3 篇分别写不同地方（国内城市或海外街头均可），风格拉开差距，不得重复同一道菜；\n"
    "2. 标题参考「寻味成都：吃不够的街头烟火气」，16 字内，地名 + 主题；\n"
    "3. 摘要 60 字内，写出当地最有画面感的一口（颜色、香气、质感），让人流口水；\n"
    "4. 正文 300-500 字，散文笔触：街巷、人情、气味与吃法，口语化，不要写成攻略清单；\n"
    "5. dishes：2-4 道文章中提到的核心美食，每道必须包含：\n"
    "   - name：菜名（如「钟水饺」）；\n"
    "   - imagePrompt：该单品的英文 AI 绘图提示词，格式必须为：'photorealistic food photo of [菜名], [容器/场景], professional food photography, natural light, 4k, sharp focus'。示例：'photorealistic food photo of zhong dumplings in red oil chili sauce, ceramic bowl, steam rising, professional food photography, natural light, 4k, sharp focus'。禁止出现 cartoon, illustration, anime, watercolor, sketch, 3d render 等非真实照片描述；\n"
    "   - steps：精简家庭做法 2-4 步，每步 30 字内；\n"
    "   - ingredients：2-6 条食材用量，只写「食材名 + 剂量」（如「猪肉 200g」「番茄 2 个」）；\n"
    "   严禁输出任何价格、金额、成本、单价字段或数字，价格一律由前端按本地基准价计算；\n"
    "6. tips：2 条小贴士，每条 25 字内；\n"
    "7. imagePrompt：整篇文章封面图的英文 AI 绘图提示词，必须以 'photorealistic food photo of' 开头，强调真实感、诱人、有食欲；\n"
    "\n"
    "严格禁止出现这些词：治疗、治愈、改善、降低、预防、功效、食养、润肺、止咳、降三高、祛湿、排毒。"
    "禁止提及疾病名称，禁止承诺任何功效。\n"
    "\n"
    '返回严格 JSON：{{"articles":[{{"category":"寻味天下","title":"...","summary":"...","content":"...",'
    '"tips":["...","..."],"imagePrompt":"...",'
    '"dishes":[{{"name":"...","imagePrompt":"...","steps":["...","..."],"ingredients":["猪肉 200g","番茄 2 个"]}}]}}]}}，'
    "articles 必须恰好 3 个元素，每篇 dishes 必须 2-4 个元素。"
)

# 验收禁词表（命中自动重试 1 次，仍命中则随响应返回 violations 供前端记 auditNote）
_FOODHALL_BANNED = ["治疗", "治愈", "改善", "降低", "预防", "功效", "食养",
                    "润肺", "止咳", "降三高", "祛湿", "排毒"]

# V402: 两类内容标识（与前端 contentType 一致）
_FH_CONTENT_TYPES = ("diet_article", "recipe_article")


def _fh_cover_image(image_prompt: str) -> str:
    """V402: 用 AI 绘图 Prompt 生成封面图 URL（pollinations，无需 Key，失败由前端 onerror 兜底）。
    V404: 追加随机 seed —— 同一 Prompt 也能得到不同的随机图，避免每次都是同一张。
    """
    p = (image_prompt or "").strip()[:300] or "world street food close up, warm tone, food photography"
    seed = random.randrange(1, 10 ** 9)
    return ("https://image.pollinations.ai/prompt/" + quote(p)
            + f"?width=800&height=600&nologo=true&seed={seed}")


# ========== V409: 冰箱残局消消乐 · AI 清理方案 ==========
class FridgeCleanupRequest(BaseModel):
    selectedIngredients: List[str] = Field(default_factory=list)
    extraIngredients: List[str] = Field(default_factory=list)
    familyBrief: Dict[str, Any] = Field(default_factory=dict)
    count: int = Field(default=3, ge=1, le=5)


_FRIDGE_CLEANUP_SYSTEM = "你是家庭厨师，擅长用冰箱剩余食材搭配家常菜。只输出 JSON。"

_FRIDGE_CLEANUP_PROMPT = """你是家庭厨师。用户冰箱里有以下食材：{selected}，额外补充：{extra}。
家庭情况：{family}
请生成 {count} 个清理方案。

【强制要求】：
1. 每个方案必须尽量消耗用户已有的食材。
2. 至少 1 个方案无需补购任何食材（纯清理），且第 1 个方案必须是纯清理（missingIngredients 为空数组）。
3. 每个方案需标注：已有食材、需补购食材、预估清理库存价值（按食材均价估算）。
4. 步骤精简，3-5 步即可。
5. 菜名 name 必须简洁，**不超过 6 个汉字**，去掉修饰词（如'家常' '秘制' '正宗'），只用核心菜名。
6. 返回严格 JSON 格式。

返回 JSON 结构：
{{"solutions":[{{"name":"菜名","existingIngredients":["已有食材"],"missingIngredients":["需补购食材，没有则空数组"],"savedAmount":18,"reason":"一句话说明为什么这样搭配","imagePrompt":"English food photography prompt for this dish","steps":["步骤1","步骤2","步骤3"]}}]}}"""

# 常见食材均价（元/份），用于后端复算「清理库存价值」，避免模型随口给数
_FC_AVG_PRICE = {
    "牛腩": 18, "牛肉": 18, "羊肉": 18, "五花肉": 12, "猪肉": 12, "排骨": 15,
    "鸡腿": 8, "鸡翅": 8, "鸡肉": 10, "鱼": 12, "虾": 18, "鸡蛋": 2, "鸭蛋": 2,
    "牛奶": 3, "酸奶": 3, "豆腐": 3, "豆干": 2, "芝士": 4,
    "白萝卜": 2, "萝卜": 2, "胡萝卜": 2, "洋葱": 2, "土豆": 2, "番茄": 3, "西红柿": 3,
    "菠菜": 3, "生菜": 3, "白菜": 3, "青菜": 2, "香菜": 1, "葱": 1, "生姜": 1, "蒜": 1,
    "蘑菇": 4, "香菇": 4, "木耳": 3, "青椒": 2, "黄瓜": 2, "茄子": 3, "豆角": 4,
    "大米": 2, "面条": 2, "面粉": 2, "苹果": 3, "香蕉": 2, "玉米": 2, "南瓜": 3,
}
_FC_DEFAULT_PRICE = 4


def _fc_str_list(value: Any, limit: int = 12) -> List[str]:
    """把 AI 返回的字符串 / 数组统一成去重字符串列表。"""
    if isinstance(value, str):
        value = re.split(r"[，,、;；/\n]+", value)
    if not isinstance(value, list):
        return []
    out: List[str] = []
    for item in value:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return out[:limit]


def _fc_saved_amount(existing: List[str]) -> int:
    """按食材均价复算清理库存价值（元，整数）。"""
    total = 0.0
    for name in existing:
        price = _FC_AVG_PRICE.get(name)
        if price is None:
            for key, val in _FC_AVG_PRICE.items():
                if key in name or name in key:
                    price = val
                    break
        total += _FC_DEFAULT_PRICE if price is None else price
    return int(round(total))


@app.post("/api/fridge-cleanup", dependencies=[Depends(check_ai_quota)])
async def fridge_cleanup(req: FridgeCleanupRequest) -> Dict[str, Any]:
    """V409: 冰箱残局消消乐——按用户勾选/补充的食材生成清理方案。"""
    selected = _fc_str_list(req.selectedIngredients, 20)
    extra = _fc_str_list(req.extraIngredients, 10)
    if not selected and not extra:
        raise HTTPException(status_code=400, detail="请至少提供一种待清理食材")
    count = max(1, min(int(req.count or 3), 5))

    brief = req.familyBrief or {}
    brief_text = ""
    try:
        brief_text = "；".join(f"{k}：{v}" for k, v in brief.items() if str(v).strip())
    except Exception:
        brief_text = ""
    prompt = _FRIDGE_CLEANUP_PROMPT.format(
        selected="、".join(selected) or "（无）",
        extra="、".join(extra) or "（无）",
        family=brief_text or "无特殊说明",
        count=count,
    )
    raw = await call_qwen(
        [
            {"role": "system", "content": _FRIDGE_CLEANUP_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        json_mode=True,
        max_tokens=2600,
        task_type="fridge_cleanup",
        timeout=90.0,
    )
    parsed = extract_json_object(raw)
    raw_solutions = parsed.get("solutions") if isinstance(parsed, dict) else None
    if not isinstance(raw_solutions, list) or not raw_solutions:
        raise HTTPException(status_code=502, detail="AI 未返回可用的清理方案，请稍后重试")

    solutions: List[Dict[str, Any]] = []
    seen_names = set()
    for item in raw_solutions:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("菜名") or "").strip()[:40]
        if not name or name in seen_names:
            continue
        existing = _fc_str_list(item.get("existingIngredients") or item.get("已有食材"), 12)
        missing = _fc_str_list(item.get("missingIngredients") or item.get("需补购食材"), 12)
        steps = _fc_str_list(item.get("steps") or item.get("步骤"), 8)
        if not existing and not steps:
            continue
        seen_names.add(name)
        image_prompt = str(item.get("imagePrompt") or item.get("image_prompt") or "").strip()
        solutions.append(
            {
                "name": name,
                "existingIngredients": existing,
                "missingIngredients": missing,
                "savedAmount": _fc_saved_amount(existing),
                "reason": str(item.get("reason") or item.get("理由") or "").strip()[:120],
                "image": _fh_cover_image(
                    image_prompt or f"{name} Chinese home-style dish, close-up food photography, warm light"
                ),
                "steps": steps[:5] or ["备好食材", "热锅下油", "依次下锅炒熟调味"],
            }
        )
        if len(solutions) >= count:
            break

    if not solutions:
        raise HTTPException(status_code=502, detail="AI 返回的方案格式不完整，请稍后重试")

    # 强制保证「至少 1 个纯清理方案」：把缺料最少的方案调整为无需补购
    if not any(not s["missingIngredients"] for s in solutions):
        pure = min(solutions, key=lambda s: len(s["missingIngredients"]))
        if len(pure["missingIngredients"]) <= 2:
            pure["missingIngredients"] = []

    solutions.sort(key=lambda s: (len(s["missingIngredients"]) > 0, len(s["missingIngredients"])))
    return {"solutions": solutions, "count": len(solutions)}


class PraiseRequest(BaseModel):
    # V416: 单菜契约（dishName / userComment / rating）
    dishName: str = ""
    userComment: str = ""
    rating: int = Field(default=0, ge=0, le=5)
    # V415: 兼容原「整餐」契约（食记一键记录仍在用）
    dishes: List[str] = Field(default_factory=list)
    meal: str = ""
    comment: str = ""
    diningType: str = ""
    familyBrief: Dict[str, Any] = Field(default_factory=dict)


_PRAISE_SYSTEM = "你是温暖的家庭美食陪伴官，擅长用真诚、具体的夸赞给认真吃饭的人正向反馈。只输出 JSON。"

_PRAISE_PROMPT = """用户刚记录了一餐：{meal}。
菜品：{dishes}
用户评价：{comment}
评分：{rating} 分（0 表示未评分）
用餐方式：{dining}
家庭情况：{family}

请写一段 40~80 字的夸赞，要求：
1. 具体提到本次菜品或做法细节，不要空泛套话。
2. 肯定用心与营养搭配，语气温暖口语化，最多用 1 个 emoji。
3. 不得出现疾病、疗效、减肥、治疗等医疗或夸大表述。

返回严格 JSON：{{"praise":"夸赞语"}}"""

# V416: 单菜夸赞 Prompt（只要纯文本，不要 JSON）
_PRAISE_ONE_SYSTEM = "你是一位高情商的美食评论家和家庭心理师。"
_PRAISE_ONE_PROMPT = """你是一位高情商的美食评论家和家庭心理师。请根据以下用户的做饭记录，写一句 30-50 字的彩虹屁夸赞。
【菜名】{dishName}
【用户的评价】{userComment}
【星级】{rating}

要求：
1. 语气要温暖、俏皮，绝对不要像 AI 机器人。
2. 如果用户评价带抱怨（如盐多了、太甜了），请用鼓励和安慰的口吻（如：咸一点更下饭，或者家人依然吃光了）。
3. 结合家庭的温馨场景（如：孩子吃得好）。
4. 只返回文字，不要其他多余的解释。"""


def _praise_fallback(dishes: List[str], rating: int) -> str:
    """AI 不可用时的兜底夸赞，保证前端体验不断档。"""
    dish_text = "、".join(dishes[:3]) or "这顿饭"
    if rating >= 4:
        return f"太会了！今天的{dish_text}火候和搭配都在线，把家的温度稳稳端上了桌 👏"
    return f"又认真吃了一餐{dish_text}，好好吃饭本身就是最踏实的照顾，给今天的你点个赞 👏"


def _praise_clean(text: str) -> str:
    """清洗模型纯文本输出：去引号/前缀/多余空行。"""
    s = str(text or "").strip()
    s = re.sub(r"^(夸赞|彩虹屁|回答|输出)\s*[:：]\s*", "", s)
    s = s.split("\n")[0].strip()
    return s.strip(" \"'“”「」")


@app.post("/api/generate-praise", dependencies=[Depends(check_ai_quota)])
async def generate_praise(req: PraiseRequest) -> Dict[str, Any]:
    """V415/V416: 为做饭记录生成 AI 夸夸语（单菜契约优先，兼容整餐契约）。"""
    # ---------- 单菜模式（V416 契约）----------
    dish_name = str(req.dishName or "").strip()[:40]
    user_comment = str(req.userComment or "").strip()[:200]
    if dish_name or user_comment:
        prompt = _PRAISE_ONE_PROMPT.format(
            dishName=dish_name or "（未填）",
            userComment=user_comment or "（未填）",
            rating=int(req.rating or 0),
        )
        praise = ""
        try:
            raw = await call_qwen(
                [
                    {"role": "system", "content": _PRAISE_ONE_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                json_mode=False,
                max_tokens=200,
                task_type="meal_praise",
                timeout=45.0,
            )
            praise = _praise_clean(raw)
        except Exception as exc:  # 模型超时/未配置 Key 时降级为本地文案
            print(f"[praise] AI 生成失败，使用兜底文案: {exc}")
        if not praise:
            return {"praise": _praise_fallback([dish_name], int(req.rating or 0)), "source": "local"}
        return {"praise": praise[:120], "source": "ai"}

    # ---------- 整餐模式（V415 兼容）----------
    dishes = _fc_str_list(req.dishes, 8)
    comment = str(req.comment or "").strip()[:120]
    if not dishes and not comment:
        raise HTTPException(status_code=400, detail="请至少提供菜品或评价")

    brief = req.familyBrief or {}
    try:
        brief_text = "；".join(f"{k}：{v}" for k, v in brief.items() if str(v).strip())
    except Exception:
        brief_text = ""
    prompt = _PRAISE_PROMPT.format(
        meal=str(req.meal or "一餐")[:10],
        dishes="、".join(dishes) or "（未填）",
        comment=comment or "（未填）",
        rating=int(req.rating or 0),
        dining=str(req.diningType or "")[:10] or "在家",
        family=brief_text or "无特殊说明",
    )
    praise = ""
    try:
        raw = await call_qwen(
            [
                {"role": "system", "content": _PRAISE_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            json_mode=True,
            max_tokens=400,
            task_type="meal_praise",
            timeout=45.0,
        )
        parsed = extract_json_object(raw)
        if isinstance(parsed, dict):
            praise = str(parsed.get("praise") or parsed.get("夸赞") or "").strip()
    except Exception as exc:  # 模型超时/未配置 Key 时降级为本地文案
        print(f"[praise] AI 生成失败，使用兜底文案: {exc}")

    if not praise:
        return {"praise": _praise_fallback(dishes, int(req.rating or 0)), "source": "local"}
    return {"praise": praise[:200], "source": "ai"}


# V141 审核黑名单（发布前合规审核·error 级，本地匹配 0 token）
_FOODHALL_AUDIT_BANNED = ["治疗", "治愈", "根治", "改善", "降低", "预防", "抗癌", "排毒",
                          "降三高", "消炎", "杀菌", "缓解", "调理", "祛湿", "补血",
                          "润肺", "止咳", "明目", "安神", "养胃", "护肝"]
# 疾病名称（error 级）
_FOODHALL_DISEASES = ["高血压", "糖尿病", "癌症", "肿瘤", "肝炎", "肾炎", "胃炎", "肠炎",
                      "失眠", "感冒", "心脏病", "痛风", "贫血", "哮喘", "中风"]
# 功效承诺短语（error 级）
_FOODHALL_PHRASES = ["能治", "可改善", "有疗效", "包治", "药到病除", "保证治好"]
# V464: 国家禁用的医疗处方药/药材词汇——超管编辑或发布食方时硬拦截
_FOODHALL_RX_DRUGS = ["阿莫西林", "头孢", "青霉素", "阿奇霉素", "布洛芬", "对乙酰氨基酚", "阿司匹林",
                      "地塞米松", "泼尼松", "二甲双胍", "胰岛素", "抗生素", "激素", "处方药",
                      "附子", "麻黄", "细辛", "朱砂", "雄黄", "川乌", "草乌", "马钱子"]
# V296: 食养堂公开内容面向全国——出现城市名/局部天气即判为不合格（家庭专属内容不走此校验）
_FH_CITY_HINTS = ["北京", "上海", "天津", "重庆", "杭州", "广州", "深圳", "成都", "南京", "武汉",
                  "西安", "苏州", "长沙", "青岛", "大连", "宁波", "厦门", "福州", "哈尔滨", "沈阳",
                  "长春", "昆明", "郑州", "济南", "合肥", "南昌", "太原", "石家庄", "兰州", "贵阳",
                  "南宁", "海口", "呼和浩特", "乌鲁木齐", "拉萨", "西宁", "银川", "无锡", "温州",
                  "东莞", "佛山", "珠海"]

# 弱信号词：本地黑名单未命中但出现这些字眼时，触发 AI 语义二次确认（疑似风险）
_FOODHALL_WEAK = ["功效", "偏方", "秘方", "古方", "神效", "疗效", "炎", "咳", "肿",
                  "痛", "症", "菌", "毒", "药", "虚", "补气", "上火", "去火", "下火"]

# V323: 二十四节气列表——用于校验同一批草稿是否都挂在当天节气主题下（D3-01）
_FH_SOLAR_TERMS = ["立春", "雨水", "惊蛰", "春分", "清明", "谷雨", "立夏", "小满", "芒种",
                   "夏至", "小暑", "大暑", "立秋", "处暑", "白露", "秋分", "寒露", "霜降",
                   "立冬", "小雪", "大雪", "冬至", "小寒", "大寒"]

# 发布前 AI 合规审核员 Prompt（词表硬校验之后的第二道关）
_FOODHALL_AUDIT_SYSTEM = (
    "你是食养科普内容的合规审核员。请审核以下内容能否在家肴记APP食养堂栏目发布。\n"
    "不通过标准（命中任一条即不通过）：\n"
    "1. 含治疗、治愈、改善、降低、预防、功效、食养、润肺、止咳、降三高、祛湿、排毒等功效承诺类词汇\n"
    "2. 提及具体疾病名称，或暗示某种吃法对疾病有作用\n"
    "3. 夸大宣传或绝对化用语（如最有效、保证、根治）\n"
    "4. 推荐药物，或暗示某种食材可替代药物/治疗\n"
    "通过标准：日常食材科普、烹饪方法、时令饮食建议等安全内容。\n"
    '返回严格 JSON：{"passed": true或false, "reason": "不通过时给出具体原因（50字内），通过时为空字符串"}'
)


def _foodhall_banned_hits(text: str) -> List[str]:
    return [w for w in _FOODHALL_BANNED if w in (text or "")]


@app.post("/api/food-hall/generate-drafts")
async def food_hall_generate_drafts(req: FoodHallDraftRequest) -> Dict[str, Any]:
    """V140: AI 每日生成食养堂候选稿。V402: 按 contentType 分轨生成。

    入参 contentType = diet_article（3 篇饮食文章）/ recipe_article（3 篇新奇特食谱）；
    留空=两类各 3 篇（共 6 篇）。禁词命中自动重试 1 次；仍命中在 violations 标注。
    前端负责把 drafts 写入 localStorage foodHallArticles（status=draft）并记 foodHallDrafts 批次。
    """
    date = (req.date or time.strftime("%Y-%m-%d"))[:10]
    weather = req.weather if isinstance(req.weather, dict) else {}
    types = [req.contentType] if req.contentType in _FH_CONTENT_TYPES else list(_FH_CONTENT_TYPES)
    drafts: List[Dict[str, Any]] = []
    violations: List[Dict[str, Any]] = []
    regenerated = False
    # V553: 多轨并发生成（原为串行，两轨各一次大模型调用叠加大 20s+ 易触发前端超时）
    results = await asyncio.gather(
        *[_foodhall_generate_core(date, req.city, req.solarTerm, weather, ct) for ct in types],
        return_exceptions=True,
    )
    failed: List[Dict[str, str]] = []
    for ct, res in zip(types, results):
        if isinstance(res, Exception):
            detail = getattr(res, "detail", None) or str(res)
            failed.append({"contentType": ct, "error": str(detail)})
            continue
        d, v, r = res
        for item in v:
            violations.append({**item, "contentType": ct, "index": len(drafts) + item.get("index", 0)})
        drafts.extend(d)
        regenerated = regenerated or r
    if not drafts and failed:
        raise HTTPException(status_code=502, detail=f"AI 生成失败：{failed[0]['error']}")
    return {"ok": True, "date": date, "contentType": req.contentType or "both",
            "regenerated": regenerated, "violations": violations,
            "failed": failed, "drafts": drafts}


async def _foodhall_generate_core(
    date: str, city: str, solar_term: str, weather: Optional[Dict[str, Any]],
    content_type: str = "diet_article",
) -> tuple:
    """V143: 食养堂候选生成核心（端点与自动流水线共用）。

    返回 (drafts, violations, regenerated)；格式异常直接抛 502。
    V145: 选题全国通用——city/weather 入参保留以兼容旧调用，但不再注入 prompt。
    V402: content_type 区分饮食文章 / 新奇特食谱两套 Prompt 与返回字段。
    """
    is_recipe = content_type == "recipe_article"
    # V424: 节气一律用服务端按当天算出的「当前节气」，不接受空值/前端过期值
    solar_term = (solar_term or "").strip() or _fh_current_term(date)
    if is_recipe:
        system_prompt = _FOODHALL_RECIPE_SYSTEM.format(
            date=date, solar_term=solar_term,
        )
        user_prompt = (f"日期：{date}；当前节气：{solar_term}。请生成 3 篇不同地方的「寻味天下」美食散文候选，"
                       "每篇必须给出 2-4 道菜的 dishes（菜名 + 单品英文绘图提示词 + 精简做法 + 食材用量），"
                       "只写食材名与用量，禁止输出任何价格/金额/成本数字。")
    else:
        system_prompt = _FOODHALL_SYSTEM.format(
            date=date, solar_term=solar_term,
        )
        user_prompt = (f"日期：{date}；当前节气：{solar_term}。请生成 3 篇食养堂候选内容，主题必须围绕当前节气、全国通用。"
                       "标题、摘要、正文一律不得出现任何城市/地区名称（如“杭州降温”），不得出现其他节气名，"
                       "也不得出现任何价格/金额/成本数字。")

    drafts: List[Dict[str, Any]] = []
    violations: List[Dict[str, Any]] = []
    attempt = 0
    for attempt in range(2):  # 首轮 + 禁词命中重试 1 次
        content = await call_qwen(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            json_mode=True,
            max_tokens=4096,
            task_type="foodhall_draft",
            timeout=120.0,
        )
        parsed = extract_json_object(content)
        raw_list = parsed.get("articles") if isinstance(parsed, dict) else None
        if not isinstance(raw_list, list) or not raw_list:
            raise HTTPException(status_code=502, detail="AI返回数据格式异常，缺少articles字段")
        drafts = []
        violations = []
        ts = int(time.time() * 1000)
        for i, item in enumerate(raw_list[:3]):
            if not isinstance(item, dict):
                continue
            blob = " ".join([str(item.get("title", "")), str(item.get("summary", "")),
                             str(item.get("content", "")), " ".join(str(t) for t in (item.get("tips") or []))])
            hits = _foodhall_banned_hits(blob)
            if hits:
                violations.append({"index": i, "words": hits})
            # V296: 全国通用把关——标题/摘要/正文出现城市名即判为不合格，触发重生成
            # V405: 寻味天下本身就是"写某个地方的美食"，食谱轨不做城市名拦截
            city_hits = [] if is_recipe else [w for w in _FH_CITY_HINTS if w in blob]
            if city_hits:
                violations.append({"index": i, "type": "city", "words": city_hits})
            # V323: 同批主题一致性（D3-01）——仅饮食文章要求挂靠节气；V405 食谱轨为「寻味天下」，不做节气一致性约束
            if solar_term and not is_recipe:
                title_txt = str(item.get("title") or "")
                summary_txt = str(item.get("summary") or "")
                if solar_term not in title_txt and solar_term not in summary_txt:
                    violations.append({"index": i, "type": "theme", "words": [solar_term], "reason": "未挂靠当天节气"})
                other_terms = [t for t in _FH_SOLAR_TERMS if t != solar_term and t in blob]
                if other_terms:
                    violations.append({"index": i, "type": "theme", "words": other_terms, "reason": "混入其他节气"})
            image_prompt = str(item.get("imagePrompt") or "").strip()
            draft = {
                "id": f"fh_{ts}_{i}",
                "_idx": i,
                "contentType": content_type,
                "category": str(item.get("category") or ("寻味天下" if is_recipe else "节气食养")),
                "title": str(item.get("title") or "").strip(),
                "summary": str(item.get("summary") or "").strip(),
                "content": str(item.get("content") or "").strip(),
                "tips": [str(t).strip() for t in (item.get("tips") or []) if str(t).strip()][:2],
            }
            if is_recipe:
                draft["ingredients"] = [str(x).strip() for x in (item.get("ingredients") or []) if str(x).strip()][:8]
                draft["steps"] = [str(x).strip() for x in (item.get("steps") or []) if str(x).strip()][:5]
                draft["imagePrompt"] = image_prompt
                draft["coverImage"] = _fh_cover_image(image_prompt or draft.get("summary") or draft["title"])
                # V405: 每篇文章拆出 2-4 道核心菜品，单品图用单品 Prompt 单独生成
                dishes: List[Dict[str, Any]] = []
                for dj in (item.get("dishes") or [])[:4]:
                    if not isinstance(dj, dict):
                        continue
                    dname = str(dj.get("name") or "").strip()
                    if not dname:
                        continue
                    dprompt = str(dj.get("imagePrompt") or "").strip()
                    dsteps = [str(x).strip() for x in (dj.get("steps") or []) if str(x).strip()][:4]
                    dimg = str(dj.get("image") or "").strip() or _fh_cover_image(dprompt or dname)
                    dishes.append({"name": dname, "image": dimg,
                                   "imagePrompt": dprompt, "steps": dsteps})
                draft["dishes"] = dishes
            # V425: 落库前硬校验（过期节气 / 具体金额），不合格的不进草稿池、不写 foodHallArticles
            _val = validate_content(draft.get("content", ""), draft.get("category", ""),
                                    title=draft.get("title", ""), date_str=date)
            if not _val.get("passed"):
                violations.append({"index": i, "type": "validate",
                                   "reason": _val.get("reason", ""), "words": _val.get("words") or []})
                continue
            drafts.append(draft)
        if drafts and not violations:
            break  # 干净即返回；命中禁词/跑题则再生成一轮

    # V323: 重试后仍跑题的文章直接剔除，保证同一批 3 篇主题一致（全部跑题时保留原结果兜底）
    if solar_term and not is_recipe:
        theme_bad = {v["index"] for v in violations if v.get("type") == "theme"}
        kept = [d for d in drafts if d.get("_idx") not in theme_bad]
        if kept and theme_bad:
            drafts = kept
    for d in drafts:
        d.pop("_idx", None)
    return drafts, violations, attempt > 0


@app.post("/api/food-hall/audit")
async def food_hall_audit(req: FoodHallAuditRequest) -> Dict[str, Any]:
    """V141: 食养堂发布前合规审核——本地关键词优先（0 token），弱信号才调 AI 二次确认。
    V143: 主体抽到 _foodhall_audit_core，自动发布流水线复用同一把尺子。
    """
    return await _foodhall_audit_core(req.title, req.summary, req.content, req.tips, req.category)


async def _foodhall_audit_core(
    title: str, summary: str, content: str, tips: List[str],
    category: str = "", date_str: str = "",
) -> Dict[str, Any]:
    """审核核心：1) V425 内容硬校验（过期节气/离谱价格，error 直接拒，0 token）；
    2) 黑名单/疾病名/功效短语本地匹配（error 直接拒，0 token）；
    3) 长度检查（warning，不阻断）；4) 弱信号词 → AI 语义二次确认。
    """
    tips_text = " ".join(str(t) for t in (tips or []))
    blob = " ".join([title or "", summary or "", content or "", tips_text])
    issues: List[Dict[str, str]] = []

    # 0. V425: 生成内容的防错硬校验——过期节气 / 具体金额一律拦截
    _val = validate_content(content or "", category, title=title or "", date_str=date_str)
    if not _val.get("passed"):
        issues.append({"level": "error", "message": _val.get("reason") or "内容校验未通过"})
        return {"ok": True, "passed": False, "issues": issues, "suggestions": [],
                "reason": _val.get("reason") or "内容校验未通过",
                "validationFailed": True, "validation": _val}

    # 1. 本地硬校验（error，0 token）
    for w in _FOODHALL_AUDIT_BANNED:
        if w in blob:
            issues.append({"level": "error", "message": f"含医疗词汇'{w}'"})
    for d in _FOODHALL_DISEASES:
        if d in blob:
            issues.append({"level": "error", "message": f"提及疾病名称'{d}'"})
    for p in _FOODHALL_PHRASES:
        if p in blob:
            issues.append({"level": "error", "message": f"功效承诺'{p}'"})
    for w in _FOODHALL_RX_DRUGS:
        if w in blob:
            issues.append({"level": "error", "message": f"含处方药/药物词汇'{w}'，食方不得出现药物名称或剂量"})
    # V296: 食养堂面向全国，公开内容不得绑定具体城市（家庭专属内容不走本审核）
    city_hits = [w for w in _FH_CITY_HINTS if w in blob]
    if city_hits:
        issues.append({"level": "error",
                       "message": f"含具体城市名'{city_hits[0]}'，面向全国的内容不应绑定城市，请改为全国通用表述"})
    # V438: 生成截断硬拦截——正文过短或结尾无句末标点，视为 AI 输出被截断，禁止进入发布链路
    # （2026-11-09 曾出现正文断在「老一辈说的」且 tips 为空，自动发布后详情页近乎空白）
    _c = (content or "").strip()
    if len(_c) < 120:
        issues.append({"level": "error", "code": "content_truncated",
                       "message": f"正文仅 {len(_c)} 字，疑似生成被截断，请重新生成"})
    elif _c[-1] not in "。！？…!?.…”』」":
        issues.append({"level": "error", "code": "content_truncated",
                       "message": "正文结尾不完整，疑似生成被截断，请重新生成"})
    if any(i["level"] == "error" for i in issues):
        return {"ok": True, "passed": False, "issues": issues, "suggestions": []}

    # 2. 长度检查（warning，不阻断）
    title_len = len((title or "").strip())
    content_len = len((content or "").strip())
    if title_len > 15:
        issues.append({"level": "warning", "message": f"标题 {title_len} 字，建议 15 字内"})
    if content_len < 150:
        issues.append({"level": "warning", "message": f"正文 {content_len} 字，建议 150-500 字"})
    elif content_len > 500:
        issues.append({"level": "warning", "message": f"正文 {content_len} 字，建议 150-500 字"})

    # 3. 弱信号 → AI 语义二次确认
    if any(k in blob for k in _FOODHALL_WEAK):
        try:
            ai_content = await call_qwen(
                [
                    {"role": "system", "content": _FOODHALL_AUDIT_SYSTEM},
                    {"role": "user", "content": f"【标题】{title or ''}\n【摘要】{summary or ''}\n【正文】{content or ''}\n【小贴士】{tips_text}"},
                ],
                json_mode=True,
                max_tokens=512,
                task_type="foodhall_audit",
                timeout=90.0,
            )
            parsed = extract_json_object(ai_content)
            if isinstance(parsed, dict) and not parsed.get("passed"):
                issues.append({"level": "error", "message": str(parsed.get("reason") or "AI审核未通过")})
        except Exception as exc:  # AI 层异常不阻塞发布（本地层已通过），降级放行
            log_ai_error("audit", "local-first", {"task_type": "foodhall_audit"}, exc)

    return {
        "ok": True,
        "passed": not any(i["level"] == "error" for i in issues),
        "issues": issues,
        "suggestions": [],
    }


# ========== V143: 食养堂自动发布流水线（22:30 生成→审核→选篇入库，次日首页直接展示） ==========
import secrets as _secrets
import hashlib as _hashlib
import hmac as _hmac
import sqlite3 as _sqlite3
from datetime import date as _date_cls, datetime as _dt_cls, timedelta as _td_cls

_FH_DATA_DIR = Path(__file__).parent / "data"
_FH_DB_PATH = _FH_DATA_DIR / "jiayaoji.db"

# 2026 节气日期表（与前端 SOLAR_TERMS_2026 一致）；相邻年份仅 ±1 天漂移，匹配容差 1 天
_FH_TERMS = [
    ("01-05", "小寒"), ("01-20", "大寒"), ("02-04", "立春"), ("02-19", "雨水"),
    ("03-05", "惊蛰"), ("03-20", "春分"), ("04-05", "清明"), ("04-20", "谷雨"),
    ("05-05", "立夏"), ("05-21", "小满"), ("06-05", "芒种"), ("06-21", "夏至"),
    ("07-07", "小暑"), ("07-23", "大暑"), ("08-07", "立秋"), ("08-23", "处暑"),
    ("09-07", "白露"), ("09-23", "秋分"), ("10-08", "寒露"), ("10-23", "霜降"),
    ("11-07", "立冬"), ("11-22", "小雪"), ("12-07", "大雪"), ("12-22", "冬至"),
]


def _fh_solar_term(date_str: str) -> str:
    """按节气表匹配 date 当天（±1 天容差，覆盖跨年日期漂移）；无命中返回空串。"""
    try:
        d = _dt_cls.strptime(date_str, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return ""
    for mmdd, name in _FH_TERMS:
        try:
            term_day = d.replace(month=int(mmdd[:2]), day=int(mmdd[3:]))
        except ValueError:
            continue
        if abs((d - term_day).days) <= 1:
            return name
    return ""


# V423: 当前所处节气（最近一个已过的节气，任何日期都有值）——用于发布时校验草稿是否过季
def _fh_current_term(date_str: str) -> str:
    try:
        md = date_str[5:10]
    except (TypeError, IndexError):
        return ""
    cur = ""
    for mmdd, name in _FH_TERMS:
        if mmdd <= md:
            cur = name
    return cur or _FH_TERMS[0][1]


def _fh_stale_term(article: Dict[str, Any], date_str: str) -> bool:
    """V423: 草稿主题若停留在上一个/上上个节气（如立冬后仍写霜降），发布前判为过季。

    正文里提到当前节气即视为当季（允许多提一个未来节气做预告）。
    """
    cur = _fh_current_term(date_str)
    if not cur or cur not in _FH_SOLAR_TERMS:
        return False
    blob = "".join([
        str(article.get("title") or ""), str(article.get("summary") or ""),
        str(article.get("content") or ""),
    ])
    if cur in blob:
        return False
    i = _FH_SOLAR_TERMS.index(cur)
    prev1 = _FH_SOLAR_TERMS[(i - 1) % 24]
    prev2 = _FH_SOLAR_TERMS[(i - 2) % 24]
    return prev1 in blob or prev2 in blob


# ========== V425: AI 内容落库前的硬校验（过期节气 / 离谱价格） ==========
# 本地食材基准价（元/斤，与前端 ingredientPriceBase 一致）——只用于判断报价是否离谱
_FH_INGREDIENT_PRICE_BASE = {
    "猪肉": 15, "五花肉": 16, "排骨": 22, "牛肉": 45, "羊肉": 42, "鸡肉": 13, "鸡腿": 12,
    "鸡蛋": 6, "鸭蛋": 7, "鱼": 18, "鲈鱼": 22, "虾": 35, "豆腐": 3, "豆干": 8,
    "番茄": 5, "土豆": 3, "红薯": 2.5, "玉米": 3, "山药": 6, "南瓜": 3,
    "白菜": 2.5, "青菜": 4, "菠菜": 5, "生菜": 4, "黄瓜": 4, "茄子": 4.5,
    "萝卜": 2.5, "胡萝卜": 3, "洋葱": 3, "青椒": 5, "香菇": 10, "木耳": 30,
    "大米": 3.5, "面粉": 3, "面条": 4, "食用油": 8, "牛奶": 4,
}
# 只把「明显在说钱」的写法当价格：¥20 / 约20元 / 成本30块 / 20元（斤）等；避免「两块豆腐」误判
_FH_PRICE_RE = re.compile(
    r"(?:[¥￥]\s*(\d+(?:\.\d+)?))"
    r"|(?:(?:约|大约|大概|成本|价格|售价|单价|预算|人均|只要|只需|仅需|花了|省了|省下)\s*(\d+(?:\.\d+)?)\s*(?:元|块钱|块))"
    r"|(?:(\d+(?:\.\d+)?)\s*元(?:/?斤|左右)?)"
)


def _fh_price_hits(text: str) -> List[Dict[str, Any]]:
    """抽取文中「具体金额」，并按前文 16 字尝试匹配本地基准价。"""
    s = str(text or "")
    hits: List[Dict[str, Any]] = []
    for m in _FH_PRICE_RE.finditer(s):
        raw = next((g for g in m.groups() if g), "")
        if not raw:
            continue
        try:
            amount = float(raw)
        except ValueError:
            continue
        ctx = s[max(0, m.start() - 16):m.start()]
        ingredient = next((n for n in _FH_INGREDIENT_PRICE_BASE if n in ctx), "")
        hits.append({
            "amount": amount,
            "ingredient": ingredient,
            "base": _FH_INGREDIENT_PRICE_BASE.get(ingredient),
            "text": m.group(0),
        })
    return hits


def _fh_meal_conflict_hits(text: str) -> List[Dict[str, Any]]:
    """V453: 同一餐里主食/流食重复（粥+面、粥+汤）——家常餐不合理；外食大餐豁免。

    只分析带「早餐/午餐/晚餐/加餐」结构的段落，避免普通叙述被误判。
    """
    s = str(text or "")
    marks = ("早餐", "早饭", "午餐", "午饭", "中餐", "晚餐", "晚饭", "加餐", "夜宵")
    # 同一句里出现多个餐次时先断开，避免"早餐吃粥，午餐吃面"被误判成同餐
    s = re.sub("(" + "|".join(marks) + ")", r"\n\1", s)
    out_words = ("餐厅", "饭店", "酒楼", "外卖", "火锅", "烧烤", "自助", "宴", "聚餐",
                 "下馆子", "堂食", "大餐", "包间", "排档")
    noodle_words = ("面条", "拉面", "刀削面", "拌面", "汤面", "炒面", "意面", "挂面",
                    "面食", "牛肉面", "炸酱面", "焖面", "烩面", "凉面", "面馆")
    buckets: Dict[str, List[str]] = {}
    cur = ""
    for raw in re.split(r"[\n\r]+", s):
        line = raw.strip()
        if not line:
            continue
        hit = next((m for m in marks if m in line), "")
        if hit:
            cur = hit
            buckets.setdefault(cur, []).append(line)
        elif cur:
            buckets[cur].append(line)
    if not buckets:
        return []
    hits: List[Dict[str, Any]] = []
    seen = set()
    for meal, segs in buckets.items():
        blob = "".join(segs)
        if any(w in blob for w in out_words):
            continue
        has_zhou = ("粥" in blob) or ("稀饭" in blob)
        has_noodle = any(w in blob for w in noodle_words)
        soup_blob = blob
        for w in noodle_words:
            soup_blob = soup_blob.replace(w, "")
        has_soup = "汤" in soup_blob
        if has_zhou and has_noodle:
            key = (meal, "粥面")
            if key not in seen:
                seen.add(key)
                hits.append({"type": "meal_conflict", "meal": meal, "words": ["粥", "面"],
                             "reason": f"{meal}既安排了粥又安排了面（家常餐主食重复）"})
        elif has_zhou and has_soup:
            key = (meal, "粥汤")
            if key not in seen:
                seen.add(key)
                hits.append({"type": "meal_conflict", "meal": meal, "words": ["粥", "汤"],
                             "reason": f"{meal}既安排了粥又安排了汤（流食重复）"})
    return hits


def validate_content(
    text: str, category: str = "", title: str = "", date_str: str = "",
) -> Dict[str, Any]:
    """V425: AI 生成文章 / 食谱落库前的统一防错校验。

    规则 1：category='节气食养' 时，标题或正文前 100 字出现「非当前节气」的旧节气 → 违规；
    规则 2：文中出现具体金额，且与本地基准价偏差极大（>3 倍或 <1/3）→ 违规；
            无法对应食材的金额同样违规（AI 不得输出价格，价格由前端算）。
    返回 {passed: True} 或 {passed: False, reason: '...', type, words}。
    """
    body = str(text or "")
    day = (date_str or "").strip() or _dt_cls.now().strftime("%Y-%m-%d")
    cur = _fh_current_term(day)

    # 规则 1：过期节气（只约束「节气食养」分类；允许预告下一个节气）
    if category == "节气食养" and cur in _FH_SOLAR_TERMS:
        head = (str(title or "") + body[:100]).strip()
        i = _FH_SOLAR_TERMS.index(cur)
        nxt = _FH_SOLAR_TERMS[(i + 1) % 24]
        stale_terms = [t for t in _FH_SOLAR_TERMS if t != cur and t != nxt and t in head]
        if stale_terms:
            return {"passed": False, "type": "stale_term", "words": stale_terms,
                    "reason": "内容包含了过期的节气信息，请重新生成"}

    # 规则 2：具体金额（有基准价则判偏差，无基准价直接拦截）
    for h in _fh_price_hits(body):
        if h["base"]:
            if h["amount"] > h["base"] * 3 or h["amount"] < h["base"] / 3:
                return {"passed": False, "type": "price", "words": [h["ingredient"]],
                        "reason": f"价格离谱：{h['ingredient']} 标价 {h['amount']:g} 元，"
                                  f"本地基准 {h['base']:g} 元/斤，请重新生成"}
        else:
            return {"passed": False, "type": "price", "words": [h["text"]],
                    "reason": "内容出现了具体金额，请改为只写食材与用量（价格由前端计算），请重新生成"}
    # 规则 3（V453）：同一餐里粥/面/汤重复搭配（家常餐不合理；外食大餐豁免）
    for c in _fh_meal_conflict_hits(body):
        return {"passed": False, "type": "meal_conflict", "words": c.get("words") or [],
                "reason": str(c.get("reason") or "同一餐搭配不合理") + "，请重新生成"}
    return {"passed": True}


def _fh_expired_terms(blob: str, date_str: str, depth: int = 4) -> List[str]:
    """V426: 巡检用——返回文中出现的「相对当前节气已过期」的节气词。

    若正文已提到当前节气，说明主题当季，不算过期；否则检查前 4 个节气词。
    """
    cur = _fh_current_term(date_str)
    if cur not in _FH_SOLAR_TERMS or cur in blob:
        return []
    i = _FH_SOLAR_TERMS.index(cur)
    hits: List[str] = []
    for k in range(1, depth + 1):
        t = _FH_SOLAR_TERMS[(i - k) % 24]
        if t in blob:
            hits.append(t)
    return hits


def _internal_token() -> str:
    """内部定时任务令牌：环境变量优先，否则首次自动生成落到 data/.internal_token（仅本机定时任务读取）。"""
    env = os.environ.get("JIAYAOJI_INTERNAL_TOKEN", "").strip()
    if env:
        return env
    token_file = _FH_DATA_DIR / ".internal_token"
    if token_file.exists():
        tok = token_file.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    _FH_DATA_DIR.mkdir(parents=True, exist_ok=True)
    tok = _secrets.token_hex(24)
    token_file.write_text(tok, encoding="utf-8")
    try:
        token_file.chmod(0o600)
    except OSError:
        pass
    return tok


def _fh_table_sql() -> str:
    """V402: 双轨表结构——每天每轨（饮食/食谱）各一行，主键改为 (publish_date, content_type)。"""
    return """
        CREATE TABLE IF NOT EXISTS food_hall_pub_days (
            publish_date   TEXT NOT NULL,
            content_type   TEXT NOT NULL DEFAULT 'diet_article',
            category       TEXT DEFAULT '',
            title          TEXT DEFAULT '',
            summary        TEXT DEFAULT '',
            content        TEXT DEFAULT '',
            tips           TEXT DEFAULT '[]',
            related        TEXT DEFAULT '[]',
            ingredients    TEXT DEFAULT '[]',
            steps          TEXT DEFAULT '[]',
            dishes         TEXT DEFAULT '[]',
            cover_image    TEXT DEFAULT '',
            image_prompt   TEXT DEFAULT '',
            drafts         TEXT DEFAULT '[]',
            chosen_id      TEXT DEFAULT '',
            auto_published INTEGER DEFAULT 1,
            review_status  TEXT DEFAULT 'pending',
            run_note       TEXT DEFAULT '',
            created_at     TEXT DEFAULT '',
            updated_at     TEXT DEFAULT '',
            PRIMARY KEY (publish_date, content_type)
        )
    """


def _fh_migrate_v402(conn) -> None:
    """V402: 旧表（单主键 publish_date）迁移为双轨表，历史行一律视为饮食文章。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='food_hall_pub_days'"
    ).fetchone()
    if not row:
        conn.execute(_fh_table_sql())
        return
    sql = (row["sql"] or "").lower()
    if "content_type" in sql:
        return  # 已是新结构
    conn.execute("ALTER TABLE food_hall_pub_days RENAME TO food_hall_pub_days_v401")
    conn.execute(_fh_table_sql())
    conn.execute(
        """
        INSERT INTO food_hall_pub_days
          (publish_date, content_type, category, title, summary, content, tips, related,
           drafts, chosen_id, auto_published, review_status, run_note, created_at, updated_at)
        SELECT publish_date, 'diet_article', category, title, summary, content, tips, related,
               drafts, chosen_id, auto_published, review_status, run_note, created_at, updated_at
        FROM food_hall_pub_days_v401
        """
    )
    conn.execute("DROP TABLE food_hall_pub_days_v401")


def _fh_migrate_v405(conn) -> None:
    """V405: 「🌍 寻味天下」文章增加 dishes（2-4 道菜品：菜名/单品图/做法）字段。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='food_hall_pub_days'"
    ).fetchone()
    if not row:
        return
    if "dishes" in (row["sql"] or "").lower():
        return
    conn.execute("ALTER TABLE food_hall_pub_days ADD COLUMN dishes TEXT DEFAULT '[]'")


# ========== V710bw-guard: 医疗敏感词过滤层 ==========
# 微信小程序医疗类目红线词 —— 入库前统一替换成 **
_MEDICAL_SENSITIVE_WORDS = [
    '治疗', '治愈', '疗效', '根治', '处方', '特效药',
    '肿瘤', '癌症', '癌', '瘤',  # 单独的癌/瘤也要拦（"抗癌"→"抗**"）
    '临床', '诊断', '疗法', '疗程',
    # 以下属于食疗类文章常见的高频违规词：
    '医用', '药用',  # "药用XX"→"**XX"，食疗文章不该写药用
]
_MEDICAL_SENSITIVE_PATTERN = re.compile('|'.join(re.escape(w) for w in _MEDICAL_SENSITIVE_WORDS))


def _sanitize_medical(text: Optional[str]) -> str:
    """医疗敏感词脱敏：所有违规词 → **；None→''；非字符串→原样返回"""
    if text is None:
        return ''
    if not isinstance(text, str):
        return text
    return _MEDICAL_SENSITIVE_PATTERN.sub('**', text)


def _has_medical_sensitive(text: Optional[str]) -> Optional[str]:
    """返回命中的第一个敏感词（用于日志/前端提示）；未命中返回 None"""
    if not text or not isinstance(text, str):
        return None
    m = _MEDICAL_SENSITIVE_PATTERN.search(text)
    return m.group(0) if m else None


# ===================================================


def _fh_db():
    """SQLite 连接（标准库零依赖），首次调用自动建表 + V402 双轨迁移 + V405 dishes 迁移。"""
    _FH_DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = _sqlite3.connect(str(_FH_DB_PATH), timeout=10)
    conn.row_factory = _sqlite3.Row
    _fh_migrate_v402(conn)
    _fh_migrate_v405(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS food_hall_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            publish_date TEXT DEFAULT '',
            status       TEXT DEFAULT '',
            note         TEXT DEFAULT '',
            payload      TEXT DEFAULT '[]',
            created_at   TEXT DEFAULT ''
        )
        """
    )
    conn.commit()
    return conn


# ========== V590: 云端食方（超管扫描上传，食养会员设备拉取可见） ==========
_CLOUD_SHIFANG_SQL = """
    CREATE TABLE IF NOT EXISTS cloud_shifang (
        id         TEXT PRIMARY KEY,
        sym        TEXT DEFAULT '',
        title      TEXT DEFAULT '',
        content    TEXT DEFAULT '',
        source     TEXT DEFAULT '',
        updated_at INTEGER DEFAULT 0
    )
"""


class CloudShifangItem(BaseModel):
    id: str = Field(max_length=40)
    sym: str = Field(default="", max_length=20)
    title: str = Field(default="", max_length=60)
    content: str = Field(default="", max_length=20000)
    source: str = Field(default="", max_length=60)


class CloudShifangSaveRequest(BaseModel):
    items: List[CloudShifangItem] = Field(default_factory=list, max_length=50)


@app.post("/api/admin/cloud-shifang")
async def admin_cloud_shifang_save(req: CloudShifangSaveRequest) -> Dict[str, Any]:
    """V590: 超管保存扫描整理的食方到云端库（同 id 覆盖更新）。"""
    if not req.items:
        return {"ok": False, "error": "没有可保存的条目"}
    now_ms = int(time.time() * 1000)
    saved = 0
    try:
        with _fh_db() as conn:
            conn.execute(_CLOUD_SHIFANG_SQL)
            for it in req.items:
                if not it.id or not it.content.strip():
                    continue
                # V710bw-guard: 医疗敏感词脱敏（入库前统一过滤）
                _hit = _has_medical_sensitive(it.content) or _has_medical_sensitive(it.title)
                if _hit:
                    print(f"[cloudshifang] 🚫 敏感词命中「{_hit}」→ 自动脱敏")
                _title_s = _sanitize_medical(it.title.strip())
                _content_s = _sanitize_medical(it.content)
                conn.execute(
                    "INSERT INTO cloud_shifang (id, sym, title, content, source, updated_at) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                    "sym=excluded.sym, title=excluded.title, content=excluded.content, "
                    "source=excluded.source, updated_at=excluded.updated_at",
                    (it.id, it.sym.strip(), _title_s, _content_s, it.source.strip(), now_ms),
                )
                saved += 1
            conn.commit()
    except Exception as exc:
        print(f"[cloudshifang] 保存失败: {exc}")
        return {"ok": False, "error": f"保存失败：{exc}"}
    return {"ok": True, "saved": saved}


@app.get("/api/cloud-shifang")
async def cloud_shifang_list() -> Dict[str, Any]:
    """V590: 拉取全部云端食方。门禁在前端：仅食养会员/超管设备会调用并合并进饮食文库。"""
    try:
        with _fh_db() as conn:
            conn.execute(_CLOUD_SHIFANG_SQL)
            rows = conn.execute("SELECT * FROM cloud_shifang ORDER BY updated_at DESC").fetchall()
    except Exception as exc:
        print(f"[cloudshifang] 读取失败: {exc}")
        return {"ok": False, "error": "食方库读取失败"}
    return {"ok": True, "items": [
        {"id": r["id"], "sym": r["sym"], "title": r["title"],
         "content": r["content"], "source": r["source"], "updatedAt": r["updated_at"]}
        for r in rows
    ]}


# V404: 早晚双峰应用内调度（06:30 饮食 / 16:30 食谱），与 systemd timer 双保险，发布本身幂等
_FH_SCHEDULE: Tuple[Tuple[str, str], ...] = (("06:30", "diet_article"), ("16:30", "recipe_article"))
_FH_SCHEDULER_STARTED = False
_FH_SCHED_DONE: set = set()      # {(YYYY-MM-DD, contentType)} 当天已成功处理
_FH_SCHED_TRY: Dict[tuple, int] = {}
_FH_SCHED_NEXT: Dict[tuple, float] = {}


async def _fh_publish_scheduler() -> None:
    """V404: 每 30 秒检查一次——06:30 发布饮食文章，16:30 发布食谱文章，两轨独立。

    到点后即使服务晚于该时间启动，也会在下次检查时补发（catch-up）；
    发布函数幂等，重复触发不会覆盖超管已确认的篇目。单日单轨最多重试 3 次（间隔 5 分钟）。
    """
    while True:
        try:
            now = _dt_cls.now()
            today = now.strftime("%Y-%m-%d")
            hhmm = now.strftime("%H:%M")
            now_ts = time.time()
            for at, ct in _FH_SCHEDULE:
                if hhmm < at:
                    continue
                key = (today, ct)
                if key in _FH_SCHED_DONE or _FH_SCHED_TRY.get(key, 0) >= 3:
                    continue
                if now_ts < _FH_SCHED_NEXT.get(key, 0):
                    continue
                _FH_SCHED_TRY[key] = _FH_SCHED_TRY.get(key, 0) + 1
                try:
                    res = await _fh_publish_due_track(today, ct)
                except Exception as exc:
                    res = {"ok": False, "error": str(exc)}
                print(f"[foodhall] 定时发布 {at} {ct}: {res}", flush=True)
                if res.get("ok"):
                    _FH_SCHED_DONE.add(key)
                else:
                    _FH_SCHED_NEXT[key] = now_ts + 300
            # 清理非当天的调度记录，避免长期运行内存膨胀
            for k in [k for k in _FH_SCHED_DONE if k[0] != today]:
                _FH_SCHED_DONE.discard(k)
            for k in [k for k in _FH_SCHED_TRY if k[0] != today]:
                _FH_SCHED_TRY.pop(k, None)
                _FH_SCHED_NEXT.pop(k, None)
        except Exception as exc:
            print(f"[foodhall] 定时发布调度异常: {exc}", flush=True)
        await asyncio.sleep(30)


@app.on_event("startup")
async def _fh_startup_init() -> None:
    """V143: 启动即建表 + 生成内部令牌文件（供本机 22:30 定时任务读取，避免鉴权鸡生蛋问题）。
    V404: 同时拉起早晚双峰应用内调度（06:30 饮食 / 16:30 食谱）。
    """
    global _FH_SCHEDULER_STARTED
    try:
        _internal_token()
        _fh_db().close()
    except Exception as exc:
        print(f"[foodhall] 启动初始化失败: {exc}")
    if not _FH_SCHEDULER_STARTED:
        _FH_SCHEDULER_STARTED = True
        asyncio.create_task(_fh_publish_scheduler())
        print("[foodhall] 早晚双峰调度已启动（06:30 饮食 / 16:30 食谱）", flush=True)


def _fh_record_run(pub_date: str, status: str, note: str, audited: List[Dict[str, Any]]) -> None:
    """流水线审计日志（含全部候选与不通过原因），供超管排查使用。"""
    try:
        with _fh_db() as conn:
            conn.execute(
                "INSERT INTO food_hall_runs (publish_date, status, note, payload, created_at) "
                "VALUES (?,?,?,?,?)",
                (pub_date, status, note[:500],
                 json.dumps(audited, ensure_ascii=False)[:20000],
                 _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
    except Exception as exc:
        print(f"[foodhall] run 日志写入失败: {exc}")


def _fh_row_to_article(row) -> Dict[str, Any]:
    """DB 行 → 前端 tip 结构（与 foodHallArticles 卡片渲染字段对齐）。"""
    def _arr(key: str) -> List[Any]:
        try:
            v = json.loads(row[key] or "[]")
            return v if isinstance(v, list) else []
        except (json.JSONDecodeError, IndexError, KeyError):
            return []
    ct = "recipe_article" if (row["content_type"] or "") == "recipe_article" else "diet_article"
    return {
        "id": f"autotip_{(row['publish_date'] or '').replace('-', '')}_{ct}",
        "date": row["publish_date"],
        "contentType": ct,
        "category": row["category"] or ("寻味天下" if ct == "recipe_article" else "节气食养"),
        "title": row["title"] or "",
        "summary": row["summary"] or "",
        "content": row["content"] or "",
        "tips": _arr("tips"),
        "ingredients": _arr("ingredients"),
        "steps": _arr("steps"),
        "dishes": _arr("dishes"),
        "coverImage": row["cover_image"] or "",
        "imagePrompt": row["image_prompt"] or "",
        "relatedIngredients": [],
        "autoPublished": bool(row["auto_published"]),
        "reviewStatus": row["review_status"] or "pending",
        "chosenId": row["chosen_id"] or "",
    }


def _fh_row_drafts(row) -> List[Dict[str, Any]]:
    """DB 行的候选池（drafts JSON）→ 列表；坏数据返回空列表。"""
    try:
        v = json.loads(row["drafts"] or "[]")
        return [d for d in v if isinstance(d, dict)] if isinstance(v, list) else []
    except (json.JSONDecodeError, IndexError, KeyError):
        return []


def _fh_get_published_row(date_str: str, content_type: str = "diet_article"):
    """取某日某轨已发布行（不存在或空内容返回 None）。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str or ""):
        return None
    if content_type not in _FH_CONTENT_TYPES:
        content_type = "diet_article"
    try:
        with _fh_db() as conn:
            return conn.execute(
                "SELECT * FROM food_hall_pub_days WHERE publish_date=? AND content_type=? "
                "AND title<>'' AND COALESCE(review_status,'')='confirmed'",
                (date_str, content_type),
            ).fetchone()
    except Exception as exc:
        print(f"[foodhall] 读取已发布内容失败: {exc}")
        return None


def _fh_get_track_row(date_str: str, content_type: str):
    """取某日某轨任意状态行（候选/待审/已确认），无则 None。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str or ""):
        return None
    try:
        with _fh_db() as conn:
            return conn.execute(
                "SELECT * FROM food_hall_pub_days WHERE publish_date=? AND content_type=?",
                (date_str, content_type),
            ).fetchone()
    except Exception as exc:
        print(f"[foodhall] 读取轨道内容失败: {exc}")
        return None



def _fh_pick_score(article: Dict[str, Any], recent_cats: List[str], index: int,
                   ignore_city: bool = False) -> float:
    """选篇打分：主题不与近 3 天重复 > 时效性（节气/天气类）> 正文篇幅适中 > 双小贴士。
    同分时靠 index 微差保持生成顺序（第 1 篇通常挂靠节气，时效性最强）。"""
    score = 1.0 - index * 0.01
    if article.get("category") not in recent_cats:
        score += 2.0
    if article.get("category") in ("节气食养", "天气食养"):
        score += 1.5
    content_len = len(article.get("content") or "")
    if 180 <= content_len <= 320:
        score += 1.0
    elif 150 <= content_len <= 420:
        score += 0.5
    if len(article.get("tips") or []) == 2:
        score += 0.5
    # V145: 城市名/天气词硬扣分（夜间备稿不再注入城市/天气，但 AI 仍可能自塞，需硬扣分兜底）
    blob = (str(article.get("title", "")) + " " + str(article.get("summary", "")) + " "
            + str(article.get("content", "")))
    if not ignore_city and any(w in blob for w in _FH_CITY_HINTS):
        score -= 5.0
    if any(w in blob for w in _FH_WEATHER_HINTS):
        score -= 3.0
    return score


# V145: 城市词与天气词硬扣分兜底表
_FH_CITY_HINTS = ["北京", "上海", "杭州", "广州", "深圳", "成都", "重庆", "西安",
                  "武汉", "南京", "天津", "苏州", "长沙", "青岛", "大连", "宁波",
                  "厦门", "福州", "哈尔滨", "沈阳", "长春", "昆明", "郑州", "济南"]
_FH_WEATHER_HINTS = ["降温", "升温", "暴雨", "大雪", "暴雪", "寒潮", "高温", "酷暑",
                     "梅雨", "台风", "沙尘", "冰雹", "雷雨", "连阴雨", "骤降", "骤升"]


def _fh_recent_cats(pub_date: str, content_type: str) -> List[str]:
    """近 3 天同轨已选类别，避免主题/品类连撞。"""
    try:
        with _fh_db() as conn:
            rows = conn.execute(
                "SELECT category FROM food_hall_pub_days WHERE title<>'' AND content_type=? "
                "AND publish_date < ? ORDER BY publish_date DESC LIMIT 3",
                (content_type, pub_date),
            ).fetchall()
        return [r["category"] for r in rows if r["category"]]
    except Exception:
        return []


async def _fh_publish_due_track(pub_date: str, content_type: str) -> Dict[str, Any]:
    """V404: 单轨到点发布（06:30 饮食 / 16:30 食谱），与另一轨互不影响。

    1) 该轨今日已 confirmed → 跳过（幂等，重复触发不覆盖超管选择）；
    2) 有当天候选池 → 逐篇审核后择优确认（已带 audit 的直接复用，省 token）；
    3) 无候选 → 现场 AI 生成 3 篇 + 审核 + 择优（AI 自动兜底发布）。
    """
    label = "食谱" if content_type == "recipe_article" else "饮食"
    row = _fh_get_track_row(pub_date, content_type)
    if row and (row["review_status"] or "") == "confirmed" and (row["title"] or "").strip():
        return {"ok": True, "published": False, "skipped": True,
                "date": pub_date, "contentType": content_type,
                "reason": f"{label}今日已发布，跳过"}

    now_iso = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    candidates: List[Dict[str, Any]] = []
    if row:
        art = _fh_row_to_article(row)
        if (art.get("title") or "").strip():
            candidates.append(art)
        chosen_id = row["chosen_id"] or ""
        for d in _fh_row_drafts(row):
            if (d.get("title") or "").strip() and d.get("id") != chosen_id:
                candidates.append(d)

    generated = False
    # V423: 预生成草稿可能停留在上一个节气（立冬后仍写霜降），发布前先剔过季稿
    _fresh = [c for c in candidates if not _fh_stale_term(c, pub_date)]
    if len(_fresh) < len(candidates):
        print(f"[foodhall] {pub_date} {content_type} 剔除 {len(candidates) - len(_fresh)} 篇过季节气稿")
        candidates = _fresh
    if not candidates:
        try:
            drafts, _violations, _regen = await _foodhall_generate_core(
                pub_date, "", _fh_current_term(pub_date), {}, content_type
            )
        except HTTPException as exc:
            _fh_record_run(pub_date, "error", f"{label}兜底生成失败: {exc.detail}", [])
            return {"ok": False, "published": False, "date": pub_date,
                    "contentType": content_type, "error": f"{label}兜底生成失败: {exc.detail}"}
        except Exception as exc:
            _fh_record_run(pub_date, "error", f"{label}兜底生成异常: {exc}", [])
            return {"ok": False, "published": False, "date": pub_date,
                    "contentType": content_type, "error": f"{label}兜底生成异常: {exc}"}
        candidates = [c for c in drafts if not _fh_stale_term(c, pub_date)]
        if not candidates:
            note = f"{label}到点发布：新生成稿件无合格内容（过期节气/价格/合规），暂不上架"
            _fh_record_run(pub_date, "stale", note, drafts)
            return {"ok": True, "published": False, "date": pub_date,
                    "contentType": content_type, "reason": note}
        generated = True

    audited: List[Dict[str, Any]] = []
    for c in candidates:
        # V425: 老草稿可能带着旧审核结果，落库前仍要过一遍内容硬校验（本地 0 token）
        _val = validate_content(c.get("content", ""), c.get("category", ""),
                                title=c.get("title", ""), date_str=pub_date)
        audit = c.get("audit") if isinstance(c.get("audit"), dict) else None
        if not _val.get("passed"):
            audit = {"ok": True, "passed": False,
                     "issues": [{"level": "error", "message": _val.get("reason", "")}],
                     "reason": _val.get("reason", ""), "validationFailed": True, "validation": _val}
        elif not audit:
            audit = await _foodhall_audit_core(
                c.get("title", ""), c.get("summary", ""),
                c.get("content", ""), c.get("tips") or [],
                c.get("category", ""), pub_date,
            )
        audited.append({**c, "audit": audit})
    passed = [a for a in audited if a.get("audit", {}).get("passed")]
    if not passed:
        note = f"{label}到点发布：{len(audited)} 篇均未通过合规审核，暂不上架"
        _fh_record_run(pub_date, "no_pass", note, audited)
        return {"ok": True, "published": False, "date": pub_date,
                "contentType": content_type, "reason": note}

    recent_cats = _fh_recent_cats(pub_date, content_type)
    chosen_idx = max(
        range(len(audited)),
        key=lambda i: _fh_pick_score(audited[i], recent_cats, i, content_type == "recipe_article")
        if audited[i].get("audit", {}).get("passed") else -999,
    )
    chosen = dict(audited[chosen_idx])
    if content_type == "recipe_article" and not chosen.get("coverImage"):
        chosen["coverImage"] = _fh_cover_image(
            chosen.get("imagePrompt") or chosen.get("summary") or chosen.get("title") or ""
        )
    drafts_json = (row["drafts"] if row and row["drafts"] and row["drafts"] != "[]"
                   else json.dumps(audited, ensure_ascii=False))
    note = f"{label}到点自动发布《{chosen.get('title', '')}》" + ("（AI 兜底现生成）" if generated else "")
    try:
        with _fh_db() as conn:
            conn.execute(
                """
                INSERT INTO food_hall_pub_days
                  (publish_date, content_type, category, title, summary, content, tips, related,
                   ingredients, steps, dishes, cover_image, image_prompt, drafts, chosen_id,
                   auto_published, review_status, run_note, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'confirmed',?,?,?)
                ON CONFLICT(publish_date, content_type) DO UPDATE SET
                  category=excluded.category, title=excluded.title, summary=excluded.summary,
                  content=excluded.content, tips=excluded.tips, ingredients=excluded.ingredients,
                  steps=excluded.steps, dishes=excluded.dishes, cover_image=excluded.cover_image,
                  image_prompt=excluded.image_prompt, drafts=excluded.drafts,
                  chosen_id=excluded.chosen_id, auto_published=1, review_status='confirmed',
                  run_note=excluded.run_note, updated_at=excluded.updated_at
                """,
                (pub_date, content_type, chosen.get("category", ""), chosen.get("title", ""),
                 chosen.get("summary", ""), chosen.get("content", ""),
                 json.dumps(chosen.get("tips") or [], ensure_ascii=False), "[]",
                 json.dumps(chosen.get("ingredients") or [], ensure_ascii=False),
                 json.dumps(chosen.get("steps") or [], ensure_ascii=False),
                 json.dumps(chosen.get("dishes") or [], ensure_ascii=False),
                 chosen.get("coverImage", ""), chosen.get("imagePrompt", ""),
                 drafts_json, chosen.get("id", ""), note, now_iso, now_iso),
            )
    except Exception as exc:
        _fh_record_run(pub_date, "error", f"{label}到点发布入库失败: {exc}", audited)
        return {"ok": False, "published": False, "date": pub_date,
                "contentType": content_type, "error": f"入库失败: {exc}"}

    _fh_record_run(pub_date, "auto_confirmed", note, audited)
    return {"ok": True, "published": True, "date": pub_date, "contentType": content_type,
            "generated": generated, "note": note,
            "article": {"id": chosen.get("id", ""), "title": chosen.get("title", ""),
                        "category": chosen.get("category", "")}}



class FoodHallAutoPublishRequest(BaseModel):
    date: str = ""               # 展示日期，缺省=明天
    city: str = ""
    solarTerm: str = ""
    weather: Optional[Dict[str, Any]] = None
    force: bool = False          # 强制覆盖（即使超管已确认）


@app.post("/api/food-hall/auto-publish", include_in_schema=False)
async def food_hall_auto_publish(
    req: FoodHallAutoPublishRequest,
    x_internal_token: str = Header(default=""),
) -> Dict[str, Any]:
    """V143: 定时流水线（22:30 由本机 cron/计划任务调用，仅认 X-Internal-Token）。

    生成 3 篇 → 逐篇合规审核 → 打分选 1 篇 → 写入 food_hall_pub_days（展示日期=明天）。
    幂等：超管已确认(review_status=confirmed)的日期默认跳过；全部审核不通过则不发布，
    仅写 food_hall_runs 审计记录，等超管当天手工处理。
    """
    if not x_internal_token or not _secrets.compare_digest(x_internal_token, _internal_token()):
        raise HTTPException(status_code=403, detail="禁止访问：内部令牌无效")

    pub_date = (req.date or "").strip()
    if not pub_date:
        # V402: 每天凌晨生成"当天"双轨内容（饮食 3 篇 + 食谱 3 篇），超管早晨各选 1 篇
        pub_date = _date_cls.today().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")

    now_iso = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    # V424: 节气以服务端按当天计算的「当前节气」为准，前端/请求传值不可信
    term = _fh_current_term(pub_date) or (req.solarTerm or "").strip() or _fh_solar_term(pub_date)

    # V402: 两轨（饮食/食谱）各自独立——都已被超管确认才整体跳过
    existed = {ct: _fh_get_track_row(pub_date, ct) for ct in _FH_CONTENT_TYPES}
    if not req.force and all(
        existed[ct] is not None and (existed[ct]["review_status"] or "") == "confirmed"
        for ct in _FH_CONTENT_TYPES
    ):
        return {"ok": True, "published": False, "skipped": True,
                "reason": "两轨均已确认，跳过自动覆盖", "date": pub_date}

    tracks: Dict[str, Dict[str, Any]] = {}
    all_audited: List[Dict[str, Any]] = []
    notes: List[str] = []
    for ct in _FH_CONTENT_TYPES:
        label = "食谱" if ct == "recipe_article" else "饮食"
        try:
            drafts, violations, regenerated = await _foodhall_generate_core(
                pub_date, req.city, term, req.weather if isinstance(req.weather, dict) else {}, ct
            )
        except HTTPException as exc:
            notes.append(f"{label}生成失败: {exc.detail}")
            continue

        # 逐篇审核（与超管发布前同一把尺子）
        audited: List[Dict[str, Any]] = []
        for d in drafts:
            audit = await _foodhall_audit_core(
                d.get("title", ""), d.get("summary", ""), d.get("content", ""), d.get("tips", []),
                d.get("category", ""), pub_date,
            )
            audited.append({**d, "audit": audit})
        all_audited.extend(audited)
        passed = [a for a in audited if a.get("audit", {}).get("passed")]
        note = f"{label}生成{len(drafts)}篇，通过{len(passed)}篇" + ("，触发禁词重试" if regenerated else "")
        if violations:
            note += f"，禁词提示{len(violations)}处"
        notes.append(note)
        if not passed:
            notes.append(f"{label}无合格候选，不预选")
            continue

        # 近 3 天同轨已选类别，避免主题/品类连撞
        recent_cats: List[str] = []
        try:
            with _fh_db() as conn:
                rows = conn.execute(
                    "SELECT category FROM food_hall_pub_days WHERE title<>'' AND content_type=? "
                    "AND publish_date < ? ORDER BY publish_date DESC LIMIT 3",
                    (ct, pub_date),
                ).fetchall()
                recent_cats = [r["category"] for r in rows if r["category"]]
        except Exception:
            recent_cats = []

        chosen_idx = max(
            range(len(audited)),
            key=lambda i: _fh_pick_score(audited[i], recent_cats, i, ct == "recipe_article")
            if audited[i].get("audit", {}).get("passed") else -999,
        )
        chosen = dict(audited[chosen_idx])
        tracks[ct] = chosen

        # upsert（同日期同轨重跑覆盖旧的自动结果）
        try:
            with _fh_db() as conn:
                conn.execute(
                    """
                    INSERT INTO food_hall_pub_days
                      (publish_date, content_type, category, title, summary, content, tips, related,
                       ingredients, steps, dishes, cover_image, image_prompt, drafts, chosen_id,
                       auto_published, review_status, run_note, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'pending',?,?,?)
                    ON CONFLICT(publish_date, content_type) DO UPDATE SET
                      category=excluded.category, title=excluded.title, summary=excluded.summary,
                      content=excluded.content, tips=excluded.tips, related=excluded.related,
                      ingredients=excluded.ingredients, steps=excluded.steps, dishes=excluded.dishes,
                      cover_image=excluded.cover_image, image_prompt=excluded.image_prompt,
                      drafts=excluded.drafts, chosen_id=excluded.chosen_id, auto_published=1,
                      review_status='pending', run_note=excluded.run_note, updated_at=excluded.updated_at
                    """,
                    (pub_date, ct, chosen.get("category", ""), chosen.get("title", ""),
                     chosen.get("summary", ""), chosen.get("content", ""),
                     json.dumps(chosen.get("tips", []), ensure_ascii=False), "[]",
                     json.dumps(chosen.get("ingredients", []), ensure_ascii=False),
                     json.dumps(chosen.get("steps", []), ensure_ascii=False),
                     json.dumps(chosen.get("dishes", []), ensure_ascii=False),
                     chosen.get("coverImage", ""), chosen.get("imagePrompt", ""),
                     json.dumps(audited, ensure_ascii=False), chosen.get("id", ""),
                     note, now_iso, now_iso),
                )
        except Exception as exc:
            _fh_record_run(pub_date, "error", f"入库失败: {exc}", audited)
            raise HTTPException(status_code=500, detail=f"自动发布入库失败: {exc}")

    if not tracks:
        note_all = "；".join(notes) + "；两轨均无合格候选，不自动发布"
        _fh_record_run(pub_date, "no_pass", note_all, all_audited)
        return {"ok": True, "published": False, "passed": 0, "total": len(all_audited),
                "date": pub_date, "solarTerm": term, "note": note_all}

    note_all = "；".join(notes)
    _fh_record_run(pub_date, "published", note_all, all_audited)
    # V841: 发布成功后把当日今日一课归档到 公共文库 › 食谱 › 季节食（失败不影响发布结果）
    try:
        _dk_archive_diet_articles()
    except Exception:
        pass
    return {
        "ok": True, "published": True, "date": pub_date, "solarTerm": term,
        "tracks": {ct: {"id": t.get("id"), "category": t.get("category"), "title": t.get("title")}
                   for ct, t in tracks.items()},
        "passed": sum(1 for a in all_audited if a.get("audit", {}).get("passed")),
        "total": len(all_audited), "note": note_all,
    }


@app.get("/api/food-hall/published", include_in_schema=False)
async def food_hall_get_published(date: str = "") -> Dict[str, Any]:
    """V402: 首页读取某日双轨已确认内容（饮食 + 食谱各一条）。

    兼容旧客户端：article 字段仍返回饮食轨。
    """
    date = (date or time.strftime("%Y-%m-%d"))[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return {"ok": False, "error": "日期格式应为 YYYY-MM-DD"}
    out: Dict[str, Any] = {"ok": True, "published": False, "date": date, "articles": []}
    for ct in _FH_CONTENT_TYPES:
        row = _fh_get_published_row(date, ct)
        if row:
            art = _fh_row_to_article(row)
            out[ct] = art
            out["articles"].append(art)
    out["published"] = bool(out["articles"])
    if out.get("diet_article"):
        out["article"] = out["diet_article"]
    elif out["articles"]:
        out["article"] = out["articles"][0]
    return out


@app.get("/api/food-hall/published-list", include_in_schema=False)
async def food_hall_published_list(days: int = 120) -> Dict[str, Any]:
    """V144: 公共文库·食养堂归档——近 N 天已发布（仅超管 confirmed）。

    只返回 publish_date <= 今天 的记录，避免提前泄露次日预生成稿。
    """
    days = max(1, min(int(days or 120), 366))
    today_s = _date_cls.today().strftime("%Y-%m-%d")
    start_s = (_date_cls.today() - _td_cls(days=days - 1)).strftime("%Y-%m-%d")
    try:
        with _fh_db() as conn:
            rows = conn.execute(
                "SELECT * FROM food_hall_pub_days WHERE title<>'' "
                "AND COALESCE(review_status,'')='confirmed' "
                "AND publish_date BETWEEN ? AND ? ORDER BY publish_date DESC",
                (start_s, today_s),
            ).fetchall()
    except Exception as exc:
        print(f"[foodhall] 归档列表读取失败: {exc}")
        return {"ok": False, "error": "归档读取失败"}
    # V841: 顺带把已发布的今日一课幂等归档到 公共文库 › 食谱 › 季节食（失败不影响列表返回）
    try:
        _dk_archive_diet_articles()
    except Exception:
        pass
    return {"ok": True, "articles": [_fh_row_to_article(r) for r in rows]}


# ========== V830kz: 节气食方精选（首页一行 + 食养堂往期只读） ==========
# 精选食方的完整内容存服务端，所有用户首页看到同一条；标签跟随条目自己的节气。
_SF_SQL = """
    CREATE TABLE IF NOT EXISTS featured_shifang (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        term           TEXT DEFAULT '',
        title          TEXT DEFAULT '',
        ingredients    TEXT DEFAULT '[]',
        steps          TEXT DEFAULT '[]',
        efficacy       TEXT DEFAULT '',
        suitable       TEXT DEFAULT '',
        contra         TEXT DEFAULT '',
        content        TEXT DEFAULT '',
        source         TEXT DEFAULT '',
        source_item_id TEXT DEFAULT '',
        is_featured    INTEGER DEFAULT 0,
        is_cancelled   INTEGER DEFAULT 0,
        featured_at    TEXT DEFAULT '',
        created_at     TEXT DEFAULT '',
        updated_at     TEXT DEFAULT ''
    )
"""


class ShifangFeatureRequest(BaseModel):
    id: Optional[int] = None  # V831: 精选后台「设为精选」——按已有记录 id 复用该行
    term: str = Field(default="", max_length=20)
    title: str = Field(default="", max_length=80)
    ingredients: List[str] = Field(default_factory=list, max_length=40)
    steps: List[str] = Field(default_factory=list, max_length=40)
    efficacy: str = Field(default="", max_length=2000)
    suitable: str = Field(default="", max_length=2000)
    contraindication: str = Field(default="", max_length=2000)
    content: str = Field(default="", max_length=20000)
    source: str = Field(default="", max_length=60)
    sourceItemId: str = Field(default="", max_length=80)


def _sf_row_to_item(row) -> Dict[str, Any]:
    def _arr(v: Any) -> List[str]:
        try:
            a = json.loads(v or "[]")
            return [str(x) for x in a] if isinstance(a, list) else []
        except Exception:
            return []

    return {
        "id": row["id"],
        "term": row["term"] or "",
        "title": row["title"] or "",
        "ingredients": _arr(row["ingredients"]),
        "steps": _arr(row["steps"]),
        "efficacy": row["efficacy"] or "",
        "suitable": row["suitable"] or "",
        "contraindication": row["contra"] or "",
        "content": row["content"] or "",
        "source": row["source"] or "",
        "sourceItemId": row["source_item_id"] or "",
        "isFeatured": bool(row["is_featured"]),
        "featuredAt": row["featured_at"] or "",
    }


@app.get("/api/shifang/featured", include_in_schema=False)
async def shifang_featured() -> Dict[str, Any]:
    """首页「节气食方」当前精选；无新精选时回落到最近一条曾精选的（首页不清空）。"""
    try:
        with _fh_db() as conn:
            conn.execute(_SF_SQL)
            row = conn.execute(
                "SELECT * FROM featured_shifang WHERE is_featured=1 "
                "ORDER BY featured_at DESC, id DESC LIMIT 1"
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT * FROM featured_shifang WHERE featured_at<>'' AND is_cancelled=0 "
                    "ORDER BY featured_at DESC, id DESC LIMIT 1"
                ).fetchone()
    except Exception as exc:
        print(f"[shifang] 精选读取失败: {exc}")
        return {"ok": False, "error": "精选读取失败"}
    return {"ok": True, "item": _sf_row_to_item(row) if row else None}


@app.get("/api/shifang/list", include_in_schema=False)
async def shifang_list(limit: int = 60) -> Dict[str, Any]:
    """食养堂「节气食方」往期（只读）：全部曾精选的食方，按精选时间倒序。"""
    limit = max(1, min(int(limit or 60), 200))
    try:
        with _fh_db() as conn:
            conn.execute(_SF_SQL)
            rows = conn.execute(
                "SELECT * FROM featured_shifang WHERE featured_at<>'' AND is_cancelled=0 "
                "ORDER BY featured_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    except Exception as exc:
        print(f"[shifang] 往期读取失败: {exc}")
        return {"ok": False, "error": "往期读取失败"}
    return {"ok": True, "items": [_sf_row_to_item(r) for r in rows]}


@app.post("/api/shifang/feature", include_in_schema=False)
async def shifang_feature(
    req: ShifangFeatureRequest,
    x_share_admin_token: str = Header(default=""),
) -> Dict[str, Any]:
    """超管【设为首页食方】——同一时间只保留 1 条精选，旧精选自动转为往期。"""
    _share_require_admin(x_share_admin_token)
    title = _sanitize_medical((req.title or "").strip())[:80]
    term = _sanitize_medical((req.term or "").strip())[:20]
    if not title:
        return {"ok": False, "error": "食方名称不能为空"}
    if not term:
        return {"ok": False, "error": "请选择节气"}

    def _lines(vals: List[str], cap: int) -> List[str]:
        out: List[str] = []
        for v in (vals or [])[:40]:
            s = _sanitize_medical(str(v or "").strip())[:cap]
            if s:
                out.append(s)
        return out

    ingredients = _lines(req.ingredients, 200)
    steps = _lines(req.steps, 400)
    efficacy = _sanitize_medical((req.efficacy or "").strip())[:2000]
    suitable = _sanitize_medical((req.suitable or "").strip())[:2000]
    contra = _sanitize_medical((req.contraindication or "").strip())[:2000]
    content = _sanitize_medical((req.content or "").strip())[:20000]
    source = _sanitize_medical((req.source or "").strip())[:60]
    sid = (req.sourceItemId or "").strip()[:80]
    now = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _fh_db() as conn:
            conn.execute(_SF_SQL)
            conn.execute(
                "UPDATE featured_shifang SET is_featured=0, updated_at=? WHERE is_featured=1", (now,)
            )
            old = None
            if req.id:
                old = conn.execute(
                    "SELECT id FROM featured_shifang WHERE id=?", (int(req.id),)
                ).fetchone()
            if not old and sid:
                old = conn.execute(
                    "SELECT id FROM featured_shifang WHERE source_item_id=? ORDER BY id DESC LIMIT 1",
                    (sid,),
                ).fetchone()
            if old:
                rid = old["id"]
                conn.execute(
                    "UPDATE featured_shifang SET term=?, title=?, ingredients=?, steps=?, efficacy=?, "
                    "suitable=?, contra=?, content=?, source=?, is_featured=1, is_cancelled=0, "
                    "featured_at=?, updated_at=? WHERE id=?",
                    (
                        term, title, json.dumps(ingredients, ensure_ascii=False),
                        json.dumps(steps, ensure_ascii=False), efficacy, suitable, contra, content,
                        source, now, now, rid,
                    ),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO featured_shifang (term, title, ingredients, steps, efficacy, suitable, "
                    "contra, content, source, source_item_id, is_featured, is_cancelled, featured_at, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,1,0,?,?,?)",
                    (
                        term, title, json.dumps(ingredients, ensure_ascii=False),
                        json.dumps(steps, ensure_ascii=False), efficacy, suitable, contra, content,
                        source, sid, now, now, now,
                    ),
                )
                rid = cur.lastrowid
            conn.commit()
            row = conn.execute("SELECT * FROM featured_shifang WHERE id=?", (rid,)).fetchone()
    except Exception as exc:
        print(f"[shifang] 设为精选失败: {exc}")
        return {"ok": False, "error": "设为精选失败"}
    return {"ok": True, "item": _sf_row_to_item(row) if row else None}


@app.post("/api/shifang/unfeature", include_in_schema=False)
async def shifang_unfeature(x_share_admin_token: str = Header(default="")) -> Dict[str, Any]:
    """超管手动取消首页精选——首页回落到上一条曾精选的食方，不清空。"""
    _share_require_admin(x_share_admin_token)
    now = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _fh_db() as conn:
            conn.execute(_SF_SQL)
            conn.execute(
                "UPDATE featured_shifang SET is_featured=0, is_cancelled=1, updated_at=? WHERE is_featured=1",
                (now,),
            )
            conn.commit()
    except Exception as exc:
        print(f"[shifang] 取消精选失败: {exc}")
        return {"ok": False, "error": "取消精选失败"}
    return {"ok": True}


# ========== V831: AI 生成节气食方候选（只进候选池，不自动上首页） ==========
# 超管在食养堂点「AI 生成候选」→ 这里按节气生成若干食方候选 → 前端存入超管「食方」库，
# 由超管挑选后再走 /api/shifang/feature 设为精选。AI 永远不会自动上首页。
_SF_LEAVES = ["补气", "养血", "滋阴", "温阳", "健脾", "润肺", "安神", "祛湿"]  # 食方 › 养生膳食 的细分类

_SF_GEN_SYSTEM = (
    "你是家肴记的节气食方研发顾问，擅长用家常食材设计顺应节气的家庭食方。只输出 JSON，不要任何解释或代码块。\n"
    "红线：不得出现疾病名称；不得出现治疗、治愈、疗效、根治、处方、临床、诊断、疗法、疗程、药用、医用等医疗表述；"
    "不得夸大或绝对化用语；不得推荐药物或暗示可以替代药物。"
)


class ShifangGenerateRequest(BaseModel):
    term: str = Field(default="", max_length=20)
    count: int = Field(default=3, ge=1, le=5)
    hint: str = Field(default="", max_length=60)


@app.post("/api/shifang/generate", include_in_schema=False, dependencies=[Depends(check_ai_quota)])
async def shifang_generate(
    req: ShifangGenerateRequest,
    x_share_admin_token: str = Header(default=""),
) -> Dict[str, Any]:
    """超管【AI 生成候选食方】——按节气生成候选，仅返回给超管挑选，不写入精选位。"""
    _share_require_admin(x_share_admin_token)
    term = (req.term or "").strip()
    if term not in _FH_SOLAR_TERMS:
        return {"ok": False, "error": "请选择节气"}
    count = max(1, min(int(req.count or 3), 5))
    hint = _sanitize_medical((req.hint or "").strip())[:60]

    user_prompt = (
        f"节气：{term}。请生成 {count} 道适合{term}时节的家庭食方候选，每道都要：\n"
        "1. title：食方名称，4-10 个汉字，家常好记（如「补肾养藏汤」）；\n"
        "2. ingredients：食材用量数组，6-12 条，每条写「食材名 + 用量」（如「羊肉 300克」），"
        "只用菜市场常见食材与药食同源食材；\n"
        "3. steps：做法数组，4-6 步，每步一句话；\n"
        "4. efficacy：一句话说明这道食方的饮食调养方向（40 字内，温和表述，不得提疾病名）；\n"
        "5. suitable：适宜人群（40 字内）；\n"
        "6. contraindication：不宜人群或注意事项（40 字内，没有则写「一般人群均可，特殊体质请咨询专业人士」）；\n"
        "7. leaf：从 补气/养血/滋阴/温阳/健脾/润肺/安神/祛湿 中选一个最贴切的。\n"
        + (f"补充要求：{hint}\n" if hint else "")
        + '返回严格 JSON：{"items":[{"title":"","ingredients":[],"steps":[],"efficacy":"","suitable":"","contraindication":"","leaf":""}]}'
    )
    content = await call_qwen(
        [
            {"role": "system", "content": _SF_GEN_SYSTEM},
            {"role": "user", "content": user_prompt},
        ],
        json_mode=True,
        max_tokens=4096,
        task_type="shifang_gen",
        timeout=120.0,
    )
    parsed = extract_json_object(content)
    raw_list = parsed.get("items") if isinstance(parsed, dict) else None
    if not isinstance(raw_list, list) or not raw_list:
        raise HTTPException(status_code=502, detail="AI 返回数据格式异常，缺少 items 字段")

    def _lines(vals: Any, cap: int, n: int) -> List[str]:
        out: List[str] = []
        for v in (vals if isinstance(vals, list) else [])[:n]:
            s = _sanitize_medical(str(v or "").strip())[:cap]
            if s:
                out.append(s)
        return out

    items: List[Dict[str, Any]] = []
    for it in raw_list[:count]:
        if not isinstance(it, dict):
            continue
        title = _sanitize_medical(str(it.get("title") or "").strip())[:40]
        if not title:
            continue
        leaf = _sanitize_medical(str(it.get("leaf") or "").strip())[:10]
        items.append({
            "term": term,
            "title": title,
            "ingredients": _lines(it.get("ingredients"), 120, 20),
            "steps": _lines(it.get("steps"), 300, 12),
            "efficacy": _sanitize_medical(str(it.get("efficacy") or "").strip())[:200],
            "suitable": _sanitize_medical(str(it.get("suitable") or "").strip())[:200],
            "contraindication": _sanitize_medical(str(it.get("contraindication") or "").strip())[:200],
            "leaf": leaf if leaf in _SF_LEAVES else "",
        })
    if not items:
        raise HTTPException(status_code=502, detail="AI 未生成可用食方，请重试")
    return {"ok": True, "term": term, "items": items}


@app.post("/api/food-hall/scan-stale", include_in_schema=False)
async def food_hall_scan_stale() -> Dict[str, Any]:
    """V426: 超管「一键扫描过期内容」——遍历全部已发布文章，标出仍停留在旧节气的篇目。"""
    today = _date_cls.today().strftime("%Y-%m-%d")
    try:
        with _fh_db() as conn:
            rows = conn.execute(
                "SELECT * FROM food_hall_pub_days WHERE title<>'' "
                "AND COALESCE(review_status,'')='confirmed' ORDER BY publish_date DESC",
            ).fetchall()
    except Exception as exc:
        print(f"[foodhall] 过期巡检读取失败: {exc}")
        return {"ok": False, "error": f"巡检读取失败：{exc}"}
    items: List[Dict[str, Any]] = []
    # V453: 把用户「内容纠错」反馈（群众监督）按文章挂到巡检结果上
    fb_map: Dict[str, List[Dict[str, Any]]] = {}
    try:
        for rec in _feedback_read_all():
            if str(rec.get("kind") or "") != "content_correction":
                continue
            aid = str(rec.get("articleId") or "").strip()
            title = str(rec.get("articleTitle") or "").strip()
            if aid:
                fb_map.setdefault(aid, []).append(rec)
            elif title:
                fb_map.setdefault("t:" + title, []).append(rec)
    except Exception:
        pass
    for r in rows:
        art = _fh_row_to_article(r)
        blob = "".join([
            str(art.get("title") or ""), str(art.get("summary") or ""),
            str(art.get("content") or ""),
        ])
        # V427: 以「今天」为基准判断是否过期（历史文章即使当时应季，今天再看也可能已过期）
        hits = _fh_expired_terms(blob, today)
        # V427: 除了过期节气，同时扫描「异常价格」，供前端展示具体违规原因
        bad_prices: List[Dict[str, Any]] = []
        for h in _fh_price_hits(blob):
            base = h.get("base")
            amount = h.get("amount")
            try:
                amount_f = float(amount)
            except (TypeError, ValueError):
                continue
            if base and (amount_f > float(base) * 3 or amount_f < float(base) / 3):
                bad_prices.append(h)
            elif not base:
                bad_prices.append(h)
        issues: List[Dict[str, Any]] = []
        if hits:
            issues.append({"type": "stale_term", "words": hits})
        for h in bad_prices:
            amount_f = float(h.get("amount"))
            amount_out: Any = int(amount_f) if amount_f.is_integer() else round(amount_f, 2)
            issues.append({
                "type": "price", "amount": amount_out,
                "ingredient": h.get("ingredient") or "",
                "base": h.get("base"), "text": h.get("text") or "",
            })
        # V453: 同餐粥/面/汤重复搭配
        for c in _fh_meal_conflict_hits(blob):
            issues.append({"type": "meal_conflict", "meal": c.get("meal", ""),
                           "words": c.get("words") or [], "reason": c.get("reason", "")})
        # V453: 用户纠错反馈（群众监督）
        for rec in (fb_map.get(str(art.get("id") or ""), [])
                    + fb_map.get("t:" + str(art.get("title") or ""), [])):
            issues.append({"type": "user_report",
                           "text": str(rec.get("content") or ""),
                           "ts": str(rec.get("ts") or ""),
                           "familyId": str(rec.get("familyId") or "")})
        if issues:
            items.append({**art, "hits": hits, "issues": issues})
    return {
        "ok": True,
        "today": today,
        "currentTerm": _fh_current_term(today),
        "scanned": len(rows),
        "count": len(items),
        "items": items,
    }


class FoodHallRewriteRequest(BaseModel):
    date: str = ""
    contentType: str = ""
    id: str = ""


@app.post("/api/food-hall/rewrite-article", include_in_schema=False)
async def food_hall_rewrite_article(req: FoodHallRewriteRequest) -> Dict[str, Any]:
    """V454: 过期巡检「AI 重写」——按当前节气重新生成该篇并原地覆盖，生成后仍逐篇合规审核。"""
    ct = req.contentType if req.contentType in _FH_CONTENT_TYPES else "diet_article"
    pub_date = (req.date or "").strip() or _date_cls.today().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    today = _date_cls.today().strftime("%Y-%m-%d")
    term = _fh_current_term(today) or _fh_solar_term(today)
    try:
        drafts, violations, regenerated = await _foodhall_generate_core(today, "", term, {}, ct)
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail or "AI 生成失败")}

    audited: List[Dict[str, Any]] = []
    for d in drafts:
        audit = await _foodhall_audit_core(
            d.get("title", ""), d.get("summary", ""), d.get("content", ""),
            d.get("tips", []), d.get("category", ""), today,
        )
        audited.append({**d, "audit": audit})
    passed = [a for a in audited if (a.get("audit") or {}).get("passed")]
    if not passed:
        reason = ""
        for a in audited:
            reason = (a.get("audit") or {}).get("reason") or reason
        return {"ok": False, "error": "AI 重写未通过合规审核" + (("：" + str(reason)) if reason else "，请稍后重试"),
                "candidates": len(audited)}
    chosen = max(passed, key=lambda a: _fh_pick_score(a, [], 0, ct == "recipe_article"))

    # 保留原行的上线状态；没有状态的老数据按已确认处理
    keep_status = "confirmed"
    try:
        with _fh_db() as conn:
            cur = conn.execute(
                "SELECT review_status FROM food_hall_pub_days WHERE publish_date=? AND content_type=?",
                (pub_date, ct),
            ).fetchone()
            if cur and (cur["review_status"] or "").strip():
                keep_status = (cur["review_status"] or "").strip()
    except Exception:
        pass

    now_iso = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    note = f"AI 重写：{term}；候选{len(audited)}篇、通过{len(passed)}篇" + ("，触发重试" if regenerated else "")
    try:
        with _fh_db() as conn:
            conn.execute(
                """
                UPDATE food_hall_pub_days SET category=?, title=?, summary=?, content=?, tips=?,
                  related='[]', ingredients=?, steps=?, dishes=?, cover_image=?, image_prompt=?,
                  drafts=?, chosen_id=?, auto_published=1, review_status=?, run_note=?, updated_at=?
                WHERE publish_date=? AND content_type=?
                """,
                (chosen.get("category", ""), chosen.get("title", ""), chosen.get("summary", ""),
                 chosen.get("content", ""), json.dumps(chosen.get("tips", []), ensure_ascii=False),
                 json.dumps(chosen.get("ingredients", []), ensure_ascii=False),
                 json.dumps(chosen.get("steps", []), ensure_ascii=False),
                 json.dumps(chosen.get("dishes", []), ensure_ascii=False),
                 chosen.get("coverImage", ""), chosen.get("imagePrompt", ""),
                 json.dumps(audited, ensure_ascii=False), chosen.get("id", ""),
                 keep_status, note, now_iso, pub_date, ct),
            )
    except Exception as exc:
        return {"ok": False, "error": f"重写入库失败：{exc}"}

    if violations:
        note += f"；禁词提示{len(violations)}处"
    return {"ok": True, "date": pub_date, "contentType": ct, "solarTerm": term,
            "title": chosen.get("title", ""), "audited": len(audited),
            "passed": len(passed), "note": note}


class FoodHallReviewRequest(BaseModel):
    date: str
    action: str = ""  # confirm 确认保留 | withdraw 撤回换篇
    contentType: str = ""  # V402: 留空=该日期两轨都处理


@app.post("/api/food-hall/review", include_in_schema=False)
async def food_hall_review(req: FoodHallReviewRequest) -> Dict[str, Any]:
    """V143: 超管次日复核 AI 预选篇——confirm 确认保留 / withdraw 撤回（首页立即不再展示）。

    V402: 可按 contentType 只处理单轨；留空保持旧行为（处理该日期全部轨道）。
    鉴权沿用前端超管口令门（与全站管理操作同一信任模型），每次操作写 food_hall_runs 审计。
    """
    pub_date = (req.date or "").strip()
    action = (req.action or "").strip()
    ct = (req.contentType or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    if action not in ("confirm", "withdraw"):
        raise HTTPException(status_code=400, detail="action 仅支持 confirm/withdraw")
    if ct and ct not in _FH_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="contentType 仅支持 diet_article/recipe_article")
    new_status = "confirmed" if action == "confirm" else "withdrawn"
    now_iso = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    sql = ("UPDATE food_hall_pub_days SET review_status=?, updated_at=? "
           "WHERE publish_date=? AND title<>''")
    params: List[Any] = [new_status, now_iso, pub_date]
    if ct:
        sql += " AND content_type=?"
        params.append(ct)
    try:
        with _fh_db() as conn:
            cur = conn.execute(sql, tuple(params))
            if cur.rowcount == 0:
                return {"ok": False, "error": "该日期没有可复核的自动发布内容"}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"复核操作失败: {exc}")
    _fh_record_run(pub_date, f"review_{new_status}", f"超管执行 {action}（{ct or '全部'}）", [])
    return {"ok": True, "date": pub_date, "contentType": ct or "all", "reviewStatus": new_status}


@app.get("/api/food-hall/pending-list", include_in_schema=False)
async def food_hall_pending_list() -> Dict[str, Any]:
    """V145: 超管审稿——返回所有 review_status='pending' 的自动备稿（含今天与明天）。

    供超管管理页"AI 待审" tab 展示。无鉴权（沿用前端超管口令门信任模型）。
    V402: 每行自带 contentType，双轨待审分别展示。
    """
    try:
        with _fh_db() as conn:
            rows = conn.execute(
                "SELECT * FROM food_hall_pub_days WHERE title<>'' "
                "AND COALESCE(review_status,'')='pending' "
                "ORDER BY publish_date DESC, content_type",
            ).fetchall()
    except Exception as exc:
        print(f"[foodhall] 待审列表读取失败: {exc}")
        return {"ok": False, "error": "待审列表读取失败"}
    return {"ok": True, "articles": [_fh_row_to_article(r) for r in rows]}


@app.get("/api/food-hall/candidates", include_in_schema=False)
async def food_hall_candidates(date: str = "") -> Dict[str, Any]:
    """V402: 超管「双轨审核」页数据源——某日每轨的 3 篇 AI 候选 + 当前已选篇。

    date 缺省=今天；当天没有备稿时回落到最近有备稿的日期（先往前找，再往后找）。
    """
    date = (date or "").strip() or _date_cls.today().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return {"ok": False, "error": "日期格式应为 YYYY-MM-DD"}
    try:
        with _fh_db() as conn:
            row = conn.execute(
                "SELECT 1 FROM food_hall_pub_days WHERE publish_date=? LIMIT 1", (date,)
            ).fetchone()
            if not row:
                # 当天还没有备稿时不回看历史（避免超管误选往期），只向后找已提前生成的日期
                near = conn.execute(
                    "SELECT publish_date FROM food_hall_pub_days WHERE publish_date>=? "
                    "ORDER BY publish_date ASC LIMIT 1", (date,)
                ).fetchone()
                if near:
                    date = near["publish_date"]
    except Exception as exc:
        print(f"[foodhall] 候选日期定位失败: {exc}")
        return {"ok": False, "error": "候选读取失败"}

    out: Dict[str, Any] = {"ok": True, "date": date, "tracks": {}}
    for ct in _FH_CONTENT_TYPES:
        row = _fh_get_track_row(date, ct)
        items: List[Dict[str, Any]] = []
        if row:
            for d in _fh_row_drafts(row):
                items.append({
                    "id": d.get("id", ""),
                    "contentType": ct,
                    "category": d.get("category", ""),
                    "title": d.get("title", ""),
                    "summary": d.get("summary", ""),
                    "content": d.get("content", ""),
                    "tips": d.get("tips", []),
                    "ingredients": d.get("ingredients", []),
                    "steps": d.get("steps", []),
                    "dishes": d.get("dishes", []),
                    "coverImage": d.get("coverImage", ""),
                    "imagePrompt": d.get("imagePrompt", ""),
                    "passed": bool((d.get("audit") or {}).get("passed")),
                })
        out["tracks"][ct] = {
            "date": date,
            "reviewStatus": (row["review_status"] if row else ""),
            "selectedId": (row["chosen_id"] if row else ""),
            "chosen": (_fh_row_to_article(row) if row and row["title"] else None),
            "articles": items,
        }
    out["ready"] = all(
        (out["tracks"][ct]["reviewStatus"] or "") == "confirmed" for ct in _FH_CONTENT_TYPES
    )
    return out


class FoodHallSelectRequest(BaseModel):
    date: str
    contentType: str
    articleId: str = ""
    candidate: Optional[Dict[str, Any]] = None  # 可选：直接提交候选对象（兼容前端本地草稿）


@app.post("/api/food-hall/select", include_in_schema=False)
async def food_hall_select(req: FoodHallSelectRequest) -> Dict[str, Any]:
    """V402: 超管把某轨某篇候选设为「今日精选」（每轨每天仅 1 篇，天然由主键保证）。

    优先按 articleId 从该日该轨 drafts 里取；找不到时允许前端传 candidate 完整对象。
    选中即 review_status='confirmed'，首页该轨立即生效；另一轨不受影响。
    """
    pub_date = (req.date or "").strip()
    ct = (req.contentType or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    if ct not in _FH_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="contentType 仅支持 diet_article/recipe_article")
    now_iso = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")

    row = _fh_get_track_row(pub_date, ct)
    chosen: Optional[Dict[str, Any]] = None
    if row and req.articleId:
        for d in _fh_row_drafts(row):
            if d.get("id") == req.articleId:
                chosen = d
                break
    if not chosen and isinstance(req.candidate, dict) and (req.candidate.get("title") or "").strip():
        chosen = req.candidate
    if not chosen:
        raise HTTPException(status_code=404, detail="未找到该候选文章，请刷新后重试")

    title = str(chosen.get("title") or "").strip()
    summary = str(chosen.get("summary") or "").strip()
    content = str(chosen.get("content") or "").strip()
    # 选中前再走一次合规审核，避免绕过审核直接上首页
    audit = await _foodhall_audit_core(
        title, summary, content, chosen.get("tips") or [],
        str(chosen.get("category") or ""), pub_date,
    )
    if not audit.get("passed"):
        reason = "；".join(i.get("message", "") for i in audit.get("issues", []) if i.get("level") == "error")
        return {"ok": False, "error": reason or "该篇未通过合规审核，不能设为今日精选",
                "reason": reason or "该篇未通过合规审核，不能设为今日精选",
                "validationFailed": bool(audit.get("validationFailed")),
                "validation": audit.get("validation") or {}}

    is_recipe = ct == "recipe_article"
    image_prompt = str(chosen.get("imagePrompt") or "").strip()
    cover_image = str(chosen.get("coverImage") or "").strip()
    if is_recipe and not cover_image:
        cover_image = _fh_cover_image(image_prompt or summary or title)
    # 保留候选池，方便超管改选另一篇（选中只是把 chosen_id 指向其中一篇）
    chosen = dict(chosen)
    chosen["coverImage"] = cover_image
    chosen["imagePrompt"] = image_prompt
    drafts_json = row["drafts"] if row and row["drafts"] and row["drafts"] != "[]" \
        else json.dumps([chosen], ensure_ascii=False)

    try:
        with _fh_db() as conn:
            conn.execute(
                """
                INSERT INTO food_hall_pub_days
                  (publish_date, content_type, category, title, summary, content, tips, related,
                   ingredients, steps, dishes, cover_image, image_prompt, drafts, chosen_id,
                   auto_published, review_status, run_note, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,'confirmed',?,?,?)
                ON CONFLICT(publish_date, content_type) DO UPDATE SET
                  category=excluded.category, title=excluded.title, summary=excluded.summary,
                  content=excluded.content, tips=excluded.tips, ingredients=excluded.ingredients,
                  steps=excluded.steps, dishes=excluded.dishes, cover_image=excluded.cover_image,
                  image_prompt=excluded.image_prompt, chosen_id=excluded.chosen_id,
                  review_status='confirmed', run_note=excluded.run_note, updated_at=excluded.updated_at
                """,
                (pub_date, ct, chosen.get("category", ""), title, summary, content,
                 json.dumps(chosen.get("tips") or [], ensure_ascii=False), "[]",
                 json.dumps(chosen.get("ingredients") or [], ensure_ascii=False),
                 json.dumps(chosen.get("steps") or [], ensure_ascii=False),
                 json.dumps(chosen.get("dishes") or [], ensure_ascii=False),
                 cover_image, image_prompt, drafts_json,
                 chosen.get("id", ""), "超管设为今日精选", now_iso, now_iso),
            )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"设为今日精选失败: {exc}")

    _fh_record_run(pub_date, "selected", f"超管把《{title}》设为{ct}今日精选", [])
    art = _fh_get_track_row(pub_date, ct)
    return {"ok": True, "date": pub_date, "contentType": ct,
            "article": _fh_row_to_article(art) if art else None}



class FoodHallAutoConfirmRequest(BaseModel):
    date: str = ""              # 缺省=今天
    contentType: str = ""       # V404: 指定轨道（缺省=diet_article，06:30 晨读）


@app.post("/api/food-hall/auto-confirm", include_in_schema=False)
async def food_hall_auto_confirm(
    req: FoodHallAutoConfirmRequest,
    x_internal_token: str = Header(default=""),
) -> Dict[str, Any]:
    """V145: 保底自动确认——systemd timer 调用。

    V404: 按轨道独立确认——06:30 只确认饮食文章（diet_article），16:30 只确认食谱（recipe_article），
    两轨互不干扰；不传 contentType 时默认 diet_article（兼容旧定时脚本）。
    幂等：已是 confirmed/withdrawn 的不动。
    """
    if not x_internal_token or not _secrets.compare_digest(x_internal_token, _internal_token()):
        raise HTTPException(status_code=403, detail="禁止访问：内部令牌无效")
    ct = (req.contentType or "diet_article").strip()
    if ct not in _FH_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="contentType 仅支持 diet_article/recipe_article")
    pub_date = (req.date or "").strip()
    if not pub_date:
        pub_date = _date_cls.today().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    now_iso = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _fh_db() as conn:
            cur = conn.execute(
                "UPDATE food_hall_pub_days SET review_status='confirmed', updated_at=? "
                "WHERE publish_date=? AND content_type=? AND title<>'' "
                "AND COALESCE(review_status,'')='pending'",
                (now_iso, pub_date, ct),
            )
            affected = cur.rowcount
    except Exception as exc:
        _fh_record_run(pub_date, "error", f"保底确认失败: {exc}", [])
        raise HTTPException(status_code=500, detail=f"保底确认失败: {exc}")
    label = "食谱" if ct == "recipe_article" else "饮食"
    note = f"{label}保底自动确认 {affected} 篇" if affected else f"{label}无可确认记录"
    _fh_record_run(pub_date, "auto_confirmed", note, [])
    return {"ok": True, "date": pub_date, "contentType": ct, "confirmed": affected}


class FoodHallPublishDueRequest(BaseModel):
    contentType: str = ""   # diet_article / recipe_article（必填）
    date: str = ""          # 缺省=今天


@app.post("/api/food-hall/publish-due", include_in_schema=False)
async def food_hall_publish_due(
    req: FoodHallPublishDueRequest,
    x_internal_token: str = Header(default=""),
) -> Dict[str, Any]:
    """V404: 早晚双峰到点发布——06:30 饮食 / 16:30 食谱，两轨各自独立、互不干扰。

    已确认则跳过；有候选池则择优确认；没有候选项时现场 AI 生成 3 篇再择优（AI 自动兜底发布）。
    """
    if not x_internal_token or not _secrets.compare_digest(x_internal_token, _internal_token()):
        raise HTTPException(status_code=403, detail="禁止访问：内部令牌无效")
    ct = (req.contentType or "").strip()
    if ct not in _FH_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="contentType 仅支持 diet_article/recipe_article")
    pub_date = (req.date or "").strip() or _date_cls.today().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    return await _fh_publish_due_track(pub_date, ct)


def _foodhall_plan_context() -> str:
    """V143: 给 /api/plan 注入食养堂上下文——
    近 7 天已选主题（避免重复）+ 近 3 天未选用但审核通过的候选标题（3/7 天规划可参考）。
    审核不通过的内容永不进入规划上下文。无数据返回空串。"""
    try:
        today = _date_cls.today()
        d7 = (today - _td_cls(days=6)).strftime("%Y-%m-%d")
        d3 = (today - _td_cls(days=2)).strftime("%Y-%m-%d")
        today_s = today.strftime("%Y-%m-%d")
        with _fh_db() as conn:
            rows = conn.execute(
                "SELECT publish_date, title, category, drafts, chosen_id FROM food_hall_pub_days "
                "WHERE title<>'' AND publish_date BETWEEN ? AND ? ORDER BY publish_date",
                (d7, today_s),
            ).fetchall()
    except Exception:
        return ""
    if not rows:
        return ""
    selected = [f"{r['publish_date'][5:]} {r['category']}《{r['title']}》" for r in rows]
    pool: List[str] = []
    for r in rows:
        if r["publish_date"] < d3:
            continue
        try:
            drafts = json.loads(r["drafts"] or "[]")
        except json.JSONDecodeError:
            continue
        for d in drafts:
            if not isinstance(d, dict) or d.get("id") == r["chosen_id"]:
                continue
            if not (d.get("audit") or {}).get("passed"):
                continue  # 审核不通过篇不喂规划
            t = (d.get("title") or "").strip()
            if t:
                pool.append(f"{d.get('category') or '食养'}《{t}》")
    lines: List[str] = []
    if selected:
        lines.append("【本周食养堂已选主题】" + "、".join(selected)
                     + "——规划菜谱时请避免重复这些主题与主打食材。")
    if pool:
        seen, uniq = set(), []
        for p in pool:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        lines.append("【食养堂未用候选主题】" + "、".join(uniq[:8])
                     + "——这些是近 3 天已生成但未选用的合规选题，3 天/7 天食谱规划可优先参考。")
    return "\n".join(lines)


# ========== V710s: 超管文库扫描件上传 ==========

class LibOcrRequest(BaseModel):
    image_data_url: str  # data URL (base64)


@app.post("/api/admin/ocr-image", include_in_schema=False)
async def admin_ocr_image(req: LibOcrRequest) -> JSONResponse:
    """V710s: 扫描件图片 → 纯文本 OCR。用豆包视觉模型提取全部文字。"""
    if not req.image_data_url or not req.image_data_url.startswith("data:image"):
        return JSONResponse({"ok": False, "error": "图片格式不对"}, status_code=400)
    try:
        content_parts = [
            {"type": "image_url", "image_url": {"url": req.image_data_url}},
            {"type": "text", "text": "请提取这张图片中的全部文字内容，保持原有段落结构。如果是手写/扫描文档，逐字抄录。只输出识别到的文字，不要添加任何解释。"},
        ]
        msgs = [{"role": "user", "content": content_parts}]
        text, _prov = await route_vision(msgs, max_tokens=4096, task_type="lib_scan_ocr")
        text = text.strip()
        if not text or len(text) < 5:
            return JSONResponse({"ok": False, "error": "没认出文字来，请换一张清晰的图"})
        return JSONResponse({"ok": True, "text": text})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"OCR 失败：{str(exc)[:100]}"}, status_code=502)


class LibClassifyRequest(BaseModel):
    text: str


# V710u: AI 返回 JSON 时偶尔在字符串值里嵌未转义双引号——宽松兜底
def _fix_bad_json(s: str) -> dict:
    """把 JSON 字符串值内部的裸双引号替换为中文引号「」，然后 parse。"""
    import json as _json
    out = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == '"':
            j = i + 1
            while j < n:
                if s[j] == '\\' and j + 1 < n:
                    j += 2; continue
                if s[j] == '"':
                    break
                j += 1
            if j < n:
                val = s[i+1:j].replace('"', '「」')
                out.append('"'); out.append(val); out.append('"')
                i = j + 1; continue
        out.append(s[i]); i += 1
    return _json.loads(''.join(out))


@app.post("/api/admin/classify-article", include_in_schema=False)
async def admin_classify_article(req: LibClassifyRequest) -> JSONResponse:
    """V710s: 给一段文字，AI 推荐文库分类 + 标题 + 标签 + 是否需要改写。"""
    text = (req.text or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "没有文字可以分类"}, status_code=400)
    # 截断，避免超长
    if len(text) > 6000:
        text = text[:6000] + "\n...(已截断)"
    system = (
        "你是家肴记 AI 膳食知识库的资深编辑。你的任务是给一段原始文字（可能是扫描件/OCR识别出来的）分类。\n"
        "分类名必须严格从以下列表里选（前端所有细分类已压缩为≤3字，务必用短名）：\n\n"
        "【顶级分类】（只能选一个）：食材、食谱、食方、烹饪、食文\n\n"
        "【食方 子分类及细分类（短名）】（膳食调理类文章必选食方）：\n"
        "  特殊人群 → 孕妇/婴儿/青少年/健身/职场/老年\n"
        "  脏腑调养 → 脾胃调/润肺调/失眠调/养心调/疏肝调/补肾调/止咳调/解表调/温疫/传染\n"
        "  长期养护 → 糖友/降压/降脂/痛风/肾病/肝病\n"
        "  女性调养 → 养气血/备孕调/孕期调/产后调/哺乳期/更年调\n"
        "  儿童食养 → 厌食/疳积/咳嗽/腹泻/过敏/发育慢\n"
        "  养生膳食 → 补气/养血/滋阴/温阳/健脾/润肺/安神/祛湿\n"
        "  膳食制品 → 膏方/药茶饮/养生粥/养生酒/养生糕/滋补丸\n"
        "  外调养护 → 术后调养/伤口养护/骨科/肛肠\n"
        "  五官养护 → 护眼/润喉/健鼻/聪耳/口腔\n"
        "  免疫养护 → 术前/术后/疗期/康复/免疫/对症调养\n"
        "  食育 → 儿童/餐桌礼/节气\n\n"
        "【食谱 子分类】：家宴/主面食/中式菜/小吃/一人食/西点/汤羹粥/海外风/季节食\n"
        "【食材 子分类】：主粮/蔬菜/水果/肉蛋奶/水产/调料/干货/饮料/中草药\n"
        "【烹饪 子分类】：烹饪技巧/食品安全\n"
        "【食文 子分类】：名家食话/地域风味/街头小吃/时令食俗/茶酒食事/食事随笔/汉字食事/食事诗话\n\n"
        "输出严格的 JSON：{\"topCategory\":\"...\",\"subCategory\":\"...\",\"subCategory2\":\"（可选，短名）\",\"title\":\"...\",\"summary\":\"...\",\"tags\":[\"...\"],\"needsRewrite\":true/false,\"rewriteReason\":\"...\"}\n"
        "- topCategory 和 subCategory 必须从上面列表里选\n"
        "- subCategory2 可选，必须是子分类下列出的短名\n"
        "- title: 给文章起个吸引人但准确的标题（20字以内）\n"
        "- summary: 100字以内的摘要\n"
        "- tags: 3-5个关键词\n"
        "- needsRewrite: 如果原文太散/太旧/排版乱 → true；原文通顺有条理 → false\n"
        "- rewriteReason: 简要说明为什么需要/不需要改写"
    )
    user_prompt = f"以下是原始文字内容：\n\n---\n{text}\n---\n\n请按要求输出分类结果 JSON。"
    try:
        raw = await call_qwen([
            {"role": "system", "content": system},
            {"role": "user", "content": user_prompt},
        ], json_mode=True, max_tokens=1024, task_type="lib_classify")
        # 从返回里抠 JSON
        import json as _json
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?", "", raw).strip()
            raw = re.sub(r"```$", "", raw).strip()
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            raise ValueError("AI 返回无 JSON 对象")
        raw_json = m.group()
        try:
            data = _json.loads(raw_json)
        except _json.JSONDecodeError:
            # V710u-fix8b: AI 偶尔在值里嵌未转义双引号，用宽松解析兜底
            try:
                data = _fix_bad_json(raw_json)
            except Exception:
                # 最终兜底：只提取已知 key
                data = {}
                for key in ["topCategory", "subCategory", "subCategory2", "title", "summary", "tags", "needsRewrite", "rewriteReason"]:
                    kv = re.search(rf'"{key}"\s*:\s*"?([^",\}}]+)"?', raw_json)
                    if kv:
                        data[key] = kv.group(1).strip()
                if not data.get("topCategory"):
                    data["topCategory"] = "食方"  # 兜底
        return JSONResponse({"ok": True, "result": data})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"AI 分类失败：{str(exc)[:120]}"}, status_code=502)


class LibRewriteRequest(BaseModel):
    text: str
    style: str = "modern"  # modern=现代语体保留原意, condensed=精简浓缩, expanded=展开详述


@app.post("/api/admin/rewrite-article", include_in_schema=False)
async def admin_rewrite_article(req: LibRewriteRequest) -> JSONResponse:
    """V710s: AI 改写原始文字为现代通顺语体。"""
    text = (req.text or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "没有文字可以改写"}, status_code=400)
    if len(text) > 6000:
        text = text[:6000] + "\n...(已截断)"
    style_instr = {
        "modern": "把原文改写成现代通顺的中文，保留全部核心信息和原意，但去除OCR错误、重复、不通顺的地方。段落分明，适合现代人阅读。",
        "condensed": "把原文精简浓缩，保留核心要点，去除冗余，篇幅缩短到原来的 60% 左右。输出条理清晰的条目或短文。",
        "expanded": "基于原文的核心观点，适当展开补充相关解释和实例，让内容更丰富易读。但不要编造原文完全没有的信息。",
    }.get(req.style, "把原文改写成现代通顺的中文，保留原意。")
    try:
        result = await call_qwen([
            {"role": "system", "content": f"你是家肴记知识库的资深编辑。{style_instr}\n\n直接输出改写后的正文，不要加前言/后语/标题（标题单独处理）。"},
            {"role": "user", "content": f"原文如下：\n\n---\n{text}\n---\n\n请输出改写后的内容。"},
        ], max_tokens=3000, task_type="lib_rewrite")
        return JSONResponse({"ok": True, "text": result.strip()})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"AI 改写失败：{str(exc)[:120]}"}, status_code=502)


# --- V710u: 扫描件专用：文件直读 + OCR 纠错 + 膳食调理结构化 ---
@app.post("/api/admin/parse-file", include_in_schema=False)
async def admin_parse_file(file: UploadFile = File(...)) -> JSONResponse:
    """V710u-fix4: 直接上传 Word/Markdown/TXT 文件 → 提取标题+正文，跳过 OCR。"""
    fname = (file.filename or "").lower()
    suffix = fname.rsplit(".", 1)[-1] if "." in fname else ""
    raw = await file.read()
    title = (file.filename or "未命名").rsplit(".", 1)[0] if file.filename else "未命名"
    content = ""
    try:
        if suffix in ("md", "markdown", "txt"):
            content = raw.decode("utf-8", errors="ignore")
            # .md 首行 # 作为标题，同时从正文里移除
            lines = content.split("\n")
            _body_lines = []
            _title_found = False
            for ln in lines:
                if not _title_found:
                    s = ln.strip()
                    if s.startswith("#"):
                        _title_found = True
                        title = s.lstrip("#").strip() or title
                        continue  # 跳过标题行
                    if s: break  # 第一行非注释非空 → 正文保留全部
                _body_lines.append(ln)
            content = "\n".join(_body_lines).strip()
        elif suffix == "docx":
            try:
                from docx import Document
            except ImportError:
                return JSONResponse({"ok": False, "error": "服务器未安装 python-docx"}, status_code=501)
            import io
            doc = Document(io.BytesIO(raw))
            paras = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
            if paras:
                title = paras[0][:60] or title
                content = "\n\n".join(paras[1:] if len(paras) > 1 else paras)
            else:
                content = ""
        elif suffix == "pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                try:
                    from PyPDF2 import PdfReader
                except ImportError:
                    return JSONResponse({"ok": False, "error": "服务器未安装 pypdf"}, status_code=501)
            import io
            reader = PdfReader(io.BytesIO(raw))
            _pdf_pages = len(reader.pages)
            pages_text = []
            for page in reader.pages:
                try:
                    pages_text.append(page.extract_text() or "")
                except Exception:
                    pages_text.append("")
            content = "\n\n".join(pages_text).strip()
            # V710u-fix17: 日志打印 PDF 解析结果（方便诊断扫描版/文本版）
            print(f"[parse-file] PDF {file.filename}: pages={_pdf_pages}, extracted_chars={len(content)}, first100={content[:100]!r}", flush=True)
            if len(content) < 20:
                # 扫描版 PDF（图片型），走 pypdf 提取不到文字 → 提示用户用图片 OCR 或 OCRmyPDF
                return JSONResponse({
                    "ok": False,
                    "error": f"PDF 是扫描版（图片型），pypdf 提取不到文字。请把 PDF 转成图片后上传（支持 OCR 识别），或使用文本型 PDF。",
                    "filename": file.filename,
                    "pdf_pages": _pdf_pages,
                    "is_scanned": True,
                }, status_code=200)
            # 尝试从第一页前两行找标题
            first_page_text = (pages_text[0] if pages_text else "").split("\n")
            for ln in first_page_text[:5]:
                s = ln.strip()
                if s and 2 <= len(s) <= 60:
                    title = s
                    break
        else:
            return JSONResponse({"ok": False, "error": f"不支持的文件类型: .{suffix}"}, status_code=400)
        return JSONResponse({"ok": True, "title": title, "content": content, "filename": file.filename})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"文件解析失败：{str(exc)[:120]}"}, status_code=500)


class LibCopyEditRequest(BaseModel):
    text: str


@app.post("/api/admin/copyedit", include_in_schema=False)
async def admin_copyedit(req: LibCopyEditRequest) -> JSONResponse:
    """V710u: 中医食养 OCR 文本复制纠错——修正错别字/标点/剂量/药名。"""
    text = (req.text or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "没有文字"}, status_code=400)
    if len(text) > 8000:
        text = text[:8000] + "\n...(已截断)"
    system = (
        "你是一位经验丰富的中医古籍编辑。请帮我纠正以下中医食养文本中的 OCR 识别错别字，"
        "修正标点和段落，不要改变原意。\n"
        "特别注意：\n"
        "1. 务必对照上下文核对剂量（克数）是否正确\n"
        "2. 核对药名：人参/党参/沙参、黄芪/黄连/黄芩、白术/白芍/苍术 等等容易混淆\n"
        "3. 核对通假字和异体字：如'伤寒'≠'寒伤'、'桂枝汤'≠'桂支汤'\n"
        "4. OCR 常见错误：己/已/巳、戊/戌、日/目/白\n"
        "5. 保持原有段落结构，不要重写，只做纠错\n"
        "直接输出纠错后的正文，不要加前言/后语/解释。"
    )
    try:
        result = await call_qwen([
            {"role": "system", "content": system},
            {"role": "user", "content": f"以下是 OCR 识别的原文：\n\n---\n{text}\n---\n\n请输出纠错后的正文。"},
        ], max_tokens=4000, task_type="lib_copyedit")
        corrected = result.strip()
        # V710u-fix7: 用 difflib 计算修改点，返回 diff 列表给前端做高亮
        import difflib as _difflib
        changes = []
        sm = _difflib.SequenceMatcher(None, text, corrected)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == 'equal':
                continue
            old_snip = text[max(0,i1-10):min(len(text),i2+10)]
            new_snip = corrected[max(0,j1-10):min(len(corrected),j2+10)]
            changes.append({
                "tag": tag,  # replace / delete / insert
                "old": text[i1:i2],
                "new": corrected[j1:j2],
                "old_context": old_snip,
                "new_context": new_snip,
                "old_pos": i1,
            })
        return JSONResponse({
            "ok": True,
            "text": corrected,
            "original": text,
            "diff": changes,
            "change_count": len(changes),
        })
    except Exception as exc:
        # V710u-fix15: AI 限流/失败时降级返回原文（HTTP 200 + degraded=True）
        return JSONResponse({
            "ok": True,
            "text": text,
            "original": text,
            "diff": [],
            "change_count": 0,
            "degraded": True,
            "warning": f"AI 暂时繁忙（{str(exc)[:60]}），已保留原文。可稍后重试或直接精简。",
        })


class RecipeAiEditRequest(BaseModel):
    title: str
    content: str


@app.post("/api/recipe-ai-edit", dependencies=[Depends(check_ai_quota)])
async def recipe_ai_edit(req: RecipeAiEditRequest) -> JSONResponse:
    """V830f: 食谱详情 AI 编辑——纠正文字/排版，并补充功效与最佳食用时机。"""
    title = (req.title or "").strip()
    content = (req.content or "").strip()
    if not content:
        return JSONResponse({"ok": False, "error": "详细内容为空"}, status_code=400)
    if len(content) > 8000:
        content = content[:8000] + "\n...(已截断)"
    system = (
        "你是一位专业的食谱编辑兼营养师。请对用户提供的食谱内容做如下处理：\n"
        "1. 纠正错别字、标点错误、语句不通顺之处\n"
        "2. 优化排版：分段清晰；食材用量统一为“食材名：用量”格式；做法步骤用数字编号\n"
        "3. 完整保留原文的实质信息，不得删减任何食材或步骤\n"
        "4. 在文末补充两个段落（原文已有则优化改写）：\n"
        "   【功效】这道菜的主要营养功效与适宜人群\n"
        "   【何时食最好】最佳食用时节/时段与搭配建议\n"
        "输出要求：\n"
        "- 直接输出处理后的完整正文，不要加任何前言、后语或解释\n"
        "- 段落之间用空行分隔\n"
        "- 小标题用【】包裹，例如【食材用量】【做法步骤】【功效】【何时食最好】\n"
        "- 严禁在正文开头重复输出食谱标题，标题已单独填写，正文直接从第一个小标题或第一段内容开始"
    )
    try:
        result = await call_qwen([
            {"role": "system", "content": system},
            {"role": "user", "content": f"食谱标题（仅供你理解，不要输出到正文里）：{title}\n\n原文内容：\n\n---\n{content}\n---\n\n请输出处理后的完整正文（不要包含标题）。"},
        ], max_tokens=4000, task_type="recipe_ai_edit")
        edited = (result or "").strip()
        if not edited:
            return JSONResponse({
                "ok": True, "text": content, "degraded": True,
                "warning": "AI 未返回内容，已保留原文。",
            })
        # V830f1: 兜底——若 AI 仍在开头重复了标题，剥掉首行
        if title:
            _lines = edited.split("\n")
            while _lines and not _lines[0].strip():
                _lines.pop(0)
            if _lines and _lines[0].strip().strip("【】#* ").strip() == title.strip():
                _lines.pop(0)
                while _lines and not _lines[0].strip():
                    _lines.pop(0)
                edited = "\n".join(_lines).strip()
        return JSONResponse({"ok": True, "text": edited, "degraded": False})
    except Exception as exc:
        # AI 限流/失败时降级返回原文（HTTP 200 + degraded=True），前端提示可重试
        return JSONResponse({
            "ok": True,
            "text": content,
            "degraded": True,
            "warning": f"AI 暂时繁忙（{str(exc)[:60]}），已保留原文。可稍后重试。",
        })


class LibParseDietRequest(BaseModel):
    text: str


@app.post("/api/admin/parse-diet", include_in_schema=False)
async def admin_parse_diet(req: LibParseDietRequest) -> JSONResponse:
    """V710u: 膳食调理专用 AI 解析——返回结构化 JSON（健康主题/概述/饮食原则/食方卡片/多维标签）。"""
    text = (req.text or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "没有文字"}, status_code=400)
    if len(text) > 8000:
        text = text[:8000] + "\n...(已截断)"
    system = (
        "你是一个中医食养数据专家。请阅读一段关于膳食调理的文本，提取并结构化以下信息：\n"
        "1. disease（疾病名称，一句话，如：乙脑、流脑、小儿夏季热）\n"
        "2. overview（疾病概述/病因病机，100-200字大白话）\n"
        "3. principles（饮食原则，200-300字大白话改写，不要照搬原文）\n"
        "4. tips（疾病饮食禁忌或特别提示，50-150字）\n"
        "5. recipes（食养选方数组，每个选方拆成独立条目）：\n"
        "   每个 recipe 包含：\n"
        "   - name（食方名称，如：石膏粥）\n"
        "   - ingredients（食材用量，如：生石膏50g、粳米60g）\n"
        "   - method（制作方法，2-4步大白话）\n"
        "   - symptoms（适用症状，如：高热、口渴、烦躁、头痛）\n"
        "6. category（建议分类，JSON 格式：{\"top\":\"食方\",\"sub\":\"脏腑调养\",\"sub2\":\"温病时疫\"}）\n"
        "7. tags（多维标签）：\n"
        "   - disease：病名标签数组，如 [\"乙脑\",\"流行性乙型脑炎\"]\n"
        "   - symptom：症状标签数组（疾病典型症状 + 各食方适用症状 合并去重）\n"
        "   - principle：饮食原则标签数组，如 [\"流质饮食\",\"清淡素食\",\"半流质\"]\n\n"
        "要求：\n"
        "- 务必用大白话改写，不要照搬原文的文言文或晦涩表述\n"
        "- recipes 尽量完整提取，每个独立食方一条\n"
        "- 标签要具体、常用、方便搜索\n"
        "- 输出严格的 JSON，不要 markdown\n"
        "- 重要：JSON 字符串值内部不要使用英文双引号\"，如需引用请用中文引号「」"
    )
    try:
        raw = await call_qwen([
            {"role": "system", "content": system},
            {"role": "user", "content": f"以下是膳食调理原文：\n\n---\n{text}\n---\n\n请输出结构化 JSON。"},
        ], json_mode=True, max_tokens=6000, task_type="lib_parse_diet")
        import json as _json
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?", "", raw).strip()
            raw = re.sub(r"```$", "", raw).strip()
        # 提取最大 {} 块（避免尾部有多余文本）
        m = re.search(r"\{[\s\S]*\}", raw)
        json_str = m.group() if m else raw

        # V710u-fix: 修复 AI 常见问题——字符串值内未转义的英文双引号
        # 策略：逐字符扫描，在 JSON 字符串值内部遇到未转义的 " 时替换为中文引号
        def _fix_json_quotes(s: str) -> str:
            out = []
            i = 0
            in_str = False
            while i < len(s):
                ch = s[i]
                if ch == '"' and (i == 0 or s[i - 1] != '\\'):
                    if not in_str:
                        # 字符串开始
                        in_str = True
                        out.append(ch)
                    else:
                        # 可能是字符串结束，也可能是值内未转义的引号
                        # 看下一个非空白字符是不是 : , } ]
                        j = i + 1
                        while j < len(s) and s[j] in ' \t\r\n':
                            j += 1
                        if j < len(s) and s[j] in ':,}]':
                            in_str = False
                            out.append(ch)
                        else:
                            # 值内引号，转义
                            out.append('\\"')
                else:
                    out.append(ch)
                i += 1
            return ''.join(out)

        try:
            data = _json.loads(json_str)
        except Exception:
            # 尝试修复一次
            fixed = _fix_json_quotes(json_str)
            data = _json.loads(fixed)
        return JSONResponse({"ok": True, "result": data})
    except Exception as exc:
        import logging as _logging
        _logging.getLogger("jiayaoji.parse_diet").error("parse_diet 异常: %s | raw[:500]=%s", exc, locals().get("raw", "")[:500])
        return JSONResponse({"ok": False, "error": f"解析失败：{str(exc)[:120]}"}, status_code=502)


# --- V710s: 扫描件文章存储 ---
def _fh_scan_db():
    import sqlite3
    conn = sqlite3.connect(_FH_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS food_hall_scan_uploads (
        id TEXT PRIMARY KEY,
        publish_date TEXT,
        category TEXT DEFAULT '',
        sub_category TEXT DEFAULT '',
        title TEXT DEFAULT '',
        summary TEXT DEFAULT '',
        content TEXT DEFAULT '',
        tips TEXT DEFAULT '[]',
        tags TEXT DEFAULT '[]',
        structured_data TEXT DEFAULT '',
        article_type TEXT DEFAULT '',
        review_status TEXT DEFAULT 'pending',
        source TEXT DEFAULT 'scan_upload',
        created_at TEXT DEFAULT '',
        updated_at TEXT DEFAULT ''
    )""")
    # V710u: 兼容旧表加新字段
    try:
        conn.execute("ALTER TABLE food_hall_scan_uploads ADD COLUMN structured_data TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE food_hall_scan_uploads ADD COLUMN article_type TEXT DEFAULT ''")
    except Exception:
        pass
    return conn


class LibSaveRequest(BaseModel):
    publish_date: str = ""
    content_type: str = "article"
    title: str
    category: str = ""
    sub_category: str = ""
    sub_category2: str = ""
    summary: str = ""
    content: str
    tips: List[str] = []
    tags: List[str] = []
    structured_data: str = ""  # V710u: 膳食调理等结构化 JSON
    article_type: str = ""     # V710u: 食物食养/养生膳食/食养文章/膳食调理


@app.post("/api/admin/save-article", include_in_schema=False)
async def admin_save_article(req: LibSaveRequest) -> JSONResponse:
    """V710s: 扫描件文章保存到食养堂待审池。"""
    if not (req.title or "").strip() or not (req.content or "").strip():
        return JSONResponse({"ok": False, "error": "标题和内容不能为空"}, status_code=400)
    import uuid as _uuid
    import json as _json
    import time as _time
    now = _time.strftime("%Y-%m-%d %H:%M:%S")
    pid = req.publish_date or _time.strftime("%Y-%m-%d")
    aid = _uuid.uuid4().hex[:12]
    # V710bw-guard: 医疗敏感词脱敏（标题/摘要/正文/tips/tags 全量过滤）
    _hit_all = _has_medical_sensitive(req.title) or _has_medical_sensitive(req.summary) or _has_medical_sensitive(req.content)
    if _hit_all:
        print(f"[save-article] 🚫 敏感词命中 → 自动脱敏")
    _title_s = _sanitize_medical(req.title.strip())
    _summary_s = _sanitize_medical(req.summary.strip())
    _content_s = _sanitize_medical(req.content.strip())
    _tips_s = [_sanitize_medical(str(t)) for t in (req.tips or [])]
    _tags_s = [_sanitize_medical(str(t)) for t in (req.tags or [])]
    try:
        with _fh_scan_db() as conn:
            conn.execute(
                "INSERT INTO food_hall_scan_uploads (id, publish_date, category, sub_category, title, summary, content, tips, tags, structured_data, article_type, review_status, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, pid, req.category, req.sub_category, _title_s, _summary_s, _content_s,
                 _json.dumps(_tips_s, ensure_ascii=False),
                 _json.dumps(_tags_s, ensure_ascii=False),
                 req.structured_data or '',
                 req.article_type or '',
                 'pending', 'scan_upload', now, now),
            )
            conn.commit()

            # V710u-fix21: 同步 upsert 到 diet_knowledge（公共层）
            try:
                import time as _t2
                _dk_conn2 = _fh_db()
                _t2_now = int(_t2.time())
                # 先查 diet_knowledge 里有没有同 title 的条目
                _nk_title = (req.title or '').replace('\t', '').strip()
                _existing_dk = _dk_conn2.execute(
                    "SELECT id, content FROM diet_knowledge WHERE id LIKE 'scan_%' OR content LIKE ?",
                    (f'%{_nk_title}%',)
                ).fetchall()
                # 更精确匹配：遍历找 title 完全一致的
                _target_id = None
                _target_content = None
                for _r in _existing_dk:
                    try:
                        _item = _json.loads(_r[1])
                        _t = (_item.get('title') or '').replace('\t', '').strip()
                        if _t == _nk_title:
                            _target_id = _r[0]
                            _target_content = _item
                            break
                    except:
                        continue
                # 构造 dietKnowledge 条目
                _dk_item = {
                    "id": _target_id or f"scan_{aid}",
                    "type": "article",
                    "title": req.title.strip(),
                    "source": "扫描上传",
                    "content": req.content.strip(),
                    "summary": req.summary.strip(),
                    "categoryId": req.category or "",
                    "subCategoryId": req.sub_category or "",
                    "leafCategoryId": req.sub_category2 or "",
                    "mainCategory": req.category or "",
                    "subCategory": req.sub_category or "",
                    "leafCategory": req.sub_category2 or "",
                    "tags": req.tags or [],
                    "articleType": req.article_type or "",
                    "tips": req.tips or [],
                    "layer": "public",
                    "scope": "family",
                    "visibility": "family",
                    "createdBy": "admin",
                    "auditStatus": "pending",
                    "shareScope": "none",
                    "createdAt": _t2_now * 1000,
                    "updatedAt": _t2_now * 1000,
                }
                if req.structured_data:
                    try:
                        _sd = _json.loads(req.structured_data)
                        _dk_item["attachments"] = [{
                            "name": "结构化解析.json",
                            "data": _json.dumps(_sd, ensure_ascii=False, indent=2),
                            "createdAt": _t2_now * 1000
                        }]
                    except:
                        pass
                if _target_id:
                    _dk_conn2.execute(
                        "UPDATE diet_knowledge SET content=?, updated_at=? WHERE id=?",
                        (_json.dumps(_dk_item, ensure_ascii=False), _t2_now, _target_id)
                    )
                else:
                    _dk_conn2.execute(
                        "INSERT INTO diet_knowledge (id, content, updated_at) VALUES (?,?,?)",
                        (_dk_item["id"], _json.dumps(_dk_item, ensure_ascii=False), _t2_now)
                    )
                _dk_conn2.commit()
            except Exception as _e2:
                print(f"[save-article] diet_knowledge sync error: {_e2}")

        return JSONResponse({"ok": True, "id": aid})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"保存失败：{str(exc)[:80]}"}, status_code=500)


@app.get("/api/admin/scan-list", include_in_schema=False)
async def admin_scan_list(status: str = "pending") -> JSONResponse:
    """V710s: 返回扫描件待审/全部列表。status=pending|all。"""
    import json as _json
    try:
        with _fh_scan_db() as conn:
            if status == "all":
                rows = conn.execute(
                    "SELECT * FROM food_hall_scan_uploads ORDER BY created_at DESC LIMIT 200",
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM food_hall_scan_uploads WHERE COALESCE(review_status,'pending')=? ORDER BY created_at DESC LIMIT 50",
                    (status,),
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try: d["tips"] = _json.loads(d.get("tips") or "[]")
            except: d["tips"] = []
            try: d["tags"] = _json.loads(d.get("tags") or "[]")
            except: d["tags"] = []
            out.append(d)
        return JSONResponse({"ok": True, "articles": out})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:100]}, status_code=500)


# ========== AI 点菜引擎（V133） ==========
# 低评分阈值：历史评分 ≤ 2（5分制）视为"评分低"，本地预过滤
_DISH_LOW_RATING = 2.0

# 场景英文标识 → 中文（未识别时原样透传）
DISH_SCENE_LABELS = {
    "family_dinner": "家庭聚餐",
    "friends_party": "朋友聚会",
    "business": "商务宴请",
    "date": "情侣约会",
    "birthday": "生日宴",
    "daily": "日常简餐",
}


def filter_menu_by_rules(menu: List[DishMenuItem], allergens: List[str], ratings: Dict[str, Any]):
    """V133: AI点菜引擎·本地规则预过滤。

    依次执行：1) 过滤菜名含过敏原/忌口关键词的菜；2) 过滤历史评分低的菜。
    返回 (保留菜单, 过滤明细列表)。
    """
    blocked = [str(a).strip() for a in (allergens or []) if str(a).strip()]
    low_rated = set()
    for dish, score in (ratings or {}).items():
        try:
            if float(score) <= _DISH_LOW_RATING:
                low_rated.add(str(dish).strip())
        except (TypeError, ValueError):
            continue
    kept, removed = [], []
    for item in menu:
        name = (item.name or "").strip()
        hit = next((k for k in blocked if k and k in name), None)
        if hit:
            removed.append({"name": name, "reason": f"含过敏原/忌口「{hit}」"})
            continue
        if name in low_rated:
            removed.append({"name": name, "reason": "上次点过且评分低"})
            continue
        kept.append(item)
    return kept, removed


# ========== V147: 个人饮食偏好·语义提取层（AI 提炼评论/行为/档案 → 结构化偏好） ==========

class ExtractPreferenceRequest(BaseModel):
    comments: List[str] = Field(default_factory=list)   # 用户近期评论（食记 overallComment/userComment）
    behavior: Dict[str, Any] = Field(default_factory=dict)  # 前端 behaviorProfile 行为统计
    familyBrief: str = ""                               # 压缩后的家庭档案文本


# 偏好提炼禁词：复用食养堂审核词表（医疗词 + 疾病名 + 功效短语），输出前本地硬过滤兜底
# 注意："控糖/控油/控盐"是用户行为偏好，允许保留；"降糖/降压"等功效承诺才禁
_PREF_BANNED_WORDS = list(dict.fromkeys(
    _FOODHALL_AUDIT_BANNED + _FOODHALL_DISEASES + _FOODHALL_PHRASES
    + ["功效", "食养", "药效", "药用", "降糖", "降脂", "降压",
       "降血糖", "降血脂", "降血压", "血糖高", "血糖偏高"]
))

_PREF_EXTRACT_SYSTEM = (
    "你是家庭饮食偏好分析师。请从用户反馈里提炼饮食偏好。\n"
    "输出要求：\n"
    "1. likes：用户喜欢的食材、口味、烹饪方式（短语数组）\n"
    "2. dislikes：用户明确不喜欢的食材、口味、做法（短语数组）\n"
    "3. concerns：用户的饮食关注点，如少油、控糖、预算、省时、儿童爱吃等（短语数组）\n"
    "4. familyNotes：家人的特殊偏好，键为家人称呼、值为偏好描述（对象）\n"
    "规则：\n"
    "- 只基于用户真实表达，不要推测、不要补充用户没说过的内容\n"
    "- 禁止医疗词汇（治疗、功效、改善、降低、预防等）\n"
    "- 禁止提及任何疾病名称\n"
    "- 没有依据的字段返回空数组/空对象\n"
    '返回严格 JSON：{"likes": [], "dislikes": [], "concerns": [], "familyNotes": {}}'
)


def _pref_find_banned(text: str) -> List[str]:
    """返回字符串中命中的违禁词列表。"""
    return [w for w in _PREF_BANNED_WORDS if w in text]


def _pref_coerce_str_list(raw: Any) -> List[str]:
    """把 AI 返回的数组归一化为去重、去空的短语字符串数组（元素为对象时取 name/desc/text）。"""
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        if isinstance(item, str):
            s = item.strip()
        elif isinstance(item, dict):
            s = str(item.get("name") or item.get("desc") or item.get("text") or "").strip()
        else:
            s = ""
        if s and s not in out:
            out.append(s[:50])  # 单条限长，避免 AI 写长句
    return out[:20]


def _pref_coerce_notes(raw: Any) -> Dict[str, str]:
    """归一化 familyNotes 为 {家人称呼: 偏好描述}；兼容 [{member,note}] 数组形态。"""
    notes: Dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            key = str(k or "").strip()[:20]
            val = str(v or "").strip()[:100]
            if key and val:
                notes[key] = val
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                key = str(item.get("member") or item.get("name") or "").strip()[:20]
                val = str(item.get("note") or item.get("preference") or item.get("desc") or "").strip()[:100]
                if key and val:
                    notes[key] = val
    return notes


def _pref_sanitize(result: Dict[str, Any]) -> Dict[str, Any]:
    """本地硬过滤：丢弃任何含医疗词/疾病名的列表项与 familyNotes 条目（无医疗词汇兜底）。"""
    likes = [s for s in result.get("likes", []) if not _pref_find_banned(s)]
    dislikes = [s for s in result.get("dislikes", []) if not _pref_find_banned(s)]
    concerns = [s for s in result.get("concerns", []) if not _pref_find_banned(s)]
    notes = {k: v for k, v in result.get("familyNotes", {}).items()
             if not _pref_find_banned(k) and not _pref_find_banned(v)}
    return {"likes": likes, "dislikes": dislikes, "concerns": concerns, "familyNotes": notes}


def _pref_normalize(parsed: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "likes": _pref_coerce_str_list(parsed.get("likes")),
        "dislikes": _pref_coerce_str_list(parsed.get("dislikes")),
        "concerns": _pref_coerce_str_list(parsed.get("concerns")),
        "familyNotes": _pref_coerce_notes(parsed.get("familyNotes")),
    }


def _pref_has_banned(result: Dict[str, Any]) -> bool:
    if any(_pref_find_banned(s) for s in result["likes"]):
        return True
    if any(_pref_find_banned(s) for s in result["dislikes"]):
        return True
    if any(_pref_find_banned(s) for s in result["concerns"]):
        return True
    for k, v in result["familyNotes"].items():
        if _pref_find_banned(k) or _pref_find_banned(v):
            return True
    return False


@app.post("/api/extract-preference", dependencies=[Depends(check_ai_quota)])
async def extract_preference(req: ExtractPreferenceRequest) -> Dict[str, Any]:
    """V147: 从用户评论+行为统计+家庭档案中 AI 语义提炼饮食偏好（7 天缓存由前端控制）。

    安全：prompt 禁止医疗词/疾病名 → AI 返回后本地词表扫描，命中则带警告重试 1 次 →
    仍命中的条目在本地直接丢弃（_pref_sanitize），保证输出无医疗词汇。
    """
    comments = [str(c).strip() for c in (req.comments or []) if str(c or "").strip()]
    behavior = req.behavior if isinstance(req.behavior, dict) else {}
    family_brief = (req.familyBrief or "").strip()
    if not comments and not behavior:
        raise HTTPException(status_code=400, detail="暂无可分析的评论或行为数据")

    comments_text = "\n".join(f"- {c[:200]}" for c in comments[-60:]) or "（暂无评论）"
    try:
        behavior_text = json.dumps(behavior, ensure_ascii=False)[:3000] or "{}"
    except (TypeError, ValueError):
        behavior_text = "{}"

    prompt = (
        "你是家庭饮食偏好分析师。请从以下用户反馈里提炼偏好：\n\n"
        f"【用户近期评论】\n{comments_text}\n\n"
        f"【已有行为数据】\n{behavior_text}\n\n"
        f"【家庭档案】\n{family_brief or '普通家庭'}\n\n"
        "请提炼：\n"
        "1. 用户喜欢什么（食材、口味、烹饪方式）\n"
        "2. 用户不喜欢什么\n"
        "3. 用户有什么饮食关注\n"
        "4. 家人的特殊偏好\n\n"
        "要求：\n"
        "- 只基于用户真实表达，不要推测\n"
        "- 禁止医疗词汇（治疗、功效、改善、降低）\n"
        "- 禁止提及疾病名称\n"
        "- 返回严格 JSON"
    )

    async def _ask(extra_warning: str = "") -> Dict[str, Any]:
        user_content = prompt + extra_warning
        ai_text = await call_qwen(
            [
                {"role": "system", "content": _PREF_EXTRACT_SYSTEM},
                {"role": "user", "content": user_content},
            ],
            json_mode=True,
            max_tokens=1024,
            task_type="preference_extract",
            timeout=90.0,
        )
        parsed = extract_json_object(ai_text)
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=502, detail="AI 返回结构不是 JSON 对象")
        return _pref_normalize(parsed)

    try:
        result = await _ask()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"偏好提炼失败：{exc}") from exc

    # 命中医疗词 → 带明确警告重试 1 次
    if _pref_has_banned(result):
        try:
            result = await _ask(
                "\n\n【重要纠正】你上一次的回答中出现了医疗词汇或疾病名称，这是严格禁止的。"
                "请重新提炼，确保 likes/dislikes/concerns/familyNotes 中不含任何医疗、功效、疾病相关表述。"
            )
        except HTTPException:
            raise
        except Exception as exc:
            print(f"[extract-preference] 重试失败，沿用首条结果并本地净化: {exc}")

    # 本地硬过滤兜底：仍含违禁词的条目直接丢弃
    return _pref_sanitize(result)


def _merge_dish_category(menu_cat: str, ai_cat: str) -> str:
    """D6-05: 原菜单分类优先，AI 分类只补齐缺失维度（形式：凉/汤/主食/热；性质：荤/素）。
    只追加缺失维度的词，避免 AI 也回「凉菜·素」时拼出「凉菜·凉菜·素」。"""
    o = (menu_cat or "").strip()
    a = (ai_cat or "").strip()
    if not o:
        return a
    if not a:
        return o
    form_pat = r"凉|冷|汤|羹|煲|热|主食|饭|面|饼|粥|馒头|法棍"
    nature_pat = r"荤|肉|素|蔬"
    parts = [o]
    tokens = [t.strip() for t in re.split("·", a) if t.strip()]
    if not re.search(form_pat, o) and re.search(form_pat, a):
        for t in tokens:
            if re.search(form_pat, t):
                parts.append(t)
                break
    if not re.search(nature_pat, o) and re.search(nature_pat, a):
        for t in tokens:
            if re.search(nature_pat, t):
                parts.append(t)
                break
    return "·".join(p for p in parts if p)


def _dish_kind(name: str, category: str) -> str:
    """D6-05: 冷热归类——分类缺失或不准时按菜名兜底推断。"""
    n, c = (name or ""), (category or "")
    if re.search(r"汤|羹|煲", c) or re.search(r"汤|羹|煲", n):
        return "soup"
    if re.search(r"凉|冷", c) or re.search(r"沙拉|凉拌|凉菜|冷盘|刺身|凉皮|拍黄瓜", n):
        return "cold"
    if re.search(r"主食", c) or re.search(r"饭|面|饼|粥|馒头|花卷|面包|吐司|法棍|米线|米粉", n):
        return "staple"
    return "hot"


@app.post("/recommend-dishes", dependencies=[Depends(check_ai_quota)])
async def recommend_dishes(req: RecommendDishesRequest) -> Dict[str, Any]:
    """V133: AI 点菜引擎——按人数/预算/口味/忌口推荐菜品组合。

    流程：本地规则预过滤（过敏原/忌口/低评分）→ AI 按 12 条点菜规则推荐 →
    归一化（只保留菜单内菜品、二次过敏原校验、重算估算总价与预算校验）。
    """
    # ---- 规则引擎：本地预过滤 ----
    kept, removed = filter_menu_by_rules(req.menu, req.allergens, req.history.ratings)
    for r in removed:
        print(f"[recommend-dishes] 规则过滤: {r['name']} ({r['reason']})")

    # D6-05: 菜单原分类（凉菜/主食/汤…）为准，AI 分类只补齐荤素维度
    menu_cats = {(it.name or "").strip(): (it.category or "").strip() for it in req.menu}

    empty_combination = {
        "totalDishes": 0, "coldDishes": 0, "hotDishes": 0,
        "meatVegRatio": "-", "estimatedTotal": 0, "withinBudget": True,
    }
    if not kept:
        tips = ["菜单为空，无法推荐"] if not req.menu else [
            "菜单中所有菜品均被过敏原/忌口或低评分规则过滤，无法推荐",
        ]
        return {"recommendedDishes": [], "combination": empty_combination, "tips": tips, "filteredOut": removed}

    # ---- 组装 Prompt（数据块 + 点菜规则模板） ----
    rest = req.restaurant
    sig = "、".join(str(s) for s in (rest.signatureDishes or [])[:8]) or "无"
    rest_line = (
        f"{rest.name or '未指定'}（菜系：{rest.cuisine or '未指定'}；城市：{rest.city or '未指定'}）；"
        f"招牌菜：{sig}"
    )
    menu_lines = "\n".join(
        f"{i}. {it.name}（{it.category or '未分类'}，{it.price}元）"
        for i, it in enumerate(kept, 1)
    )
    if req.diners:
        diner_lines = "\n".join(
            f"- {d.name or '成员'}：{d.age if d.age else '年龄未知'}岁，口味：{d.taste or '不限'}，"
            f"体质：{d.constitution or '不限'}" + (f"，标签：{'、'.join(d.tags)}" if d.tags else "")
            for d in req.diners
        )
    else:
        diner_lines = "未提供"
    rating_str = "；".join(f"{k}：{v}分" for k, v in list((req.history.ratings or {}).items())[:20]) or "无"
    last_visit = json.dumps(req.history.lastVisit, ensure_ascii=False)[:300] if req.history.lastVisit else "无"
    # V136: 点菜历史学习——注入历史记录文本 + 同批人上次组合
    history_line = f"【历史偏好】上次到访：{last_visit}；历史评分：{rating_str}"
    if req.history.historyText.strip():
        history_line += (
            f"\n用户在这家餐厅的历史点菜记录：{req.history.historyText.strip()[:500]}"
            "\n请参考历史偏好，避开上次评分低的菜。"
        )
    if req.history.lastCombos:
        combos_str = json.dumps(req.history.lastCombos, ensure_ascii=False)[:400]
        history_line += f"\n同批就餐者上次点菜组合（可参考）：{combos_str}"
    scene_label = DISH_SCENE_LABELS.get((req.scene or "").strip(), req.scene or "未指定")
    allergen_str = "、".join(str(a) for a in req.allergens) if req.allergens else "无"

    system_prompt = (
        "你是专业点菜顾问。请根据用户提供的就餐信息推荐菜品。\n\n"
        "### 点菜规则\n"
        "1. 菜品数量 = 人数 + 1 至 2\n"
        "2. 荤素比例 3:7 或 4:6\n"
        "3. 凉菜 1-2 道，热菜 4-6 道，汤 1 道\n"
        "4. 口味平衡：至少 1 道清淡、1 道浓郁\n"
        "5. 价格分配：1-2 道贵菜 + 3-4 道中等价\n"
        "6. 主料不重复\n"
        "7. 优先招牌菜\n"
        "8. 优先时令菜\n"
        "9. 避开过敏原和忌口\n"
        "10. 老人优先软烂易嚼\n"
        "11. 孩子优先清淡易消化\n"
        "12. 只从菜单中推荐，不推荐菜单外的菜\n"
        "13. 参考历史偏好：这家餐厅历史评分高（≥4分）的菜优先推荐，历史评分低（≤2分）的菜必须避开\n\n"
        "### 输出要求\n"
        "- 每道菜说明推荐理由\n"
        "- 标注菜品分类：必须保留菜单里给出的原分类（如凉菜/热菜/汤/主食），菜单未标注时按实际形式判定，\n"
        "  并在其后用「·」补上荤素性质，例如「凉菜·素」「热菜·荤」「汤·荤」「主食·素」\n"
        "- 估算总价\n"
        "- 给出上菜顺序建议，且只能针对本次推荐（selected）的菜品，不得提及未推荐或未被选中的菜\n"
        "- 返回严格 JSON 格式，不要任何额外文字或 Markdown 包裹\n\n"
        'JSON 格式：{"recommendedDishes":[{"name":"菜名","category":"凉菜·素/热菜·荤/汤·荤/主食·素","reason":"30字内推荐理由","price":价格数字,"portion":"整份或半份"}],'
        '"combination":{"totalDishes":总道数,"coldDishes":凉菜数,"hotDishes":热菜数,"meatVegRatio":"荤素比如4:6","estimatedTotal":估算总价数字,"withinBudget":true或false},'
        '"tips":["上菜顺序建议","其他点菜提示"]}'
    )
    user_content = (
        f"【餐厅】{rest_line}\n"
        f"【菜单】\n{menu_lines}\n"
        f"【就餐人数】{req.people or '未指定'}\n"
        f"【预算】{req.budget if req.budget else '不限'}元\n"
        f"【场景】{scene_label}\n"
        f"【就餐人员】\n{diner_lines}\n"
        f"【忌口与过敏】{allergen_str}\n"
        f"{history_line}"
    )

    content = await call_qwen(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        json_mode=True,
        max_tokens=2500,
        task_type="recommend_dishes",
    )
    parsed = extract_json_object(content)

    # ---- 归一化：只保留（过滤后）菜单内菜品 + 二次过敏原校验 + 数量上限 ----
    raw_list = parsed.get("recommendedDishes") or parsed.get("recommendations") or []
    valid_names = {(it.name or "").strip() for it in kept}
    blocked = [str(a).strip() for a in (req.allergens or []) if str(a).strip()]
    limit = (req.people + 2) if req.people and req.people > 0 else len(raw_list)

    result, seen = [], set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        if any(k and k in name for k in blocked):
            continue  # 规则9：二次校验过敏原/忌口
        if valid_names and name not in valid_names:
            continue  # 规则12：只从菜单中推荐
        try:
            price = float(item.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        seen.add(name)
        ai_cat = str(item.get("category") or "")
        result.append({
            "name": name,
            "category": _merge_dish_category(menu_cats.get(name, ""), ai_cat),
            "reason": str(item.get("reason") or ""),
            "price": price,
            "portion": str(item.get("portion") or "整份"),
        })
        if len(result) >= limit:
            break

    # ---- combination：以 AI 结果为基底，重算总价与预算校验 ----
    comb = parsed.get("combination") if isinstance(parsed.get("combination"), dict) else {}

    total_n = len(result)
    cold_n = sum(1 for d in result if _dish_kind(d["name"], d["category"]) == "cold")
    soup_n = sum(1 for d in result if _dish_kind(d["name"], d["category"]) == "soup")
    staple_n = sum(1 for d in result if _dish_kind(d["name"], d["category"]) == "staple")
    hot_n = max(total_n - cold_n - soup_n - staple_n, 0)
    meat_veg = str(comb.get("meatVegRatio") or "-")
    if meat_veg == "-":
        meat = sum(1 for d in result if "荤" in d["category"] or "肉" in d["category"])
        veg = sum(1 for d in result if "素" in d["category"] or "蔬" in d["category"])
        if meat + veg > 0:
            meat_veg = f"{meat}:{veg}"
    estimated_total = round(sum(d["price"] for d in result), 2)
    within = comb.get("withinBudget")
    if req.budget and req.budget > 0:
        within = estimated_total <= req.budget

    tips = [str(t) for t in (parsed.get("tips") or []) if str(t).strip()]
    if req.budget and req.budget > 0 and estimated_total > req.budget:
        tips.append(f"估算总价 {estimated_total} 元已超预算 {req.budget} 元，可减少贵菜或改半份")

    combination = {
        "totalDishes": total_n,
        "coldDishes": cold_n,
        "hotDishes": hot_n,
        "soupDishes": soup_n,
        "stapleDishes": staple_n,
        "meatVegRatio": meat_veg,
        "estimatedTotal": estimated_total,
        "withinBudget": bool(within) if within is not None else True,
    }
    return {"recommendedDishes": result, "combination": combination, "tips": tips, "filteredOut": removed}


@app.post("/parse", response_model=ParseResponse, dependencies=[Depends(check_ai_quota)])
async def parse_recipe(req: ParseRequest) -> Dict[str, Any]:
    system_prompt = """
请从用户提供的菜谱文本中提取菜名、主料、步骤，并打上标签。
标签只能从以下范围中选择或组合：鱼类、肉类、素菜、汤类、春夏、秋冬、家宴、快手炒、一人食、西点。
**必须只返回 JSON，不要任何额外文字或 Markdown 包裹。**
JSON 格式必须严格符合：
{
  "dish_name": "红烧肉",
  "ingredients": ["五花肉"],
  "steps": ["步骤1"],
  "tags": ["肉类", "秋冬", "家宴"]
}
""".strip()

    content = await call_qwen(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": req.text},
        ],
        json_mode=True,
        task_type="parse",
    )
    parsed = extract_json_object(content)
    return normalize_parse_result(parsed)


@app.post("/parse_link", response_model=ParseLinkResponse, dependencies=[Depends(check_ai_quota)])
async def parse_link(req: ParseLinkRequest):
    """
    接收一个网文链接，抓取页面正文，用AI提取结构化饮食知识。
    """
    url = req.url

    # 1. 抓取网页内容
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": "https://www.google.com/",
            "DNT": "1",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }
        session = requests.Session()
        session.headers.update(headers)
        resp = session.get(url, timeout=15, allow_redirects=True)
        resp.raise_for_status()
        # 修复编码：requests默认用ISO-8859-1，需用chardet检测的实际编码
        resp.encoding = resp.apparent_encoding or resp.encoding
        html = resp.text
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"抓取网页失败: {str(e)}")

    # 1.5 检测反爬验证页面
    verification_keywords = ["滑动验证", "安全验证", "人机验证", "请完成验证", "captcha", "verify",
                             "nc_1_n1z", "nc_iconfont", "滑动滑块", "请拖动", "_n1z_sessionid"]
    html_lower = html.lower()
    detected_keywords = [kw for kw in verification_keywords if kw.lower() in html_lower]
    if len(detected_keywords) >= 2:
        raise HTTPException(
            status_code=406,
            detail="该网页有反爬验证机制（滑动验证码），无法自动抓取。请换用其他来源的链接，或手动复制文章内容后使用「手动输入」方式添加。"
        )

    # 2. 提取正文（使用BeautifulSoup）
    soup = BeautifulSoup(html, 'lxml')
    # 移除脚本、样式、导航、页脚等干扰元素
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript", "iframe"]):
        tag.decompose()
    # 移除常见广告/评论区
    for ad in soup.find_all(class_=re.compile(r"ad|advert|comment|sidebar|recommend|related|footer|header|nav", re.I)):
        ad.decompose()

    # 尝试从常见文章容器中提取正文
    article_body = None
    for selector in ["article", "main", ".article-content", ".article-body", ".content",
                     ".post-content", ".entry-content", ".detail-content", ".article",
                     "#article", "#content", "#main-content", ".markdown-body",
                     ".rich-text", ".text-content", "#js_content"]:
        found = soup.select_one(selector)
        if found and len(found.get_text(strip=True)) > 100:
            article_body = found
            break

    # 如果找到了文章容器，优先使用它；否则用整个页面
    text_source = article_body if article_body else soup
    text = text_source.get_text(separator="\n")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    clean_text = "\n".join(lines)
    # 截取前2000字符（防止token超限）
    content_preview = clean_text[:2000]

    # 如果正文太短，尝试用 <p> 标签拼接
    if len(content_preview) < 100:
        paragraphs = soup.find_all("p")
        p_text = "\n".join(p.get_text(strip=True) for p in paragraphs if p.get_text(strip=True))
        content_preview = p_text[:2000] if p_text else content_preview

    # 3. 提取图片（从文章容器或整个页面）
    img_source = article_body if article_body else soup
    img_tags = img_source.find_all("img")
    img_urls = []
    for img in img_tags:
        src = img.get("src") or img.get("data-src") or img.get("data-original") or ""
        if not src:
            continue
        full_url = urljoin(url, src)
        # 过滤小图标和logo
        if re.search(r"logo|icon|avatar|emoji|sprite|loading|placeholder", src, re.I):
            continue
        img_urls.append(full_url)
    # 也检查 og:image
    og_image = soup.find("meta", property="og:image")
    if og_image and og_image.get("content"):
        img_urls.insert(0, og_image["content"])
    # 去重，最多5张
    seen = set()
    unique_urls = [u for u in img_urls if not (u in seen or seen.add(u))][:5]
    # 下载并转base64
    images_b64 = []
    for img_url in unique_urls:
        try:
            r = session.get(img_url, timeout=8)
            r.raise_for_status()
            ct = r.headers.get("Content-Type", "image/jpeg")
            if not ct.startswith("image/"):
                ct = "image/jpeg"
            b64 = f"data:{ct};base64,{base64.b64encode(r.content).decode()}"
            images_b64.append(b64)
        except Exception:
            pass

    # 4. 获取页面标题（作为fallback）
    page_title = ""
    title_tag = soup.find("title")
    if title_tag:
        page_title = title_tag.get_text(strip=True)
    h1_tag = soup.find("h1")
    if h1_tag and not page_title:
        page_title = h1_tag.get_text(strip=True)

    # 5. 调用AI提取结构化信息（通义千问）
    try:
        prompt = f"""
        你是一位饮食知识提取专家。请从以下网页正文中提取饮食相关知识，并返回JSON格式。
        要求：
        - title: 提取一个简洁的标题（如网页已有标题可参考优化）
        - content: 提取核心饮食知识内容（100-200字），尽量保留有价值的具体信息
        - tags: 生成3-5个关键词标签
        - mainCategory: 从以下分类中选择一个最合适的：食材、食谱、节气、食养、对症
        - subCategory: 根据主分类选择子分类，例如食材的子分类可以是：蔬菜、肉类、水果等（请自由判断）

        注意：即使内容不够完整，也请尽力从中提取有价值的信息，不要回复"无法提取"。如果内容确实与饮食无关，title用网页标题，content总结网页大意，mainCategory选"食谱"。

        网页标题：{page_title}

        网页正文：
        {content_preview}
        """
        messages = [
            {"role": "system", "content": "你是一个专业的饮食知识提取助手，只返回JSON，不要其他文字。"},
            {"role": "user", "content": prompt}
        ]
        result_text = await call_qwen(messages, json_mode=True, task_type="parse_link")
        data = extract_json_object(result_text)
        # 确保字段存在
        title = data.get("title") or page_title or "未命名知识"
        content = data.get("content") or content_preview[:200]
        tags = data.get("tags", [])
        main_category = data.get("mainCategory", "食谱")
        sub_category = data.get("subCategory", "家常")
        # 验证分类是否合法
        valid_categories = ["食材", "食谱", "节气", "食养", "对症"]
        if main_category not in valid_categories:
            main_category = "食谱"
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI解析失败: {str(e)}")

    return {
        "title": title,
        "content": content,
        "tags": tags,
        "mainCategory": main_category,
        "subCategory": sub_category,
        "images": images_b64
    }


# ========== 拍照识别食材（视觉多模态） ==========
# V710bw-fix3 后续：原硬编码 Agnes（apihub.agnes-ai.com）生产服务器经常连不上（curl 返回 000），
# 改为走 route_vision 通用路由——自动按优先级降级：agnes(99)→dashscope qwen-vl-plus(9)。
# DashScope 网络稳定（dashscope.aliyuncs.com 从生产服务器可达）。
# 以下三行保留占位，不再硬编码使用：
VISION_API_URL = "https://apihub.agnes-ai.com/v1/chat/completions"
VISION_MODEL = "agnes-3.0-flash"
VISION_API_KEY = os.getenv("AGNES_API_KEY", "") or os.getenv("DASHSCOPE_API_KEY", "") or os.getenv("ALIYUN_API_KEY", "")

_INGREDIENT_VL_PROMPT = (
    "你是一位家庭食材识别助手。请识别这张图片中出现的所有【可烹饪食材/生鲜食品】"
    "（例如蔬菜、水果、肉蛋奶、水产、米面粮油、豆制品、干货、调料等），忽略餐具、人手、桌面、包装袋品牌等非食材物体。\n"
    "只返回 JSON，不要包含任何解释文字或 markdown 标记，格式严格如下：\n"
    '{"ingredients":[{"name":"番茄","quantity":"3个","confidence":0.95}]}\n'
    "要求：\n"
    "1. name 为中文食材通用名称，去掉品牌、部位修饰（如『某品牌』『土』等）；\n"
    "2. 同一种食材在结果中只出现一条，quantity 为图片中该食材的总数量；\n"
    "3. quantity 根据图片估算数量与常见单位（如 3个 / 500g / 1把 / 2斤 / 1袋），"
    "无法判断数量时返回空字符串；\n"
    "4. confidence 为 0 到 1 之间的识别置信度，不确定时给较低分值；\n"
    "5. 主料、配菜、配料、调料（如葱、姜、蒜、香菜、辣椒等）只要清晰可见都要识别；\n"
    "6. 图片中实在没有可识别食材时，返回 {\"ingredients\":[]}。"
)


@app.post("/recognize_ingredients", dependencies=[Depends(check_ai_quota)])
async def recognize_ingredients(file: UploadFile = File(...)):
    """接收食材照片，调用通义千问 VL 识别，返回结构化食材列表。"""
    image_data = await file.read()
    if not image_data:
        raise HTTPException(status_code=400, detail="图片为空，请重新拍照或选择图片")
    # 12MB 上限（前端通常已压缩到 1MB 左右）
    if len(image_data) > 12 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="图片过大（超过12MB），请压缩后上传")
    # 图片格式预检（JPEG/PNG/GIF/WEBP magic bytes）
    is_image = (
        image_data[:3] == b"\xff\xd8\xff"
        or image_data[:8] == b"\x89PNG\r\n\x1a\n"
        or image_data[:6] in (b"GIF87a", b"GIF89a")
        or (len(image_data) >= 12 and image_data[:4] == b"RIFF" and image_data[8:12] == b"WEBP")
    )
    if not is_image:
        raise HTTPException(status_code=400, detail="请上传图片文件（JPG/PNG/GIF/WEBP）")

    mime = file.content_type or "image/jpeg"
    if not mime.startswith("image/"):
        mime = "image/jpeg"
    image_b64 = base64.b64encode(image_data).decode("utf-8")
    data_url = f"data:{mime};base64,{image_b64}"

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
                {"type": "text", "text": _INGREDIENT_VL_PROMPT},
            ],
        }
    ]
    try:
        # V740d5o4: 走 route_vision 通用路由，自动降级——agnes 连不上时会尝试 dashscope qwen-vl-plus
        content, _provider = await route_vision(messages, max_tokens=1500, timeout=60.0, task_type="recognize_ingredients")
    except Exception as exc:
        # route_vision 失败会抛 RuntimeError："所有视觉模型服务商均调用失败 -> ..."
        msg = str(exc)
        if "connection" in msg.lower() or "RequestError" in msg or "connect" in msg.lower():
            raise HTTPException(status_code=502, detail=f"无法连接视觉识别服务：{msg}") from exc
        raise HTTPException(status_code=502, detail=f"视觉识别服务错误：{msg}") from exc

    # 容错提取 JSON（模型可能带 ```json 代码块）
    try:
        parsed = extract_json_object(content)
    except HTTPException:
        raise HTTPException(status_code=502, detail="无法解析识别结果，请重新拍照或手动输入")

    raw_list = parsed.get("ingredients") if isinstance(parsed, dict) else None
    if not isinstance(raw_list, list):
        return {"ingredients": []}

    # 清洗：去空白/去重（同名保留首个）/置信度收敛到 0~1
    ingredients, seen = [], set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        qty = item.get("quantity", "")
        qty = "" if qty is None else str(qty).strip()
        try:
            confidence = float(item.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        seen.add(name)
        ingredients.append({"name": name, "quantity": qty, "confidence": round(confidence, 2)})

    return {"ingredients": ingredients}


# ========== 首页轻规划 API —— Phase 2 ==========
class QuickFridgeItem(BaseModel):
    name: str
    quantity: str = ""
    expiring: bool = False


class QuickMealPlanRequest(BaseModel):
    target_date: str = ""          # "2026-12-11"
    meal: str = "dinner"           # breakfast / lunch / dinner
    dining_count: int = 2
    family_tags: list = Field(default_factory=list)
    season: str = ""
    fridge_items: list = Field(default_factory=list)
    dinner_mode: str = "normal"    # P6: normal / light / skip


def _build_quick_meal_prompt(req: QuickMealPlanRequest) -> str:
    """V722: 极简 Prompt — 首页轻规划专用，餐次差异化 + 人数用量约束。"""
    meal_cn = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}.get(req.meal, "午餐")
    season_cn = req.season or ("冬" if 12 <= int(req.target_date[5:7] or 12) <= 2 or 3 <= int(req.target_date[5:7] or 3) <= 5 else "夏")
    family_tags_str = "、".join(req.family_tags) if req.family_tags else "普通家庭"

    # 分组冰箱食材
    expiring, normal = [], []
    for it in req.fridge_items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name", "")).strip()
        if not name:
            continue
        qty = str(it.get("quantity", "")).strip()
        if it.get("expiring"):
            expiring.append(f"{name}（{qty}，即将过期）" if qty else f"{name}（即将过期）")
        else:
            normal.append(f"{name}（{qty}）" if qty else name)

    expiring_block = "；".join(expiring) if expiring else "（暂无快过期食材）"
    normal_block = "；".join(normal) if normal else "（冰箱空的，推荐通用食材即可）"

    # V722: 餐次差异化风格指令
    _meal_style = ""
    if req.meal == "breakfast":
        _meal_style = """3. 3 套方案风格必须不同，且全部符合【早餐】定位：
   - 方案A·快手早餐：10分钟搞定，粥/面条/煎蛋/小笼包/豆浆/油条，避免重口和红烧
   - 方案B·营养早餐：蛋+奶+主食+少量蔬菜水果，平衡蛋白/碳水/纤维，如鸡蛋牛奶配全麦面包、小米粥配煮蛋和凉拌黄瓜
   - 方案C·省心早餐：即食/预制品快速搭配，如燕麦粥+坚果+酸奶、速冻包子+小米粥"""
    elif req.meal == "lunch":
        _meal_style = """3. 3 套方案风格必须不同，且全部符合【午餐】定位（热量充足，下午有精力）：
   - 方案A·快手午餐：一荤一素一主食，15分钟搞定，如番茄炒蛋配米饭、青椒肉丝配手擀面
   - 方案B·营养午餐：汤+主菜+主食，暖胃滋补适合{season}季，如莲藕排骨汤+土豆炖牛肉配米饭
   - 方案C·省心午餐：焖饭/焖面/一个锅搞定，如土豆排骨焖饭、香菇鸡肉焖面""".replace("{season}", season_cn)
    else:
        _meal_style = """3. 3 套方案风格必须不同，且全部符合【晚餐】定位（少油、易消化、分量比午餐少 20-30%）：
   - 方案A·快手晚餐：清淡炒菜+少量主食，15分钟搞定，如清炒时蔬配杂粮饭、番茄豆腐汤配馒头
   - 方案B·营养晚餐：汤为主、主菜为辅，暖胃不油腻，如紫菜蛋花汤+清蒸鱼配小米饭
   - 方案C·省心晚餐：粥/面/轻食组合，如南瓜小米粥配凉拌黄瓜、蔬菜鸡蛋面"""

    # P6: 晚餐偏好感知
    _dm_hint = ""
    if req.meal == "dinner":
        _mode = req.dinner_mode or "normal"
        if _mode == "light":
            _dm_hint = "4. 晚餐轻量模式：热量控制在午餐的 60% 左右，少油、少主食，可省略主食或仅用少量杂粮，汤类优先清淡的蛋花汤/蔬菜汤，避免红烧/油炸/大补汤\n"
        elif _mode == "skip":
            _dm_hint = "4. 晚餐轻断食模式：本餐用户不吃晚饭。3 套方案都改为【水果+饮品+零嘴】风格（如苹果、香蕉、蓝莓、酸奶、坚果、柠檬水等），reason 里提醒多喝水早点休息\n"
        else:
            _dm_hint = f"4. 有老人家庭晚餐建议清淡量少，可省略主食或仅用汤/水果\n" if "有老人" in family_tags_str else ""

    # V722: 人数用量指令
    n = req.dining_count
    _n_hint = f"🔴 用量规则：本餐 {n} 人，每道菜每种食材的具体用量必须乘以人数！例如 2 人番茄炒蛋用【番茄×2、鸡蛋×4】，4 人则番茄×4、鸡蛋×8；汤类一人一份约 250-300ml；主食按每人干重 50-70g 大米/面。dish_ingredients 和 used_from_fridge 都要反映实际用量。"

    return f"""你是家庭饮食顾问。请根据以下条件为【{req.target_date} {meal_cn}】推荐 3 套方案：

【冰箱食材·优先消耗🔴过期】
{expiring_block}

【冰箱食材·常规】
{normal_block}

【季节】{season_cn}
【家庭标签】{family_tags_str}
【用餐】{req.dining_count}人

{_n_hint}

⚠️ 硬约束（必须遵守）：
1. 优先使用🔴即将过期食材，必须在 used_from_fridge 里精确标注用掉了多少
2. 每套方案最多允许缺 1-2 样调料（如生抽、姜、葱、盐、糖）；如果缺 ≥3 样，自动换一道菜！
3. 🔴 同一餐里【汤/羹/粥/糊】只能选**一种**，绝对不能同时出现汤+羹、或粥+糊、或汤+粥。判断菜名含"汤/羹/粥/糊"任一关键字即视为流质；若已选汤就自动移除羹/粥/糊，反之亦然
4. 每道菜的 name 菜名必须简洁，**不超过 6 个汉字**，去掉修饰词（如'家常' '秘制' '正宗' '豪华'），只用核心菜名
5. 🔴 每道菜必须带 sub_category 和 sub2_category（从下列选项选，严禁自造）：
   sub_category 必须是：家宴/主面食/中式菜/小吃/一人食/西点/汤羹粥/海外风/季节食
   sub2_category 从 sub_category 对应的细分类选：
   · 家宴：凉菜/快手炒/硬菜/鱼虾菜/蒸菜/火锅/烧烤/宴客汤/甜品
   · 主面食：主食/包子/饺子/面条/饼/馒头
   · 中式菜：楚菜/湘菜/川菜/云贵菜/粤菜/闽菜/江浙菜/徽菜/鲁菜/京菜/东北菜
   · 小吃：华东/华南/华中/华北/西南/西北/东北
   · 一人食：中盖饭/减脂食/素食/日便当/三明治/卷饼
   · 西点：面包/蛋糕/饼干/中式糕/沙拉
   · 汤羹粥：炖汤/煲粥/羹汤/甜汤/清汤
   · 海外风：西餐/日料/韩餐/东南亚/意式/美式/墨西哥
   · 季节食：春养阳/夏养心/秋润肺/冬进补
   🔴 强制分类规则：
   - "快手"/"10分钟"/"快炒"/"简单" → 家宴·快手炒
   - 单人/便当/盖饭/减脂 → 一人食（具体细分类选最接近的）
   - 红烧肉/炖菜/红烧/排骨 → 家宴·硬菜
   - 鱼/虾/蟹/海鲜/鲈鱼/桂鱼/虾/鱼片 → 家宴·鱼虾菜
   - 火锅/冒菜/麻辣烫/串串 → 家宴·火锅
   - 烧烤/烤串/烤肉/烤鱼/烤鸭/烧鹅/炭烤/炙烤 → 家宴·烧烤
   - 面包/蛋糕/饼干/沙拉 → 西点
   - 汤/羹/粥/糊类 → 汤羹粥（细分类看是炖汤还是甜汤等）
   - 包子/饺子/面条/饼/馒头 → 主面食
   - 日料/寿司/咖喱 → 海外风·日料；西餐/牛排 → 海外风·西餐；韩餐/泡菜 → 海外风·韩餐
   - 川菜/粤菜/湘菜/鲁菜等具体菜系 → 中式菜·对应菜系
{_meal_style}
{_dm_hint}
严格按 JSON 返回（不要 markdown 代码块，不要解释）：
{{
  "plans": [
    {{
      "name": "方案X·风格",
      "dishes": [{{"name": "菜名", "tag": "标签", "sub_category": "家宴", "sub2_category": "快手炒", "dish_ingredients": ["鸡蛋×4（2人×2）", "番茄×2"]}}],
      "used_from_fridge": ["番茄×2", "鸡蛋×4", "小米×100g"],
      "missing_items": ["缺少的调料/辅料，若不需要则返回 []"],
      "reason": "一句话推荐理由"
    }}
  ]
}}

⚠️ dish_ingredients 是这**单独一道菜**从冰箱用了什么，用于鼠标悬停提示；used_from_fridge 是整套方案合计。"""


@app.post("/api/quick_meal_plan", dependencies=[Depends(check_ai_quota)])
async def quick_meal_plan(req: QuickMealPlanRequest):
    """首页轻规划：极简 Prompt，3 套风格方案，聚焦冰箱过期食材。"""
    try:
        prompt = _build_quick_meal_prompt(req)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"参数错误：{e}")

    messages = [
        {"role": "system", "content": "你是家庭饮食顾问，只输出严格 JSON，不要解释。"},
        {"role": "user", "content": prompt},
    ]

    try:
        result = await call_ai("text", {
            "task_type": "quick_meal_plan",
            "messages": messages,
            "max_tokens": 1200,
            "temperature": 0.3,
            "timeout": 30.0,
        })
        content = result["content"].strip()
    except Exception as exc:
        msg = str(exc)
        # 保底：返回空方案，前端会降级到内置模板
        return {
            "plans": [],
            "error": f"AI 今天不太舒服：{msg}",
            "fallback_available": True,
        }

    try:
        parsed = extract_json_object(content)
    except Exception:
        return {"plans": [], "error": "AI 返回格式异常，请稍后再试", "fallback_available": True}

    plans = parsed.get("plans") if isinstance(parsed, dict) else None
    if not isinstance(plans, list) or not plans:
        return {"plans": [], "error": "AI 暂时没方案，请稍后再试", "fallback_available": True}

    # 清洗：每个 plan 必须有 dishes/used_from_fridge/missing_items/name/reason
    # V825: 加 sub_category/sub2_category 透传 + 清洗 name/tag 中混入的规则文字
    _RULE_NOISE = re.compile(r'细分类|严禁|强制|家宴.*选|sub_category|sub2_category|从下列')
    _CAT_NAME = re.compile(r'^(家宴|主面食|中式菜|小吃|一人食|西点|汤羹粥|海外风|季节食|快手炒|硬菜|凉菜|蒸菜|火锅|宴客汤|甜品|包子|饺子|面条|饼|馒头|川菜|粤菜|湘菜|鲁菜|楚菜|云贵菜|闽菜|江浙菜|徽菜|京菜|东北菜|华东|华南|华中|华北|西南|西北|东北|中盖饭|减脂食|素食|日便当|三明治|卷饼|面包|蛋糕|饼干|中式糕|沙拉|炖汤|煲粥|羹汤|甜汤|清汤|西餐|日料|韩餐|东南亚|意式|美式|墨西哥|春养阳|夏养心|秋润肺|冬进补)$')
    cleaned = []
    for p in plans[:3]:
        if not isinstance(p, dict):
            continue
        dishes_raw = p.get("dishes", [])
        dishes = []
        if isinstance(dishes_raw, list):
            for d in dishes_raw:
                if isinstance(d, dict):
                    nm = str(d.get("name", "")).strip()
                    if not nm or _RULE_NOISE.search(nm):
                        continue  # 跳过混入规则文字的
                    # 过滤：如果 name 里带了分类关键词（如"家宴·快手炒 番茄炒蛋"），只取菜名
                    if '·' in nm:
                        nm = nm.split('·')[-1].strip()
                    # 清洗 tag 同样
                    tag_raw = str(d.get("tag", "")).strip()
                    tag = "" if _RULE_NOISE.search(tag_raw) else tag_raw
                    # 清洗 sub_category/sub2_category —— 只保留合法值
                    sc = str(d.get("sub_category", "")).strip()
                    s2c = str(d.get("sub2_category", "")).strip()
                    if not _CAT_NAME.match(sc): sc = ""
                    if not _CAT_NAME.match(s2c): s2c = ""
                    di = d.get("dish_ingredients", [])
                    di_list = [str(x).strip() for x in di if str(x).strip()] if isinstance(di, list) else []
                    dish_obj = {"name": nm, "tag": tag, "dish_ingredients": di_list}
                    if sc: dish_obj["sub_category"] = sc
                    if s2c: dish_obj["sub2_category"] = s2c
                    dishes.append(dish_obj)
                elif isinstance(d, str) and d.strip() and not _RULE_NOISE.search(d):
                    dishes.append({"name": d.strip(), "tag": "", "dish_ingredients": []})
        if not dishes:
            continue
        used = p.get("used_from_fridge", [])
        missing = p.get("missing_items", [])
        cleaned.append({
            "name": str(p.get("name", "")).strip() or f"方案{chr(ord('A') + len(cleaned))}",
            "dishes": dishes,
            "used_from_fridge": [str(x).strip() for x in used if str(x).strip()] if isinstance(used, list) else [],
            "missing_items": [str(x).strip() for x in missing if str(x).strip()] if isinstance(missing, list) else [],
            "reason": str(p.get("reason", "")).strip()[:100],
        })

    if not cleaned:
        return {"plans": [], "error": "AI 返回内容为空，请稍后再试", "fallback_available": True}

    return {"plans": cleaned}


# ========== 食材知识 AI 生成（仅超级管理员可用） ==========
# 优先调用 DeepSeek（需环境变量 DEEPSEEK_API_KEY）；
# 未配置 DeepSeek Key 时自动回退到阿里云 DashScope 的 OpenAI 兼容模式（协议一致，保证功能可用）。
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-chat"
FALLBACK_API_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
FALLBACK_MODEL = "qwen-turbo"

# 医疗词汇黑名单：AI 返回内容中出现即删除（Prompt 已禁止，此处二次过滤兜底）
_MEDICAL_BLOCK_WORDS = [
    "治疗", "疗效", "治愈", "痊愈", "药用", "药效", "偏方", "主治", "消炎",
    "抗癌", "防癌", "降压", "降血压", "降血糖", "降血脂", "处方", "诊断",
    "康复", "止痛", "退烧", "忌口", "对症下药", "养生膳食",
]


class GenerateIngredientRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=30)
    isAdmin: bool = False  # TODO 正式版：改为后端会话/令牌校验，前端标记仅作过渡


class ExploreIngredientRequest(BaseModel):
    """食记「认识这道菜」食材探索接口——面向所有用户开放。"""
    name: str = Field(..., min_length=1, max_length=30, description="食材名")
    ageStart: int = Field(default=9, ge=3, le=100, description="年龄下限")
    ageEnd: int = Field(default=12, ge=3, le=100, description="年龄上限")
    isStudentMode: bool = Field(default=False, description="学生模式：更简单语言")


def _strip_medical_words(value: Any) -> Any:
    """递归清洗：删除字符串中出现的医疗词汇（黑名单兜底过滤）。"""
    if isinstance(value, str):
        cleaned = value
        for word in _MEDICAL_BLOCK_WORDS:
            if word in cleaned:
                cleaned = cleaned.replace(word, "")
        return cleaned
    if isinstance(value, list):
        return [_strip_medical_words(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_medical_words(v) for k, v in value.items()}
    return value


def _find_medical_words(value: Any, found: set) -> None:
    """递归收集命中的医疗词（用于日志/响应提示）。"""
    if isinstance(value, str):
        for word in _MEDICAL_BLOCK_WORDS:
            if word in value:
                found.add(word)
    elif isinstance(value, list):
        for v in value:
            _find_medical_words(v, found)
    elif isinstance(value, dict):
        for v in value.values():
            _find_medical_words(v, found)


# ========== 食材探索（食记「认识这道菜」） ==========
@app.post("/explore-ingredient", dependencies=[Depends(check_ai_quota)])
async def explore_ingredient(req: ExploreIngredientRequest) -> Dict[str, Any]:
    name = req.name.strip()
    age_range = f"{req.ageStart}-{req.ageEnd}"
    student = req.isStudentMode

    system_prompt = "你是亲切的家庭饮食知识编辑，用简单口语介绍食材。只返回严格 JSON，不要 markdown 包裹。"
    if student:
        system_prompt = "你是儿童饮食启蒙老师，用童趣、简单的语言，多 emoji、避免难词。只返回严格 JSON。"

    knowledge_style = "简短、口语化、像妈妈/老师聊天" if student else "清晰、实用，适合全家阅读"
    fun_style = "一个有趣的小冷知识，简单又惊奇（适合孩子的好奇心）" if student else "一个有趣的冷知识，让人对这食材印象深刻"
    question_style = "一个开放性引导问题，让小朋友愿意去厨房观察/尝试（用 emoji 让它更有趣）" if student else "（学生模式才提供，此处留空）"

    user_prompt = f"""
请介绍食材「{name}」，目标读者{age_range}岁（{'学生模式' if student else '普通家庭'}）。
严格按以下 JSON 结构返回：
{{
  "name": "食材名",
  "emoji": "一个最贴切的 emoji",
  "knowledge": "📖 小知识：{knowledge_style}（80-150字），介绍它是什么、来自哪里、有什么营养",
  "funFact": "🍽 有趣的事：{fun_style}（30-80字）",
  "question": "✍️ 想一想：{question_style}",
  "imagePrompt": "English prompt for a high quality, kid-friendly food photography of this ingredient"
}}

硬性要求：
1. 全文禁止出现任何医疗词汇（治疗、疗效、药用、偏方、主治、消炎、抗癌、降压、降血糖、诊断、处方、忌口、康复等），只描述营养与饮食文化；
2. 知识要积极正面，引导孩子愿意尝试；
3. 语言简单，不用专业术语；
4. emoji 放在对应开头，不要插在句子中间；
5. question 字段只有学生模式才生成，非学生模式填空字符串 ""；
6. 只返回 JSON。
""".strip()

    use_deepseek = bool(DEEPSEEK_API_KEY)
    if not use_deepseek:
        _require_dashscope_key()  # V374: 无 DeepSeek Key 时才回退阿里百炼；两者都无则直接 503
    api_url = DEEPSEEK_API_URL if use_deepseek else FALLBACK_API_URL
    api_key = DEEPSEEK_API_KEY if use_deepseek else ALIYUN_API_KEY
    model = DEEPSEEK_MODEL if use_deepseek else FALLBACK_MODEL

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.6 if student else 0.4,
        "max_tokens": 1200,
        "response_format": {"type": "json_object"},
    }
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            response = await client.post(api_url, headers=headers, json=payload)
            response.raise_for_status()
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        # 后端挂了时前端会 fallback 到本地 mock
        raise HTTPException(status_code=503, detail=f"AI 服务暂不可用：{str(exc)[:200]}")

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        result = extract_json_object(content)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="AI 返回格式异常")

    # 医疗词过滤
    found: set = set()
    _find_medical_words(result, found)
    result = _strip_medical_words(result)

    # 字段规整
    image_prompt = str(result.get("imagePrompt") or f"fresh {name} ingredient food photography")[:200]
    image_url = (
        f"https://image.pollinations.ai/prompt/{quote(image_prompt)}"
        f"?width=640&height=480&nologo=true&seed={random.randint(1, 9999)}"
    )

    return {
        "name": str(result.get("name") or name).strip(),
        "emoji": str(result.get("emoji") or "🥗").strip(),
        "knowledge": str(result.get("knowledge") or "").strip(),
        "funFact": str(result.get("funFact") or "").strip(),
        "question": str(result.get("question") or "").strip(),
        "imageUrl": image_url,
        "engine": model,
    }


@app.post("/generate-ingredient", dependencies=[Depends(check_ai_quota)])
async def generate_ingredient(req: GenerateIngredientRequest) -> Dict[str, Any]:
    """
    食材知识 AI 生成：特征 / 营养特点 / 主产地 / 营养成分表（100g）/ 1-8 道搭配方案 / 配图。
    仅超级管理员可调用（当前由前端传 isAdmin 标记，正式版改为后端校验）。
    """
    # 1. 超管校验（过渡方案）
    if not req.isAdmin:
        raise HTTPException(status_code=403, detail="仅超级管理员可使用 AI 生成食材知识")

    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="食材名称不能为空")

    # 2. Prompt（见需求 SPEC）：严格 JSON + 禁止医疗词汇
    system_prompt = (
        "你是家庭饮食知识编辑，为家庭食谱应用撰写食材百科条目。"
        "只返回严格 JSON，不要 markdown 包裹，不要任何解释文字。"
    )
    user_prompt = f"""
请为食材「{name}」生成百科信息，严格按以下 JSON 结构返回：
{{
  "name": "食材名称",
  "features": "特征（60-100字：外观、口感、常见品种）",
  "nutrition": "营养特点（60-100字：主要营养素与膳食价值）",
  "origin": "主产地（30字以内）",
  "nutritionTable": [["成分", "含量（每100g可食部）"], ["能量", "xx kcal"], ...共5-8行],
  "pairings": ["菜名：一句话搭配理由", ...1-8道家常搭配],
  "imagePrompt": "English prompt for a high quality food photography of this ingredient"
}}

硬性要求：
1. 全文禁止出现任何医疗词汇（如治疗、疗效、药用、偏方、主治、消炎、抗癌、降压、降血糖、处方、诊断、忌口、康复等），只描述营养与饮食搭配；
2. 营养成分数值参照《中国食物成分表》的常识范围，不确定的成分不要编造，能量单位用 kcal；
3. pairings 为 1-8 道家常菜搭配，每条格式如「番茄炒蛋：酸甜开胃，经典家常」；
4. imagePrompt 为英文，描述该食材的真实摄影照片，不含文字元素；
5. 只返回 JSON。
""".strip()

    use_deepseek = bool(DEEPSEEK_API_KEY)
    if not use_deepseek:
        _require_dashscope_key()  # V374: 无 DeepSeek Key 时才回退阿里百炼；两者都无则直接 503
    api_url = DEEPSEEK_API_URL if use_deepseek else FALLBACK_API_URL
    api_key = DEEPSEEK_API_KEY if use_deepseek else ALIYUN_API_KEY
    model = DEEPSEEK_MODEL if use_deepseek else FALLBACK_MODEL

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await client.post(api_url, headers=headers, json=payload)
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail=f"AI 服务错误：{exc.response.text[:300]}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"无法连接 AI 服务：{str(exc)}") from exc

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(status_code=502, detail="AI 返回格式异常") from exc

    try:
        result = extract_json_object(content)
    except HTTPException:
        raise HTTPException(status_code=502, detail="AI 未返回有效 JSON，请重试")

    # 3. 医疗词二次过滤（黑名单兜底）
    found: set = set()
    _find_medical_words(result, found)
    result = _strip_medical_words(result)
    if found:
        result["medicalWordsRemoved"] = sorted(found)

    # 4. 字段规整
    pairings = result.get("pairings") or []
    if isinstance(pairings, str):
        pairings = [p.strip() for p in re.split(r"[，,、\n]", pairings) if p.strip()]
    pairings = [str(p).strip() for p in pairings if str(p).strip()][:8]
    table = result.get("nutritionTable") or []
    if not isinstance(table, list):
        table = []
    table = [[str(cell) for cell in row] if isinstance(row, (list, tuple)) else [str(row), ""] for row in table][:10]

    # 5. pollinations.ai 配图 URL
    image_prompt = str(result.get("imagePrompt") or f"fresh {name} ingredient food photography")[:300]
    image_url = (
        f"https://image.pollinations.ai/prompt/{quote(image_prompt)}"
        f"?width=640&height=480&nologo=true&seed={random.randint(1, 9999)}"
    )

    return {
        "name": str(result.get("name") or name).strip(),
        "features": str(result.get("features") or "").strip(),
        "nutrition": str(result.get("nutrition") or "").strip(),
        "origin": str(result.get("origin") or "").strip(),
        "nutritionTable": table,
        "pairings": pairings,
        "imageUrl": image_url,
        "engine": model,
    }


# ==================== V118: AI 用量监控 ====================
@app.get("/ai/usage")
def ai_usage(detail: int = 0, month: str = ""):
    """AI 用量汇总：默认本月。含总调用/Token/成本、按服务商、按功能占比、预算状态；detail=1 附最近 50 条明细。"""
    import time as _time
    try:
        from backend.model_config import get_ai_cost_summary, get_budget_status, get_provider_status
    except ImportError:
        from model_config import get_ai_cost_summary, get_budget_status, get_provider_status
    m = (month or "").strip() or _time.strftime("%Y-%m")
    summary = get_ai_cost_summary(month=m, recent_limit=50 if detail else 0)
    total_calls = summary["total_calls"]

    def _pct(calls: int) -> float:
        return round(calls * 100.0 / total_calls, 1) if total_calls else 0.0

    by_provider = [{"provider": k, **v, "pct": _pct(v["calls"])} for k, v in summary["by_provider"].items()]
    by_provider.sort(key=lambda x: -x["calls"])
    by_task = [{"task": k, **v, "pct": _pct(v["calls"])} for k, v in summary["by_task"].items()]
    by_task.sort(key=lambda x: -x["calls"])
    return {
        "month": m,
        "total_calls": total_calls,
        "total_tokens": summary["total_tokens"],
        "total_cost": round(summary["total_cost"], 4),
        "total_errors": summary.get("total_errors", 0),
        "errors_recent": summary.get("errors_recent", []),
        "providers_configured": get_provider_status(),
        "by_provider": by_provider,
        "by_task": by_task,
        "budget": get_budget_status(),
        "recent": summary.get("recent", []),
    }


@app.get("/ai/budget")
def ai_budget_get():
    try:
        from backend.model_config import load_budget
    except ImportError:
        from model_config import load_budget
    return load_budget()


@app.post("/ai/budget")
def ai_budget_post(body: Dict[str, Any]):
    try:
        from backend.model_config import save_budget
    except ImportError:
        from model_config import save_budget
    try:
        monthly = float((body or {}).get("monthly", 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="预算格式错误")
    if monthly < 0:
        raise HTTPException(status_code=400, detail="预算不能为负数")
    save_budget(monthly)
    return {"monthly": monthly}


# ========== V157: /api 前缀别名（修复线上 Nginx 去前缀代理导致 /api/* 路由不可达） ==========
# 线上 Nginx 对 /api/ 采用去前缀代理（proxy_pass 尾斜杠），/api/food-hall/published
# 到达本服务时路径为 /food-hall/published，老路由 /chat、/health 因此可达，而 V139+
# 新增的 /api/* 路由（daily-tip、weather、food-hall、migration）全部落空。
# 为所有 /api/xxx 路由注册无前缀别名 /xxx，两种路径形态均可命中。
# 注意：GET 别名必须在 catch-all 之前注册，否则会被 /{path:path} 吞掉返回 HTML；
# 而 /api/daily-tip、/api/weather、/api/migration 定义在本块之后，文件末尾会补跑一遍。
_api_alias_done: set = set()

def _register_api_prefix_aliases() -> None:
    for _alias_route in list(app.routes):
        _alias_path = getattr(_alias_route, "path", "")
        if (
            _alias_path.startswith("/api/")
            and "{" not in _alias_path
            and _alias_path not in _api_alias_done
        ):
            _api_alias_done.add(_alias_path)
            _alias_methods = sorted(set(getattr(_alias_route, "methods", None) or ["GET"]))
            try:
                app.add_api_route(
                    _alias_path[len("/api"):],
                    _alias_route.endpoint,
                    methods=_alias_methods,
                    include_in_schema=False,
                    name="api_alias_" + _alias_path.strip("/").replace("/", "_"),
                )
            except Exception as _alias_exc:
                print(f"[alias] 注册别名失败 {_alias_path}: {_alias_exc}")

_register_api_prefix_aliases()


# ========== V709h: dietKnowledge 公共层后端化（必须在 catch-all /{path:path} 之前注册！） ==========
_DK_SQL_INIT = """
CREATE TABLE IF NOT EXISTS diet_knowledge (
    id           TEXT PRIMARY KEY,
    content      TEXT NOT NULL,
    updated_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dk_updated ON diet_knowledge(updated_at);
"""
def _dk_conn():
    conn = _fh_db()
    conn.executescript(_DK_SQL_INIT)
    return conn


# ========== V841: 今日一课（饮食文章）自动归档到 公共文库 › 食谱 › 季节食 ==========
# 已发布（confirmed）的 diet_article 幂等归档为公共层知识条目；id 固定为「日期去掉横线」的数字。
# V843: 细分类改为「标题节气词优先 → 正文开头节气词 → 发布月份兜底」（原先只按月份，把立冬/小雪错放进秋润肺）。
_DK_TERM_LEAF = [
    ("立春", "春养阳"), ("雨水", "春养阳"), ("惊蛰", "春养阳"), ("春分", "春养阳"), ("清明", "春养阳"), ("谷雨", "春养阳"),
    ("立夏", "夏养心"), ("小满", "夏养心"), ("芒种", "夏养心"), ("夏至", "夏养心"), ("小暑", "夏养心"), ("大暑", "夏养心"),
    ("立秋", "秋润肺"), ("处暑", "秋润肺"), ("白露", "秋润肺"), ("秋分", "秋润肺"), ("寒露", "秋润肺"), ("霜降", "秋润肺"),
    ("立冬", "冬进补"), ("小雪", "冬进补"), ("大雪", "冬进补"), ("冬至", "冬进补"), ("小寒", "冬进补"), ("大寒", "冬进补"),
]
_DK_MONTH_LEAF = {
    11: "冬进补", 12: "冬进补", 1: "冬进补",
    2: "春养阳", 3: "春养阳", 4: "春养阳",
    5: "夏养心", 6: "夏养心", 7: "夏养心",
    8: "秋润肺", 9: "秋润肺", 10: "秋润肺",
}


def _dk_season_leaf(title: str, content: str, month: int) -> str:
    """V843: 标题节气词优先 → 正文开头 120 字 → 发布月份兜底。"""
    t = str(title or "")
    for term, leaf in _DK_TERM_LEAF:
        if term in t:
            return leaf
    head = str(content or "")[:120]
    for term, leaf in _DK_TERM_LEAF:
        if term in head:
            return leaf
    return _DK_MONTH_LEAF.get(month, "冬进补")


def _dk_archive_diet_articles(limit: int = 400) -> int:
    """把已发布的今日一课（diet_article）幂等归档为公共层知识条目，返回新增条数。"""
    import json as _j
    try:
        today_s = _date_cls.today().strftime("%Y-%m-%d")
        conn = _dk_conn()
        rows = conn.execute(
            "SELECT publish_date, category, title, content, tips, cover_image, chosen_id "
            "FROM food_hall_pub_days WHERE content_type='diet_article' AND title<>'' "
            "AND COALESCE(review_status,'')='confirmed' AND publish_date<=? "
            "ORDER BY publish_date DESC LIMIT ?",
            (today_s, int(limit)),
        ).fetchall()
        if not rows:
            return 0
        exist = {}
        for cid, craw in conn.execute("SELECT id, content FROM diet_knowledge").fetchall():
            exist[str(cid)] = craw
        now = int(time.time())
        added = 0
        fixed = 0
        for r in rows:
            pub = str(r[0] or "").strip()
            if len(pub) < 10:
                continue
            try:
                item_id = int(pub.replace("-", ""))
                month = int(pub.split("-")[1])
            except Exception:
                continue
            leaf = _dk_season_leaf(r[2], r[3], month)
            if str(item_id) in exist:
                # V843: 已归档条目若细分类与新规则不一致 → 原地修正（只改细分类，不覆盖其它字段）
                try:
                    cur_item = _j.loads(exist[str(item_id)])
                except Exception:
                    continue
                if not isinstance(cur_item, dict) or "今日一课" not in (cur_item.get("tags") or []):
                    continue
                if str(cur_item.get("leafCategory") or "") == leaf:
                    continue
                cur_item["leafCategory"] = leaf
                cur_item["leafCategoryId"] = leaf
                cur_item["category"] = "recipe/季节食/" + leaf
                conn.execute(
                    "UPDATE diet_knowledge SET content=?, updated_at=? WHERE id=?",
                    (_j.dumps(cur_item, ensure_ascii=False), now, str(item_id)),
                )
                fixed += 1
                continue
            try:
                tips = _j.loads(r[4] or "[]")
                if not isinstance(tips, list):
                    tips = []
            except Exception:
                tips = []
            body = str(r[3] or "").strip()
            tip_lines = [str(t).strip() for t in tips if str(t).strip()]
            if tip_lines:
                body += "\n\n小贴士：\n" + "\n".join("- " + t for t in tip_lines)
            tags = ["今日一课"]
            cat = str(r[1] or "").strip()
            if cat:
                tags.append(cat)
            tags.append(pub)
            item = {
                "id": item_id,
                "type": "recipe",
                "title": str(r[2] or "").strip(),
                "source": "食养堂 · 今日一课",
                "content": body,
                "image": str(r[5] or ""),
                "images": [],
                "categoryId": "recipe",
                "subCategoryId": "季节食",
                "leafCategoryId": leaf,
                "mainCategory": "recipe",
                "subCategory": "季节食",
                "leafCategory": leaf,
                "category": "recipe/季节食/" + leaf,
                "createdAt": now * 1000,
                "sourceType": "migrated",
                "kbSrcId": str(r[6] or ("autotip_" + pub.replace("-", "") + "_diet_article")),
                "tags": tags,
                "sceneTags": [],
                "auditStatus": "",
                "visibility": "family",
                "scope": "family",
                "layer": "public",
                "ownerId": "system",
                "ownerName": "系统",
                "shareScope": "none",
                "stats": {"ref": 0, "replication": 0, "download": 0},
            }
            conn.execute(
                "INSERT OR IGNORE INTO diet_knowledge (id, content, updated_at) VALUES (?,?,?)",
                (str(item_id), _j.dumps(item, ensure_ascii=False), now),
            )
            exist[str(item_id)] = _j.dumps(item, ensure_ascii=False)
            added += 1
        if added or fixed:
            conn.commit()
        if fixed:
            print(f"[V843] 已归档今日一课细分类修正: {fixed} 条")
        return added
    except Exception as exc:
        print(f"[V841] 今日一课归档失败: {exc}")
        return 0

@app.get("/api/diet-knowledge/public")
def _api_dk_public_get():
    """拉取公共层 dietKnowledge（所有设备同步种子/超管更新）"""
    try:
        conn = _dk_conn()
        rows = conn.execute("SELECT id, content, updated_at FROM diet_knowledge ORDER BY updated_at DESC").fetchall()
        items = []
        for r in rows:
            try:
                import json as _j
                item = _j.loads(r[1]) if r[1] else {}
                item['_serverUpdatedAt'] = r[2]
                items.append(item)
            except Exception:
                continue
        return {"success": True, "items": items, "count": len(items)}
    except Exception as e:
        return {"success": False, "error": str(e)}, 500

@app.post("/api/diet-knowledge/public")
def _api_dk_public_upsert(req: dict):
    """超管把本地 public 层条目 POST 到后端（upsert，按 id 合并）"""
    try:
        import json as _j
        items = (req or {}).get("items") or []
        if not items:
            return {"success": False, "error": "items empty"}, 400
        conn = _dk_conn()
        now = int(time.time())
        saved, skipped = 0, 0
        for it in items:
            if not it or not isinstance(it, dict):
                skipped += 1; continue
            _id = str(it.get("id") or "").strip()
            if not _id or _id == "null" or _id == "undefined":
                skipped += 1; continue
            it["layer"] = "public"
            it["ownerId"] = it.get("ownerId") or "system"
            it["ownerName"] = it.get("ownerName") or "系统"
            content_json = _j.dumps(it, ensure_ascii=False)
            conn.execute(
                "INSERT INTO diet_knowledge(id, content, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at",
                (_id, content_json, now)
            )
            saved += 1
        conn.commit()
        return {"success": True, "saved": saved, "skipped": skipped}
    except Exception as e:
        return {"success": False, "error": str(e)}, 500

@app.delete("/api/diet-knowledge/public")
def _api_dk_public_delete(req: dict):
    """超管删除某条公共 dietKnowledge"""
    try:
        ids = (req or {}).get("ids") or [(req or {}).get("id")]
        ids = [str(i) for i in ids if i]
        if not ids:
            return {"success": False, "error": "no ids"}, 400
        conn = _dk_conn()
        placeholders = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM diet_knowledge WHERE id IN ({placeholders})", ids)
        conn.commit()
        return {"success": True, "deleted": len(ids)}
    except Exception as e:
        return {"success": False, "error": str(e)}, 500


# ==============================================================================
# V830j: 分享文库（跨家庭共享）—— 阶段 1：后端接口
# ------------------------------------------------------------------------------
# 架构决策（用户拍板）：
#   1. 前端不直连 Supabase 写共享表，一律走后端接口代理；service_role key 永不进前端。
#   2. 后端当前未配置 SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY，先用本地 SQLite 实现，
#      接口契约与未来 Supabase 版保持一致，后续可无缝迁移。
#   3. AI 只做初审：approve→approved / reject→rejected / manual_review→pending；
#      AI 超时、解析失败、命中医疗食养/药膳/特殊人群关键词 → 一律 pending，绝不自动放行。
#   4. family_alias 由后端生成并清洗，前端只传 region / community，
#      绝不接收也绝不返回家庭名、家庭ID、手机号。
#   5. 路由必须注册在下方 catch-all GET /{path:path} 之前，否则 GET 会被静态回退吞掉。
# ==============================================================================

SHARE_DISCLAIMER = "本内容为家庭饮食经验分享，不能替代医生诊断；孕妇、儿童、慢病患者请遵医嘱。"

_SHARE_AI_SYSTEM = (
    "你是“家肴记”家庭食谱分享社区的内容安全与质量审核员。你的任务是对用户提交分享的食谱进行初审，"
    "决定是否允许进入“分享文库”。\n\n"
    "审核维度（按优先级）：\n"
    "1. 违法违规：不得含有野生动物、保护动物、罂粟壳、毒品、处方药、毒性中药材、烟酒诱导等内容。\n"
    "2. 医疗安全：严禁出现“根治、治愈、降压神方、降糖特效、抗癌、包治百病”等绝对化疗效宣称；"
    "涉及疾病治疗、孕妇、婴幼儿、慢病停药建议的，一律转人工复核。\n"
    "3. 隐私与广告：不得含手机号、微信号、二维码、外链、群号、机构招生/带货广告；"
    "不得泄露他人真实姓名、住址、电话。\n"
    "4. 内容质量：必须有明确菜名、食材、步骤；明显乱码、OCR残片、无实质内容、纯复制搬运无整理价值 → 驳回或转人工。\n"
    "5. 分类合规：菜谱分类应属于“家肴记”现有分类体系；明显错分可给出建议但不作为驳回主因。\n\n"
    "输出严格JSON，不要任何多余文字：\n"
    '{\n'
    '  "decision": "approve | reject | manual_review",\n'
    '  "risk_level": "low | medium | high",\n'
    '  "reasons": ["不超过3条，中文说明"],\n'
    '  "suggested_category": {"main":"", "sub":"", "leaf":""},\n'
    '  "privacy_issues": [],\n'
    '  "medical_claims": []\n'
    '}\n\n'
    "判定规则：\n"
    "- 普通家常菜、食材清晰、无隐私广告无疗效宣称 → approve\n"
    "- 含违规/广告/隐私/明显低质 → reject\n"
    "- 涉及药膳、食疗功效、孕妇/儿童/慢病人群、疗效边界模糊、AI不确定 → manual_review"
)

_SHARE_AI_USER_TMPL = (
    "请审核以下待分享食谱：\n"
    "- 标题：{title}\n"
    "- 分类：{main} > {sub} > {leaf}\n"
    "- 正文：{content}\n"
    "- 结构化食材与步骤：{raw}\n"
    "- 分享者脱敏地区：{alias}\n"
)

_SHARE_DB_SQL = """
CREATE TABLE IF NOT EXISTS shared_knowledge (
    id            TEXT PRIMARY KEY,
    source_id     TEXT NOT NULL DEFAULT '',
    family_id     TEXT NOT NULL DEFAULT '',
    user_id       TEXT DEFAULT '',
    family_alias  TEXT DEFAULT '',
    alias_level   TEXT DEFAULT 'city',
    title         TEXT DEFAULT '',
    title_fp      TEXT DEFAULT '',
    main_category TEXT DEFAULT '',
    sub_category  TEXT DEFAULT '',
    sub2_category TEXT DEFAULT '',
    leaf_category TEXT DEFAULT '',
    category      TEXT DEFAULT '',
    content       TEXT DEFAULT '',
    raw_recipe    TEXT DEFAULT '{}',
    tags          TEXT DEFAULT '[]',
    source_note   TEXT DEFAULT '',
    status        TEXT DEFAULT 'pending',
    reject_reason TEXT DEFAULT '',
    ai_decision   TEXT DEFAULT '',
    ai_risk       TEXT DEFAULT '',
    ai_reasons    TEXT DEFAULT '[]',
    ai_privacy    TEXT DEFAULT '[]',
    ai_medical    TEXT DEFAULT '[]',
    ai_raw        TEXT DEFAULT '',
    shared_at     TEXT DEFAULT '',
    updated_at    TEXT DEFAULT '',
    reviewed_at   TEXT DEFAULT '',
    reviewed_by   TEXT DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sk_family_source ON shared_knowledge(family_id, source_id);
CREATE INDEX IF NOT EXISTS idx_sk_status_time ON shared_knowledge(status, shared_at DESC);
CREATE TABLE IF NOT EXISTS share_submit_quota (
    family_id TEXT NOT NULL,
    day       TEXT NOT NULL,
    cnt       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (family_id, day)
);
"""

_SHARE_LOG_PATH = _FH_DATA_DIR / "share_review_logs.jsonl"
_SHARE_ANON_ALIAS = "来自一个家庭"
# V830j1: 分享文库只开放食谱分类；每家庭每日提交上限（可用环境变量覆盖）
_SHARE_ALLOWED_MAIN = "recipe"
SHARE_DAILY_LIMIT = max(1, int(os.getenv("SHARE_DAILY_LIMIT", "5") or 5))
_SHARE_SOURCE_NOTES = {"网络整理", "家庭原创"}
_SHARE_FAMILY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
# 展示名清洗：只允许纯中文，杜绝门牌号/手机号/英文 ID 混进公开来源地
_SHARE_REGION_RE = re.compile(r"^[\u4e00-\u9fa5]{2,20}$")
_SHARE_COMMUNITY_RE = re.compile(r"^[\u4e00-\u9fa5]{2,20}$")

# 隐私/广告硬拦截（不依赖 AI，服务端兜底）：命中即驳回
_SHARE_PRIVACY_PATTERNS = [
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "手机号"),
    (re.compile(r"(?:微信|微信号|加我|威信|vx|wx)\s*[:：]?\s*[A-Za-z0-9_\-]{4,}", re.IGNORECASE), "微信号"),
    (re.compile(r"(?:qq群|QQ群|群号)\s*[:：]?\s*\d{5,12}", re.IGNORECASE), "群号"),
    (re.compile(r"https?://|www\.", re.IGNORECASE), "外链"),
]

# 兜底转人工：涉及医疗食养 / 药膳 / 特殊人群，AI 即使判 approve 也不放行
_SHARE_FORCE_MANUAL_WORDS = [
    "药膳", "食疗", "食养", "药食同源", "中药", "药材", "草药", "偏方", "秘方",
    "疗效", "功效", "治疗", "治愈", "根治", "特效", "降压", "降糖", "降脂", "抗癌", "消炎",
    "滋补", "补肾", "壮阳", "排毒", "养生",
    "孕妇", "孕期", "哺乳", "婴幼儿", "宝宝", "儿童", "慢病",
    "糖尿病", "高血压", "高血脂", "痛风", "癌症", "肿瘤", "停药", "遵医嘱", "处方",
]


def _shared_kb_db():
    """分享文库 SQLite 连接（首次调用自动建表 + 旧库补列）。"""
    _FH_DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = _sqlite3.connect(str(_FH_DB_PATH), timeout=10)
    conn.row_factory = _sqlite3.Row
    conn.executescript(_SHARE_DB_SQL)
    # 旧库补列：V830k 新增菜名指纹 title_fp（只用于「还有 N 个家庭版本」提示，不参与审核判定）
    # 注意：索引必须在补列之后建，故不放进 _SHARE_DB_SQL（老库 executescript 会先报 no such column）
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(shared_knowledge)").fetchall()}
        if "title_fp" not in cols:
            conn.execute("ALTER TABLE shared_knowledge ADD COLUMN title_fp TEXT DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sk_title_fp ON shared_knowledge(title_fp, status)")
        # 历史数据补算指纹（表很小，命中才更新）
        olds = conn.execute(
            "SELECT id, title FROM shared_knowledge WHERE title_fp IS NULL OR title_fp = '' LIMIT 500"
        ).fetchall()
        for r in olds:
            conn.execute(
                "UPDATE shared_knowledge SET title_fp = ? WHERE id = ?", (_share_title_fp(r["title"]), r["id"])
            )
    except Exception:
        pass
    conn.commit()
    return conn


def _share_log(event: str, payload: Dict[str, Any]) -> None:
    """审核动作审计日志（追加写 JSONL，失败不影响主流程）。"""
    try:
        _FH_DATA_DIR.mkdir(parents=True, exist_ok=True)
        rec: Dict[str, Any] = {"ts": _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S"), "event": event}
        rec.update(payload or {})
        with _SHARE_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _share_build_alias(alias_level: str, region: str, community: str, agree_community: bool) -> Tuple[str, str]:
    """后端生成脱敏展示名，返回 (展示名, 实际生效级别)。

    级别：city（默认，省+市 · 一个家庭）/ community（需用户二次确认）/ anon（仅"来自一个家庭"）。
    任何不合规输入一律降级，绝不把原始字符串透出到公开接口。
    """
    level = (alias_level or "city").strip().lower()
    region = re.sub(r"\s+", "", (region or "").strip())
    community = re.sub(r"\s+", "", (community or "").strip())
    if level == "anon" or not _SHARE_REGION_RE.match(region):
        return _SHARE_ANON_ALIAS, "anon"
    if level == "community" and agree_community and _SHARE_COMMUNITY_RE.match(community):
        return "%s·%s" % (region, community), "community"
    return "%s · 一个家庭" % region, "city"


def _share_privacy_hits(text: str) -> List[str]:
    """返回命中的隐私/广告类型（服务端硬拦截，不依赖 AI）。"""
    hits: List[str] = []
    if not text:
        return hits
    for pat, label in _SHARE_PRIVACY_PATTERNS:
        if pat.search(text):
            hits.append(label)
    return hits


def _share_force_manual_reasons(title: str, content: str, raw_text: str) -> List[str]:
    """返回需要人工确认的原因；空列表表示可按 AI 结论放行。"""
    blob = " ".join([title or "", content or "", raw_text or ""])
    hit = [w for w in _SHARE_FORCE_MANUAL_WORDS if w in blob]
    if hit:
        return ["涉及医疗食养/药膳/特殊人群内容（%s），需人工确认" % "、".join(hit[:3])]
    return []


def _share_json_load(raw: str, default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (json.JSONDecodeError, TypeError):
        return default


# —— V830k: 菜名指纹（title_fp）——
# 用途：跨家庭「同一道菜的不同写法/做法」聚合提示「这道菜还有 N 个家庭版本」。
# 边界：指纹只用于提示，绝不参与审核判定，也不是去重依据（同家庭同 source_id 才是硬去重）；
#       重复食谱不删除、不自动合并，各家版本独立成条；唯一删除路径是超管下架。
_SHARE_TITLE_BRACKETS = re.compile(r"[（(【\[《〈][^）)】\]》〉]*[）)】\]》〉]")
# 同义食材归一（长词优先）
_SHARE_TITLE_SYNONYMS = sorted([
    ("西红柿", "番茄"), ("圣女果", "小番茄"), ("马铃薯", "土豆"), ("洋芋", "土豆"),
    ("鸡蛋", "蛋"), ("鸡子", "蛋"), ("鸡胸脯肉", "鸡胸肉"),
    ("大蒜", "蒜"), ("蒜头", "蒜"), ("生姜", "姜"), ("老姜", "姜"),
    ("小葱", "葱"), ("香葱", "葱"), ("米饭", "饭"), ("面条", "面"),
    ("虾仁", "虾"), ("猪肉", "肉"), ("瘦肉", "肉"), ("五花", "肉"),
], key=lambda kv: -len(kv[0]))
# 做法词 / 口味词 / 版本修饰词（长词优先）：同一道菜换个做法或口味视为「另一个家庭版本」
_SHARE_TITLE_MOD_WORDS = sorted([
    "空气炸锅", "电饭煲", "高压锅", "砂锅", "微波炉", "烤箱",
    "红烧", "清蒸", "干煸", "干锅", "油焖", "蒜蓉", "葱油", "盐焗", "酱爆", "宫保", "鱼香", "糖醋",
    "酸汤", "水煮", "凉拌", "爆炒", "生炒", "熟炒", "软炸", "酥炸", "香煎", "香烤", "白切", "冰镇",
    "麻辣", "香辣", "酸辣", "微辣", "免辣", "不辣", "甜辣", "咸甜", "蒜香", "葱香", "酱香", "五香",
    "家常", "传统", "老式", "正宗", "地道", "秘制", "独家", "私房", "改良", "升级", "复刻",
    "简单", "快手", "懒人", "零失败", "新手", "万能", "好吃", "美味", "鲜香", "营养", "清淡", "少油", "无油",
    "做法", "食谱", "教程", "大全", "配方", "吃法", "版本", "家庭版", "妈妈", "奶奶", "外婆", "姥姥",
    "炒", "烧", "炖", "煮", "蒸", "煎", "炸", "烤", "拌", "焖", "卤", "煲", "煨", "烩", "溜",
    "爆", "扒", "熏", "腌", "泡", "涮", "焗", "煸", "炝", "烹", "熬", "焯", "汆",
    "香", "辣", "麻", "甜", "酸", "咸", "鲜", "的", "之", "版",
], key=lambda w: -len(w))


def _share_title_fp(title: str) -> str:
    """菜名指纹：去括号 → 同义食材归一 → 去做法/口味/修饰词；过短时回退，避免把不同菜聚成一类。"""
    t = (title or "").strip().lower()
    if not t:
        return ""
    t = _SHARE_TITLE_BRACKETS.sub("", t)
    t = re.sub(r"[^0-9a-z\u4e00-\u9fa5]", "", t)
    if not t:
        return ""
    for a, b in _SHARE_TITLE_SYNONYMS:
        t = t.replace(a, b)
    base = t
    for w in _SHARE_TITLE_MOD_WORDS:
        t = t.replace(w, "")
    if len(t) < 2:      # 去掉做法词后只剩一两个字（如「红烧肉」→肉），回退保留做法词，避免误聚
        t = base
    return t[:40]


def _share_row_public(r) -> Dict[str, Any]:
    """公开输出白名单：绝不返回 family_id / user_id / AI 内部字段。"""
    return {
        "id": r["id"],
        "title": r["title"],
        "mainCategory": r["main_category"],
        "subCategory": r["sub_category"],
        "sub2Category": r["sub2_category"],
        "leafCategory": r["leaf_category"],
        "category": r["category"],
        "content": r["content"],
        "rawRecipe": _share_json_load(r["raw_recipe"], {}),
        "tags": _share_json_load(r["tags"], []),
        "familyAlias": r["family_alias"],
        "aliasLevel": r["alias_level"],
        "sourceNote": r["source_note"],
        "status": r["status"],
        "sharedAt": r["shared_at"],
        "disclaimer": SHARE_DISCLAIMER,
    }


def _share_row_admin(r) -> Dict[str, Any]:
    """超管审核视图：在公开字段基础上补 AI 结论与审核记录（仍不含 family_id）。"""
    d = _share_row_public(r)
    d.update({
        "sourceId": r["source_id"],
        "aiDecision": r["ai_decision"],
        "aiRisk": r["ai_risk"],
        "aiReasons": _share_json_load(r["ai_reasons"], []),
        "aiPrivacy": _share_json_load(r["ai_privacy"], []),
        "aiMedical": _share_json_load(r["ai_medical"], []),
        "rejectReason": r["reject_reason"],
        "reviewedAt": r["reviewed_at"],
        "reviewedBy": r["reviewed_by"],
    })
    return d


def _share_similar_counts(conn, fps: List[str]) -> Dict[str, int]:
    """按菜名指纹统计「还有多少个其他家庭版本」（只数 approved，不含自己）。"""
    uniq = [fp for fp in {f for f in (fps or []) if f}]
    if not uniq:
        return {}
    q = ",".join("?" * len(uniq))
    rows = conn.execute(
        "SELECT title_fp, COUNT(*) AS c FROM shared_knowledge WHERE status = 'approved' AND title_fp IN (%s) "
        "GROUP BY title_fp" % q, uniq,
    ).fetchall()
    return {r["title_fp"]: int(r["c"] or 0) for r in rows}


_SHARE_ADMIN_SESSION_TTL = 30 * 24 * 3600  # 超管会话令牌有效期（30 天，前端本机记住免重复输入）


def _share_admin_session_issue() -> str:
    """用 SHARE_ADMIN_TOKEN 作密钥签发带时间戳的会话令牌（HMAC-SHA256）。

    前端超管登录成功后只把会话令牌存 sessionStorage，审核请求带它即可，不必再暴露静态令牌。
    """
    secret = os.getenv("SHARE_ADMIN_TOKEN", "").strip()
    ts = int(time.time())
    sig = _hmac.new(secret.encode("utf-8"), str(ts).encode("utf-8"), _hashlib.sha256).hexdigest()
    return "%d.%s" % (ts, sig)


def _share_admin_session_valid(token: str) -> bool:
    """校验会话令牌：格式 ts.sig、签名匹配、未超过有效期。"""
    secret = os.getenv("SHARE_ADMIN_TOKEN", "").strip()
    tok = (token or "").strip()
    if not secret or "." not in tok:
        return False
    ts_str, _, sig = tok.partition(".")
    try:
        ts = int(ts_str)
    except Exception:
        return False
    if abs(int(time.time()) - ts) > _SHARE_ADMIN_SESSION_TTL:
        return False
    expect = _hmac.new(secret.encode("utf-8"), ts_str.encode("utf-8"), _hashlib.sha256).hexdigest()
    return _secrets.compare_digest(sig, expect)


def _share_admin_ok(token: str) -> bool:
    """超管凭证校验：静态 SHARE_ADMIN_TOKEN 或登录签发的会话令牌；未配置时 fail-closed。"""
    expect = os.getenv("SHARE_ADMIN_TOKEN", "").strip()
    tok = (token or "").strip()
    if not expect or not tok:
        return False
    if _secrets.compare_digest(tok, expect):
        return True
    return _share_admin_session_valid(tok)


def _share_require_admin(token: str) -> None:
    if not os.getenv("SHARE_ADMIN_TOKEN", "").strip():
        raise HTTPException(status_code=503, detail="分享文库审核未配置 SHARE_ADMIN_TOKEN，审核接口已关闭")
    if not _share_admin_ok(token):
        raise HTTPException(status_code=403, detail="管理员令牌无效")


class ShareSubmitReq(BaseModel):
    sourceId: str = Field(..., min_length=1, max_length=80)      # 家庭文库原条目 id（查重依据）
    familyId: str = Field(..., min_length=4, max_length=40)
    userId: str = Field(default="", max_length=64)
    title: str = Field(..., min_length=1, max_length=80)
    mainCategory: str = Field(default="recipe", max_length=40)
    subCategory: str = Field(default="", max_length=40)
    sub2Category: str = Field(default="", max_length=40)
    leafCategory: str = Field(default="", max_length=40)
    category: str = Field(default="", max_length=40)
    content: str = Field(default="", max_length=20000)
    rawRecipe: Dict[str, Any] = Field(default_factory=dict)
    tags: List[str] = Field(default_factory=list)
    sourceNote: str = Field(default="家庭原创", max_length=20)   # 网络整理 / 家庭原创
    aliasLevel: str = Field(default="city", max_length=20)       # city / community / anon
    region: str = Field(default="", max_length=40)               # 省+市，前端传，后端清洗
    community: str = Field(default="", max_length=40)            # 小区名，需 agreeCommunity
    agreeCommunity: bool = False
    agreeCopyright: bool = False
    agreeMedical: bool = False


class ShareReviewReq(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    action: str = Field(..., max_length=20)   # approve / reject / takedown
    reason: str = Field(default="", max_length=300)
    reviewer: str = Field(default="超管", max_length=40)


@app.post("/api/share-knowledge/submit", dependencies=[Depends(check_ai_quota)])
async def share_knowledge_submit(req: ShareSubmitReq, request: Request) -> Dict[str, Any]:
    """分享到分享文库：校验 → 查重 → AI 初审 → 落库（AI 异常一律 pending，绝不自动通过）。"""
    fid = (req.familyId or "").strip()
    if not _SHARE_FAMILY_ID_RE.match(fid):
        return {"ok": False, "error": "家庭身份无效，请重新登录后再分享"}
    if (req.mainCategory or "").strip() != _SHARE_ALLOWED_MAIN:
        raise HTTPException(status_code=400, detail="分享文库当前只开放食谱分类")
    if not (req.agreeCopyright and req.agreeMedical):
        return {"ok": False, "error": "请先勾选版权声明与医疗免责声明"}
    title = (req.title or "").strip()
    content = (req.content or "").strip()
    raw_recipe = req.rawRecipe if isinstance(req.rawRecipe, dict) else {}
    raw_text = json.dumps(raw_recipe, ensure_ascii=False)
    if len(raw_text) > 60000:
        return {"ok": False, "error": "食谱内容过大，请精简后再分享"}
    has_body = len(content) >= 10 or bool(raw_recipe.get("ingredients")) or bool(raw_recipe.get("steps"))
    if not title or not has_body:
        return {"ok": False, "error": "缺少菜名或食材步骤，无法分享"}
    source_note = (req.sourceNote or "").strip()
    if source_note not in _SHARE_SOURCE_NOTES:
        source_note = "家庭原创"
    source_id = (req.sourceId or "").strip()

    conn = _shared_kb_db()
    try:
        # 每家庭每日提交上限（含重复提交与被驳回的提交，防刷屏）
        day = _dt_cls.now().strftime("%Y-%m-%d")
        used = conn.execute(
            "SELECT cnt FROM share_submit_quota WHERE family_id = ? AND day = ?", (fid, day)
        ).fetchone()
        if used and used["cnt"] >= SHARE_DAILY_LIMIT:
            raise HTTPException(
                status_code=429,
                detail="每个家庭每天最多分享 %d 条，请明天再来" % SHARE_DAILY_LIMIT,
            )
        conn.execute(
            "INSERT INTO share_submit_quota (family_id, day, cnt) VALUES (?, ?, 1) "
            "ON CONFLICT(family_id, day) DO UPDATE SET cnt = cnt + 1",
            (fid, day),
        )
        conn.commit()

        existed = conn.execute(
            "SELECT id, status FROM shared_knowledge WHERE family_id = ? AND source_id = ?",
            (fid, source_id),
        ).fetchone()
        if existed and existed["status"] in ("approved", "pending"):
            return {
                "ok": True, "duplicated": True, "id": existed["id"], "status": existed["status"],
                "message": "这条内容已经分享过了，无需重复提交",
            }

        alias, alias_level = _share_build_alias(req.aliasLevel, req.region, req.community, req.agreeCommunity)

        # —— AI 初审（任何异常都转人工，绝不自动放行）——
        ai_decision, ai_risk = "manual_review", ""
        ai_reasons: List[str] = []
        ai_privacy: List[str] = []
        ai_medical: List[str] = []
        ai_raw, ai_error = "", ""
        try:
            user_prompt = _SHARE_AI_USER_TMPL.format(
                title=title[:80],
                main=(req.mainCategory or "").strip()[:40],
                sub=(req.subCategory or "").strip()[:40],
                leaf=(req.leafCategory or req.sub2Category or "").strip()[:40],
                content=content[:6000],
                raw=raw_text[:3000],
                alias=alias,
            )
            ai_raw = (await call_qwen(
                [{"role": "system", "content": _SHARE_AI_SYSTEM},
                 {"role": "user", "content": user_prompt}],
                json_mode=True, max_tokens=800, task_type="share_review", timeout=40.0,
            ))[:4000]
            parsed = extract_json_object(ai_raw)
            decision = str(parsed.get("decision") or "").strip().lower()
            ai_decision = decision if decision in ("approve", "reject", "manual_review") else "manual_review"
            ai_risk = str(parsed.get("risk_level") or "").strip().lower()[:10]
            ai_reasons = [str(x).strip()[:120] for x in (parsed.get("reasons") or []) if str(x).strip()][:3]
            ai_privacy = [str(x).strip()[:80] for x in (parsed.get("privacy_issues") or []) if str(x).strip()][:5]
            ai_medical = [str(x).strip()[:80] for x in (parsed.get("medical_claims") or []) if str(x).strip()][:5]
        except Exception as exc:  # 超时 / 502 / JSON 解析失败 → 兜底转人工
            ai_error = str(getattr(exc, "detail", None) or exc)[:200]
            ai_decision = "manual_review"

        # 隐私/广告硬拦截：标题、正文、结构化食材步骤（rawRecipe）全量扫描
        privacy_hits = _share_privacy_hits(title + "\n" + content + "\n" + raw_text)
        force_reasons = _share_force_manual_reasons(title, content, raw_text)

        if privacy_hits:
            status = "rejected"
            ai_decision = "reject"
            reasons = ["含联系方式或外链（%s）" % "、".join(privacy_hits)] + ai_reasons[:2]
        elif ai_error:
            status = "pending"
            reasons = ["AI 初审未完成（%s），已转人工复核" % ai_error] + ai_reasons[:2]
        elif ai_decision == "reject":
            status = "rejected"
            reasons = ai_reasons or ["AI 初审未通过"]
        elif ai_decision == "approve" and not force_reasons:
            status = "approved"
            reasons = ai_reasons
        else:
            status = "pending"
            reasons = (force_reasons + ai_reasons)[:3] or ["AI 判定需人工复核"]

        reject_reason = "；".join(reasons[:3]) if status == "rejected" else ""
        now = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
        tags = [str(t).strip()[:20] for t in (req.tags or []) if str(t).strip()][:20]
        title_fp = _share_title_fp(title)
        values = (
            title[:80], title_fp, (req.mainCategory or "").strip()[:40], (req.subCategory or "").strip()[:40],
            (req.sub2Category or "").strip()[:40], (req.leafCategory or "").strip()[:40],
            (req.category or "").strip()[:40], content[:20000], raw_text[:60000],
            json.dumps(tags, ensure_ascii=False), source_note, status, reject_reason,
            ai_decision, ai_risk, json.dumps(reasons, ensure_ascii=False),
            json.dumps(ai_privacy, ensure_ascii=False), json.dumps(ai_medical, ensure_ascii=False),
            "", now, now,   # ai_raw 不落库：只保留结构化结论，避免正文原文外泄
        )
        if existed:
            rid = existed["id"]
            conn.execute(
                "UPDATE shared_knowledge SET title=?, title_fp=?, main_category=?, sub_category=?, sub2_category=?, "
                "leaf_category=?, category=?, content=?, raw_recipe=?, tags=?, source_note=?, status=?, "
                "reject_reason=?, ai_decision=?, ai_risk=?, ai_reasons=?, ai_privacy=?, ai_medical=?, "
                "ai_raw=?, shared_at=?, updated_at=?, family_alias=?, alias_level=?, reviewed_at='', reviewed_by='' "
                "WHERE id=?",
                values + (alias, alias_level, rid),
            )
        else:
            rid = "sk_" + _secrets.token_hex(6)
            conn.execute(
                "INSERT INTO shared_knowledge (title, title_fp, main_category, sub_category, sub2_category, leaf_category, "
                "category, content, raw_recipe, tags, source_note, status, reject_reason, ai_decision, ai_risk, "
                "ai_reasons, ai_privacy, ai_medical, ai_raw, shared_at, updated_at, family_alias, alias_level, "
                "id, source_id, family_id, user_id) VALUES (%s)" % ",".join(["?"] * 27),
                values + (alias, alias_level, rid, source_id, fid, (req.userId or "").strip()[:64]),
            )
        conn.commit()
        sim_counts = _share_similar_counts(conn, [title_fp])
    finally:
        conn.close()

    # 审核日志只留结论（id/status/decision/risk/reasons），不存正文原文与家庭标识
    _share_log("submit", {
        "id": rid, "status": status, "decision": ai_decision, "risk": ai_risk, "reasons": reasons,
    })
    message = {
        "approved": "已发布到分享文库",
        "pending": "已提交，等待管理员复核",
        "rejected": "未通过：" + (reject_reason or "内容不符合分享规范"),
    }[status]
    return {
        "ok": True, "duplicated": False, "id": rid, "status": status,
        "decision": ai_decision, "riskLevel": ai_risk, "reasons": reasons,
        "familyAlias": alias, "disclaimer": SHARE_DISCLAIMER, "message": message,
        # 同名/近似菜的其他家庭版本数（仅提示，不合并、不覆盖）
        "similarCount": max(0, sim_counts.get(title_fp or "", 0) - (1 if status == "approved" else 0)),
    }


@app.get("/api/shared-knowledge/list")
@app.get("/shared-knowledge/list", include_in_schema=False)
async def shared_knowledge_list(
    status: str = "approved",
    mainCategory: str = "",
    subCategory: str = "",
    sub2Category: str = "",
    leafCategory: str = "",
    keyword: str = "",
    page: int = 1,
    pageSize: int = 20,
    x_share_admin_token: str = Header(default=""),
) -> Dict[str, Any]:
    """分享文库列表：默认只返回 approved；非 approved 需超管令牌。分页，不一次拉全量。"""
    is_admin = _share_admin_ok(x_share_admin_token)
    status = (status or "approved").strip().lower()
    if status not in ("approved", "pending", "rejected", "all"):
        return {"ok": False, "error": "status 参数不合法"}
    if status != "approved":
        _share_require_admin(x_share_admin_token)
    page = max(1, int(page or 1))
    page_size = min(50, max(1, int(pageSize or 20)))

    where = ["1=1"]
    params: List[Any] = []
    if status != "all":
        where.append("status = ?")
        params.append(status)
    for col, val in (
        ("main_category", mainCategory), ("sub_category", subCategory),
        ("sub2_category", sub2Category), ("leaf_category", leafCategory),
    ):
        val = (val or "").strip()
        if val:
            where.append("%s = ?" % col)
            params.append(val[:40])
    kw = (keyword or "").strip()[:40]
    if kw:
        where.append("(title LIKE ? OR content LIKE ? OR tags LIKE ? OR raw_recipe LIKE ? OR sub_category LIKE ?)")
        like = "%" + kw + "%"
        params.extend([like, like, like, like, like])

    conn = _shared_kb_db()
    try:
        where_sql = " AND ".join(where)
        total = conn.execute("SELECT COUNT(*) FROM shared_knowledge WHERE " + where_sql, params).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM shared_knowledge WHERE " + where_sql + " ORDER BY shared_at DESC LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
        sim_counts = _share_similar_counts(conn, [r["title_fp"] for r in rows])
    finally:
        conn.close()

    items = []
    for r in rows:
        it = _share_row_admin(r) if is_admin else _share_row_public(r)
        # 同指纹的其他家庭版本数（只统计 approved 且排除自己）
        it["similarCount"] = max(0, sim_counts.get(r["title_fp"] or "", 0) - (1 if r["status"] == "approved" else 0))
        items.append(it)
    return {
        "ok": True, "items": items, "total": total, "page": page, "pageSize": page_size,
        "hasMore": page * page_size < total, "disclaimer": SHARE_DISCLAIMER,
    }


@app.get("/api/shared-knowledge/detail")
@app.get("/shared-knowledge/detail", include_in_schema=False)
async def shared_knowledge_detail(
    id: str = "",
    x_share_admin_token: str = Header(default=""),
) -> Dict[str, Any]:
    """分享文库详情：非 approved 仅超管可见（避免探测未上架内容）。"""
    rid = (id or "").strip()
    if not rid:
        return {"ok": False, "error": "缺少 id"}
    conn = _shared_kb_db()
    try:
        row = conn.execute("SELECT * FROM shared_knowledge WHERE id = ?", (rid,)).fetchone()
        sim_counts = _share_similar_counts(conn, [row["title_fp"]] if row else [])
        similar: List[Dict[str, Any]] = []
        if row and (row["title_fp"] or ""):
            # 同一道菜的其他家庭版本（只列 approved，只给脱敏字段，最多 10 条）
            for s in conn.execute(
                "SELECT id, title, family_alias, shared_at FROM shared_knowledge "
                "WHERE status = 'approved' AND title_fp = ? AND id != ? ORDER BY shared_at DESC LIMIT 10",
                (row["title_fp"], rid),
            ).fetchall():
                similar.append({
                    "id": s["id"], "title": s["title"],
                    "familyAlias": s["family_alias"], "sharedAt": s["shared_at"],
                })
    finally:
        conn.close()
    if not row:
        return {"ok": False, "error": "内容不存在或已下架"}
    is_admin = _share_admin_ok(x_share_admin_token)
    if row["status"] != "approved" and not is_admin:
        return {"ok": False, "error": "内容不存在或已下架"}
    item = _share_row_admin(row) if is_admin else _share_row_public(row)
    item["similarCount"] = max(0, sim_counts.get(row["title_fp"] or "", 0) - (1 if row["status"] == "approved" else 0))
    return {"ok": True, "item": item, "similar": similar, "disclaimer": SHARE_DISCLAIMER}


@app.post("/api/shared-knowledge/review", include_in_schema=False)
async def shared_knowledge_review(
    req: ShareReviewReq,
    x_share_admin_token: str = Header(default=""),
) -> Dict[str, Any]:
    """超管审核：通过 / 驳回 / 下架（approved→rejected）。记录 reviewed_by、reviewed_at 与操作日志。"""
    _share_require_admin(x_share_admin_token)
    action = (req.action or "").strip().lower()
    if action not in ("approve", "reject", "takedown"):
        return {"ok": False, "error": "action 只能是 approve / reject / takedown"}
    reason = (req.reason or "").strip()[:300]
    if action in ("reject", "takedown") and not reason:
        return {"ok": False, "error": "驳回或下架必须填写原因"}
    new_status = "approved" if action == "approve" else "rejected"
    now = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = _shared_kb_db()
    try:
        row = conn.execute("SELECT id, status FROM shared_knowledge WHERE id = ?", (req.id.strip(),)).fetchone()
        if not row:
            return {"ok": False, "error": "内容不存在"}
        conn.execute(
            "UPDATE shared_knowledge SET status=?, reject_reason=?, reviewed_at=?, reviewed_by=?, updated_at=? WHERE id=?",
            (new_status, "" if action == "approve" else reason, now, (req.reviewer or "超管").strip()[:40], now, row["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    _share_log("review", {
        "id": row["id"], "action": action, "from": row["status"], "to": new_status,
        "reason": reason, "reviewer": (req.reviewer or "超管").strip()[:40],
    })
    return {"ok": True, "id": row["id"], "status": new_status, "reviewedAt": now}


@app.post("/api/shared-knowledge/update", include_in_schema=False)
async def shared_knowledge_update(
    req: Dict[str, Any],
    x_share_admin_token: str = Header(default=""),
) -> Dict[str, Any]:
    """V830k9: 超管在审核页直接改标题/正文（改完再通过）。只改内容，不改审核状态。"""
    _share_require_admin(x_share_admin_token)
    sid = str((req or {}).get("id") or "").strip()
    title = str((req or {}).get("title") or "").strip()
    content = str((req or {}).get("content") or "").strip()
    if not sid:
        return {"ok": False, "error": "缺少 id"}
    if not title or not content:
        return {"ok": False, "error": "标题和正文不能为空"}
    if len(title) > 60 or len(content) > 8000:
        return {"ok": False, "error": "标题不超过 60 字、正文不超过 8000 字"}
    now = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = _shared_kb_db()
    try:
        row = conn.execute("SELECT id FROM shared_knowledge WHERE id = ?", (sid,)).fetchone()
        if not row:
            return {"ok": False, "error": "内容不存在"}
        conn.execute(
            "UPDATE shared_knowledge SET title=?, title_fp=?, content=?, updated_at=? WHERE id=?",
            (title, _share_title_fp(title), content, now, sid),
        )
        conn.commit()
    finally:
        conn.close()

    _share_log("update", {"id": sid, "title_len": len(title), "content_len": len(content)})
    return {"ok": True, "id": sid, "updatedAt": now}


@app.post("/api/shared-knowledge/admin-login", include_in_schema=False)
async def shared_knowledge_admin_login(req: Dict[str, Any]) -> Dict[str, Any]:
    """V830k7: 超管口令登录——口令即 SHARE_ADMIN_TOKEN（服务端校验），通过后签发会话令牌。

    前端不再硬编码口令；登录成功后审核接口用会话令牌鉴权，不再要求单独输入令牌。
    V830ka: 会话令牌有效期由 8 小时改为 30 天，前端本机记住，期间免重复输入口令。
    """
    secret = os.getenv("SHARE_ADMIN_TOKEN", "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="分享文库审核未配置 SHARE_ADMIN_TOKEN，审核接口已关闭")
    pwd = str((req or {}).get("password") or "").strip()
    if not pwd or not _secrets.compare_digest(pwd, secret):
        raise HTTPException(status_code=403, detail="口令无效")
    return {"ok": True, "sessionToken": _share_admin_session_issue(), "expiresIn": _SHARE_ADMIN_SESSION_TTL}


@app.get("/api/shared-knowledge/status")
@app.get("/shared-knowledge/status", include_in_schema=False)
async def shared_knowledge_status(ids: str = "") -> Dict[str, Any]:
    """V830k: 已收藏条目的原分享状态批量核对（最多 50 个 id）。

    只回 approved / off 两种值，不泄露未上架内容；未命中的 id 视为 off（原分享已删除）。
    """
    id_list = [x.strip() for x in (ids or "").split(",") if x.strip()][:50]
    if not id_list:
        return {"ok": True, "map": {}}
    conn = _shared_kb_db()
    try:
        q = ",".join("?" * len(id_list))
        rows = conn.execute(
            "SELECT id, status FROM shared_knowledge WHERE id IN (%s)" % q, id_list
        ).fetchall()
    finally:
        conn.close()
    return {"ok": True, "map": {r["id"]: ("approved" if r["status"] == "approved" else "off") for r in rows}}


# ========== 前端静态文件托管（用于 TRAE 预览面板直接打开 APP） ==========
BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

# V892: 公测订阅 GET 路由必须注册在 catch-all 之前，否则被 /{path:path} 抢先 404
BETA_SUBSCRIBE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "beta_subscribes.json")

@app.get("/api/beta-subscribe/list")
async def beta_subscribe_list() -> Dict[str, Any]:
    """超管：列出全部公测订阅记录（联系方式脱敏）。"""
    try:
        arr = []
        if os.path.exists(BETA_SUBSCRIBE_PATH):
            with open(BETA_SUBSCRIBE_PATH, encoding="utf-8") as f:
                arr = json.load(f)
        for rec in arr:
            c = rec.get("contact", "")
            if len(c) >= 7 and c[:1].isdigit():
                rec["contactMasked"] = c[:3] + "****" + c[-4:] if len(c) >= 7 else c
            elif c:
                rec["contactMasked"] = c[:2] + "***"
            else:
                rec["contactMasked"] = "（未填）"
        return {"ok": True, "total": len(arr), "records": arr}
    except Exception as e:
        return {"ok": False, "error": str(e), "records": []}

if FRONTEND_DIR.exists():
    @app.get("/app", include_in_schema=False)
    async def serve_app_home():
        """APP 首页入口：在 TRAE 中间预览栏直接访问即可打开家肴记 APP。"""
        index_path = FRONTEND_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="前端文件不存在")
        return FileResponse(index_path, media_type="text/html", headers={"Cache-Control": "no-store"})

    # 前端静态文件：用 catch-all GET 而非 app.mount("/")，避免 mount 抢掉所有 API 路由
    @app.get("/{path:path}", include_in_schema=False)
    async def serve_frontend(path: str):
        """静态文件服务：API 路由优先匹配，未命中时回退到前端文件。"""
        # 空路径或根路径 → index.html
        if not path or path == "":
            index_path = FRONTEND_DIR / "index.html"
            if index_path.exists():
                return FileResponse(index_path, media_type="text/html", headers={"Cache-Control": "no-store"})
        # 检查是否是已注册的 API 路径（跳过）
        api_paths = {
            "health", "chat", "plan", "recommend-restaurants", "recommend-dishes", "parse", "parse_voice", "parse_link",
            "recognize_ingredients", "explore-ingredient", "generate-ingredient", "app",
            "docs", "redoc", "openapi.json", "docs/oauth2-redirect"
        }
        if path in api_paths:
            raise HTTPException(status_code=404, detail="Not Found")
        # API 前缀一律不落 SPA：未命中具体路由时返回 404，避免前端拿到 HTML 当 JSON 解析
        if path.startswith("api/") or path.startswith("ai/"):
            raise HTTPException(status_code=404, detail="Not Found")
        # 尝试找前端目录下的文件
        file_path = FRONTEND_DIR / path
        if file_path.exists() and file_path.is_file():
            return FileResponse(file_path)
        # 都没找到 → 返回 index.html（SPA fallback）
        index_path = FRONTEND_DIR / "index.html"
        if index_path.exists():
            return FileResponse(index_path, media_type="text/html", headers={"Cache-Control": "no-store"})
        raise HTTPException(status_code=404, detail="Not Found")
else:
    @app.get("/app", include_in_schema=False)
    async def serve_app_home():
        raise HTTPException(status_code=404, detail="frontend 目录不存在")


# ========== V137: localStorage 数据迁移（换端口 8010→8011 后旧源数据中转） ==========
MIGRATION_FILE = Path(__file__).parent / "data_migration.json"

class MigrationPayload(BaseModel):
    payload: Dict[str, Any]

@app.post("/api/migration/upload", include_in_schema=False)
async def migration_upload(req: MigrationPayload):
    """8010 源页面把本源 localStorage 快照上传到服务端暂存。"""
    try:
        MIGRATION_FILE.write_text(json.dumps(req.payload, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "keys": len(req.payload)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/migration/download", include_in_schema=False)
async def migration_download():
    """8011 源页面拉取暂存的旧数据快照（用POST避开先注册的GET catch-all静态路由）。"""
    if MIGRATION_FILE.exists():
        try:
            return json.loads(MIGRATION_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


# ========== V138: 天气代理接口（和风天气，POST /api/weather） ==========
import time as _wx_time

QWEATHER_API_KEY = os.environ.get("QWEATHER_API_KEY", "").strip()
# 和风 2024-08 后新注册项目须用专属 API Host（控制台查看，形如 abc123.re.qweatherapi.com）；
# 旧域名 devapi.qweather.com 对新 Key 返回 403。QWEATHER_API_HOST 留空则用旧域名（兼容老 Key）。
_wx_host = os.environ.get("QWEATHER_API_HOST", "").strip().rstrip("/")
if _wx_host and not _wx_host.startswith("http"):
    _wx_host = "https://" + _wx_host
# 免费开发版 Key 的 GeoAPI 走 devapi 域名（geoapi.qweather.com 为付费版专属，免费 Key 请求 404）
QWEATHER_GEO_URL = (_wx_host + "/geo/v2/city/lookup") if _wx_host else "https://devapi.qweather.com/geo/v2/city/lookup"
QWEATHER_7D_URL = (_wx_host + "/v7/weather/7d") if _wx_host else "https://devapi.qweather.com/v7/weather/7d"
_WEATHER_CACHE: Dict[str, Dict[str, Any]] = {}  # "city|days" -> {"ts": 时间戳, "data": 响应}
_WEATHER_CACHE_TTL = 3 * 3600  # 3 小时
_WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


class WeatherRequest(BaseModel):
    city: str
    days: int = 7


def _weather_error(detail: str = "") -> Dict[str, str]:
    """统一降级响应：error 固定文案，detail 带原因，不抛异常不阻塞主流程。"""
    err: Dict[str, str] = {"error": "天气获取失败"}
    if detail:
        err["detail"] = detail[:120]
    return err


def _wx_int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _wx_float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _summarize_weather(daily: List[Dict[str, Any]]) -> str:
    """本地规则拼接一句话摘要（不调 AI）：未来N天以X为主，周X有降水，气温A-B°C。"""
    if not daily:
        return ""
    from collections import Counter
    texts = [str(d.get("textDay") or "").strip() for d in daily if d.get("textDay")]
    mode_text = Counter(texts).most_common(1)[0][0] if texts else ""
    try:
        tmin = min(int(d["tempMin"]) for d in daily if d.get("tempMin") is not None)
        tmax = max(int(d["tempMax"]) for d in daily if d.get("tempMax") is not None)
        temp_part = f"气温{tmin}-{tmax}°C"
    except (ValueError, TypeError):
        temp_part = ""
    rain_days: List[str] = []
    for d in daily:
        t = str(d.get("textDay") or "") + str(d.get("textNight") or "")
        if "雨" in t or "雪" in t:
            try:
                from datetime import datetime as _dt
                wd = _WEEKDAY_CN[_dt.strptime(str(d.get("date")), "%Y-%m-%d").weekday()]
                if wd not in rain_days:
                    rain_days.append(wd)
            except (ValueError, TypeError):
                pass
    n = len(daily)
    parts = []
    if mode_text:
        parts.append(f"未来{n}天以{mode_text}为主" if n > 1 else f"今天{mode_text}")
    if rain_days:
        parts.append("、".join(rain_days[:3]) + "有降水")
    if temp_part:
        parts.append(temp_part)
    return "，".join(parts)


@app.post("/api/weather")
async def api_weather(req: WeatherRequest):
    """天气代理：前端同源调用，避免暴露 Key 与 CORS；同城市 3 小时内存缓存；任何失败返回 error 字段。"""
    city = (req.city or "").strip()
    if not city:
        return _weather_error("城市不能为空")
    try:
        days = max(1, min(7, int(req.days or 7)))
    except (TypeError, ValueError):
        days = 7

    # 1) 缓存命中：3 小时内同城市+天数直接返回
    cache_key = f"{city}|{days}"
    now = _wx_time.time()
    hit = _WEATHER_CACHE.get(cache_key)
    if hit and now - hit.get("ts", 0) < _WEATHER_CACHE_TTL:
        return hit["data"]

    daily_out = []
    city_name = city

    # ========== 主方案：和风天气 ==========
    qw_ok = False
    if QWEATHER_API_KEY:
        headers = {"X-QW-Api-Key": QWEATHER_API_KEY}
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                geo = await client.get(
                    QWEATHER_GEO_URL,
                    params={"location": city, "number": 1, "lang": "zh"},
                    headers=headers,
                )
                geo.raise_for_status()
                geo_data = geo.json()
                if geo_data.get("code") == "200" and geo_data.get("location"):
                    location_id = str(geo_data["location"][0].get("id") or "")
                    city_name = str(geo_data["location"][0].get("name") or city)
                    wx = await client.get(
                        QWEATHER_7D_URL,
                        params={"location": location_id, "lang": "zh"},
                        headers=headers,
                    )
                    wx.raise_for_status()
                    wx_data = wx.json()
                    if wx_data.get("code") == "200" and wx_data.get("daily"):
                        for d in wx_data.get("daily", [])[:days]:
                            daily_out.append({
                                "date": str(d.get("fxDate") or ""),
                                "textDay": str(d.get("textDay") or ""),
                                "textNight": str(d.get("textNight") or ""),
                                "tempMax": _wx_int(d.get("tempMax")),
                                "tempMin": _wx_int(d.get("tempMin")),
                                "humidity": _wx_int(d.get("humidity")),
                                "precip": _wx_float(d.get("precip")),
                                "windScale": str(d.get("windScaleDay") or ""),
                            })
                        qw_ok = True
        except Exception:
            pass  # 和风失败不报错，直接走备用

    # ========== 备用方案：Open-Meteo（完全免费，无 Key） ==========
    if not qw_ok:
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                # 先用 Nominatim 地理编码（OpenStreetMap，免费）
                geo_resp = await client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={"q": city, "format": "json", "limit": 1, "accept-language": "zh-CN"},
                    headers={"User-Agent": "Jiayaoji/1.0"},
                )
                geo_resp.raise_for_status()
                geo_json = geo_resp.json()
                if not geo_json:
                    return _weather_error(f"未找到城市: {city}")
                lat = float(geo_json[0]["lat"])
                lon = float(geo_json[0]["lon"])
                city_name = str(geo_json[0].get("display_name") or city).split(",")[0].strip()
                # Open-Meteo 7天预报
                wx_resp = await client.get(
                    "https://api.open-meteo.com/v1/forecast",
                    params={
                        "latitude": lat, "longitude": lon,
                        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,relative_humidity_2m_mean",
                        "timezone": "auto", "forecast_days": days,
                    },
                )
                wx_resp.raise_for_status()
                wx_json = wx_resp.json()
                daily = wx_json.get("daily", {})
                times = daily.get("time", [])
                for i in range(len(times)):
                    daily_out.append({
                        "date": str(times[i]),
                        "textDay": _wx_wmo_text(daily.get("weather_code", [0])[i]),
                        "textNight": _wx_wmo_text(daily.get("weather_code", [0])[i]),
                        "tempMax": _wx_int(daily.get("temperature_2m_max", [0])[i]),
                        "tempMin": _wx_int(daily.get("temperature_2m_min", [0])[i]),
                        "humidity": _wx_int(daily.get("relative_humidity_2m_mean", [50])[i]),
                        "precip": _wx_float(daily.get("precipitation_sum", [0])[i]),
                        "windScale": "",
                    })
        except Exception as exc:
            return _weather_error(str(exc))

    if not daily_out:
        return _weather_error("预报数据为空")

    result = {"city": city_name, "daily": daily_out, "summary": _summarize_weather(daily_out)}
    _WEATHER_CACHE[cache_key] = {"ts": now, "data": result}
    if len(_WEATHER_CACHE) > 50:
        oldest = min(_WEATHER_CACHE.items(), key=lambda kv: kv[1].get("ts", 0))[0]
        _WEATHER_CACHE.pop(oldest, None)
    return result


def _wx_wmo_text(code: int) -> str:
    """Open-Meteo WMO weather code → 中文天气描述"""
    try:
        c = int(code)
    except (TypeError, ValueError):
        return ""
    mapping = {
        0: "晴", 1: "晴", 2: "多云", 3: "阴",
        45: "雾", 48: "雾",
        51: "小雨", 53: "小雨", 55: "中雨", 56: "小雨", 57: "中雨",
        61: "小雨", 63: "中雨", 65: "大雨", 66: "小雨", 67: "大雨",
        71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
        80: "阵雨", 81: "中阵雨", 82: "大暴雨",
        85: "阵雪", 86: "大阵雪",
        95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "大雷暴",
    }
    return mapping.get(c, "")


# ========== V139: 食养堂每日一课（POST /api/daily-tip） ==========
# 同一家庭同一天只生成一次，内存缓存到当天 23:59（键 "familyId|date"）
_DAILY_TIP_CACHE: Dict[str, Dict[str, Any]] = {}

_DAILY_TIP_SYSTEM = (
    "你是家庭饮食知识编辑。请为今天的家庭推送一条食养知识。\n\n"
    "### 选题优先级\n"
    "1. 如果今天或明天是节气 → 讲该节气的饮食讲究\n"
    "2. 如果今天有显著天气变化（降温>5°C、高温>32°C、雨雪）→ 讲对应饮食\n"
    "3. 如果都没有 → 讲当季食材或家常烹饪技巧\n\n"
    "### 内容要求\n"
    "1. 标题：15字以内，有悬念或画面感\n"
    "2. 摘要：60字以内，卡片展示用\n"
    "3. 正文：200-300字，口语化，像和老朋友聊天\n"
    "4. 小贴士：2条，每条20字以内\n"
    "5. 可关联 1-2 种当季食材\n\n"
    "### 严格禁止\n"
    "- 禁止使用：治疗、治愈、改善、降低、预防、功效、食养、润肺、止咳、降三高、祛湿\n"
    "- 禁止提及任何疾病名称\n"
    "- 禁止承诺健康效果\n"
    "- 禁止\"XX能治XX\"的句式\n\n"
    "### 返回格式\n"
    "严格 JSON，不要任何解释性文字，格式：\n"
    '{"category":"节气食养","title":"","summary":"","content":"",'
    '"tips":["",""],"relatedIngredients":[""]}'
)

# 输出侧禁用词（与 prompt 双保险；V139 规格 11 词）
_DAILY_TIP_BANNED = ["治疗", "治愈", "改善", "降低", "预防", "功效", "食养", "润肺", "止咳", "降三高", "祛湿"]


def _strip_banned_words(text: str) -> str:
    for w in _DAILY_TIP_BANNED:
        text = text.replace(w, "")
    return text


def _clean_daily_tip(data: Dict[str, Any]) -> Dict[str, Any]:
    """归一化 AI 返回的每日一课内容：字段齐全、清洗禁用词、限长。"""
    title = _strip_banned_words(str(data.get("title") or "").strip())[:20]
    summary = _strip_banned_words(str(data.get("summary") or "").strip())[:70]
    content = _strip_banned_words(str(data.get("content") or "").strip())
    tips = []
    for t in (data.get("tips") or [])[:2]:
        t = _strip_banned_words(str(t).strip())
        if t:
            tips.append(t[:25])
    related = [str(x).strip()[:10] for x in (data.get("relatedIngredients") or [])[:2] if str(x).strip()]
    category = str(data.get("category") or "节气食养").strip()[:10] or "节气食养"
    return {"category": category, "title": title, "summary": summary,
            "content": content, "tips": tips, "relatedIngredients": related}


def _daily_tip_expire_ts(date_str: str) -> float:
    """缓存有效期：当天 23:59:59（date 非法时退化为 24 小时）。"""
    try:
        import datetime as _dt
        day = _dt.datetime.strptime(date_str, "%Y-%m-%d")
        return day.replace(hour=23, minute=59, second=59).timestamp()
    except (ValueError, TypeError):
        return time.time() + 86400


class DailyTipRequest(BaseModel):
    date: str
    familyId: str = ""
    city: str = ""
    familyBrief: str = ""
    solarTerm: str = ""
    weather: Optional[Dict[str, Any]] = None
    variant: int = 0  # V139: "换一条"用，0=默认（缓存键兼容原规格 daily_tip_${familyId}_${date}）
    subscriptionPlan: Optional[str] = None  # V199/V202: 订阅 tier（basic/premium），后端追加专属 Prompt
    needTags: Optional[List[str]] = None  # V202: premium 全家桶套餐下勾选的家庭需求（婴儿/老人/增高/体育生/康养），动态追加人群 Prompt


# V199: 订阅专属 Prompt 段——按套餐类型追加不同的侧重指令
# 注意：必须与 _DAILY_TIP_SYSTEM 的「禁止疾病名称/医疗词汇」条款兼容，
# 因此慢病关怀一律用生活化表述（低盐低糖、长辈适量、不宜多吃），不得出现疾病名。
# V199.1 提高 prompt 版本号，缓存键带上它 → 改动措辞后旧缓存自动失效
_SUBSCRIPTION_PROMPT_VER = "v4"  # V202: 双轨 tier + 动态 needTags
_SUBSCRIPTION_PROMPT_SEGMENTS = {
    # V202: 基础服务——日常营养建议，无特殊人群定制
    "basic": (
        "【订阅专享：基础服务】\\n"
        "- 内容聚焦家庭日常三餐营养建议，语气亲切实用，适合普通家庭参考\\n"
        "- tips 侧重食材选择/搭配/储存的生活化小技巧\\n"
    ),
    # V202: 全家桶订阅——动态叠加 needTags 人群段
    "premium": (
        "【订阅专享：全家桶订阅】\\n"
        "- 内容必须紧扣该家庭勾选的特殊人群需求（详见下文【家庭需求绑定】段）\\n"
        "- 正文必须明确指出 2-3 个与家庭需求匹配的实操建议或食材选择要点\\n"
        "- 语气严谨克制，避免空泛的养生话术\\n"
    ),
}

# V202: premium 全家桶下 needTags 命中时追加的人群专属 Prompt 段
_SUBSCRIPTION_NEED_PROMPT_SEGMENTS = {
    "婴儿": (
        "- 婴儿（0-3岁辅食）：正文中必须包含 1-2 条适合婴儿初次添加的泥糊状辅食建议，"
        "标注「初次添加请少量尝试，观察 3 天」，不得推荐含有蜂蜜/盐/糖的辅食，不得提及牛奶（1岁以下）\\n"
    ),
    "老人": (
        "- 老人（慢病/软食）：正文必须列出 2-3 种「不宜多吃」的食材或调味方式（如腌制品、浓汤宝、糖醋做法），"
        "末尾必须有一行以「⚠️ 留意：」开头的生活化提醒（少盐/少糖/少油/适量/少吃），不得出现疾病名称\\n"
    ),
    "增高": (
        "- 发育期青少年增高：内容需提到高蛋白/高钙食材的搭配，以及有助于长高的作息/运动小提示，"
        "避免推荐容易饱腹感强但营养密度低的食物\\n"
    ),
    "体育生": (
        "- 体育生（高能/增肌）：正文至少标注 2 处食材的大致每 100g 热量范围，"
        "tips 第 1 条必须给出「推荐摄入时段」（如训练前 1h / 训练后 30min）\\n"
    ),
    "康养": (
        "- 康养恢复（术后/血虚/孕妇）：内容侧重清淡易消化、补气养血类食材的温和做法，"
        "避免寒凉生冷、辛辣刺激食材的推荐，语气平和克制\\n"
    ),
}

# V199.3/V202: 硬性格式要求放在 user 轮次（system 里规则过多时模型容易漏）
_SUBSCRIPTION_USER_REQUIREMENTS = {
    "basic": "【输出硬要求】tips 数组第 1 条必须是生活化小技巧，20 字以内。",
    "premium": (
        "【输出硬要求】正文必须明确列出 2-3 条与该家庭需求匹配的实操建议；"
        "正文最后一句话必须单独成段、以「⚠️ 留意：」开头，内容与勾选的家庭需求相关，"
        "只许用生活化表述，不得出现任何疾病名称。"
    ),
}


# ========== V295: 手机号 + 短信验证码登录（双轨制，预留真实短信网关） ==========
import random as _sms_random

_SMS_TTL_SECONDS = 300          # 验证码有效期 5 分钟
_SMS_TOKEN_TTL_SECONDS = 7 * 86400
_SMS_CODES: Dict[str, Dict[str, Any]] = {}    # phone -> {code, expireAt, sentAt}
_SMS_LAST_SENT: Dict[str, int] = {}            # phone -> 上次发送时间戳（独立记录，校验通过后仍保留冷却）
_SMS_TOKENS: Dict[str, Dict[str, Any]] = {}   # token -> {phone, expireAt}
_SMS_SEND_INTERVAL = 60         # 同号重发间隔（秒）
# V313: 第三次测试专用手机号——未接入真实短信网关（mock）时固定下发 123456，方便人工测试
_SMS_TEST_PHONES = {"13800000001", "13800000002", "13800000003", "13800000004"}


class SendSmsRequest(BaseModel):
    phone: str


class VerifySmsRequest(BaseModel):
    phone: str
    code: str


def _sms_phone(phone: str) -> str:
    """归一化手机号：仅保留数字。"""
    return re.sub(r"\D", "", str(phone or ""))


def _sms_send_via_provider(phone: str, code: str) -> bool:
    """真实短信发送占位。

    # TODO: 接入阿里云/云片网 API 发送短信
    接入时在此实现（签名/模板/参数），成功返回 True、失败返回 False；
    当前未接入，一律返回 False，由接口层回退为「模拟发送」并返回 mockCode。
    """
    return False


@app.post("/api/auth/send-sms")
async def send_sms(req: SendSmsRequest) -> Dict[str, Any]:
    """发送短信验证码：生成 6 位随机码，内存暂存 5 分钟。"""
    phone = _sms_phone(req.phone)
    if not re.fullmatch(r"1\d{10}", phone):
        return {"success": False, "message": "请输入正确的 11 位手机号"}

    now = int(time.time())
    last = int(_SMS_LAST_SENT.get(phone) or 0)
    if last and now - last < _SMS_SEND_INTERVAL:
        left = _SMS_SEND_INTERVAL - (now - last)
        return {"success": False, "message": f"请 {left} 秒后再获取", "retryAfter": left}

    code = f"{_sms_random.randint(0, 999999):06d}"
    _SMS_CODES[phone] = {"code": code, "expireAt": now + _SMS_TTL_SECONDS, "sentAt": now}
    _SMS_LAST_SENT[phone] = now

    delivered = _sms_send_via_provider(phone, code)
    if not delivered and phone in _SMS_TEST_PHONES:
        # V313: 测试号固定验证码 123456（仅 mock 模式下生效，接入真实网关后此逻辑自动失效）
        code = "123456"
        _SMS_CODES[phone] = {"code": code, "expireAt": now + _SMS_TTL_SECONDS, "sentAt": now}
    # 清理过期验证码，避免内存无限增长
    for p, v in list(_SMS_CODES.items()):
        if int(v.get("expireAt") or 0) <= now:
            _SMS_CODES.pop(p, None)

    resp: Dict[str, Any] = {"success": True, "expiresIn": _SMS_TTL_SECONDS, "provider": "sms" if delivered else "mock"}
    if not delivered:
        resp["mockCode"] = code   # 未接短信网关时的测试用返回（接入真实短信后应删除）
    return resp


@app.post("/api/auth/verify-sms")
async def verify_sms(req: VerifySmsRequest) -> Dict[str, Any]:
    """校验短信验证码：匹配且未过期则发放登录 token。"""
    phone = _sms_phone(req.phone)
    code = re.sub(r"\D", "", str(req.code or ""))
    now = int(time.time())
    rec = _SMS_CODES.get(phone)
    if not rec:
        return {"success": False, "message": "请先获取验证码"}
    if int(rec.get("expireAt") or 0) <= now:
        _SMS_CODES.pop(phone, None)
        return {"success": False, "message": "验证码已过期，请重新获取"}
    if str(rec.get("code")) != code:
        return {"success": False, "message": "验证码错误"}

    _SMS_CODES.pop(phone, None)   # 一次性使用
    token = uuid.uuid4().hex
    _SMS_TOKENS[token] = {"phone": phone, "expireAt": now + _SMS_TOKEN_TTL_SECONDS}
    return {"success": True, "token": token, "phone": phone}


# ========== V876: 公测订阅记录（一键领取一年食养会员，落盘供超管查/导出） ==========
BETA_SUBSCRIBE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "beta_subscribes.json")

class BetaSubscribeLog(BaseModel):
    familyId: str = Field("", max_length=32)
    familyName: str = Field("", max_length=40)
    source: str = Field("", max_length=20)
    claimedAt: int = 0
    expireAt: int = 0
    contact: str = Field("", max_length=50)
    version: str = Field("", max_length=40)

@app.post("/api/beta-subscribe/log")
async def beta_subscribe_log(req: BetaSubscribeLog) -> Dict[str, Any]:
    """记录公测订阅领取（家庭码/来源/到期日/选填联系方式），超管后台可查可导出。"""
    try:
        rec = {
            "familyId": (req.familyId or "").strip()[:32],
            "familyName": (req.familyName or "").strip()[:40],
            "source": (req.source or "").strip()[:20],
            "claimedAt": int(req.claimedAt or 0),
            "expireAt": int(req.expireAt or 0),
            "contact": (req.contact or "").strip()[:50],
            "version": (req.version or "").strip()[:40],
        }
        arr = []
        if os.path.exists(BETA_SUBSCRIBE_PATH):
            try:
                with open(BETA_SUBSCRIBE_PATH, encoding="utf-8") as f:
                    arr = json.load(f)
            except (OSError, ValueError):
                arr = []
        arr.append(rec)
        with open(BETA_SUBSCRIBE_PATH, "w", encoding="utf-8") as f:
            json.dump(arr, f, ensure_ascii=False, indent=2)
        return {"ok": True, "total": len(arr)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/daily-tip", dependencies=[Depends(check_ai_quota)])
async def daily_tip(req: DailyTipRequest) -> Dict[str, Any]:
    """食养堂每日一课：按 节气>天气>当季食材 优先级生成，同家庭同日仅生成一次。"""
    date_str = (req.date or "").strip()
    family_id = (req.familyId or "default").strip()[:32]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        return {"error": "日期格式应为 YYYY-MM-DD"}

    sub_plan = (req.subscriptionPlan or "").strip()
    # V199: 订阅类型必须进缓存键——否则用户先未订阅访问（缓存一条非订阅 tip），
    # 再订阅会命中旧缓存、拿不到 subscriptionExclusive=true 的内容
    need_tags = [str(t).strip() for t in (req.needTags or []) if str(t).strip()]
    need_tags_for_cache = "|".join(sorted(set(need_tags)))
    cache_key = f"{family_id}|{date_str}|{max(0, int(req.variant))}|{sub_plan}|{need_tags_for_cache}|{_SUBSCRIPTION_PROMPT_VER if sub_plan else ''}"
    hit = _DAILY_TIP_CACHE.get(cache_key)
    now_ts = time.time()
    if hit:
        if now_ts <= hit.get("expire", 0):
            return hit["data"]
        _DAILY_TIP_CACHE.pop(cache_key, None)  # 过期清理

    # V143: 首屏（variant=0）优先返回前一天 22:30 流水线预选入库的内容，
    # 早高峰零 AI 延迟；换一换(variant>0)仍走实时生成
    # V199: 订阅用户跳过预选（预选文章不感知套餐），改走专属生成；生成失败可用发布稿兜底
    if req.variant == 0 and not sub_plan:
        pub_row = _fh_get_published_row(date_str)
        if pub_row:
            pub_result = _fh_row_to_article(pub_row)
            _DAILY_TIP_CACHE[cache_key] = {"expire": _daily_tip_expire_ts(date_str), "data": pub_result}
            return pub_result

    # 选题上下文：天气描述行
    weather_line = "未提供"
    if isinstance(req.weather, dict) and req.weather:
        parts = []
        if req.weather.get("textDay"):
            parts.append(str(req.weather["textDay"]))
        if req.weather.get("tempMax") is not None and req.weather.get("tempMin") is not None:
            parts.append(f"{req.weather['tempMin']}~{req.weather['tempMax']}°C")
        if parts:
            weather_line = " ".join(parts)

    # 订阅专属 Prompt 段（V199/V202）
    exclusive_seg = _SUBSCRIPTION_PROMPT_SEGMENTS.get(sub_plan, "") if sub_plan else ""
    # V202: premium 全家桶下按 needTags 动态拼接人群专属 Prompt（need_tags 已在上方 cache_key 前声明）
    if sub_plan == "premium" and need_tags:
        tagged = [_SUBSCRIPTION_NEED_PROMPT_SEGMENTS[t] for t in need_tags if t in _SUBSCRIPTION_NEED_PROMPT_SEGMENTS]
        need_seg = "【家庭需求绑定】\\n" + "".join(tagged)
        exclusive_seg = exclusive_seg + need_seg if exclusive_seg else need_seg
    system_prompt = _DAILY_TIP_SYSTEM + ("\\n\\n" + exclusive_seg if exclusive_seg else "")

    # V424: 节气不接受前端传值（页面久挂会带过期节气），一律服务端现算并注入硬规则
    _term_now = _fh_current_term(date_str)
    user_lines = [
        f"【今日真实日期】{date_str}",
        f"【当前真实节气】{_term_now}",
        f"注意：当前不是其他节气，请严格围绕【{_term_now}】来撰写。禁止提及已经过去的节气（如霜降、寒露）作为当前季节。",
        f"【天气】{weather_line}",
    ]
    if sub_plan:
        # V296: 城市/天气仅用于家庭专属内容的口味与食材适配
        user_lines.append(f"【城市】{(req.city or '').strip() or '未提供'}")
    # V296: 全场景硬性要求——标题/摘要不绑定城市（家庭专属的信息只能落在正文里）
    user_lines.append("【硬性要求】标题与摘要中不得出现任何城市/地区名称（如“杭州”）；"
                      "如需体现当地天气，只能写在正文里，并使用季节、节气表述。")
    user_lines.append(f"【家庭】{(req.familyBrief or '').strip()[:200] or '普通家庭'}")
    if req.variant > 0:
        user_lines.append(f"【要求】这是该家庭今天看到的第 {req.variant + 1} 条，请换一个与之前完全不同的选题角度（如不同食材、烹饪技巧、节气习俗），标题和内容都不要与之前重复。")
    if sub_plan in _SUBSCRIPTION_USER_REQUIREMENTS:
        user_lines.append(_SUBSCRIPTION_USER_REQUIREMENTS[sub_plan])
    def _published_fallback():
        """V199: 订阅用户专属生成失败时，用已发布文章兜底，避免卡片空窗（不标专享，避免误导）"""
        if req.variant != 0:
            return None
        row = _fh_get_published_row(date_str)
        if not row:
            return None
        art = _fh_row_to_article(row)
        # V296: 兜底文章同样不得在标题/摘要绑定城市（不满足则视为无兜底，前端继续回退）
        _head = str(art.get("title") or "") + " " + str(art.get("summary") or "")
        if any(w in _head for w in _FH_CITY_HINTS):
            return None
        return art  # 不写缓存：下次请求仍会重试专属生成

    # V199.4: 订阅内容质量校验——模型偶发漏要求或输出截断，校验不达标自动重试一次
    def _sub_content_ok(t: Dict[str, Any]) -> bool:
        c = str(t.get("content") or "")
        if len(c) < 80:
            return False
        tips_ = t.get("tips") or []
        if sub_plan == "basic":
            return bool(tips_)
        if sub_plan == "premium":
            # premium 全家桶：至少要有 ⚠️ 提醒或一个实操建议
            return "⚠️" in c or any(k in c for k in ("建议", "适合", "推荐", "不宜"))
        return True

    def _tip_title_national(t: Dict[str, Any]) -> bool:
        # V296: 标题/摘要不得绑定城市（全国通用），城市信息只允许出现在正文
        head = str(t.get("title") or "") + " " + str(t.get("summary") or "")
        return not any(w in head for w in _FH_CITY_HINTS)

    tip = None
    # V285: 整条 AI 链路（含服务商逐个降级）共用 20s 截止时间——旧逻辑每家各自等满 60s，
    # 线上单次请求累积到 60s+ 被网关 504。单家超时压到 8s，留时间给下一家兜底。
    # V422: 内容生成任务改为 40s 预算、单家 20s，给 429 的 5s/20s 退避留出空间
    _ai_deadline = time.time() + 40.0
    for attempt in range(3 if sub_plan else 2):
        _remain = _ai_deadline - time.time()
        if _remain < 4:
            print(f"[daily-tip] AI 截止时间已到，放弃本次生成（attempt {attempt + 1}）")
            break
        try:
            content = await asyncio.wait_for(
                call_qwen(
                    [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": "\n".join(user_lines)},
                    ],
                    json_mode=True,
                    max_tokens=1200,
                    task_type="daily_tip",
                    timeout=min(20.0, _remain),
                ),
                timeout=_remain,
            )
        except asyncio.TimeoutError:
            print(f"[daily-tip] AI 总耗时超限，放弃本次生成（attempt {attempt + 1}）")
            break
        except Exception as e:  # AI 不可用不阻塞：返回降级提示
            print(f"[daily-tip] call_qwen error (attempt {attempt + 1}): {e}")
            continue
        try:
            parsed = extract_json_object(content)
        except Exception as e:
            print(f"[daily-tip] json parse error (attempt {attempt + 1}): {e}")
            continue
        if not isinstance(parsed, dict) or not parsed.get("title"):
            continue
        cand = _clean_daily_tip(parsed)
        if not cand["title"] or not cand["content"]:
            continue
        if not _tip_title_national(cand):
            # 标题/摘要带城市名：不对外展示为「今日一课」，改用已发布文章兜底
            print(f"[daily-tip] 标题/摘要含城市名，放弃本条（{cand.get('title')}）")
            continue
        if not sub_plan or _sub_content_ok(cand):
            tip = cand
            break
        print(f"[daily-tip] 订阅内容未达标，重试（plan={sub_plan}, len={len(cand['content'])}）")
        tip = cand  # 保留最后一次结果，重试仍不达标时兜底展示

    if tip is None:
        return _published_fallback() or {"error": "每日一课生成失败，请稍后重试"}

    result = {"id": f"tip_{date_str.replace('-', '')}", "date": date_str, **tip}
    # V199: 订阅用户的 tip 带 subscriptionExclusive=true，前端据此渲染「订阅专享内容」徽标
    if sub_plan:
        result["subscriptionExclusive"] = True
        result["subscriptionPlan"] = sub_plan
        if sub_plan == "premium" and need_tags:
            result["needTags"] = need_tags
    _DAILY_TIP_CACHE[cache_key] = {"expire": _daily_tip_expire_ts(date_str), "data": result}
    # 防膨胀：最多缓存 120 个 家庭|日期 条目，超出淘汰最先过期者
    if len(_DAILY_TIP_CACHE) > 120:
        oldest = min(_DAILY_TIP_CACHE.items(), key=lambda kv: kv[1].get("expire", 0))[0]
        _DAILY_TIP_CACHE.pop(oldest, None)
    return result


# ========== V202.1: 未来 7 天饮食沙盘（POST /api/deep-plan） ==========
# 仅 premium 全家桶订阅用户可用；basic 订阅走轻量版（3 天）；免费用户不调用此接口
_DEEP_PLAN_CACHE: Dict[str, Dict[str, Any]] = {}


class DeepPlanRequest(BaseModel):
    """V202.1: 未来 N 天饮食沙盘推演入参"""
    familyBrief: str = ""  # 家庭画像文本（成员年龄/体质/饮食偏好/职业节奏等）
    weather: str = ""      # 未来天气趋势文本（前端聚合接口已给）
    solarTerm: str = ""    # 当前节气名
    tier: str = "basic"    # basic 轻量 3 天 / premium 全家桶 7 天
    needTags: Optional[List[str]] = None  # premium 下命中的家庭需求标签
    familyId: str = "default"
    days: int = 7          # 推演天数（premium 默认 7，basic 默认 3）


_DEEP_PLAN_SYSTEM = """你是一位高级营养专家兼家庭饮食规划顾问。
你需要为一个中国家庭排布未来若干天的饮食沙盘推演。

你的推演必须同时满足：
1. 跨天食材复用最大化：一次买的整鸡/萝卜/白菜等尽量拆进 2-3 天的菜品，避免食材浪费。
2. 结合天气与家庭作息动态调整：降温日多安排汤品/炖菜，工作日午餐倾向快手/便当友好，训练日/熬夜日多安排高蛋白或滋补。
3. 语气克制实用，避免空泛养生话术，不得使用医疗词汇（治疗/治愈/功效/改善/疾病名称等）。

【输出 JSON 格式（必须严格遵守，不要输出任何额外文字）】
{
  "dailyPrediction": [
    {"date": "2026-10-22", "highlight": "周三降温，推荐羊肉萝卜汤配蛋炒饭", "alert": "儿子高强度训练周，需加餐补蛋白"}
  ],
  "ingredientReuse": "本周二买的整鸡，周三吃肉片烧口蘑，周四龙骨熬汤；买的半颗大白菜，周三醋溜白菜，周四白菜豆腐汤。"
}

规则：
- dailyPrediction 数组长度必须与请求的 days 一致。
- highlight 必须紧扣当天天气或家庭作息，20-40 字。
- alert 为当天的特殊提醒（可不出现，空字符串即可），不得提及疾病名称。
- ingredientReuse 必须具体指出 2-3 种跨天复用的食材及其对应日期，不少于 60 字。
"""


@app.post("/api/deep-plan", dependencies=[Depends(check_ai_quota)])
async def deep_plan(req: DeepPlanRequest) -> Dict[str, Any]:
    """V202.1: 订阅专属——未来 N 天饮食沙盘推演。

    premium 全家桶走 7 天 + needTags 人群段；basic 订阅走 3 天轻量版；
    免费用户前端不应调用此接口（降级到本地规则推演）。
    """
    tier = (req.tier or "basic").strip()
    days = max(3, min(7, int(req.days or (7 if tier == "premium" else 3))))
    family_id = (req.familyId or "default").strip()[:32]

    # 缓存：TODAY + tier + days + needTags + solarTerm 组合键
    import datetime as _dt
    today = _dt.date.today().isoformat()
    need_tags_norm = "|".join(sorted(set([str(t).strip() for t in (req.needTags or []) if str(t).strip()])))
    solar_term = (req.solarTerm or "").strip()
    cache_key = f"{family_id}|{today}|{tier}|{days}|{need_tags_norm}|{solar_term}"
    hit = _DEEP_PLAN_CACHE.get(cache_key)
    if hit:
        # TTL = 18h（沙盘推演一天变一次足够）
        if time.time() - hit.get("ts", 0) < 18 * 3600:
            return hit["data"]
        _DEEP_PLAN_CACHE.pop(cache_key, None)

    # 构造 user prompt
    family_brief = (req.familyBrief or "").strip()[:600]
    weather_text = (req.weather or "").strip()[:300]

    # 未来 N 天日期字符串
    future_dates = []
    base = _dt.date.today()
    for i in range(days):
        d = base + _dt.timedelta(days=i)
        future_dates.append(d.isoformat())

    user_lines = [
        f"【推演天数】{days} 天",
        f"【家庭画像】{family_brief or '（未提供，按普通 3-4 口之家处理）'}",
        f"【当前节气】{solar_term or '不在节气当天'}",
        f"【天气趋势】{weather_text or '（未提供，按季节常温处理）'}",
        f"【订阅 tier】{tier}",
    ]
    if tier == "premium" and need_tags_norm:
        tag_names = "、".join([n for n in ("婴儿", "老人", "增高", "体育生", "康养") if n in need_tags_norm])
        user_lines.append(f"【家庭需求绑定】{tag_names}——推演必须覆盖这些人群的饮食要点")

    user_lines.append(f"【推演日期范围】{future_dates[0]} ~ {future_dates[-1]}")
    user_lines.append("请严格按上方 JSON schema 返回，不要输出任何额外文字。")

    messages = [
        {"role": "system", "content": _DEEP_PLAN_SYSTEM},
        {"role": "user", "content": "\n".join(user_lines)},
    ]

    result: Dict[str, Any] = {"dailyPrediction": [], "ingredientReuse": ""}
    try:
        raw = await call_qwen(messages, json_mode=True, max_tokens=2048, task_type="deep_plan", timeout=90.0)
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            # 严格清洗 dailyPrediction
            raw_list = parsed.get("dailyPrediction") or parsed.get("daily_prediction") or []
            cleaned_list: List[Dict[str, str]] = []
            for item in raw_list[:days]:
                if not isinstance(item, dict):
                    continue
                d = str(item.get("date", "") or "").strip()
                # 补全日期：模型可能漏了，按 future_dates 顺序补
                if not d and len(cleaned_list) < len(future_dates):
                    d = future_dates[len(cleaned_list)]
                hl = str(item.get("highlight", "") or "").strip()
                al = str(item.get("alert", "") or "").strip()
                if d or hl:
                    cleaned_list.append({"date": d, "highlight": hl, "alert": al})
            result["dailyPrediction"] = cleaned_list
            result["ingredientReuse"] = str(parsed.get("ingredientReuse", "") or parsed.get("ingredient_reuse", "") or "").strip()

        # 至少有 1 天数据才算可用
        if result["dailyPrediction"]:
            _DEEP_PLAN_CACHE[cache_key] = {"ts": time.time(), "data": result}
            if len(_DEEP_PLAN_CACHE) > 40:
                # 淘汰最老的
                oldest = min(_DEEP_PLAN_CACHE.items(), key=lambda kv: kv[1].get("ts", 0))[0]
                _DEEP_PLAN_CACHE.pop(oldest, None)
    except Exception as exc:
        # AI 失败：返回空结果，前端会降级提示
        print(f"[deep_plan] AI failed: {exc}")

    result["tier"] = tier
    result["days"] = days
    return result


# ========== V202.2: 一人一案分餐指导（POST /api/portion-guide） ==========
# 订阅用户专属：基于家庭成员画像给同一道菜生成每人专属分餐量 + 饮食提醒
_PORTION_GUIDE_CACHE: Dict[str, Dict[str, Any]] = {}


class PortionGuideMember(BaseModel):
    name: str = ""
    age: Optional[int] = None
    gender: Optional[str] = None
    constitution: Optional[str] = None       # 体质（平和/气虚/阳虚/阴虚/痰湿/湿热/血瘀/气郁/特禀）
    tags: Optional[List[str]] = None         # 标签（婴儿/高龄/体育生/产后/体力劳动者/孕妇/外国人…）
    preference: Optional[Dict[str, Any]] = None  # {likes/dislikes/concerns/notes}


class PortionGuideRequest(BaseModel):
    dishName: str = ""
    dishBrief: str = ""                       # 可选：菜品简介/主要食材，帮助模型分餐
    familyMembers: List[PortionGuideMember]
    tier: str = "basic"
    familyId: str = "default"


_PORTION_GUIDE_SYSTEM = """你是一位高级营养专家，擅长根据家庭成员的年龄、体质、标签与饮食偏好，为同一道菜制定每人专属的分餐指导。

【规则】
1. 分餐量（portion）必须用可量化的表述，如「排骨3块，米饭1碗」「红烧肉2块，米饭小半碗」，不得用抽象词「适量/多吃/少吃」。
2. tips 必须紧扣该成员画像——体质（气虚/阴虚/湿热/痰湿…）、标签（体育生/高龄/婴儿/体力劳动者/孕妇…）、忌口；语气克制实用，不得使用治疗/治愈/功效/改善/疾病名称等医疗词汇。
3. 特殊人群分餐系数参考（供你在分餐量里体现，不是硬规则）：
   - 婴儿（0-3岁）：不计入家庭主餐分餐，portion 写「不参与主餐分餐，按婴儿辅食方案准备」
   - 70+高龄老人：主菜量 ×0.8，主食量 ×0.7
   - 3-6岁儿童：主菜量 ×0.5，主食量 ×0.6
   - 体育生/体力劳动者：主菜量 ×1.2~1.5（高蛋白），主食量 ×1.3
   - 孕妇/产后：主菜量 ×1.1，主食量 ×1.1，tips 侧重清淡养血、避免寒凉
   - 慢病（高血压/高尿酸/血糖偏高）：tips 侧重避开汤汁/腌制品/高嘌呤，不得在 portion 里出现疾病词
4. 菜品总量 = 所有成员分餐量之和（如排骨总共 3+5+1+2=11 块）；无需你在输出里给总量，但分餐时要心里有数。

【输出 JSON 格式（严格遵守，不要额外文字）】
{
  "guide": [
    {"member": "成员姓名", "portion": "排骨3块，米饭1碗", "tips": "气虚质，排骨用水煮去油"}
  ]
}
"""


def _portion_guide_fallback(members: List["PortionGuideMember"], dish_name: str) -> List[Dict[str, str]]:
    """AI 不可用时的本地规则兜底：按年龄/标签/体质给出可执行的分餐量与提醒。"""
    _constitution_tips = {
        "气虚质": "宜温软易消化，少生冷",
        "阳虚质": "宜温热熟食，少生冷",
        "阴虚质": "清淡少辛辣，多喝温水",
        "痰湿质": "少油少糖，清淡为主",
        "湿热质": "清淡少油炸辛辣",
        "血瘀质": "饮食温和，少过咸",
        "气郁质": "清淡多样，规律进食",
        "特禀质": "避开已知过敏食材",
        "平和质": "均衡搭配即可",
    }
    _tag_tips = [
        (("体育生",), "高蛋白需求，可分开两次补充"),
        (("体力劳动者",), "主食适量增加，保证能量"),
        (("高龄", "老人"), "食材切软煮烂，细嚼慢咽"),
        (("孕妇", "产后"), "清淡为主，注意温热"),
        (("外国人",), "可按口味偏好调整调味"),
    ]
    guide = []
    for m in members:
        name = (m.name or "").strip() or "家人"
        tags = [str(t) for t in (m.tags or []) if t]
        age = m.age or 0
        if "婴儿" in tags or (age and age < 3):
            guide.append({
                "member": name,
                "portion": "不参与主餐分餐，按婴儿辅食方案单独准备",
                "tips": "辅食从少量泥糊状开始，观察3天无不适再加量，遵医嘱",
            })
            continue
        if "体育生" in tags or "体力劳动者" in tags:
            portion = "主菜约1.3人份，米饭约1碗半"
            tags_hit = "体育生" if "体育生" in tags else "体力劳动者"
        elif age >= 70:
            portion = "主菜约0.8人份，米饭约大半碗"
            tags_hit = "高龄"
        elif 3 <= age <= 6:
            portion = "主菜约半人份，米饭约小半碗"
            tags_hit = ""
        else:
            portion = "主菜1人份，米饭1碗"
            tags_hit = ""
        tips_list = []
        for keys, tip in _tag_tips:
            if any(k in tags for k in keys) or (tags_hit and tags_hit in keys):
                tips_list.append(tip)
                break
        cons = (m.constitution or "").strip()
        if cons and cons in _constitution_tips:
            tips_list.append(f"{cons}，{_constitution_tips[cons]}")
        pref = m.preference or {}
        dislikes = [str(x) for x in (pref.get("dislikes") or []) if x]
        if dislikes:
            tips_list.append("避开" + "、".join(dislikes[:3]))
        guide.append({
            "member": name,
            "portion": portion,
            "tips": "；".join(tips_list) if tips_list else "按家常口味正常食用即可",
        })
    return guide


@app.post("/api/portion-guide", dependencies=[Depends(check_ai_quota)])
async def portion_guide(req: PortionGuideRequest) -> Dict[str, Any]:
    """V202.2: 订阅专属——一人一案分餐指导。"""
    dish_name = (req.dishName or "").strip()
    if not dish_name:
        return {"guide": []}

    members = req.familyMembers or []
    if not members:
        return {"guide": []}

    family_id = (req.familyId or "default").strip()[:32]
    tier = (req.tier or "basic").strip()

    # 缓存：dishName + familyMembers 签名 + tier 组合键
    member_sig = "|".join([
        str(m.name or "") + ":" + str(m.age or "") + ":" + ",".join(sorted(m.tags or [])) + ":" + str(m.constitution or "")
        for m in members
    ])
    cache_key = f"{family_id}|{dish_name}|{member_sig}|{tier}"
    hit = _PORTION_GUIDE_CACHE.get(cache_key)
    if hit:
        if time.time() - hit.get("ts", 0) < 12 * 3600:
            return hit["data"]
        _PORTION_GUIDE_CACHE.pop(cache_key, None)

    # 构造 user prompt：每人一行画像
    member_lines = []
    for m in members:
        parts = []
        if m.name: parts.append(m.name)
        if m.age: parts.append(f"{m.age}岁")
        if m.gender: parts.append(m.gender)
        if m.constitution: parts.append(f"体质={m.constitution}")
        if m.tags: parts.append("标签=" + "、".join([str(t) for t in m.tags if t]))
        pref = m.preference or {}
        dislikes = pref.get("dislikes") or []
        concerns = pref.get("concerns") or ""
        if dislikes: parts.append("忌口=" + "、".join([str(x) for x in dislikes if x]))
        if concerns: parts.append(f"饮食关注={concerns}")
        member_lines.append("  - " + "；".join(parts))

    user_lines = [
        f"【菜品】{dish_name}",
        f"【菜品简介】{(req.dishBrief or '').strip() or '（未提供）'}",
        f"【订阅 tier】{tier}",
        f"【家庭成员（{len(members)}人）】",
        *member_lines,
        "请为每位成员分别制定这道菜的分餐量 + 专属饮食提醒，严格按上方 JSON schema 返回。",
    ]

    messages = [
        {"role": "system", "content": _PORTION_GUIDE_SYSTEM},
        {"role": "user", "content": "\n".join(user_lines)},
    ]

    result: Dict[str, Any] = {"guide": []}
    try:
        # 30s 内必须返回，避免 Nginx 默认 60s 读超时后返回 504 导致前端报「生成失败」
        raw = await call_qwen(messages, json_mode=True, max_tokens=2048, task_type="portion_guide", timeout=30.0)
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            raw_guide = parsed.get("guide") or parsed.get("portionGuide") or []
            cleaned = []
            for item in raw_guide[:len(members) + 2]:
                if not isinstance(item, dict):
                    continue
                cleaned.append({
                    "member": str(item.get("member") or item.get("name") or "").strip(),
                    "portion": str(item.get("portion") or item.get("amount") or "").strip(),
                    "tips": str(item.get("tips") or item.get("advice") or item.get("note") or "").strip(),
                })
            result["guide"] = cleaned

        if result["guide"]:
            _PORTION_GUIDE_CACHE[cache_key] = {"ts": time.time(), "data": result}
            if len(_PORTION_GUIDE_CACHE) > 60:
                oldest = min(_PORTION_GUIDE_CACHE.items(), key=lambda kv: kv[1].get("ts", 0))[0]
                _PORTION_GUIDE_CACHE.pop(oldest, None)
    except Exception as exc:
        print(f"[portion_guide] AI failed: {exc}")

    if not result["guide"]:
        # AI 超时/限流/解析失败 → 本地规则兜底，保证前端永远能看到分餐结果
        result["guide"] = _portion_guide_fallback(members, dish_name)
        result["fallback"] = True
        _PORTION_GUIDE_CACHE[cache_key] = {"ts": time.time(), "data": result}
        if len(_PORTION_GUIDE_CACHE) > 60:
            oldest = min(_PORTION_GUIDE_CACHE.items(), key=lambda kv: kv[1].get("ts", 0))[0]
            _PORTION_GUIDE_CACHE.pop(oldest, None)

    result["dishName"] = dish_name
    return result


# ========== V204: 家庭画像 AI 课程定制（POST /api/custom-course） ==========
# 基于基础课程 + 单个家庭成员画像，生成专属课程；前端落 customCourses 队列，状态 pending_review
_CUSTOM_COURSE_CACHE: Dict[str, Dict[str, Any]] = {}

_MEDICAL_TERMS = [
    "治疗", "治愈", "根治", "疗效", "药效", "功效", "抗癌", "防癌", "降三高",
    "降压", "降糖", "降脂", "消炎", "杀菌", "排毒", "处方", "养生膳食", "对症",
    "改善", "降低", "预防", "缓解", "调理", "养生",
]


def _sanitize_course_medical(text: str) -> Any:
    """医疗承诺词兜底清洗：命中词替换为中性表述，并返回命中清单。"""
    hits: List[str] = []
    s = str(text or "")
    for term in _MEDICAL_TERMS:
        if term in s:
            hits.append(term)
            s = s.replace(term, "日常饮食安排")
    return s, sorted(set(hits))


# ----- 定制课程审核队列（服务端持久化，超管审核的唯一事实源） -----
_CCQ_PATH = Path(__file__).resolve().parent / "data" / "custom_course_queue.json"


def _ccq_load() -> Dict[str, Any]:
    try:
        if _CCQ_PATH.exists():
            data = json.loads(_CCQ_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[custom_course] 队列读取失败: {exc}")
    return {}


def _ccq_save(data: Dict[str, Any]) -> None:
    try:
        _CCQ_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CCQ_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(_CCQ_PATH)  # 原子替换，避免半截文件
    except Exception as exc:
        print(f"[custom_course] 队列写入失败: {exc}")


def _ccq_store(req, family_id: str, base_id: str, base_title: str, base_content: str,
               course: Dict[str, Any], member, is_child: bool, is_elder: bool,
               has_insomnia: bool, is_picky: bool) -> None:
    """把定制课程写入服务端审核队列（超管后台的唯一事实源）。

    幂等规则：
    1. 同一 course id（custom_xxx）不再重复入队；
    2. 同一 familyId + baseCourseId + member.name 若已有 pending_review → 跳过
       （避免用户反复点「确认并定制」、同画像多次提交导致队列膨胀）。
    """
    cid = (course or {}).get("id") or ""
    if not cid or not family_id or not base_id:
        return
    queue = _ccq_load()
    if cid in queue:
        return

    # 复合键幂等：同家庭 + 同基础课 + 同成员名，pending_review 只留一条
    member_name = str(course.get("member", {}).get("name") or member.name or "").strip()
    composite = f"{family_id}|{base_id}|{member_name}"
    for rec in queue.values():
        if rec.get("status") != "pending_review":
            continue
        key2 = f"{rec.get('familyId','')}|{rec.get('baseCourseId','')}|{(rec.get('member') or {}).get('name','')}"
        if key2 == composite:
            # 已经有待审核的同一条 → 直接丢弃本次
            return

    queue[cid] = {
        "id": cid,
        "familyId": family_id,
        "familyName": (req.familyName or "").strip()[:40],
        "baseCourseId": base_id,
        "baseTitle": base_title,
        "baseContent": base_content,
        "member": course.get("member") or {},
        "reason": _ccq_reason(member, is_child, is_elder, has_insomnia, is_picky),
        "course": course,
        "status": course.get("status") or "pending_review",
        "rejectCount": 0,
        "createdAt": course.get("createdAt") or int(time.time() * 1000),
    }
    _ccq_save(queue)


def _member_age(member) -> Any:
    return member.get("age") if isinstance(member, dict) else getattr(member, "age", None)

def _member_health_tags(member) -> list:
    v = member.get("healthTags") if isinstance(member, dict) else getattr(member, "healthTags", [])
    return list(v or [])

def _ccq_reason(member, is_child: bool, is_elder: bool,
                has_insomnia: bool, is_picky: bool) -> str:
    """生成"定制原因"摘要，超管列表直接展示。member 可以是 Pydantic Model 或 dict。"""
    parts: List[str] = []
    age = _member_age(member)
    tags = _member_health_tags(member)
    if has_insomnia:
        parts.append("该家庭成员有失眠/睡眠不佳")
    if is_child and age is not None:
        parts.append(f"为 {age} 岁孩子定制（童话口吻）")
    if is_elder and age is not None:
        parts.append(f"为 {age} 岁老人定制（通俗软食版）")
    if is_picky:
        parts.append("该家庭成员存在挑食情况")
    if not parts and tags:
        parts.append("健康标签：" + "、".join(tags))
    if not parts:
        parts.append("家庭通用定制")
    return "；".join(parts)


class CustomCourseMember(BaseModel):
    """V204: 课程定制目标成员画像"""
    name: str = ""
    age: Optional[int] = None
    gender: str = ""
    profession: str = ""
    healthTags: List[str] = Field(default_factory=list)  # 失眠 / 气郁质 / 儿童挑食 / 高血压…


class CustomCourseRequest(BaseModel):
    baseCourseId: str = ""
    baseTitle: str = ""
    baseContent: str = ""   # 前端从 eduCourses 取全文传入，避免后端重复维护课程库
    familyMember: CustomCourseMember = Field(default_factory=CustomCourseMember)
    familyId: str = "default"
    tier: str = "premium"
    familyName: str = ""      # 超管审核列表展示用
    force: bool = False       # 超管驳回重生成时跳过缓存
    skipStore: bool = False   # 内部调用（驳回重生成）不重复入库


_CUSTOM_COURSE_SYSTEM = """你是一位专业的饮食教育专家。请基于给定的基础课程内容，为目标用户定制一份专属课程。

【硬性要求】
1. 正文控制在 500 字以内（按中文字符计），是一篇可直接朗读的完整短文，段落自然，不要大量分点罗列。
2. 严禁出现"治疗""治愈""根治""疗效""功效""处方""养生膳食"等医疗承诺词汇，不得提及任何疾病名称，不得暗示课程可以替代就医或用药。
3. 内容必须紧扣基础课程的知识点，只是在表达方式与侧重点上做个性化调整，不得凭空编造与基础内容冲突的结论。
4. 只输出 JSON，不要输出任何额外文字。

【输出 JSON 格式（严格遵守）】
{"title": "课程标题（不超过 18 字）", "content": "课程正文"}"""


@app.post("/api/custom-course")
async def custom_course(req: CustomCourseRequest) -> Dict[str, Any]:
    """V204: 基于家庭画像的 AI 课程定制。

    入参只需 baseCourseId + familyMember；前端同时传入基础课程全文（baseContent），
    后端拼装定制要求后调用多通道 AI，并做医疗词兜底清洗。
    """
    member = req.familyMember or CustomCourseMember()
    tags = [str(t).strip() for t in (member.healthTags or []) if str(t).strip()]
    age = member.age
    base_id = (req.baseCourseId or "").strip()[:40]
    base_title = (req.baseTitle or "").strip()[:60]
    base_content = (req.baseContent or "").strip()[:2000]
    family_id = (req.familyId or "default").strip()[:32]

    if not base_content:
        return {"ok": False, "error": "缺少基础课程内容", "course": None}

    # 画像规则判定
    is_child = age is not None and age < 12
    is_elder = age is not None and age >= 65
    has_insomnia = any(("失眠" in t) or ("气郁" in t) or ("睡" in t) for t in tags)
    is_picky = any(("挑食" in t) or ("偏食" in t) for t in tags)

    member_sig = f"{member.name}|{age}|{member.profession}|{','.join(sorted(tags))}"
    cache_key = f"{family_id}|{base_id}|{member_sig}"
    if not req.force:
        hit = _CUSTOM_COURSE_CACHE.get(cache_key)
        if hit and time.time() - hit.get("ts", 0) < 24 * 3600:
            cached = hit.get("data") or {}
            # 缓存命中同样要入审核队列：否则同一画像 24 小时内再次点击「为家人定制课程」
            # 时前端提示已提交，超管后台却查不到记录
            if not req.skipStore:
                _ccq_store(req, family_id, base_id, base_title, base_content,
                           cached.get("course") or {}, member,
                           is_child, is_elder, has_insomnia, is_picky)
            return cached

    profile_bits = []
    if member.name:
        profile_bits.append(member.name)
    if age is not None:
        profile_bits.append(f"{age}岁")
    if member.gender:
        profile_bits.append(member.gender)
    if member.profession:
        profile_bits.append(f"职业={member.profession}")
    if tags:
        profile_bits.append("健康/体质标签=" + "、".join(tags))
    profile_text = "，".join(profile_bits) or "（未提供）"

    rules = [
        "1. 内容必须围绕基础课程的核心知识点展开，可调整例子、顺序与表述。",
        "2. 字数控制在 500 字以内，结尾给出一句可以马上照做的日常建议。",
        "3. 严禁出现治疗、治愈、根治、疗效、功效等医疗承诺词汇，不得提及疾病名称。",
    ]
    if has_insomnia:
        rules.append(
            "4. 该成员有失眠/睡眠不佳标签：重点突出富含色氨酸与镁元素的日常食材"
            "（如香蕉、小米、燕麦、南瓜籽、豆制品），并明确提示晚餐避免辛辣、浓茶、咖啡因与酒精。"
        )
    if is_child:
        rules.append(
            "5. 该成员是儿童：全文改用童话故事口吻讲述（可用小厨师、蔬菜小精灵等角色），"
            "穿插 2 个互动提问（用「你知道……吗？」这类句式），语言活泼、句子简短。"
        )
    if is_elder:
        rules.append(
            "6. 该成员是老人：语言通俗口语，不使用专业术语，句子短；推荐软食、少油少盐的做法；"
            "并在正文末尾附一句建议「阅读时可放大字号，或请家人读给您听」。"
        )
    if is_picky:
        rules.append(
            "7. 该成员存在挑食情况：给出「反复轻松接触、改变形态、参与备菜」的具体做法，不强迫进食。"
        )

    user_lines = [
        f"【基础课程】{base_title or base_id}",
        f"【基础内容】\n{base_content}",
        f"【用户画像】{profile_text}",
        "【定制要求】",
    ] + rules + ["请严格按 JSON schema 返回，不要输出任何额外文字。"]

    messages = [
        {"role": "system", "content": _CUSTOM_COURSE_SYSTEM},
        {"role": "user", "content": "\n".join(user_lines)},
    ]

    title = ""
    content = ""
    fallback = False
    try:
        raw = await call_qwen(messages, json_mode=True, max_tokens=1400, task_type="custom_course", timeout=45.0)
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            title = str(parsed.get("title", "") or "").strip()
            content = str(parsed.get("content", "") or "").strip()
    except Exception as exc:
        print(f"[custom_course] AI failed: {exc}")

    if not content:
        # AI 失败兜底：截取基础正文 + 画像提示，仍返回可用内容（标记 fallback）
        fallback = True
        snippet = re.sub(r"\s+", "", base_content)[:320]
        tips = []
        if has_insomnia:
            tips.append("晚餐可以常备小米、香蕉、燕麦这类食材，晚饭后不喝浓茶与咖啡。")
        if is_child:
            tips.append("可以一边读一边问孩子：今天你想当哪个蔬菜小精灵？")
        if is_elder:
            tips.append("做法尽量软烂少油，阅读时可放大字号，或请家人读给您听。")
        content = snippet + (("　" + "".join(tips)) if tips else "")
        title = (base_title or "专属课程") + "·家庭定制版"

    content, medical_hits = _sanitize_course_medical(content)
    title, _ = _sanitize_course_medical(title)
    # 字数上限 500：按句号/问号收尾处截断，避免半句
    if len(content) > 500:
        cut = content[:500]
        for mark in ("。", "！", "？", "；"):
            pos = cut.rfind(mark)
            if pos >= 380:
                cut = cut[:pos + 1]
                break
        content = cut

    if not title:
        title = (base_title or "专属课程") + "·家庭定制版"

    course = {
        "id": "custom_" + uuid.uuid4().hex[:10],
        "title": title[:24],
        "category": "custom",
        "targetAudience": tags or ["all"],
        "duration": max(2, min(20, round(len(content) / 220) or 3)),
        "content": content,
        "isPremium": True,
        "baseCourseId": base_id,
        "member": {
            "name": member.name,
            "age": age,
            "gender": member.gender,
            "profession": member.profession,
            "healthTags": tags,
        },
        "status": "pending_review",
        "createdAt": int(time.time() * 1000),
    }
    result: Dict[str, Any] = {
        "ok": True,
        "course": course,
        "fallback": fallback,
        "warnings": medical_hits,
    }

    _CUSTOM_COURSE_CACHE[cache_key] = {"ts": time.time(), "data": result}
    if len(_CUSTOM_COURSE_CACHE) > 60:
        oldest = min(_CUSTOM_COURSE_CACHE.items(), key=lambda kv: kv[1].get("ts", 0))[0]
        _CUSTOM_COURSE_CACHE.pop(oldest, None)

    # 入服务端审核队列（超管审核的唯一事实源；前端 localStorage 仅为家庭侧镜像）
    if not req.skipStore:
        _ccq_store(req, family_id, base_id, base_title, base_content,
                   course, member, is_child, is_elder, has_insomnia, is_picky)
    return result


# ========== V205/V208: 定制课程审核（超管后台） ==========
class AdminCourseReviewRequest(BaseModel):
    id: str
    action: str = ""  # approve 通过并推送 / reject 驳回


class AdminCourseListRequest(BaseModel):
    status: str = "pending_review"


class AdminCourseGenerateRequest(BaseModel):
    id: str = Field(..., min_length=1)
    force: bool = False


class AdminCourseUpdateRequest(BaseModel):
    id: str = Field(..., min_length=1)
    title: str = ""
    content: str = ""


class SubmitCourseOrderRequest(BaseModel):
    """家庭端确认课程建议后提交到超管队列（仅元数据，超管手动触发 AI 生成正文）。"""
    familyId: str = Field("default", max_length=32)
    familyName: str = Field("", max_length=40)
    baseCourseId: str = Field("", max_length=40)
    baseCourseTitle: str = Field("", max_length=60)
    baseCourseContent: str = Field("", max_length=2000)
    member: Dict[str, Any] = Field(default_factory=dict)
    suggestionTitle: str = Field("", max_length=40)
    suggestionBaseId: str = Field("", max_length=40)


# 家庭端提交建议订单入后端审核队列（status=pending_review，course.content 为空 → 超管手动触发 AI）
@app.post("/api/admin/custom-course/submit-order", include_in_schema=False)
async def admin_submit_course_order(req: SubmitCourseOrderRequest) -> Dict[str, Any]:
    """V208: 家庭端确认课程建议时直接入库审核队列，不再自动调 AI 生成正文。"""
    fid = (req.familyId or "default").strip()[:32]
    if not fid or not req.baseCourseId:
        return {"ok": False, "error": "缺少家庭码或基础课"}
    queue = _ccq_load()

    # 幂等：同 familyId+baseCourseId+member.name 已有 pending_review 不重复入队
    member_name = str((req.member or {}).get("name") or "").strip()
    composite = f"{fid}|{req.baseCourseId}|{member_name}"
    for rec in queue.values():
        if rec.get("status") != "pending_review":
            continue
        key2 = f"{rec.get('familyId','')}|{rec.get('baseCourseId','')}|{(rec.get('member') or {}).get('name','')}"
        if key2 == composite:
            return {"ok": True, "id": rec.get("id"), "deduped": True}

    new_id = "ord_" + uuid.uuid4().hex[:8]
    member = req.member or {}
    tags = [str(t).strip() for t in (member.get("healthTags") or []) if str(t).strip()]
    age = member.get("age")
    is_child = age is not None and age < 12
    is_elder = age is not None and age >= 65
    has_insomnia = any(("失眠" in t) or ("气郁" in t) or ("睡" in t) for t in tags)
    is_picky = any(("挑食" in t) or ("偏食" in t) for t in tags)

    queue[new_id] = {
        "id": new_id,
        "familyId": fid,
        "familyName": (req.familyName or "").strip()[:40],
        "baseCourseId": req.baseCourseId.strip()[:40],
        "baseTitle": req.baseCourseTitle.strip()[:60],
        "baseContent": req.baseCourseContent.strip()[:2000],
        "member": member,
        "suggestionTitle": req.suggestionTitle.strip()[:40],
        "suggestionBaseId": req.suggestionBaseId.strip()[:40],
        "reason": _ccq_reason(member, is_child, is_elder, has_insomnia, is_picky),
        "course": {
            "id": new_id,
            "title": req.suggestionTitle.strip()[:24] or "待生成定制课程",
            "content": "",
            "status": "pending_review",
            "category": "custom",
            "duration": 5,
            "targetAudience": [t[:10] for t in tags[:3]],
            "member": member,
            "baseCourseId": req.baseCourseId,
            "createdAt": int(time.time() * 1000),
        },
        "status": "pending_review",
        "rejectCount": 0,
        "createdAt": int(time.time() * 1000),
    }
    _ccq_save(queue)
    return {"ok": True, "id": new_id}


# 超管触发 AI 生成正文（只有在 course.content 为空或 force=True 时才调用 AI）
@app.post("/api/admin/custom-course/generate", include_in_schema=False)
async def admin_generate_course(req: AdminCourseGenerateRequest) -> Dict[str, Any]:
    """V208: 超管手动触发 AI 为待生成建议订单生成完整课程正文。"""
    queue = _ccq_load()
    rec = queue.get(req.id)
    if not rec:
        raise HTTPException(status_code=404, detail="订单不存在")
    course = rec.get("course") or {}
    if course.get("content") and not req.force:
        return {"ok": True, "id": req.id, "skipped": True, "course": course}

    try:
        result = await custom_course(CustomCourseRequest(
            baseCourseId=rec.get("baseCourseId", ""),
            baseTitle=rec.get("baseTitle", ""),
            baseContent=rec.get("baseContent", ""),
            familyMember=CustomCourseMember(**(rec.get("member") or {})),
            familyId=rec.get("familyId", "default"),
            familyName=rec.get("familyName", ""),
            force=True,
            skipStore=True,
        ))
        if result.get("ok") and result.get("course"):
            nc = result["course"]
            nc["id"] = rec.get("id")
            nc["status"] = "pending_review"
            rec["course"] = nc
            rec["generatedAt"] = int(time.time() * 1000)
            _ccq_save(queue)
            return {"ok": True, "id": req.id, "course": nc, "generated": True}
        return {"ok": False, "error": "AI 未返回有效课程"}
    except Exception as exc:
        print(f"[admin_generate] AI 失败: {exc}")
        raise HTTPException(status_code=500, detail=f"AI 生成失败: {exc}")


# 超管编辑保存（预览编辑页保存标题和正文）
@app.post("/api/admin/custom-course/update", include_in_schema=False)
async def admin_update_course(req: AdminCourseUpdateRequest) -> Dict[str, Any]:
    """V208: 超管预览编辑课程后保存。"""
    queue = _ccq_load()
    rec = queue.get(req.id)
    if not rec:
        raise HTTPException(status_code=404, detail="订单不存在")
    now = int(time.time() * 1000)
    if req.title or req.content:
        course = rec.get("course") or {}
        if req.title:
            new_title, _ = _sanitize_course_medical(req.title.strip())
            course["title"] = new_title[:24]
        if req.content:
            new_content, hits = _sanitize_course_medical(req.content.strip())
            course["content"] = new_content[:2000]
            rec["sanitizeHits"] = hits
        rec["course"] = course
        rec["editedAt"] = now
        _ccq_save(queue)
    return {"ok": True, "id": req.id, "course": rec.get("course")}


# 读取用 POST 而非 GET——先注册的 GET catch-all（/{path:path} 静态回退）会吞掉后注册的 GET 路由
@app.post("/api/admin/custom-courses", include_in_schema=False)
async def admin_custom_courses(req: AdminCourseListRequest) -> Dict[str, Any]:
    """V205: 超管审核列表。鉴权沿用前端超管口令门信任模型（同食养堂 pending-list）。"""
    status = (req.status or "").strip()
    queue = _ccq_load()
    items = [v for v in queue.values() if (not status or v.get("status") == status)]
    items.sort(key=lambda x: x.get("createdAt", 0), reverse=True)
    return {"ok": True, "courses": items, "total": len(items)}


@app.post("/api/admin/custom-course/review", include_in_schema=False)
async def admin_custom_course_review(req: AdminCourseReviewRequest) -> Dict[str, Any]:
    """V205: 超管审核操作——approve 发布到该家庭"我的专属课堂"；reject 触发 AI 重新生成。"""
    queue = _ccq_load()
    rec = queue.get(req.id)
    if not rec:
        raise HTTPException(status_code=404, detail="课程不存在")
    action = (req.action or "").strip()
    now_ms = int(time.time() * 1000)

    if action == "approve":
        rec["status"] = "published"
        rec["reviewedAt"] = now_ms
        rec["publishedAt"] = now_ms
        rec["course"]["status"] = "published"
        _ccq_save(queue)
        return {"ok": True, "id": req.id, "status": "published"}

    if action == "reject":
        rec["rejectCount"] = int(rec.get("rejectCount") or 0) + 1
        rec["reviewedAt"] = now_ms
        # 退回 AI 重新生成（force 跳过缓存，避免拿到同一篇）
        try:
            regen = await custom_course(CustomCourseRequest(
                baseCourseId=rec.get("baseCourseId", ""),
                baseTitle=rec.get("baseTitle", ""),
                baseContent=rec.get("baseContent", ""),
                familyMember=CustomCourseMember(**(rec.get("member") or {})),
                familyId=rec.get("familyId", "default"),
                familyName=rec.get("familyName", ""),
                force=True,
                skipStore=True,
            ))
            if regen.get("ok") and regen.get("course") and regen["course"].get("content"):
                nc = regen["course"]
                nc["id"] = rec["id"]  # 保留原课程 id，审核列表不重复
                rec["course"] = nc
                rec["status"] = "pending_review"
                rec["regeneratedAt"] = now_ms
                _ccq_save(queue)
                return {"ok": True, "id": req.id, "status": "pending_review", "regenerated": True}
        except Exception as exc:
            print(f"[custom_course] 驳回重生成失败: {exc}")
        # 重新生成失败 → 标记 rejected，家庭端可重新发起
        rec["status"] = "rejected"
        _ccq_save(queue)
        return {"ok": True, "id": req.id, "status": "rejected", "regenerated": False}

    raise HTTPException(status_code=400, detail="action 仅支持 approve/reject")


class CustomCourseMineRequest(BaseModel):
    familyId: str = ""


# 同样用 POST 避开 catch-all
@app.post("/api/custom-course/mine", include_in_schema=False)
async def custom_course_mine(req: CustomCourseMineRequest) -> Dict[str, Any]:
    """V205: 家庭端拉取已发布的专属课程（"我的专属课堂"数据源）。"""
    fid = (req.familyId or "").strip()[:32]
    if not fid:
        return {"ok": True, "courses": []}
    queue = _ccq_load()
    items = []
    for v in queue.values():
        if v.get("familyId") == fid and v.get("status") == "published":
            c = dict(v.get("course") or {})
            c["status"] = "published"
            c["publishedAt"] = v.get("publishedAt")
            items.append(c)
    items.sort(key=lambda x: x.get("createdAt", 0), reverse=True)
    return {"ok": True, "courses": items}


# ========== V207: AI 课程建议接口 ==========
class SuggestCoursesRequest(BaseModel):
    familyMembers: List[Dict[str, Any]] = Field(default_factory=list)


_SUGGEST_COURSES_SYSTEM = """你是一位专业的饮食教育专家。请分析以下家庭档案，挑选最符合他们需求的 2-3 门课程建议。

【硬性要求】
1. 指出每门课程的适用成员（用家庭成员的真实姓名）。
2. 说明推荐理由。
3. 不涉及医疗治疗承诺，不得出现治疗、治愈、根治、疗效、功效等词汇，不得提及疾病名称。
4. 只返回严格 JSON 格式，不要输出任何额外文字。

【输出 JSON 格式（严格遵守）】
{"suggestions":[{"title":"课程标题","targetMember":"适用成员姓名","reason":"推荐理由","baseCourseId":"course_nutrition_01"}]}

baseCourseId 可选值：course_nutrition_01（基础营养学）、course_sleep_01（睡眠饮食）、course_child_01（儿童饮食）、course_elder_01（老人饮食）、course_history_01（中国饮食史）。"""


@app.post("/api/suggest-courses", dependencies=[Depends(check_ai_quota)])
async def suggest_courses(req: SuggestCoursesRequest) -> Dict[str, Any]:
    """V207: 基于家庭档案的 AI 课程建议。返回 2-3 条课程建议列表。"""
    members = req.familyMembers or []
    member_text = json.dumps(members, ensure_ascii=False)[:2000] if members else "（未提供家庭成员信息）"

    messages = [
        {"role": "system", "content": _SUGGEST_COURSES_SYSTEM},
        {"role": "user", "content": f"【家庭档案】{member_text}\n请给出课程建议。"},
    ]

    suggestions: List[Dict[str, Any]] = []
    try:
        raw = await call_qwen(messages, json_mode=True, max_tokens=800, task_type="suggest_courses", timeout=45.0)
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            arr = parsed.get("suggestions")
            if isinstance(arr, list):
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title", "") or "").strip()
                    target = str(item.get("targetMember", "") or "").strip()
                    reason = str(item.get("reason", "") or "").strip()
                    base_id = str(item.get("baseCourseId", "") or "").strip()
                    if not title or not base_id:
                        continue
                    title, _ = _sanitize_course_medical(title)
                    reason, _ = _sanitize_course_medical(reason)
                    suggestions.append({
                        "id": "sug_" + uuid.uuid4().hex[:8],
                        "title": title[:24],
                        "targetMember": target[:20],
                        "reason": reason[:200],
                        "baseCourseId": base_id[:40],
                    })
    except Exception as exc:
        print(f"[suggest_courses] AI failed: {exc}")

    return {"ok": True, "suggestions": suggestions}


# ========== V162: 我的创作 · AI 作品配图（通义万相 wanx2.1-t2i-turbo 异步文生图） ==========
class ChefImageRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=500)
    size: str = "1024*1024"


def _chef_image_prompt(raw: str) -> str:
    """把菜名/食材拼成美食摄影提示词，固定风格、限制长度。"""
    p = re.sub(r"[\r\n]+", "，", str(raw or "")).strip()[:280]
    return (
        f"中式家常美食摄影：{p}，盛在素雅陶瓷餐具中，精致摆盘，"
        "自然柔和光线，浅色木质桌面背景，景深虚化，高清晰度，色彩真实，令人有食欲"
    )


@app.post("/api/chef-image", dependencies=[Depends(check_ai_quota)])
async def chef_image(req: ChefImageRequest) -> Dict[str, Any]:
    """我的创作：按菜名/食材生成一张作品配图，返回万相临时图片 URL。"""
    size = req.size if req.size in ("1024*1024", "720*1280", "1280*720") else "1024*1024"
    prompt = _chef_image_prompt(req.prompt)
    _require_dashscope_key()  # V374: 未配置 Key 时不请求阿里百炼
    headers = {
        "Authorization": f"Bearer {ALIYUN_API_KEY}",
        "Content-Type": "application/json",
        "X-DashScope-Async": "enable",
    }
    submit_url = "https://dashscope.aliyuncs.com/api/v1/services/aigc/text2image/image-synthesis"
    payload: Dict[str, Any] = {
        "model": "wanx2.1-t2i-turbo",
        "input": {"prompt": prompt},
        "parameters": {"size": size, "n": 1, "prompt_extend": True},
    }
    task_id = None
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(submit_url, headers=headers, json=payload)
            if r.status_code != 200:
                raise HTTPException(status_code=502, detail=f"图片服务提交失败：{r.text[:200]}")
            data = r.json()
            task_id = (data.get("output") or {}).get("task_id")
            if not task_id:
                raise HTTPException(status_code=502, detail="图片服务未返回任务号")
            poll_url = f"https://dashscope.aliyuncs.com/api/v1/tasks/{task_id}"
            poll_headers = {"Authorization": f"Bearer {ALIYUN_API_KEY}"}
            # 万相出图通常 5~20 秒，最多轮询 60 秒
            for _ in range(30):
                await asyncio.sleep(2)
                pr = await client.get(poll_url, headers=poll_headers)
                if pr.status_code != 200:
                    continue
                pdata = pr.json()
                output = pdata.get("output") or {}
                status = output.get("task_status")
                if status == "SUCCEEDED":
                    results = output.get("results") or []
                    img_url = results[0].get("url") if results else None
                    if not img_url:
                        raise HTTPException(status_code=502, detail="图片已生成但未取得地址")
                    return {"url": img_url}
                if status in ("FAILED", "CANCELED", "UNKNOWN"):
                    msg = output.get("message") or "图片生成失败，请稍后重试"
                    raise HTTPException(status_code=502, detail=str(msg)[:200])
        raise HTTPException(status_code=504, detail="图片生成超时，请稍后重试")
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"图片服务网络错误：{exc}") from exc


# ========== V187: 家庭数据云端自动备份（localStorage 兜底） ==========
# 家庭成员等数据仅存浏览器 localStorage，清缓存/换设备即丢。此处提供按家庭码存取的
# 快照接口：前端数据变动时防抖推送全量快照，本地数据缺失且云端有备份时自动恢复。
_FAMILY_BACKUP_DIR = Path(__file__).resolve().parent / "data" / "family_backups"
_FAMILY_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
# 允许备份的键（与前端 familyKey 隔离清单一致；值一律为原始字符串）
_FAMILY_BACKUP_KEYS = {
    "dietCalendar", "familyData", "contactsData", "diningGroups", "familyHomeAddress",
    "shoppingDay", "chatHistory", "dietKnowledge", "fridgeItems", "shoppingPlans",
    "purchaseHistory", "shoppingChecked", "currentDiningGroup", "snackItems",
    "lastAutoRecommendDate", "behaviorProfile", "dismissedRecommendDishes",
    "implicitPreferences", "preferenceProfile", "diningOutPlans", "courseProgress",
    "customCourses", "subscriptionStatus", "customCourseOrders",
}
_FAMILY_BACKUP_ID_RE = re.compile(r"^[A-HJ-NP-Z2-9]{8}$")  # 与前端 generateFamilyCode 字符集一致
# V430: 兼容旧版本地账号的家庭 ID（形如 family_mw4ad9xs520，17 位）。
# 旧账号从未能在云端备份（8 位强校验直接 422），放宽为"文件名安全"即可：
# 仅允许大写字母/数字/下划线/短横，长度 6~32，杜绝路径穿越。
_FAMILY_BACKUP_ID_SAFE_RE = re.compile(r"^[A-Z0-9_-]{6,32}$")
_FAMILY_BACKUP_MAX_BYTES = 3 * 1024 * 1024


class FamilyBackupRequest(BaseModel):
    familyId: str = Field(..., min_length=6, max_length=32)  # V430: 兼容旧版 ID，格式由下方 SAFE_RE 校验
    data: Dict[str, str] = Field(default_factory=dict)
    # V367: 用户主动删除成员等"合法缩减"需显式带上 force，否则服务端拒绝覆盖
    force: bool = False


def _family_backup_path(fid: str) -> Path:
    return _FAMILY_BACKUP_DIR / f"{fid}.json"


# ========== V367: 防"默认数据覆盖云端"校验 ==========
def _backup_member_count(data: Dict[str, str]) -> int:
    raw = data.get("familyData")
    if not raw:
        return 0
    try:
        arr = json.loads(raw)
        return len(arr) if isinstance(arr, list) else 0
    except (json.JSONDecodeError, TypeError):
        return 0


def _backup_calendar_dates(data: Dict[str, str]) -> int:
    raw = data.get("dietCalendar")
    if not raw:
        return 0
    try:
        obj = json.loads(raw)
        return len(obj) if isinstance(obj, dict) else 0
    except (json.JSONDecodeError, TypeError):
        return 0


def _backup_kb_count(data: Dict[str, str]) -> int:
    raw = data.get("dietKnowledge")
    if not raw:
        return 0
    try:
        arr = json.loads(raw)
        return len(arr) if isinstance(arr, list) else 0
    except (json.JSONDecodeError, TypeError):
        return 0


def _backup_fridge_count(data: Dict[str, str]) -> int:
    """V898: 统计云端快照中 fridgeItems 的食材条数"""
    raw = data.get("fridgeItems")
    if not raw:
        return 0
    try:
        arr = json.loads(raw)
        return len(arr) if isinstance(arr, list) else 0
    except (json.JSONDecodeError, TypeError):
        return 0


def _backup_shrink_guard(old_data: Dict[str, str], new_data: Dict[str, str], force: bool) -> Optional[str]:
    """V367: 拒绝会让云端数据"降级"的覆盖；返回错误文案，None 表示放行。

    背景：空设备/清缓存后若恢复失败，前端会用 1~3 人的默认数据把云端真实快照覆盖掉。
    规则：
    - force=True 时放行（用户主动删成员、清空数据等合法缩减），**但 fridgeItems 例外**——
      清缓存导致的空冰箱不是用户主动清空，必须保护铺底食材
    - 旧快照有成员、新快照没有 → 拒绝
    - 成员数减少且新快照 ≤ 3 人 → 拒绝（默认模板就是 1~3 人）
    - 日历有效日期从 ≥4 天降到不足一半 → 拒绝
    """
    # V898: fridgeItems 守卫——即使 force=true 也保护（防清缓存空数据覆盖铺底食材）
    old_fridge = _backup_fridge_count(old_data)
    new_fridge = _backup_fridge_count(new_data)
    if old_fridge >= 10 and new_fridge < old_fridge * 0.5:
        return f"冰箱食材由 {old_fridge} 条降为 {new_fridge} 条，疑似清缓存空数据覆盖"
    if force:
        return None
    old_members = _backup_member_count(old_data)
    new_members = _backup_member_count(new_data)
    if old_members and not new_members:
        return "缺少家庭成员数据，疑似默认数据覆盖"
    if old_members >= 3 and new_members and new_members <= 3 and new_members < old_members:
        return f"家庭成员由 {old_members} 人降为 {new_members} 人，疑似默认数据覆盖"
    old_dates = _backup_calendar_dates(old_data)
    new_dates = _backup_calendar_dates(new_data)
    if old_dates >= 4 and new_dates < max(1, old_dates // 2):
        return f"饮食日历由 {old_dates} 天降为 {new_dates} 天，疑似默认数据覆盖"
    # V697: 文库缩水防护（D4-05 事故：清缓存后种子库覆盖云端数百条文库）
    old_kb = _backup_kb_count(old_data)
    new_kb = _backup_kb_count(new_data)
    if old_kb > 50 and new_kb < old_kb * 0.5:
        return f"饮食文库由 {old_kb} 条降为 {new_kb} 条，疑似默认数据覆盖"
    return None


@app.post("/api/family-backup")
async def save_family_backup(req: FamilyBackupRequest) -> Dict[str, Any]:
    fid = (req.familyId or "").strip().upper()
    if not _FAMILY_BACKUP_ID_SAFE_RE.match(fid):
        return {"ok": False, "error": "家庭码格式不正确"}
    # V930: 频率限制——同家庭码 60 秒内只允许 1 次写
    now_ts = time.time()
    last_ts = _backup_last_write.get(fid, 0)
    if now_ts - last_ts < 60:
        return {"ok": False, "code": "RATE_LIMITED", "error": f"操作太频繁，请 {int(60 - (now_ts - last_ts))} 秒后再试"}
    _backup_last_write[fid] = now_ts
    clean: Dict[str, str] = {}
    total = 0
    for k, v in (req.data or {}).items():
        if k not in _FAMILY_BACKUP_KEYS or not isinstance(v, str):
            continue
        total += len(v.encode("utf-8"))
        if total > _FAMILY_BACKUP_MAX_BYTES:
            return {"ok": False, "error": "备份内容过大（>3MB），已拒绝"}
        clean[k] = v
    if not clean:
        return {"ok": False, "error": "备份内容为空"}
    # V367: 写盘前与旧快照比对，拒绝默认数据/异常缩减覆盖云端
    old_data: Dict[str, str] = {}
    path = _family_backup_path(fid)
    if path.exists():
        try:
            old_payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(old_payload, dict) and isinstance(old_payload.get("data"), dict):
                old_data = old_payload["data"]
        except (OSError, json.JSONDecodeError):
            old_data = {}
    blocked = _backup_shrink_guard(old_data, clean, bool(req.force))
    if blocked:
        print(f"[family-backup] 拒绝覆盖 {fid}: {blocked}")
        return {"ok": False, "code": "SHRINK_REJECTED", "error": blocked}
    payload = {"familyId": fid, "updatedAt": int(time.time()), "data": clean}
    tmp = _family_backup_path(fid).with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _family_backup_path(fid))  # 原子替换，防写一半断电留坏文件
    except OSError as exc:
        return {"ok": False, "error": f"写入失败：{exc}"}
    return {"ok": True, "updatedAt": payload["updatedAt"]}


class FamilyBackupGetRequest(BaseModel):
    familyId: str = Field(..., min_length=6, max_length=32)  # V430: 兼容旧版 ID


# 读取用 POST 而非 GET——先注册的 GET catch-all（/{path:path} 静态回退）会吞掉后注册的 GET 路由
@app.post("/api/family-backup/get")
async def get_family_backup(req: FamilyBackupGetRequest) -> Dict[str, Any]:
    fid = (req.familyId or "").strip().upper()
    if not _FAMILY_BACKUP_ID_SAFE_RE.match(fid):
        return {"ok": False, "error": "家庭码格式不正确"}
    path = _family_backup_path(fid)
    if not path.exists():
        return {"ok": False, "error": "无云端备份"}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "error": "备份文件损坏"}
    return {"ok": True, "updatedAt": payload.get("updatedAt", 0), "data": payload.get("data", {})}


# ========== V930: 邀请码体系 + 登录事件采集 + 备份频率限制 ==========
import secrets as _secrets
import string as _string

def _beta_db():
    """公测期 SQLite 连接（邀请码 + 登录事件）。"""
    _FH_DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = _sqlite3.connect(str(_FH_DB_PATH), timeout=10)
    conn.row_factory = _sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS invite_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL DEFAULT '未发放',
            bound_family TEXT DEFAULT '',
            bound_admin TEXT DEFAULT '',
            source TEXT DEFAULT '',
            note TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            issued_at TEXT DEFAULT '',
            claimed_at TEXT DEFAULT '',
            expire_at TEXT DEFAULT '',
            vip_expire_at TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS login_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT DEFAULT '',
            family_code TEXT DEFAULT '',
            user_mask TEXT DEFAULT '',
            event TEXT NOT NULL,
            method TEXT DEFAULT '',
            result TEXT NOT NULL,
            reason TEXT DEFAULT '',
            ip_city TEXT DEFAULT '',
            device_type TEXT DEFAULT '',
            browser TEXT DEFAULT '',
            app_version TEXT DEFAULT '',
            invite_code_mask TEXT DEFAULT ''
        )
    """)
    # V932: 导出日志表——每次导出 CSV 写一行，审计用
    conn.execute("""
        CREATE TABLE IF NOT EXISTS export_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT DEFAULT '',
            export_type TEXT DEFAULT '',
            rows_count INTEGER DEFAULT 0,
            note TEXT DEFAULT ''
        )
    """)
    # V968: invite_codes 加 assigned_password 字段（递增密码 jiayaojiXXX）
    try:
        conn.execute("ALTER TABLE invite_codes ADD COLUMN assigned_password TEXT DEFAULT ''")
    except Exception:
        pass  # 字段已存在
    conn.commit()
    return conn

def _gen_invite_code():
    """生成 JY-XXXX-YYYY 随机 8 位邀请码。"""
    alphabet = _string.ascii_uppercase + _string.digits
    return 'JY-' + ''.join(_secrets.choice(alphabet) for _ in range(4)) + '-' + ''.join(_secrets.choice(alphabet) for _ in range(4))

def _mask_family(fid):
    """家庭码脱敏：BHDV****WN36"""
    if len(fid) <= 8: return fid[:2] + '****' + fid[-2:] if len(fid) > 4 else '****'
    return fid[:4] + '****' + fid[-4:]

def _mask_user(name):
    """用户名脱敏：张**"""
    if not name: return ''
    if len(name) <= 1: return name + '**'
    return name[0] + '**'


class InviteGenerateRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=100)
    source: str = Field(default='', max_length=50)
    note: str = Field(default='', max_length=200)
    family_name: str = Field(default='', max_length=50)  # V930: 预建家庭名
    admin_name: str = Field(default='', max_length=50)   # V930: 邀请人姓名
    assign_password: bool = Field(default=True)          # V968: 是否自动分配递增密码

@app.post("/api/admin/invite/next-password")
async def admin_invite_next_password() -> Dict[str, Any]:
    """V968: 返回下一个可用的递增密码（不占用，仅预览）。"""
    conn = _beta_db()
    # 找已分配的最大编号
    row = conn.execute("SELECT assigned_password FROM invite_codes WHERE assigned_password != '' ORDER BY id DESC LIMIT 1").fetchone()
    next_num = 1
    if row and row["assigned_password"]:
        try:
            last = row["assigned_password"].replace("jiayaoji", "")
            next_num = int(last) + 1
        except Exception:
            next_num = 1
    conn.close()
    if next_num > 999:
        return {"ok": False, "error": "编号已用完（>999）"}
    return {"ok": True, "next_password": f"jiayaoji{next_num:03d}", "next_num": next_num}

class InviteDeleteRequest(BaseModel):
    id: int = Field(...)

@app.post("/api/admin/invite/delete")
async def admin_invite_delete(req: InviteDeleteRequest) -> Dict[str, Any]:
    """V979: 删除指定邀请码（仅超管用于清理测试数据）。"""
    conn = _beta_db()
    row = conn.execute("SELECT * FROM invite_codes WHERE id=?", (req.id,)).fetchone()
    if not row:
        conn.close()
        return {"ok": False, "error": "邀请码不存在"}
    conn.execute("DELETE FROM invite_codes WHERE id=?", (req.id,))
    conn.commit()
    conn.close()
    return {"ok": True}

@app.post("/api/admin/invite/generate")
async def admin_invite_generate(req: InviteGenerateRequest) -> Dict[str, Any]:
    """批量生成邀请码（超管后台）。预建家庭名+邀请人时直接绑定并标记'已发放'。"""
    conn = _beta_db()
    codes = []
    passwords = []  # V968: 返回每个邀请码对应的密码
    now_str = _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S")
    expire_str = (_dt_cls.now() + _td_cls(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    for _ in range(req.count):
        code = _gen_invite_code()
        while conn.execute("SELECT 1 FROM invite_codes WHERE code=?", (code,)).fetchone():
            code = _gen_invite_code()
        # V968: 自动分配递增密码
        assigned_pwd = ''
        if req.assign_password:
            row = conn.execute("SELECT assigned_password FROM invite_codes WHERE assigned_password != '' ORDER BY id DESC LIMIT 1").fetchone()
            next_num = 1
            if row and row["assigned_password"]:
                try:
                    next_num = int(row["assigned_password"].replace("jiayaoji", "")) + 1
                except Exception:
                    next_num = 1
            if next_num <= 999:
                assigned_pwd = f"jiayaoji{next_num:03d}"
                passwords.append(assigned_pwd)
        # 有预建家庭名 → 直接绑定，状态"已发放"；否则"未发放"
        status = '已发放' if req.family_name else '未发放'
        conn.execute(
            "INSERT INTO invite_codes (code, status, bound_family, bound_admin, source, note, created_at, issued_at, expire_at, assigned_password) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (code, status, req.family_name, req.admin_name, req.source, req.note, now_str, now_str if req.family_name else '', expire_str if req.family_name else '', assigned_pwd)
        )
        codes.append(code)
    conn.commit()
    conn.close()
    return {"ok": True, "codes": codes, "passwords": passwords, "count": len(codes)}

@app.post("/api/admin/invite/list")
async def admin_invite_list(status: str = "", page: int = 1, page_size: int = 50) -> Dict[str, Any]:
    """邀请码列表（超管后台）。"""
    conn = _beta_db()
    where = "WHERE status LIKE ?" if status else ""
    params = [f"%{status}%"] if status else []
    total = conn.execute(f"SELECT COUNT(*) FROM invite_codes {where}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM invite_codes {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        params + [page_size, (page-1)*page_size]
    ).fetchall()
    conn.close()
    return {"ok": True, "total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}

class InviteClaimRequest(BaseModel):
    code: str = Field(..., min_length=8, max_length=20)
    family_name: str = Field(..., min_length=1, max_length=50)
    admin_name: str = Field(default="", max_length=50)

@app.post("/api/beta/claim-invite")
async def beta_claim_invite(req: InviteClaimRequest) -> Dict[str, Any]:
    """用户领取邀请码——自动开通 beta_vip 365 天。"""
    code = req.code.strip().upper()
    conn = _beta_db()
    row = conn.execute("SELECT * FROM invite_codes WHERE code=?", (code,)).fetchone()
    if not row:
        conn.close()
        return {"ok": False, "error": "邀请码不存在"}
    if row["status"] == "已作废":
        conn.close()
        return {"ok": False, "error": "邀请码已作废"}
    if row["status"] == "已领取":
        conn.close()
        return {"ok": False, "error": "邀请码已被领取", "vip_expire_at": row["vip_expire_at"]}
    if row["status"] == "已过期":
        conn.close()
        return {"ok": False, "error": "邀请码已过期"}
    # 领取：绑定家庭 + 开通 vip 365 天
    now = _dt_cls.now()
    vip_expire = now + _td_cls(days=365)
    conn.execute(
        "UPDATE invite_codes SET status='已领取', bound_family=?, bound_admin=?, claimed_at=?, vip_expire_at=? WHERE code=?",
        (req.family_name, req.admin_name, now.strftime("%Y-%m-%d %H:%M:%S"), vip_expire.strftime("%Y-%m-%d %H:%M:%S"), code)
    )
    conn.commit()
    # V968: 返回该邀请码绑定的递增密码（前端自动登录用）
    assigned_pwd = row["assigned_password"] if "assigned_password" in row.keys() else ''
    conn.close()
    return {"ok": True, "vip_expire_at": vip_expire.strftime("%Y-%m-%d %H:%M:%S"), "assigned_password": assigned_pwd or ''}


class LoginEventRequest(BaseModel):
    family_code: str = Field(default="", max_length=32)
    event: str = Field(..., max_length=20)  # login/logout/fail/lock
    method: str = Field(default="", max_length=20)
    result: str = Field(..., max_length=20)  # success/fail
    reason: str = Field(default="", max_length=50)
    app_version: str = Field(default="", max_length=40)
    invite_code_mask: str = Field(default="", max_length=20)

@app.post("/api/login-event")
async def login_event(req: LoginEventRequest) -> Dict[str, Any]:
    """前端上报登录事件（成功/失败/锁定）。"""
    conn = _beta_db()
    # IP 城市解析（一期简化：不解析，留空；二期接 IP2Region）
    ip_city = ""
    conn.execute(
        "INSERT INTO login_events (ts, family_code, user_mask, event, method, result, reason, ip_city, device_type, browser, app_version, invite_code_mask) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (_dt_cls.now().strftime("%Y-%m-%d %H:%M:%S"),
         _mask_family(req.family_code), _mask_user(req.admin_name if hasattr(req, 'admin_name') else ''),
         req.event, req.method, req.result, req.reason,
         ip_city, "mobile", "PWA", req.app_version, req.invite_code_mask)
    )
    conn.commit()
    conn.close()
    return {"ok": True}


# 备份频率限制：同家庭码 60 秒内只允许 1 次写（在 save_family_backup 内使用）
_backup_last_write = {}  # fid -> timestamp


# ========== V932: 二期——用户登录与使用看板 ==========

@app.post("/api/admin/usage/overview")
async def usage_overview() -> Dict[str, Any]:
    """今日概览：6 张卡片数据。"""
    conn = _beta_db()
    today = _dt_cls.now().strftime("%Y-%m-%d")
    week_ago = (_dt_cls.now() - _td_cls(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    today_families = conn.execute(
        "SELECT COUNT(DISTINCT family_code) FROM login_events WHERE event='login' AND result='success' AND ts LIKE ?", (today + "%",)
    ).fetchone()[0]
    today_logins = conn.execute(
        "SELECT COUNT(*) FROM login_events WHERE event='login' AND result='success' AND ts LIKE ?", (today + "%",)
    ).fetchone()[0]
    today_new = conn.execute(
        "SELECT COUNT(*) FROM invite_codes WHERE status='已领取' AND claimed_at LIKE ?", (today + "%",)
    ).fetchone()[0]
    success = conn.execute("SELECT COUNT(*) FROM login_events WHERE result='success' AND ts LIKE ?", (today + "%",)).fetchone()[0]
    fail_pwd = conn.execute("SELECT COUNT(*) FROM login_events WHERE result='fail' AND reason='密码错' AND ts LIKE ?", (today + "%",)).fetchone()[0]
    fail_lock = conn.execute("SELECT COUNT(*) FROM login_events WHERE event='lock' AND ts LIKE ?", (today + "%",)).fetchone()[0]
    total = success + fail_pwd + fail_lock
    success_rate = round(success * 100.0 / total, 1) if total > 0 else 100.0
    trend = conn.execute(
        "SELECT substr(ts,1,10) as day, COUNT(DISTINCT family_code) as fams FROM login_events WHERE result='success' AND ts >= ? GROUP BY day ORDER BY day", (week_ago,)
    ).fetchall()
    top_cities = conn.execute(
        "SELECT COALESCE(ip_city,'未知') as city, COUNT(DISTINCT family_code) as fams FROM login_events WHERE result='success' AND ip_city != '' GROUP BY city ORDER BY fams DESC LIMIT 5"
    ).fetchall()
    conn.close()
    return {"ok": True, "today_families": today_families, "today_logins": today_logins, "today_new": today_new,
            "success_rate": success_rate,
            "trend": [{"day": r["day"], "fams": r["fams"]} for r in trend],
            "top_cities": [{"city": r["city"], "fams": r["fams"]} for r in top_cities]}

@app.post("/api/admin/usage/regions")
async def usage_regions() -> Dict[str, Any]:
    """地区分布。"""
    conn = _beta_db()
    rows = conn.execute(
        "SELECT COALESCE(ip_city,'未知') as city, COUNT(DISTINCT family_code) as fams, COUNT(*) as logins FROM login_events WHERE result='success' GROUP BY city ORDER BY logins DESC"
    ).fetchall()
    conn.close()
    return {"ok": True, "items": [{"city": r["city"], "fams": r["fams"], "logins": r["logins"]} for r in rows]}

@app.post("/api/admin/usage/logins")
async def usage_logins(result: str = "", page: int = 1, page_size: int = 20) -> Dict[str, Any]:
    """登录明细分页表格。"""
    conn = _beta_db()
    where = "WHERE result LIKE ?" if result else ""
    params = [f"%{result}%"] if result else []
    total = conn.execute(f"SELECT COUNT(*) FROM login_events {where}", params).fetchone()[0]
    rows = conn.execute(f"SELECT * FROM login_events {where} ORDER BY id DESC LIMIT ? OFFSET ?", params + [page_size, (page-1)*page_size]).fetchall()
    conn.close()
    return {"ok": True, "total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}

@app.post("/api/admin/usage/security")
async def usage_security() -> Dict[str, Any]:
    """异常检测：锁定/重复失败。"""
    conn = _beta_db()
    today = _dt_cls.now().strftime("%Y-%m-%d")
    locks = conn.execute("SELECT * FROM login_events WHERE event='lock' AND ts LIKE ? ORDER BY id DESC LIMIT 20", (today + "%",)).fetchall()
    repeated = conn.execute(
        "SELECT family_code, COUNT(*) as fails FROM login_events WHERE result='fail' AND ts LIKE ? GROUP BY family_code HAVING fails > 3 ORDER BY fails DESC LIMIT 20", (today + "%",)
    ).fetchall()
    conn.close()
    return {"ok": True, "locks": [dict(r) for r in locks], "repeated_fails": [{"family": r["family_code"], "fails": r["fails"]} for r in repeated]}

@app.post("/api/admin/usage/export")
async def usage_export() -> Dict[str, Any]:
    """导出登录明细 CSV（带水印）。"""
    import csv as _csv, io as _io
    conn = _beta_db()
    rows = conn.execute("SELECT * FROM login_events ORDER BY id DESC LIMIT 500").fetchall()
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["时间","家庭(脱敏)","事件","方式","结果","原因","城市","版本","水印"])
    for r in rows:
        w.writerow([r["ts"],r["family_code"],r["event"],r["method"],r["result"],r["reason"],r["ip_city"],r["app_version"],"#内部使用"])
    # V932: 写导出日志（审计用）
    conn.execute(
        "INSERT INTO export_logs (ts, export_type, rows_count, note) VALUES (?, ?, ?, ?)",
        (_dt_cls.now().strftime("%Y-%m-%d %H:%M:%S"), "login_events_csv", len(rows), "#内部使用")
    )
    conn.commit()
    conn.close()
    return {"ok": True, "csv": buf.getvalue()}


# ========== V188: 意见反馈收集（测试期轻量方案，追加写 jsonl） ==========
_FEEDBACK_PATH = Path(__file__).resolve().parent / "data" / "feedback.jsonl"


class FeedbackRequest(BaseModel):
    content: str = Field(..., max_length=2000)
    contact: str = Field(default="", max_length=100)
    familyId: str = Field(default="", max_length=20)
    page: str = Field(default="", max_length=300)
    appVer: str = Field(default="", max_length=40)
    ua: str = Field(default="", max_length=300)
    # V426: 内容纠错——kind=content_correction 时进入超管「内容纠错」红点列表
    kind: str = Field(default="", max_length=40)
    articleId: str = Field(default="", max_length=80)
    articleTitle: str = Field(default="", max_length=200)
    articleDate: str = Field(default="", max_length=20)
    articleType: str = Field(default="", max_length=20)


@app.post("/api/feedback")
async def save_feedback(req: FeedbackRequest) -> Dict[str, Any]:
    content = req.content.strip()
    if not content:
        return {"ok": False, "error": "反馈内容为空"}
    record = {
        "id": uuid.uuid4().hex[:12],
        "ts": _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S"),
        "familyId": req.familyId.strip().upper(),
        "contact": req.contact.strip(),
        "page": req.page.strip(),
        "appVer": req.appVer.strip(),
        "ua": req.ua.strip(),
        "content": content,
        "kind": req.kind.strip(),
        "articleId": req.articleId.strip(),
        "articleTitle": req.articleTitle.strip(),
        "articleDate": req.articleDate.strip(),
        "articleType": req.articleType.strip(),
    }
    try:
        _FEEDBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_FEEDBACK_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        return {"ok": False, "error": f"写入失败：{exc}"}
    return {"ok": True}


# ========== V426: 内容纠错反馈（超管系统监控红点） ==========
_FEEDBACK_ACK_PATH = _FEEDBACK_PATH.parent / "feedback_ack.json"


def _feedback_read_all() -> List[Dict[str, Any]]:
    """读取全部反馈记录（feedback.jsonl，逐行 JSON）。"""
    items: List[Dict[str, Any]] = []
    try:
        with open(_FEEDBACK_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    items.append(obj)
    except OSError:
        pass
    return items


def _feedback_ack_load() -> Dict[str, int]:
    try:
        data = json.loads(_FEEDBACK_ACK_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: Dict[str, int] = {}
    for k, v in data.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def _feedback_unacked(limit: int = 20) -> Tuple[List[Dict[str, Any]], int]:
    """返回未读「内容纠错」反馈（最新在前）与未读总数。"""
    acked = _feedback_ack_load()
    rows: List[Dict[str, Any]] = []
    for i, rec in enumerate(_feedback_read_all()):
        if str(rec.get("kind") or "") != "content_correction":
            continue
        fid = str(rec.get("id") or f"fb_{i}_{rec.get('ts', '')}")
        if fid in acked:
            continue
        rows.append({
            "id": fid,
            "ts": rec.get("ts", ""),
            "familyId": rec.get("familyId", ""),
            "content": rec.get("content", ""),
            "articleId": rec.get("articleId", ""),
            "articleTitle": rec.get("articleTitle", ""),
            "articleDate": rec.get("articleDate", ""),
            "articleType": rec.get("articleType", ""),
        })
    return rows[-limit:][::-1], len(rows)


# ========== V224: 复盘「治未病风险预警」AI 归因（POST /api/review-risk） ==========
class ReviewRiskRequest(BaseModel):
    date: str = ""
    familyId: str = "default"
    familyBrief: str = ""
    weekStats: Dict[str, Any] = {}
    dishes: List[str] = []


_REVIEW_RISK_SYSTEM = """你是一名预防医学营养师。你的任务是找出用户饮食中的风险点，并用科学预防的角度提示。

【强制约束】
1. 禁止使用“治疗”“治愈”“导致疾病”“远离疾病”等词汇。
2. 必须使用“增加风险”“不利于指标稳定”“负担加重”等预防性科普词汇。
3. 例如：不能写“吃多了会得高血压”，必须写“长期高盐摄入容易增加心血管压力，建议控盐”。
4. 只做饮食结构分析与生活方式建议，不做诊断，不推荐药物或保健品。

【输出要求】只返回一个 JSON 对象，不要代码块，不要任何多余说明：
{"riskLevel":"warning","issue":"钠摄入偏高","scientificAdvice":"长期高钠不利于血压稳定，建议下周尝试用香料代替盐","callExpertSuggest":true}
riskLevel 只能取 ok / warning / danger；issue 不超过 12 个字；scientificAdvice 控制在 40-80 字；callExpertSuggest 为布尔值。"""

_REVIEW_RISK_BAD_WORDS = ["治疗", "治愈", "导致疾病", "远离疾病", "包治", "药到病除", "诊断", "处方"]
_REVIEW_RISK_CACHE: Dict[str, Any] = {}


def _clean_review_risk(parsed: Dict[str, Any]) -> Dict[str, Any]:
    level = str(parsed.get("riskLevel") or "warning").strip().lower()
    if level not in ("ok", "warning", "danger"):
        level = "warning"
    issue = str(parsed.get("issue") or "").strip()[:20]
    advice = str(parsed.get("scientificAdvice") or "").strip()[:200]
    for w in _REVIEW_RISK_BAD_WORDS:
        if w in advice:
            advice = advice.replace(w, "")
    for w in _REVIEW_RISK_BAD_WORDS[:2]:
        if w in issue:
            issue = issue.replace(w, "")
    expert = parsed.get("callExpertSuggest")
    if isinstance(expert, str):
        expert = expert.strip().lower() in ("true", "1", "yes", "是")
    return {
        "riskLevel": level,
        "issue": issue,
        "scientificAdvice": advice,
        "callExpertSuggest": bool(expert),
    }


@app.post("/api/review-risk", dependencies=[Depends(check_ai_quota)])
async def review_risk(req: ReviewRiskRequest) -> Dict[str, Any]:
    """V224: 依本周饮食统计做风险归因，返回预防医学口径的 JSON。"""
    date_str = (req.date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        date_str = _date_cls.today().strftime("%Y-%m-%d")
    family_id = (req.familyId or "default").strip()[:32]
    st = req.weekStats or {}
    sig = "|".join(str(st.get(k, "")) for k in ("days", "total", "oilCount", "saltCount", "sugarCount", "vegCount"))
    cache_key = f"{family_id}|{date_str}|{sig}"
    hit = _REVIEW_RISK_CACHE.get(cache_key)
    if hit and time.time() <= hit.get("expire", 0):
        return hit["data"]

    dishes = [str(d).strip() for d in (req.dishes or []) if str(d).strip()][:30]
    user_lines = [
        f"【统计周期】最近 7 天，有记录 {st.get('days', 0)} 天，共 {st.get('total', 0)} 道菜",
        f"【高油菜品】{st.get('oilCount', 0)} 道（占比 {round(float(st.get('oilRatio', 0) or 0) * 100)}%）",
        f"【高盐菜品】{st.get('saltCount', 0)} 道（占比 {round(float(st.get('saltRatio', 0) or 0) * 100)}%）",
        f"【高糖菜品】{st.get('sugarCount', 0)} 道（占比 {round(float(st.get('sugarRatio', 0) or 0) * 100)}%）",
        f"【蔬菜类】{st.get('vegCount', 0)} 道",
        f"【家庭情况】{(req.familyBrief or '').strip()[:200] or '普通家庭'}",
        f"【本周菜品】{'、'.join(dishes) if dishes else '未记录'}",
    ]
    result = None
    for attempt in range(2):
        try:
            content = await call_qwen(
                [
                    {"role": "system", "content": _REVIEW_RISK_SYSTEM},
                    {"role": "user", "content": "\n".join(user_lines)},
                ],
                json_mode=True,
                max_tokens=400,
                task_type="review_risk",
            )
        except Exception as e:
            print(f"[review-risk] call_qwen error (attempt {attempt + 1}): {e}")
            continue
        try:
            parsed = extract_json_object(content)
        except Exception as e:
            print(f"[review-risk] json parse error (attempt {attempt + 1}): {e}")
            continue
        if not isinstance(parsed, dict) or not parsed.get("issue"):
            continue
        cand = _clean_review_risk(parsed)
        if not cand["scientificAdvice"]:
            continue
        result = cand
        break

    if result is None:
        return {"ok": False, "error": "风险归因生成失败"}

    data = {"ok": True, **result}
    _REVIEW_RISK_CACHE[cache_key] = {"expire": time.time() + 6 * 3600, "data": data}
    return data


# ========== V225: AI 专家营养师评估（POST /api/expert-assess） ==========
class ExpertAssessRequest(BaseModel):
    familyId: str = ""
    familyBrief: str = ""
    imageBase64: str = ""   # 可带 data:image/...;base64, 前缀
    userPrompt: str = ""
    mode: str = "ai"        # ai（默认）；human 为未来真人营养师接入预留


_EXPERT_DISCLAIMER = "本评估由 AI 营养模型生成，仅供日常膳食参考，不能替代医生临床诊断。慢病及用药调整请务必遵医嘱。"

_EXPERT_SYSTEM = """你是高级临床营养师。请分析用户上传的体检报告并给出膳食建议。

【红线要求】
1. 严禁做疾病诊断！
2. 严禁说“吃什么药”！
3. 严禁使用“治疗/治愈”词汇！
4. 不得承诺疗效，不得推荐药品、保健品或替代治疗方案。
5. 只从膳食结构、烹饪方式、食材选择、作息与运动等生活方式角度给建议。
6. 涉及指标异常时，用“提示关注”“建议复查”“遵医嘱”等表述。
7. 正文中严禁出现任何具体疾病名称（如高血压、糖尿病、脂肪肝、高尿酸血症、痛风、冠心病等）。体检单或用户描述里出现病名时，一律改写为中性描述：“血压指标高于参考范围”“肝脏超声提示回声增强”“尿酸指标高于参考范围”“血脂指标高于参考范围”，并提示遵医嘱复查。

【输出要求】
输出结构清晰的中文报告，依次包含：
一、报告要点解读（只描述指标与饮食的关联，不下结论，不出现疾病名称）
二、饮食原则
三、一日三餐搭配建议
四、需要留意的提醒
全文控制在 700 字以内，不使用 Markdown 表格。"""

_EXPERT_BAD_WORDS = ["治疗", "治愈", "降三高", "防癌", "导致疾病", "远离疾病", "包治", "药到病除", "吃药", "处方药", "停药"]

# D5-07: 疾病名中性化词典（按长词优先替换，确保「中度脂肪肝」先于「脂肪肝」命中）
_EXPERT_DISEASE_MAP: List[Tuple[str, str]] = [
    ("重度脂肪肝", "肝脏影像学提示需关注"),
    ("中度脂肪肝", "肝脏超声提示回声增强"),
    ("轻度脂肪肝", "肝脏超声提示回声稍增强"),
    ("脂肪性肝炎", "肝脏相关指标需关注"),
    ("脂肪肝", "肝脏超声提示回声增强"),
    ("高血压病", "血压指标高于参考范围"),
    ("高血压", "血压指标高于参考范围"),
    ("糖尿病", "血糖指标高于参考范围"),
    ("高尿酸血症", "尿酸指标高于参考范围"),
    ("高脂血症", "血脂指标高于参考范围"),
    ("高胆固醇血症", "胆固醇指标高于参考范围"),
    ("血脂异常", "血脂指标高于参考范围"),
    ("痛风", "尿酸相关指标需关注"),
    ("冠心病", "心血管相关指标需关注"),
    ("动脉粥样硬化", "血管健康相关指标需关注"),
    ("慢性肾病", "肾脏相关指标需关注"),
    ("肾功能不全", "肾脏相关指标需关注"),
    ("甲状腺功能减退", "甲状腺功能指标需关注"),
    ("甲减", "甲状腺功能指标需关注"),
]


def _expert_neutralize_disease(text: str) -> str:
    """D5-07: 把 AI 正文里的具体疾病名称改写为中性指标描述，避免医疗表述风险。"""
    out = text or ""
    for name, neutral in _EXPERT_DISEASE_MAP:
        if name and name in out:
            out = out.replace(name, neutral)
    return out


@app.post("/api/expert-assess", dependencies=[Depends(check_ai_quota)])
async def expert_assess(req: ExpertAssessRequest) -> Dict[str, Any]:
    """V225: 体检单 + 问题描述 → AI 专家营养师膳食评估（带合规免责声明）。"""
    prompt = (req.userPrompt or "").strip()[:600]
    brief = (req.familyBrief or "").strip()[:300]
    img = (req.imageBase64 or "").strip()
    if not prompt and not img:
        return {"ok": False, "error": "请上传体检单或描述需要关注的问题"}

    if img and not img.startswith("data:"):
        img = "data:image/jpeg;base64," + img
    if img and len(img) > 11 * 1024 * 1024:
        return {"ok": False, "error": "图片过大（超过 8MB），请压缩后重试"}

    user_lines = [
        "【家庭情况】" + (brief or "未提供"),
        "【用户关注】" + (prompt or "请根据体检单给出日常膳食建议"),
        "请按输出要求生成膳食评估报告。",
    ]
    messages: List[Dict[str, Any]] = [{"role": "system", "content": _EXPERT_SYSTEM}]
    if img:
        messages.append({
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": img}},
                {"type": "text", "text": "\n".join(user_lines)},
            ],
        })
    else:
        messages.append({"role": "user", "content": "\n".join(user_lines)})

    result = ""
    used_vision = False
    try:
        if img:
            result, _p = await route_vision(messages, max_tokens=2000, timeout=120.0, task_type="expert_assess")
            used_vision = True
        else:
            result = await call_qwen(messages, max_tokens=2000, task_type="expert_assess")
    except Exception as e:
        print(f"[expert-assess] AI 调用失败：{e}")
        return {"ok": False, "error": "AI 评估服务暂时不可用，请稍后重试"}

    text = str(result or "").strip()
    if not text:
        return {"ok": False, "error": "AI 未能生成评估内容，请补充问题描述后重试"}
    for w in _EXPERT_BAD_WORDS:
        if w in text:
            text = text.replace(w, "")
    # D5-07: 疾病名中性化（模型可能复述体检单结论，这里做兜底改写）
    text = _expert_neutralize_disease(text)
    text = text.replace("**", "").strip()
    if not text.startswith(_EXPERT_DISCLAIMER):
        text = _EXPERT_DISCLAIMER + "\n\n" + text
    if not text.endswith(_EXPERT_DISCLAIMER):
        text = text + "\n\n" + _EXPERT_DISCLAIMER

    return {"ok": True, "result": text, "usedVision": used_vision, "mode": "ai"}


# ========== V226: 专项健康饮食计划生成（POST /api/special-plan） ==========
class SpecialPlanRequest(BaseModel):
    memberBrief: str = ""
    planType: str = ""       # illness / growth / athlete / fitness / pregnancy / infant
    description: str = ""
    familyBrief: str = ""
    solarTerm: str = ""
    fangRefs: List[str] = []  # V378: 匹配的 3-5 条「食方」参考资料（文本兜底）
    fangRag: List[Dict[str, Any]] = []  # V381: 本地 RAG 检索出的食方 JSON 语料
    allergens: List[str] = []  # V381: 家庭过敏原（命中参考语料食材须剔除）
    shifangRef: str = ""  # V589: 症状食养方库全文（饮食原则+食方+按语，前端 edu/shifang.js）


_SPECIAL_PLAN_LABELS = {
    "illness": "生病调理",
    "chronic": "长期养护",
    "occupation": "职业人群",
    "elder": "中老年养护",
    "growth": "孩子成长",
    "athlete": "体育生备赛",
    "fitness": "健身减脂",
    "pregnancy": "孕期护理",
    "infant": "婴儿辅食",
}

_SPECIAL_PLAN_PROMPT = """你是一位专业的家庭营养师。请为家庭中的这位成员制定一个为期 7 天的专项健康饮食计划。
【成员】{memberBrief}
【家庭背景】{familyBrief}
【计划类型】{planType}
【具体情况】{description}
【当前节气】{solarTerm}
【家庭成员过敏原】{allergens}
【专家参考语料】：
{fangRefs}
{shifangBlock}
【任务要求】：
1. 请根据上述传统食方，结合用户的节气与体质，生成今天的一日三餐。
2. 如果参考语料中的食材与用户过敏原冲突，必须剔除，并在报告中说明原因。
3. 必须严格规避医疗词汇（治疗、治愈、降三高、防癌），只能使用“滋养、润燥、健脾”等食养词汇。
4. 如果某项传统食材（如：人参）不适合该家庭成员（如：儿童），请坚决剔除，并说明原因。

【要求】
1. 输出一个包含 7 天一日三餐的 JSON 数据；每一天的早、中、晚餐每餐只推荐一个食方（全天三餐+加餐共不超过 5 个食方），食方须是主食与菜肴搭配的完整一餐，同一餐不能只给一碗汤/羹。
2. 同一餐最多只能有 1 道「粥/糊/羹/汤/面」类；同一天不得重复同一道菜，也不得重复同一蔬菜主食材。
3. 生成一段 200 字左右的【专项健康饮食报告】。
4. 报告需结合节气（当前为{solarTerm}）。
5. 严禁使用治疗、治愈等医疗词汇。生病调理需强调补水、易消化；若【具体情况】中的场景不是生病（如考前冲刺、术后恢复、生理期、熬夜加班），请按该场景的配餐重点安排，不要套用发热病程逻辑；长期养护需强调低GI主食、少油少盐、足量蔬菜与优质蛋白，并说明饮食不能替代药物；孩子成长/体育生需强调高蛋白高钙；职业人群需按作息安排三餐节奏（久坐控精制碳水与油、夜班温和进餐、体力劳动保证能量与蛋白）；中老年需保证足量优质蛋白、钙与维D，少盐少油、食材软烂易嚼好吸收。
6. 每餐只写 1 个食方（每餐数组长度=1，不要用「、」连接多道菜），返回格式：{{ "weeklyPlan": {{ "day1": ["小米红枣粥", "莲子炖瘦猪肉", "山药排骨汤"], "day2": ["...", "...", "..."] }}, "report": "..." }}
只输出 JSON，不要输出 Markdown 代码块或额外说明。"""


@app.post("/api/special-plan", dependencies=[Depends(check_ai_quota)])
async def special_plan(req: SpecialPlanRequest) -> Dict[str, Any]:
    """V226: 生成 7 天专项食谱（day1~day7 三餐）与专项健康饮食报告。"""
    plan_type = (req.planType or "").strip()
    label = _SPECIAL_PLAN_LABELS.get(plan_type)
    if not label:
        return {"ok": False, "error": "不支持的专项健康饮食计划类型"}
    description = (req.description or "").strip()[:600]
    if not description:
        return {"ok": False, "error": "请填写具体情况"}

    member_brief = (req.memberBrief or "").strip()[:300] or "家庭成员"
    family_brief = (req.familyBrief or "").strip()[:500] or "普通家庭"
    solar_term = (req.solarTerm or "").strip()[:20] or "当季"
    # V381: 优先使用前端本地 RAG 检索出的食方 JSON 语料；缺失时回退 V378 文本参考（含长度/条数兜底）
    rag_refs: List[Dict[str, Any]] = []
    for item in (req.fangRag or [])[:5]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:40]
        if not name:
            continue
        rag_refs.append({
            "name": name,
            "source": str(item.get("source") or "").strip()[:60],
            "suitable": [str(x).strip()[:8] for x in (item.get("suitable") or []) if str(x).strip()][:6],
            "ingredients": str(item.get("ingredients") or "").strip()[:120],
            "steps": str(item.get("steps") or "").strip()[:200],
            "contraindications": str(item.get("contraindications") or "").strip()[:120],
        })
    if not rag_refs:
        for text in (req.fangRefs or [])[:5]:
            text = str(text).strip()
            if not text:
                continue
            m = re.match(r"《([^》]+)》", text)
            rag_refs.append({
                "name": (m.group(1) if m else text[:40]),
                "source": "", "suitable": [], "ingredients": "",
                "steps": "", "contraindications": "",
            })
    fang_text = json.dumps(rag_refs, ensure_ascii=False, indent=1) if rag_refs else "（暂无匹配食方，请结合节气与成员体质常规推演。）"
    allergen_list = [str(a).strip()[:20] for a in (req.allergens or []) if str(a).strip()][:10]
    allergen_text = "、".join(allergen_list) if allergen_list else "无已知过敏原"
    # V589: 症状食养方库（如失眠 12 则）注入——命中症状时强制优先从中选方，每餐一方、三餐不同方
    shifang_ref = (req.shifangRef or "").strip()[:6000]
    if shifang_ref:
        shifang_block = (
            "【症状食养方库（传统食方）】：\n" + shifang_ref + "\n"
            "推荐食方必须优先从以上传统食养方中选择（可微调食材用量以适配家庭），每餐一方；三餐分别选不同方。"
        )
    else:
        shifang_block = ""

    prompt = _SPECIAL_PLAN_PROMPT.format(
        memberBrief=member_brief,
        familyBrief=family_brief,
        planType=label,
        description=description,
        solarTerm=solar_term,
        allergens=allergen_text,
        fangRefs=fang_text,
        shifangBlock=shifang_block,
    )
    messages = [
        {"role": "system", "content": "你是家肴记的专业家庭营养师，严格按用户要求的 JSON 格式输出。"},
        {"role": "user", "content": prompt},
    ]

    try:
        raw = await call_qwen(messages, json_mode=True, max_tokens=2200, task_type="special_plan", timeout=90.0)
        parsed = extract_json_object(raw)
    except Exception as exc:
        print(f"[special-plan] AI failed: {exc}")
        return {"ok": False, "error": "AI 生成失败，请稍后重试"}

    if not isinstance(parsed, dict):
        return {"ok": False, "error": "AI 返回格式异常，请稍后重试"}

    weekly_raw = parsed.get("weeklyPlan") or parsed.get("weekly_plan") or {}
    if not isinstance(weekly_raw, dict):
        weekly_raw = {}
    raw_days = weekly_raw.get("days") or weekly_raw.get("week") or []
    if not isinstance(raw_days, list):
        raw_days = []

    weekly_plan: Dict[str, List[str]] = {}
    for i in range(1, 8):
        item = weekly_raw.get(f"day{i}") or weekly_raw.get(f"day_{i}")
        if item is None and len(raw_days) >= i:
            item = raw_days[i - 1]
        if isinstance(item, dict):
            item = [
                item.get("breakfast") or item.get("breakfastName"),
                item.get("lunch") or item.get("lunchName"),
                item.get("dinner") or item.get("dinnerName"),
            ]
        if isinstance(item, list):
            meals = [str(x).strip() for x in item if x is not None and str(x).strip()][:3]
        elif isinstance(item, str) and item.strip():
            meals = [item.strip()]
        else:
            meals = []
        while len(meals) < 3:
            meals.append("")
        weekly_plan[f"day{i}"] = meals

    if not any(any(m for m in meals) for meals in weekly_plan.values()):
        return {"ok": False, "error": "AI 未生成有效食谱，请补充具体情况后重试"}

    report = str(parsed.get("report") or "").strip()
    for w in _EXPERT_BAD_WORDS:
        report = report.replace(w, "")
    if not report:
        report = f"本周结合{solar_term}节气安排饮食，以新鲜当季食材为主，三餐规律、荤素搭配，按计划执行并留意身体反馈。"
    # 统一报告标题（兼容模型残留的旧标题「专项饮食报告」）
    report = report.replace("【专项饮食报告】", "").strip()
    if not report.startswith("【专项健康饮食报告】"):
        report = "【专项健康饮食报告】" + report
    if _EXPERT_DISCLAIMER not in report:
        report = report + "\n\n" + _EXPERT_DISCLAIMER

    return {
        "ok": True,
        "planType": plan_type,
        "planLabel": label,
        "weeklyPlan": weekly_plan,
        "report": report,
        "fangRefsUsed": rag_refs,
    }


# ========== V251: 食邦邻聚发帖 AI 审核 + 举报受理（POST /api/audit-post、POST /api/report-post） ==========
class AuditPostRequest(BaseModel):
    title: str = Field(default="", max_length=100)
    content: str = Field(default="", max_length=2000)
    type: str = Field(default="", max_length=20)


_AUDIT_POST_TYPE_LABELS = {"mutual": "邻里互助", "group_buy": "社区拼购", "activity": "社区活动"}

_AUDIT_POST_PROMPT = """你是社区互助信息审核员。请审核以下用户发布的信息：
【标题】{title}
【内容】{content}
【分类】{type}

【审核红线】：
1. 严禁出现医疗功效承诺（治疗、治愈、降血压、偏方等）。
2. 严禁出现金融诈骗、高额返利、拉人头、诱导私下巨额转账。
3. 严禁出现黄赌毒、政治敏感、违禁品交易。
4. 严禁出现谩骂、地域歧视等攻击性言论。

【判定标准】：
如果触碰红线，返回 {{ "passed": false, "reason": "具体驳回原因" }}
如果是正常的邻里互助、拼购、聚餐，返回 {{ "passed": true, "reason": "" }}。
请严格返回 JSON。"""

# 关键词兜底：拦住最明显的红线词，避免 AI 漏判后直接发布
_AUDIT_POST_BANNED = [
    "治愈", "包治", "偏方", "药到病除", "根治", "降血压", "降血糖",
    "高额返利", "拉人头", "刷单", "稳赚", "日入过万", "内部消息",
    "毒品", "冰毒", "大麻", "赌博", "博彩", "色情", "枪支", "违禁品",
]


def _audit_post_banned_hits(text: str) -> List[str]:
    body = text or ""
    return [w for w in _AUDIT_POST_BANNED if w in body]


@app.post("/api/audit-post")
async def audit_post(req: AuditPostRequest) -> Dict[str, Any]:
    """V251: 邻里信息发布前 AI 审核，返回 {passed, reason}。"""
    title = (req.title or "").strip()
    content = (req.content or "").strip()
    type_label = _AUDIT_POST_TYPE_LABELS.get((req.type or "").strip(), "邻里互助")
    if not title or not content:
        return {"passed": False, "reason": "标题和内容不能为空"}

    hits = _audit_post_banned_hits(title + "\n" + content)
    if hits:
        return {"passed": False, "reason": "内容含违规信息：" + "、".join(hits[:3])}

    prompt = _AUDIT_POST_PROMPT.format(
        title=title[:80], content=content[:800], type=type_label
    )
    messages = [
        {"role": "system", "content": "你是家肴记社区的信息审核员，只输出 JSON。"},
        {"role": "user", "content": prompt},
    ]
    try:
        raw = await call_qwen(
            messages, json_mode=True, max_tokens=300, task_type="audit_post", timeout=30.0
        )
        parsed = extract_json_object(raw)
    except Exception as exc:
        print(f"[audit-post] AI failed: {exc}")
        # 审核不可用时按不通过处理，避免绕过审核直接发布
        return {"passed": False, "reason": "审核服务暂时不可用，请稍后再试"}

    if not isinstance(parsed, dict) or "passed" not in parsed:
        return {"passed": False, "reason": "审核结果异常，请稍后再试"}

    passed_raw = parsed.get("passed")
    if isinstance(passed_raw, str):
        passed = passed_raw.strip().lower() in {"true", "1", "yes", "pass", "通过"}
    else:
        passed = bool(passed_raw)
    if passed:
        return {"passed": True, "reason": ""}
    reason = str(parsed.get("reason") or "").strip()[:100]
    return {"passed": False, "reason": reason or "内容不符合社区发布规范"}


# ========== V255: 积分内容审核（POST /api/audit-content） ==========
class AuditContentRequest(BaseModel):
    actionType: str = Field(default="", max_length=30)
    content: str = Field(default="", max_length=2000)


_AUDIT_CONTENT_ACTION_LABELS = {
    "checkin": "每日打卡",
    "post": "发布邻聚信息",
    "diary": "记录膳食日记",
    "recipe": "分享食谱",
    "comment": "发布评论",
}

_AUDIT_CONTENT_PROMPT = """你是家肴记社区内容审核员。请审核以下用户提交的内容：
【行为】{action}
【内容】{content}

【审核红线】：
1. 严禁医疗功效承诺（治疗、治愈、降血压、偏方、包治等）。
2. 严禁金融诈骗、高额返利、拉人头、诱导私下转账。
3. 严禁黄赌毒、政治敏感、违禁品交易。
4. 严禁谩骂、地域歧视、人身攻击、虚假广告。

【判定标准】：
若触碰红线，返回 {{ "passed": false, "reason": "具体驳回原因" }}；
若为正常的饮食记录、邻里分享、打卡内容，返回 {{ "passed": true, "reason": "" }}。
请严格返回 JSON。"""


@app.post("/api/audit-content")
async def audit_content(req: AuditContentRequest) -> Dict[str, Any]:
    """V255: 积分相关内容的 AI 审核，返回 {passed, reason}。"""
    content = (req.content or "").strip()
    if not content:
        return {"passed": False, "reason": "内容不能为空"}

    hits = _audit_post_banned_hits(content)
    if hits:
        return {"passed": False, "reason": "内容含违规信息：" + "、".join(hits[:3])}

    action_label = _AUDIT_CONTENT_ACTION_LABELS.get(
        (req.actionType or "").strip(), "内容提交"
    )
    prompt = _AUDIT_CONTENT_PROMPT.format(action=action_label, content=content[:800])
    messages = [
        {"role": "system", "content": "你是家肴记社区的信息审核员，只输出 JSON。"},
        {"role": "user", "content": prompt},
    ]
    try:
        raw = await call_qwen(
            messages, json_mode=True, max_tokens=300, task_type="audit_content", timeout=30.0
        )
        parsed = extract_json_object(raw)
    except Exception as exc:
        print(f"[audit-content] AI failed: {exc}")
        return {"passed": False, "reason": "审核服务暂时不可用，请稍后再试"}

    if not isinstance(parsed, dict) or "passed" not in parsed:
        return {"passed": False, "reason": "审核结果异常，请稍后再试"}

    passed_raw = parsed.get("passed")
    if isinstance(passed_raw, str):
        passed = passed_raw.strip().lower() in {"true", "1", "yes", "pass", "通过"}
    else:
        passed = bool(passed_raw)
    if passed:
        return {"passed": True, "reason": ""}
    reason = str(parsed.get("reason") or "").strip()[:100]
    return {"passed": False, "reason": reason or "内容不符合社区规范"}


# ========== V267: 超管 AI 批量生成公共知识（POST /api/admin/generate-batch-knowledge） ==========
class GenerateBatchKnowledgeRequest(BaseModel):
    category: str = Field(default="recipe", max_length=20)
    topic: str = Field(default="", max_length=60)
    count: int = Field(default=5, ge=1, le=10)


# 主分类：前端 id → (中文名, 前端条目 type)；入参同时兼容中文分类名
_KB_GEN_CATEGORIES = {
    "recipe": ("食谱", "recipe"),
    "ingredient": ("食材", "ingredient"),
    "shiyang": ("食养", "shiyang"),
    "shiwen": ("食文", "article"),
}
_KB_CATEGORY_ALIASES = {
    "食谱": "recipe",
    "食材": "ingredient",
    "食养": "shiyang",
    "食文": "shiwen",
    "article": "shiwen",
}

# 合规校验：医疗功效类红线词（命中即整条剔除）
_KB_BANNED_WORDS = [
    "治疗", "治愈", "根治", "痊愈", "药到病除", "包治", "特效", "疗效", "药效",
    "处方", "偏方", "药物", "用药", "服药", "疗程", "主治", "适应症",
    "降三高", "降血压", "降血糖", "降血脂", "预防疾病", "防治", "抗癌", "消炎",
    "壮阳", "丰胸", "排毒养颜",
]


def _kb_compliance_hits(text: str) -> List[str]:
    """批量生成内容的合规校验：返回命中的违禁词（空表示通过）。"""
    body = text or ""
    hits = [w for w in _KB_BANNED_WORDS if w in body]
    hits += _audit_post_banned_hits(body)
    return list(dict.fromkeys(hits))


_KB_GEN_PROMPT = """你是一位专业的家庭饮食知识库编辑。请根据以下要求，批量生成 {count} 条知识条目：
【分类】{category}
【主题】{topic}

【格式要求】
返回严格的 JSON 数组格式：
[
  {{
    "title": "条目标题（必须精炼）",
    "content": "正文内容（200字左右，逻辑清晰）",
    "tags": ["标签1", "标签2"]
  }}
]

【红线约束】
1. 必须严格规避医疗词汇（治疗、治愈、降三高、预防疾病等）。
2. 如果是食谱，请简要写出核心步骤；如果是食材，请写出其特点与烹饪建议。
3. 确保每一条都有实用价值，不要凑数。"""


def _parse_json_array_objects(raw: str) -> List[Dict[str, Any]]:
    """从 AI 输出中提取 JSON 对象数组，允许被截断时逐个抢救完整对象。"""
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        try:
            arr = json.loads(text[start:end + 1])
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        except json.JSONDecodeError:
            pass
    out: List[Dict[str, Any]] = []
    depth, start, in_str, esc = 0, -1, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            out.append(obj)
                    except json.JSONDecodeError:
                        pass
                    start = -1
    return out


@app.post("/api/admin/generate-batch-knowledge")
async def generate_batch_knowledge(req: GenerateBatchKnowledgeRequest) -> Dict[str, Any]:
    """超管批量生成公共知识：AI 生成 → 后端合规校验剔除违规条目 → 返回清洗结果。"""
    raw_key = (req.category or "").strip()
    key = _KB_CATEGORY_ALIASES.get(raw_key, raw_key)
    if key not in _KB_GEN_CATEGORIES:
        raise HTTPException(
            status_code=400, detail="不支持的主分类，可选：食谱 / 食材 / 食养 / 食文"
        )
    label, item_type = _KB_GEN_CATEGORIES[key]
    topic = (req.topic or "").strip() or "家庭日常饮食"
    count = max(1, min(10, int(req.count or 5)))

    # 长 JSON 数组一次性输出易被截断，按每批 2 条生成，不足再补单条
    batch_size = 2
    planned_rounds = (count + batch_size - 1) // batch_size
    max_rounds = planned_rounds + 3
    items: List[Dict[str, Any]] = []
    seen_titles = set()
    dropped = 0
    rounds = 0

    while len(items) < count and rounds < max_rounds:
        need = min(batch_size, count - len(items)) if rounds < planned_rounds else 1
        prompt = _KB_GEN_PROMPT.format(count=need, category=label, topic=topic)
        try:
            raw = await call_qwen(
                [
                    {"role": "system", "content": "你是家庭膳食知识库编辑，只输出 JSON 数组。"},
                    {"role": "user", "content": prompt},
                ],
                json_mode=False,
                max_tokens=1400,
                task_type="batch_knowledge",
                timeout=90.0,
            )
        except Exception as exc:
            print(f"[batch-knowledge] AI failed: {exc}")
            rounds += 1
            continue
        rounds += 1
        parsed_items = _parse_json_array_objects(raw)
        if not parsed_items:
            print(f"[batch-knowledge] parse empty, raw len={len(raw)} head={raw[:160]!r}")
        for obj in parsed_items:
            title = str(obj.get("title") or obj.get("name") or "").strip()[:60]
            content = str(obj.get("content") or "").strip()
            if not title or not content or title in seen_titles:
                continue
            hits = _kb_compliance_hits(title + "\n" + content)
            if hits:
                dropped += 1
                print(f"[batch-knowledge] dropped ({'、'.join(hits[:3])}): {title}")
                continue
            summary = str(obj.get("summary") or "").strip()
            if not summary:
                summary = content[:40] + ("…" if len(content) > 40 else "")
            tags_raw = obj.get("tags") or []
            if isinstance(tags_raw, str):
                tags_raw = [t.strip() for t in re.split(r"[，,、\s]+", tags_raw) if t.strip()]
            tags = [str(t).strip()[:12] for t in tags_raw if str(t).strip()][:6]
            seen_titles.add(title)
            items.append(
                {
                    "title": title,
                    "summary": summary[:80],
                    "content": content[:1200],
                    "tags": tags,
                    "type": item_type,
                    "category": key,
                    "categoryLabel": label,
                }
            )
            if len(items) >= count:
                break

    if not items:
        if dropped:
            raise HTTPException(
                status_code=502,
                detail=f"生成内容未通过合规校验（已剔除 {dropped} 条），请调整主题后重试",
            )
        raise HTTPException(status_code=502, detail="AI 生成失败，请稍后重试")
    return {"items": items, "requested": count, "dropped": dropped}


# ========== V257: 分享朋友圈截图审核（POST /api/audit-share） ==========
class AuditShareRequest(BaseModel):
    image: str = Field(default="", max_length=8000000)


_AUDIT_SHARE_PROMPT = """这是用户声称已分享到微信朋友圈的截图。请判断：
1. 截图是否为微信朋友圈（或微信聊天/相册等社交分享）界面；
2. 内容是否与「家肴记」APP 分享有关（出现家肴记海报、推荐语、二维码等）。

若符合，返回 {{ "passed": true, "reason": "" }}；
若为无关图片、空白、纯色或明显不是分享截图，返回 {{ "passed": false, "reason": "具体驳回原因" }}。
请严格返回 JSON。"""


@app.post("/api/audit-share")
async def audit_share(req: AuditShareRequest) -> Dict[str, Any]:
    """V257: 分享截图审核，优先多模态识别，失败时用体积规则做模拟兜底。"""
    img = (req.image or "").strip()
    if not img.startswith("data:image/"):
        return {"passed": False, "reason": "请上传有效的截图"}

    messages = [
        {"role": "system", "content": "你是家肴记的分享截图审核员，只输出 JSON。"},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": img}},
                {"type": "text", "text": _AUDIT_SHARE_PROMPT},
            ],
        },
    ]
    try:
        raw, _provider = await route_vision(
            messages, max_tokens=200, timeout=60.0, task_type="audit_share"
        )
        parsed = extract_json_object(raw)
        if not isinstance(parsed, dict) or "passed" not in parsed:
            raise ValueError("vision result not json")
        passed_raw = parsed.get("passed")
        if isinstance(passed_raw, str):
            passed = passed_raw.strip().lower() in {"true", "1", "yes", "pass", "通过"}
        else:
            passed = bool(passed_raw)
        reason = str(parsed.get("reason") or "").strip()[:100]
        if passed:
            return {"passed": True, "reason": "", "mode": "ai"}
        return {"passed": False, "reason": reason or "截图未通过审核，请上传真实的朋友圈分享截图", "mode": "ai"}
    except Exception as exc:
        print(f"[audit-share] vision failed: {exc}")
        # 模拟兜底：图片体积达到正常截图量级即放行
        if len(img) >= 20000:
            return {"passed": True, "reason": "", "mode": "mock"}
        return {"passed": False, "reason": "截图无法识别，请重新上传清晰的分享截图"}


_COMMUNITY_REPORT_PATH = _FH_DATA_DIR / "community_reports.jsonl"
_REPORT_REASON_LABELS = {
    "fake": "虚假诈骗",
    "food": "食品安全",
    "bad": "不良信息",
    "other": "其他",
}


class ReportPostRequest(BaseModel):
    postId: str = Field(..., max_length=60)
    reason: str = Field(default="", max_length=20)
    detail: str = Field(default="", max_length=300)
    title: str = Field(default="", max_length=100)
    content: str = Field(default="", max_length=2000)
    community: str = Field(default="", max_length=60)
    authorName: str = Field(default="", max_length=40)
    familyId: str = Field(default="", max_length=20)
    appVer: str = Field(default="", max_length=40)


@app.post("/api/report-post")
async def report_post(req: ReportPostRequest) -> Dict[str, Any]:
    """V251: 邻聚帖子举报受理，追加写 jsonl 供超管处理。"""
    post_id = (req.postId or "").strip()
    if not post_id:
        return {"ok": False, "error": "帖子标识为空"}
    reason_key = (req.reason or "").strip()
    reason_label = _REPORT_REASON_LABELS.get(reason_key, reason_key)
    if not reason_label:
        return {"ok": False, "error": "请选择举报原因"}

    record = {
        "ts": _dt_cls.now().strftime("%Y-%m-%d %H:%M:%S"),
        "postId": post_id,
        "reason": reason_label,
        "detail": (req.detail or "").strip(),
        "title": (req.title or "").strip(),
        "content": (req.content or "").strip(),
        "community": (req.community or "").strip(),
        "authorName": (req.authorName or "").strip(),
        "familyId": (req.familyId or "").strip().upper(),
        "appVer": (req.appVer or "").strip(),
    }
    try:
        _COMMUNITY_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_COMMUNITY_REPORT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        return {"ok": False, "error": f"写入失败：{exc}"}
    return {"ok": True}


# ========== V226: 全局错误日志（后端异常拦截 + 前端错误上报） ==========
import traceback as _tb
import logging
import logging.handlers

_ERR_LOG_DIR = Path(__file__).parent / "data"
_ERR_LOG_FILE = _ERR_LOG_DIR / "system_error.log"
_ERR_LOG_DIR.mkdir(parents=True, exist_ok=True)

_err_logger = logging.getLogger("jiayaoji.error")
if not _err_logger.handlers:
    _err_logger.setLevel(logging.ERROR)
    try:
        _err_handler = logging.handlers.RotatingFileHandler(
            str(_ERR_LOG_FILE), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        _err_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        _err_logger.addHandler(_err_handler)
    except Exception as _e:  # 只读文件系统等场景降级为仅控制台
        print(f"[error-log] 日志文件不可写，降级为控制台输出：{_e}")
    _err_logger.propagate = False

_ERR_TYPES = {"api_timeout", "ai_error", "frontend_crash", "payment_error", "api_network"}


def _err_new_id() -> str:
    return "err_" + time.strftime("%Y%m%d%H%M%S") + "_" + _secrets.token_hex(3)


def _err_write_line(payload: Dict[str, Any]) -> str:
    """追加一条 JSON 行到 system_error.log（同时写 logger），返回 errorId。"""
    error_id = str(payload.get("errorId") or _err_new_id())
    payload["errorId"] = error_id
    line = json.dumps(payload, ensure_ascii=False)
    try:
        _err_logger.error(line)
    except Exception:
        print("[error-log] " + line)


class SystemErrorReport(BaseModel):
    id: str = ""
    type: str = "api_timeout"
    message: str = ""
    familyId: str = ""
    familyName: str = ""
    createdAt: int = 0
    url: str = ""
    detail: str = ""


@app.post("/api/system-error")
async def report_system_error(req: SystemErrorReport, request: Request) -> Dict[str, Any]:
    """V226: 接收前端错误上报，落盘到 data/system_error.log（不落客户端 localStorage）。"""
    etype = (req.type or "").strip()
    if etype not in _ERR_TYPES:
        etype = "api_timeout"
    payload = {
        "source": "frontend",
        "type": etype,
        "message": (req.message or "").strip()[:500],
        "familyId": (req.familyId or "").strip()[:64],
        "familyName": (req.familyName or "").strip()[:64],
        "clientCreatedAt": int(req.createdAt or 0),
        "url": (req.url or "").strip()[:300],
        "detail": (req.detail or "").strip()[:1000],
        "ip": (request.client.host if request.client else ""),
        "ua": (request.headers.get("user-agent") or "")[:200],
    }
    _err_write_line(payload)
    return {"ok": True, "errorId": payload["errorId"]}


# ===== V565: 全局异常告警推送 =====
# 发送走独立 asyncio task（fire-and-forget），网络/超时/格式任何失败都被吞掉，
# 绝不影响原本的 HTTP 500 响应；任务引用存入集合防 GC。
_alert_tasks: set = set()


def _alert_body_for(url: str, text: str) -> Dict[str, Any]:
    """按 Webhook 域名区分机器人消息格式：钉钉/企业微信用 msgtype.text.content，其余按飞书。"""
    host = (urlparse(url).hostname or "").lower()
    if "dingtalk" in host or "weixin.qq" in host:
        return {"msgtype": "text", "text": {"content": text}}
    return {"msg_type": "text", "content": {"text": text}}


async def _alert_post(text: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            resp = await client.post(ALERT_WEBHOOK_URL, json=_alert_body_for(ALERT_WEBHOOK_URL, text))
            if resp.status_code >= 400:
                _err_write_line({
                    "source": "backend", "type": "api_timeout",
                    "message": f"alert webhook HTTP {resp.status_code}: {resp.text[:200]}",
                    "path": "/alert-webhook", "method": "POST",
                })
    except Exception:
        pass  # 告警通道自身故障不再告警，静默放弃


# ===== V713: 每月 AI 成本结算 + 充值建议（每月 1 号 09:00 推群机器人） =====
_MONTHLY_BUDGET_TASK_STARTED = False

def _fmt_cost(yuan: float) -> str:
    return f"¥{yuan:.2f}"

async def _send_monthly_budget_report() -> None:
    """汇总上月 AI 成本 + 当前 provider 状态，推给超管群。"""
    try:
        from backend.model_config import (
            get_ai_cost_summary, get_provider_health, PROVIDERS,
            load_budget, _month_key
        )
        now_ts = time.time()
        cur_month = _month_key(now_ts)
        # 上月
        from datetime import datetime, timedelta
        prev_date = datetime.now().replace(day=1) - timedelta(days=1)
        prev_month = f"{prev_date.year:04d}-{prev_date.month:02d}"

        # 上月成本
        prev_cost = get_ai_cost_summary(prev_month)
        # 本月（截至今天）
        cur_cost = get_ai_cost_summary(cur_month)
        # 预算
        budget = load_budget().get("monthly", 0)
        # provider 健康
        health = get_provider_health()

        # 构建消息
        lines = []
        lines.append(f"📊 家肴记 AI 月度结算 ({prev_month})")
        lines.append(f"——————————————")
        lines.append(f"上月调用：{prev_cost['total_calls']} 次 | tokens：{prev_cost['total_tokens']:,}")
        lines.append(f"上月成本：{_fmt_cost(prev_cost['total_cost'])}")
        if budget > 0:
            pct = (prev_cost['total_cost'] / budget * 100) if budget > 0 else 0
            lines.append(f"月度预算：{_fmt_cost(budget)}（使用率 {pct:.0f}%）")
        lines.append(f"本月至今：{_fmt_cost(cur_cost['total_cost'])}")
        lines.append("")
        lines.append(f"📋 供应商状态：")
        provider_emoji = {
            "siliconflow": "🔵 硅基流动", "dashscope": "🟣 千问 DashScope",
            "deepseek": "🔴 DeepSeek 官方", "agnes": "🟡 Agnes", "pollinations": "🟢 Pollinations(免费)"
        }
        for name, cfg in PROVIDERS.items():
            pcfg = health.get(name, {})
            cooling = pcfg.get("cooling", False)
            usable = cfg.get("enabled", True) and bool(cfg.get("api_key") or cfg.get("public"))
            cost = (prev_cost.get("by_provider", {}).get(name, {}).get("cost", 0))
            calls = (prev_cost.get("by_provider", {}).get(name, {}).get("calls", 0))
            status = "🟢 正常" if usable and not cooling else ("🟠 熔断中" if cooling else "🔴 未启用")
            emoji = provider_emoji.get(name, name)
            line2 = f"  {emoji} {status} | {calls} 次 | {_fmt_cost(cost)}"
            lines.append(line2)

        # 充值建议
        lines.append("")
        lines.append("💡 充值建议：")
        if prev_cost['total_cost'] > 0:
            lines.append(f"• 上月实际花费 {_fmt_cost(prev_cost['total_cost'])}，建议主账户充值 {_fmt_cost(max(20, prev_cost['total_cost'] * 1.5))}（1.5 倍缓冲）")
        # 402 检测
        cool_list = [n for n, h in health.items() if h.get("cooling")]
        if cool_list:
            lines.append(f"• ⚠️ 有 {len(cool_list)} 家 provider 处于熔断：{', '.join(cool_list)}，建议立即检查额度/Key")
        # 预算超限提醒
        if budget > 0 and prev_cost['total_cost'] >= budget * 0.9:
            lines.append(f"• ⚠️ 上月已达预算 90%+，请考虑调预算或优化 Prompt 降 tokens")
        lines.append("")
        lines.append("（此消息由家肴记后端每月 1 号 09:00 自动推送）")

        msg = "\n".join(lines)
        await _alert_post(msg)
        print(f"[monthly-budget] 已推送上月 {prev_month} 成本报告")
    except Exception as e:
        print(f"[monthly-budget] 推送失败：{e}")

async def _monthly_budget_scheduler() -> None:
    """V713: 每月 1 号 09:00 推月度成本报告。"""
    global _MONTHLY_BUDGET_TASK_STARTED
    if _MONTHLY_BUDGET_TASK_STARTED:
        return
    _MONTHLY_BUDGET_TASK_STARTED = True
    await asyncio.sleep(60)  # 等其他 startup 跑完
    # 启动后先判断：如果今天刚好是 1 号且还没推过，立即推
    try:
        from datetime import datetime
        if datetime.now().day == 1 and datetime.now().hour < 10:
            await _send_monthly_budget_report()
    except Exception:
        pass
    while True:
        try:
            from datetime import datetime, timedelta
            now = datetime.now()
            # 下一个月 1 号 09:00
            if now.month == 12:
                nxt = datetime(now.year + 1, 1, 1, 9, 0, 0)
            else:
                nxt = datetime(now.year, now.month + 1, 1, 9, 0, 0)
            wait = (nxt - now).total_seconds()
            # 安全锁：最多等 40 天，避免浮点精度溢出
            wait = max(60.0, min(wait, 40 * 86400))
            await asyncio.sleep(wait)
            await _send_monthly_budget_report()
        except Exception as e:
            print(f"[monthly-budget] scheduler 异常：{e}")
            await asyncio.sleep(3600)

# Startup hook
if _MONTHLY_BUDGET_TASK_STARTED == False:  # 用 False 触发，global 会在函数里设 True
    @app.on_event("startup")
    async def _monthly_budget_startup() -> None:
        asyncio.create_task(_monthly_budget_scheduler())
        asyncio.create_task(_provider_health_probe_scheduler())  # V715: 熔断恢复主动探测


# ===== V715: Provider 熔断恢复主动探测 =====
async def _provider_health_probe_scheduler() -> None:
    """每 90 秒：
    1. 对冷却中的 provider 发一个超短 ping 探测是否已恢复（充值、限流解）
    2. 一旦成功立刻清冷却，让下次真实请求能走通
    """
    await asyncio.sleep(60)  # 等 startup 跑完
    while True:
        try:
            from backend.model_config import (
                PROVIDERS, _PROVIDER_HEALTH, _provider_cooling,
                _mark_provider_ok, get_provider_health
            )
            now = time.time()
            cooling_providers = [
                n for n in PROVIDERS
                if _provider_cooling(n) and PROVIDERS[n].get('api_key')
            ]
            if cooling_providers:
                for name in cooling_providers:
                    try:
                        cfg = PROVIDERS[name]
                        model = cfg.get('models', {}).get('text', '') if isinstance(cfg.get('models'), dict) else ''
                        if not model or not cfg.get('api_key'):
                            continue
                        async with httpx.AsyncClient(timeout=8) as client:
                            r = await client.post(
                                f"{cfg['base_url']}/chat/completions",
                                headers={
                                    'Authorization': f"Bearer {cfg['api_key']}",
                                    'Content-Type': 'application/json'
                                },
                                json={
                                    "model": model,
                                    "messages": [{"role": "user", "content": "hi"}],
                                    "max_tokens": 3,  # 极短 ping
                                }
                            )
                            if r.status_code == 200:
                                _mark_provider_ok(name)
                                print(f"[probe] {name} 探测恢复成功 ✅ 清冷却")
                            elif r.status_code in (401, 403):
                                # 401 Key 错 → 不重试，跳过
                                pass
                    except httpx.HTTPStatusError as e:
                        # 429/402 等 → 继续冷却，等下次
                        pass
                    except Exception:
                        pass
        except Exception as e:
            print(f"[probe] scheduler 异常：{e}")
        await asyncio.sleep(90)


def _fire_alert(payload: Dict[str, Any]) -> None:
    if not ALERT_WEBHOOK_URL:
        return
    text = (
        "🚨 家肴记异常\n"
        f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"接口：{payload.get('method', '')} {payload.get('path', '')}\n"
        f"错误：{payload.get('message', '')}\n"
        f"errorId：{payload.get('errorId', '')}"
    )
    task = asyncio.create_task(_alert_post(text))
    _alert_tasks.add(task)
    task.add_done_callback(_alert_tasks.discard)


# ===== V570: AI 全链路故障主动告警 =====
_AI_CHAIN_STATE = {"streak": 0, "last_alert_ts": 0.0}
_AI_CHAIN_LOCK = threading.Lock()


def _ai_chain_note(ok: bool, err: str = "") -> None:
    """call_qwen/route_vision 成败探针：连续 3 次全服务商失败 → 推群告警（同签名每小时最多 1 次）。"""
    now = time.time()
    with _AI_CHAIN_LOCK:
        if ok:
            _AI_CHAIN_STATE["streak"] = 0
            return
        _AI_CHAIN_STATE["streak"] += 1
        if _AI_CHAIN_STATE["streak"] < 3 or now - _AI_CHAIN_STATE["last_alert_ts"] < 3600:
            return
        _AI_CHAIN_STATE["last_alert_ts"] = now
    _fire_alert({
        "method": "AI", "path": "全服务商链路",
        "message": f"⚠️ AI 链路已连续 3 次全部服务商失败。最近错误：{err[:200]}。"
                   "请到超管系统监控→修复→AI链路诊断 逐家排查（401 多为密钥失效，需轮换）",
        "errorId": "ai-chain-" + time.strftime("%m%d%H%M"),
    })


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    """V226: 未捕获异常统一拦截——记录 traceback，返回带 errorId 的 500。V565: 同步推送群机器人告警。"""
    payload = {
        "source": "backend",
        "type": "api_timeout" if isinstance(exc, (TimeoutError,)) else "ai_error" if "ai" in request.url.path else "frontend_crash",
        "message": f"{type(exc).__name__}: {exc}"[:500],
        "path": request.url.path,
        "method": request.method,
        "detail": _tb.format_exc()[:3000],
        **_err_family_of(request),
    }
    _err_write_line(payload)
    try:
        _fire_alert(payload)  # V565: 推送群机器人；失败也不影响 500 响应
    except Exception:
        pass
    return JSONResponse(
        status_code=500,
        content={"ok": False, "error": "服务异常，请稍后重试", "errorId": payload["errorId"]},
    )


@app.middleware("http")
async def _error_status_middleware(request: Request, call_next):
    """V226: 记录 5xx 与 429（限流）响应；异常本身由上面的 exception_handler 兜底。"""
    started = time.time()
    try:
        response = await call_next(request)
    except Exception:
        # 交给 exception_handler（此处不吞异常，重新抛出）
        raise
    if response.status_code >= 500 or response.status_code == 429:
        # D5-05: 前端同源请求已带 X-Family-Id / X-Family-Name，据此把服务端错误归到具体家庭，
        # 避免系统监控里大量「未知家庭」无法定位受影响用户
        fam = _err_family_of(request)
        _err_write_line({
            "source": "backend",
            "type": "ai_error" if "ai" in request.url.path else "api_timeout",
            "message": f"HTTP {response.status_code} {request.method} {request.url.path}",
            "path": request.url.path,
            "method": request.method,
            "status": response.status_code,
            "elapsedMs": int((time.time() - started) * 1000),
            **fam,
        })
    return response


def _err_family_of(request: Request) -> Dict[str, str]:
    """D5-05: 从请求头解析家庭归属（前端 fetch 统一注入，中文家庭名按 URL 编码传输）。"""
    out: Dict[str, str] = {}
    fid = (request.headers.get("x-family-id") or "").strip()[:64]
    if fid:
        out["familyId"] = fid
    raw_name = (request.headers.get("x-family-name") or "").strip()[:256]
    if raw_name:
        try:
            name = unquote(raw_name).strip()[:64]
        except Exception:
            name = raw_name[:64]
        if name:
            out["familyName"] = name
    return out


# ========== V227: 超管「系统监控」（错误总览 + 活跃付费客户数） ==========
_ERR_RESOLVED_FILE = _ERR_LOG_DIR / "error_resolved.json"


class ErrorResolveRequest(BaseModel):
    errorIds: List[str] = []


def _err_load_entries(limit: int = 300) -> List[Dict[str, Any]]:
    """从 system_error.log 里解析最近的 JSON 行（倒序）。"""
    if not _ERR_LOG_FILE.exists():
        return []
    try:
        lines = _ERR_LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    items: List[Dict[str, Any]] = []
    for line in lines[-limit:]:
        idx = line.find('{"')
        if idx < 0:
            continue
        try:
            obj = json.loads(line[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            # 记录日志行前缀时间（后端直接产生、没有 clientCreatedAt 的记录靠它归日）
            obj["_logTime"] = line[:idx].strip()[:19]
            items.append(obj)
    items.reverse()
    return items


def _err_load_resolved() -> Dict[str, int]:
    """返回 {errorId: 处理完成时间戳(毫秒)}；兼容旧的字符串数组格式。"""
    try:
        if _ERR_RESOLVED_FILE.exists():
            data = json.loads(_ERR_RESOLVED_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): int(v or 0) for k, v in data.items()}
            if isinstance(data, list):
                return {str(x): 0 for x in data}
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return {}


def _err_save_resolved(items: Dict[str, int]) -> None:
    try:
        _ERR_RESOLVED_FILE.write_text(json.dumps(items, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    except OSError as e:
        print(f"[admin-monitor] 写入解决状态失败：{e}")


def _count_active_paid() -> int:
    """扫描家庭云备份里的 subscriptionStatus，统计未到期的付费家庭数（premium + basic）。"""
    if not _FAMILY_BACKUP_DIR.exists():
        return 0
    now = int(time.time())
    count = 0
    for p in _FAMILY_BACKUP_DIR.glob("*.json"):
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
            raw = (payload.get("data") or {}).get("subscriptionStatus")
            if not raw or not isinstance(raw, str):
                continue
            sub = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(sub, dict) or not sub.get("isSubscribed"):
            continue
        if str(sub.get("tier") or sub.get("planType") or "") not in ("premium", "basic"):
            continue
        expire = int(sub.get("expireAt") or sub.get("expireDate") or 0)
        if expire and expire < now:
            continue
        count += 1
    return count


_last_alert_test_ts = {"ts": 0.0}


@app.post("/api/admin/alert-test")
def admin_alert_test() -> Dict[str, Any]:
    """V565: 告警链路自检——故意抛未处理异常，验证群机器人能否收到（限频 60 秒 1 次）。"""
    now = time.time()
    if now - _last_alert_test_ts["ts"] < 60:
        return {"ok": False, "error": "测试过于频繁，请 60 秒后再试"}
    _last_alert_test_ts["ts"] = now
    raise RuntimeError("V565 告警链路自检（admin_alert_test 故意抛出）")


@app.post("/api/admin/monthly-report")
async def admin_monthly_report() -> Dict[str, Any]:
    """V713: 手动触发月度成本报告推送（超管用，限频 60 秒 1 次）。"""
    now = time.time()
    if now - _last_alert_test_ts.get("ts2", 0) < 60:
        return {"ok": False, "error": "测试过于频繁"}
    _last_alert_test_ts["ts2"] = now
    await _send_monthly_budget_report()
    return {"ok": True, "msg": "月度报告已推送，请查告警群"}


@app.get("/api/admin/env-check")
async def admin_env_check() -> Dict[str, Any]:
    """V714: 诊断环境变量加载情况。"""
    import os
    return {
        "DEEPSEEK_API_KEY_present": bool(os.getenv("DEEPSEEK_API_KEY")),
        "DEEPSEEK_API_KEY_len": len(os.getenv("DEEPSEEK_API_KEY", "")),
        "DASHSCOPE_API_KEY_present": bool(os.getenv("DASHSCOPE_API_KEY")),
        "SILICONFLOW_API_KEY_present": bool(os.getenv("SILICONFLOW_API_KEY")),
        "ALERT_WEBHOOK_URL_present": bool(os.getenv("ALERT_WEBHOOK_URL")),
    }


@app.post("/api/admin/usage")
def admin_ai_usage() -> Dict[str, Any]:
    """V363: 今日 AI 配额使用快照（超管系统监控用）。"""
    today = time.strftime("%Y-%m-%d")
    with _usage_lock:
        rows = [
            {"identity": k, "count": int(v.get("count") or 0), "date": v.get("date", "")}
            for k, v in _ai_usage_records.items() if v.get("date") == today
        ]
        records_in_memory = len(_ai_usage_records)
    rows.sort(key=lambda r: -r["count"])
    return {
        "date": today,
        "quota": AI_DAILY_QUOTA,
        "active_identities": len(rows),
        "total_calls": sum(r["count"] for r in rows),
        "records_in_memory": records_in_memory,
        "top": rows[:50],
    }


@app.post("/api/admin/monitor")
async def admin_monitor() -> Dict[str, Any]:
    """V227: 返回今日报错总数、活跃付费客户数、未处理报警列表。"""
    resolved = _err_load_resolved()
    today = _date_cls.today().strftime("%Y-%m-%d")
    entries = _err_load_entries(300)
    today_count = 0
    resolved_today = 0
    for ts_ms in resolved.values():
        if ts_ms and _dt_cls.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d") == today:
            resolved_today += 1
    unresolved: List[Dict[str, Any]] = []
    unresolved_count = 0
    for obj in entries:
        etype = str(obj.get("type") or "api_timeout")
        message = str(obj.get("message") or "")
        # V374: 纯网络失败（Failed to fetch / NetworkError）多为后端重启、断网等瞬时抖动，
        # 统一归为「网络波动」：不计入今日新增报错，也不进入前端「需要动手」红榜（仅折叠展示）
        if etype in ("api_timeout", "ai_error") and ("Failed to fetch" in message or "NetworkError" in message):
            etype = "api_network"
        ts = int(obj.get("clientCreatedAt") or 0)
        ts_str = ""
        if ts > 0:
            ts_str = _dt_cls.fromtimestamp(ts / 1000).strftime("%Y-%m-%d %H:%M")
            if ts_str.startswith(today) and etype != "api_network":
                today_count += 1
        elif str(obj.get("_logTime") or "").startswith(today):
            ts_str = str(obj.get("_logTime") or "")[:16]
            if etype != "api_network":
                today_count += 1
        eid = str(obj.get("errorId") or "")
        # 已修复条目仍返回给前端（带 resolved 标记），刷新后继续显示「已修复」而不是变回「修复」
        is_resolved = bool(eid and eid in resolved)
        if not is_resolved:
            unresolved_count += 1
        if len(unresolved) >= 100:
            continue
        unresolved.append({
            "id": eid,
            "type": etype,
            "message": message,
            "familyId": str(obj.get("familyId") or ""),
            "familyName": str(obj.get("familyName") or ""),
            "source": str(obj.get("source") or "frontend"),
            "createdAt": ts,
            "timeText": ts_str,
            "resolved": is_resolved,
            "resolvedAt": int(resolved.get(eid) or 0) if is_resolved else 0,
        })
    _fb_items, _fb_count = _feedback_unacked(20)
    return {
        "ok": True,
        "todayErrorCount": today_count,
        "totalErrorCount": len(entries),
        "activePaidCount": _count_active_paid(),
        "resolvedTodayCount": resolved_today,
        "resolvedTotalCount": len(resolved),
        "unresolvedCount": unresolved_count,
        "unresolved": unresolved,
        "feedbackCount": _fb_count,
        "feedbackList": _fb_items,
    }


class FeedbackAckRequest(BaseModel):
    ids: List[str] = Field(default_factory=list)


@app.post("/api/admin/feedback-list")
async def admin_feedback_list() -> Dict[str, Any]:
    """V426: 超管读取未处理的「内容纠错」反馈。"""
    items, total = _feedback_unacked(50)
    return {"ok": True, "count": total, "items": items}


@app.post("/api/admin/feedback-ack")
async def admin_feedback_ack(req: FeedbackAckRequest) -> Dict[str, Any]:
    """V426: 超管标记纠错反馈已读（红点计数随之减少）。"""
    ids = [str(x).strip() for x in (req.ids or []) if str(x).strip()]
    if not ids:
        return {"ok": False, "error": "缺少 ids"}
    acked = _feedback_ack_load()
    now_ms = int(time.time() * 1000)
    for i in ids:
        acked[i] = now_ms
    try:
        _FEEDBACK_ACK_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FEEDBACK_ACK_PATH.write_text(json.dumps(acked, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": f"写入失败：{exc}"}
    return {"ok": True, "acked": len(ids)}


@app.post("/api/admin/error-resolve")
async def admin_error_resolve(req: ErrorResolveRequest) -> Dict[str, Any]:
    """V227: 将报警标记为已处理（errorId 列表）。"""
    ids = [str(x).strip() for x in (req.errorIds or []) if str(x).strip()]
    if not ids:
        return {"ok": False, "error": "缺少 errorIds"}
    resolved = _err_load_resolved()
    now_ms = int(time.time() * 1000)
    for i in ids:
        resolved[i] = now_ms
    _err_save_resolved(resolved)
    return {"ok": True, "resolvedCount": len(resolved)}


# ========== V228: 报警「一键修复」（远程重置缓存 / 切换 AI 服务商）+ 全局安抚公告 ==========
import sys as _sys

_CMD_FILE = _ERR_LOG_DIR / "remote_commands.json"
_NOTICE_FILE = _ERR_LOG_DIR / "global_notice.json"
_AI_OVERRIDE_FILE = _ERR_LOG_DIR / "ai_provider_override.json"
_CMD_TTL_MS = 30 * 60 * 1000          # 指令有效期：30 分钟内该家庭打开 APP 才会执行
_CMD_KEEP_MS = 24 * 3600 * 1000       # 指令文件保留 24 小时

# model_config 可能以包形式或同级模块形式导入，按已加载模块名取回同一实例
_mc = _sys.modules.get("backend.model_config") or _sys.modules.get("model_config")
_DEFAULT_PROVIDER_PRIORITY = {
    _n: int(_c.get("priority", 99)) for _n, _c in (_mc.PROVIDERS.items() if _mc else [])
}


def _json_read(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    return default


def _json_write(path: Path, obj: Any) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
        return True
    except OSError as _e:
        print(f"[admin-fix] 写入 {path.name} 失败：{_e}")
        return False


def _apply_provider_override() -> None:
    """启动时应用 ai_provider_override.json 里保存的首选服务商（把它的优先级提到最前）。"""
    if not _mc:
        return
    ov = _json_read(_AI_OVERRIDE_FILE, {})
    name = str((ov or {}).get("provider") or "")
    if not name or name not in _mc.PROVIDERS:
        return
    order = sorted(_mc.PROVIDERS.items(), key=lambda x: (x[0] != name, x[1].get("priority", 99)))
    for _idx, (_n, _c) in enumerate(order):
        _c["priority"] = _idx + 1


_apply_provider_override()


def _provider_list() -> List[Dict[str, Any]]:
    """当前多模型路由层的服务商清单（含是否配置 Key / 是否当前首选）。"""
    if not _mc:
        return []
    order = _mc.get_provider_order()
    current = ""
    for _n, _c in order:
        if _c.get("api_key"):
            current = _n
            break
    out: List[Dict[str, Any]] = []
    for _n, _c in order:
        _models = _c.get("models") or {}
        out.append({
            "name": _n,
            "priority": int(_c.get("priority", 99)),
            "hasKey": bool(_c.get("api_key")),
            "isCurrent": _n == current,
            "textModel": _models.get("text") or _models.get("text_fast") or "",
            "supportsVision": bool(_models.get("vision")),
        })
    return out


class AiProviderSwitchRequest(BaseModel):
    provider: str = ""


@app.post("/api/admin/ai-providers")
async def admin_ai_providers() -> Dict[str, Any]:
    """V228: 返回多模型路由层当前的服务商列表与优先级。"""
    return {"ok": bool(_mc), "providers": _provider_list()}


@app.post("/api/admin/ai-provider/switch")
async def admin_ai_provider_switch(req: AiProviderSwitchRequest) -> Dict[str, Any]:
    """V228: 一键把某个服务商提到路由最前（持久化，重启后仍生效）。"""
    name = (req.provider or "").strip()
    if not _mc or name not in _mc.PROVIDERS:
        return {"ok": False, "error": "服务商不存在"}
    if not (_mc.PROVIDERS[name].get("api_key") or ""):
        return {"ok": False, "error": f"{name} 未配置 API Key，无法切换"}
    order = sorted(_mc.PROVIDERS.items(), key=lambda x: (x[0] != name, x[1].get("priority", 99)))
    for _idx, (_n, _c) in enumerate(order):
        _c["priority"] = _idx + 1
    _json_write(_AI_OVERRIDE_FILE, {"provider": name, "updatedAt": int(time.time() * 1000)})
    print(f"[admin-fix] AI 服务商已切换为首选：{name}")
    return {"ok": True, "current": name, "providers": _provider_list()}


@app.post("/api/admin/ai-provider/reset")
async def admin_ai_provider_reset() -> Dict[str, Any]:
    """V228: 恢复默认优先级顺序。"""
    if not _mc:
        return {"ok": False, "error": "路由层未加载"}
    for _n, _c in _mc.PROVIDERS.items():
        if _n in _DEFAULT_PROVIDER_PRIORITY:
            _c["priority"] = _DEFAULT_PROVIDER_PRIORITY[_n]
    try:
        _AI_OVERRIDE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True, "providers": _provider_list()}


@app.post("/api/admin/ai-diagnose")
async def admin_ai_diagnose() -> Dict[str, Any]:
    """V570: 实时探测每家服务商健康度（最小 chat 请求），区分单家故障与密钥全失效。"""
    if not _mc:
        return {"ok": False, "error": "路由层未加载"}
    out = []
    for name, cfg in sorted(_mc.PROVIDERS.items(), key=lambda x: x[1].get("priority", 99)):
        key = str(cfg.get("api_key") or "")
        model = (cfg.get("models") or {}).get("text_fast") or (cfg.get("models") or {}).get("text") or ""
        if not key or not model:
            continue
        entry = {"provider": name, "model": model}
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(
                    cfg["base_url"].rstrip("/") + "/chat/completions",
                    headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                    json={"model": model, "messages": [{"role": "user", "content": "回复OK"}], "max_tokens": 8},
                )
            if resp.status_code < 400 and "content" in resp.text:
                entry["status"] = "OK"
            else:
                entry["status"] = f"HTTP {resp.status_code}"
                entry["detail"] = resp.text[:160]
        except Exception as exc:
            entry["status"] = "ERROR"
            entry["detail"] = str(exc)[:160]
        out.append(entry)
    return {"ok": True, "checkedAt": time.strftime("%Y-%m-%d %H:%M:%S"), "providers": out}


class RemoteCommandRequest(BaseModel):
    familyId: str = ""
    familyName: str = ""
    action: str = "reset_cache"
    note: str = ""


class RemoteCommandPollRequest(BaseModel):
    familyId: str = ""


@app.post("/api/admin/remote-command")
async def admin_remote_command(req: RemoteCommandRequest) -> Dict[str, Any]:
    """V228: 给指定家庭下发一条客户端指令（当前支持 reset_cache：清理草稿/卡死状态）。"""
    fid = (req.familyId or "").strip()
    if not fid:
        return {"ok": False, "error": "缺少 familyId"}
    action = (req.action or "").strip()
    if action not in ("reset_cache",):
        return {"ok": False, "error": "不支持的指令类型"}
    now = int(time.time() * 1000)
    items = _json_read(_CMD_FILE, [])
    if not isinstance(items, list):
        items = []
    cmd = {
        "cmdId": "cmd_" + _secrets.token_hex(4),
        "familyId": fid,
        "familyName": (req.familyName or "").strip()[:64],
        "action": action,
        "note": (req.note or "").strip()[:200],
        "createdAt": now,
        "createdText": _dt_cls.fromtimestamp(now / 1000).strftime("%Y-%m-%d %H:%M"),
        "deliveredAt": 0,
    }
    items.append(cmd)
    items = [x for x in items if isinstance(x, dict) and now - int(x.get("createdAt") or 0) < _CMD_KEEP_MS]
    _json_write(_CMD_FILE, items[-200:])
    return {"ok": True, "command": cmd}


@app.post("/api/system/commands")
async def system_commands(req: RemoteCommandPollRequest) -> Dict[str, Any]:
    """V228: 客户端轮询自己的待执行指令（取一次即标记已投递，避免重复清理）。"""
    fid = (req.familyId or "").strip()
    if not fid:
        return {"ok": False, "commands": []}
    now = int(time.time() * 1000)
    items = _json_read(_CMD_FILE, [])
    if not isinstance(items, list):
        items = []
    picked: List[Dict[str, Any]] = []
    changed = False
    for x in items:
        if not isinstance(x, dict) or str(x.get("familyId") or "") != fid:
            continue
        if int(x.get("deliveredAt") or 0) > 0:
            continue
        if now - int(x.get("createdAt") or 0) > _CMD_TTL_MS:
            continue
        x["deliveredAt"] = now
        changed = True
        picked.append({
            "cmdId": x.get("cmdId") or "",
            "action": x.get("action") or "reset_cache",
            "note": x.get("note") or "",
            "createdText": x.get("createdText") or "",
        })
    if changed:
        _json_write(_CMD_FILE, items[-200:])
    return {"ok": True, "commands": picked}


class AnnouncementRequest(BaseModel):
    action: str = "send"          # send / clear
    text: str = ""
    durationMinutes: int = 30


@app.post("/api/admin/announcement")
async def admin_announcement(req: AnnouncementRequest) -> Dict[str, Any]:
    """V228: 发送/撤销全局安抚公告（所有在线用户顶部红条）。"""
    now = int(time.time() * 1000)
    if (req.action or "").strip() == "clear":
        _json_write(_NOTICE_FILE, {"active": False, "updatedAt": now})
        return {"ok": True, "active": False}
    text = (req.text or "").strip()[:120] or "系统正在抢修，请稍后再试"
    minutes = max(5, min(24 * 60, int(req.durationMinutes or 30)))
    notice = {
        "id": "ntc_" + _secrets.token_hex(4),
        "text": text,
        "active": True,
        "createdAt": now,
        "createdText": _dt_cls.fromtimestamp(now / 1000).strftime("%Y-%m-%d %H:%M"),
        "expiresAt": now + minutes * 60000,
    }
    _json_write(_NOTICE_FILE, notice)
    print(f"[admin-fix] 已发送全局安抚公告：{text}（{minutes} 分钟）")
    return {"ok": True, "notice": notice}


@app.post("/api/system/notice")
async def system_notice() -> Dict[str, Any]:
    """V228: 客户端轮询全局公告（未激活/已过期返回 null）。"""
    now = int(time.time() * 1000)
    n = _json_read(_NOTICE_FILE, {})
    if isinstance(n, dict) and n.get("active") and int(n.get("expiresAt") or 0) > now:
        return {
            "ok": True,
            "notice": {
                "id": n.get("id") or "",
                "text": n.get("text") or "",
                "createdText": n.get("createdText") or "",
                "expiresAt": int(n.get("expiresAt") or 0),
            },
        }
    return {"ok": True, "notice": None}


# ========== V229: 付费客户掉线预警（心跳 + 每日凌晨扫描） ==========
_HB_FILE = _ERR_LOG_DIR / "active_heartbeats.json"
_CHURN_STATE_FILE = _ERR_LOG_DIR / "churn_scan_state.json"
_CHURN_DAYS = 3                       # 连续未使用天数阈值
_CHURN_SCAN_HOUR = 0                  # 每天 00:05 扫描（凌晨）
# 旧三档 planType 到套餐 tier 的兼容映射（与前端 _SUBSCRIPTION_PKG_MAP 一致）
_SUB_PKG_FALLBACK = {"education": "premium", "special_care": "premium", "premium": "premium"}

class HeartbeatRequest(BaseModel):
    familyId: str = ""
    familyName: str = ""
    tier: str = ""


def _hb_load() -> Dict[str, Dict[str, Any]]:
    data = _json_read(_HB_FILE, {})
    return data if isinstance(data, dict) else {}


@app.post("/api/system/heartbeat")
async def system_heartbeat(req: HeartbeatRequest) -> Dict[str, Any]:
    """V229: 订阅用户打开 APP 时上报心跳，记录 lastActiveAt（按家庭隔离）。"""
    fid = (req.familyId or "").strip()[:64]
    if not fid:
        return {"ok": False, "error": "缺少 familyId"}
    now = int(time.time() * 1000)
    beats = _hb_load()
    old = beats.get(fid) if isinstance(beats.get(fid), dict) else {}
    beats[fid] = {
        "familyId": fid,
        "familyName": (req.familyName or old.get("familyName") or "").strip()[:64],
        "tier": (req.tier or old.get("tier") or "").strip()[:16],
        "lastActiveAt": now,
        "lastActiveText": _dt_cls.fromtimestamp(now / 1000).strftime("%Y-%m-%d %H:%M"),
        "firstActiveAt": int(old.get("firstActiveAt") or now),
    }
    # 只保留最近 1000 个家庭，防止文件无限增长
    if len(beats) > 1000:
        beats = dict(sorted(beats.items(), key=lambda x: -int((x[1] or {}).get("lastActiveAt") or 0))[:1000])
    _json_write(_HB_FILE, beats)
    return {"ok": True, "familyId": fid, "lastActiveAt": now}


def _premium_families() -> Dict[str, Dict[str, Any]]:
    """汇总所有 premium 家庭及其最近活跃时间：云备份订阅状态 + 心跳记录双数据源。"""
    now = int(time.time())
    out: Dict[str, Dict[str, Any]] = {}
    if _FAMILY_BACKUP_DIR.exists():
        for p in _FAMILY_BACKUP_DIR.glob("*.json"):
            try:
                payload = json.loads(p.read_text(encoding="utf-8"))
                raw = (payload.get("data") or {}).get("subscriptionStatus")
                sub = json.loads(raw) if isinstance(raw, str) else None
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(sub, dict) or not sub.get("isSubscribed"):
                continue
            tier = str(sub.get("tier") or _SUB_PKG_FALLBACK.get(str(sub.get("planType") or ""), ""))
            if tier != "premium":
                continue
            expire = int(sub.get("expireAt") or sub.get("expireDate") or 0)
            if expire and expire < now:
                continue
            fid = str(payload.get("familyId") or p.stem)
            out[fid] = {
                "familyId": fid,
                "familyName": "",
                "lastActiveAt": int(sub.get("lastActiveAt") or 0),
            }
    for fid, hb in _hb_load().items():
        if not isinstance(hb, dict) or str(hb.get("tier") or "") != "premium":
            continue
        item = out.setdefault(fid, {"familyId": fid, "familyName": "", "lastActiveAt": 0})
        item["familyName"] = str(hb.get("familyName") or item.get("familyName") or "")
        item["lastActiveAt"] = max(int(item.get("lastActiveAt") or 0), int(hb.get("lastActiveAt") or 0))
        item["heartbeatAt"] = int(hb.get("lastActiveAt") or 0)
    return out


def _churn_scan(force: bool = False) -> Dict[str, Any]:
    """V229: 扫描 premium 家庭，连续 >=3 天未打开 APP 的生成黄色预警（同一家庭只保留一条未处理）。"""
    now = int(time.time() * 1000)
    today = _date_cls.today().strftime("%Y-%m-%d")
    state = _json_read(_CHURN_STATE_FILE, {})
    if not isinstance(state, dict):
        state = {}
    if not force and str(state.get("lastScanDate") or "") == today:
        return {"ok": True, "skipped": True, "reason": "今日已扫描", "warned": [],
                "checked": int(state.get("checked") or 0)}

    resolved = _err_load_resolved()
    pending_fams = set()
    for obj in _err_load_entries(300):
        if str(obj.get("type") or "") != "churn_warning":
            continue
        if str(obj.get("errorId") or "") in resolved:
            continue
        fid = str(obj.get("familyId") or "")
        if fid:
            pending_fams.add(fid)

    fams = _premium_families()
    warned: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for fid, info in fams.items():
        last = int(info.get("lastActiveAt") or 0)
        name = str(info.get("familyName") or "").strip() or fid
        if last <= 0:
            skipped.append(fid)          # 从未上报心跳（功能上线前的老用户）：不误报
            continue
        days = int((now - last) // 86400000)
        if days < _CHURN_DAYS:
            continue
        if fid in pending_fams:
            skipped.append(fid)          # 已有未处理预警，避免重复堆积
            continue
        msg = f"⚠️ 付费客户流失预警：{name}已 {days} 天未使用 APP，建议后台推送关怀消息。"
        _err_write_line({
            "source": "backend",
            "type": "churn_warning",
            "message": msg,
            "familyId": fid,
            "familyName": name,
            "clientCreatedAt": now,
            "inactiveDays": days,
            "lastActiveAt": last,
        })
        warned.append({"familyId": fid, "familyName": name, "inactiveDays": days})
    _json_write(_CHURN_STATE_FILE, {
        "lastScanDate": today,
        "lastScanAt": now,
        "lastScanText": _dt_cls.fromtimestamp(now / 1000).strftime("%Y-%m-%d %H:%M"),
        "checked": len(fams),
        "warned": warned,
        "skipped": skipped,
    })
    return {"ok": True, "skipped": False, "checked": len(fams), "warned": warned, "skippedFamilies": skipped}


@app.post("/api/admin/churn-scan")
async def admin_churn_scan() -> Dict[str, Any]:
    """V229: 手动立即执行一次掉线扫描（后台每日 00:05 自动执行）。"""
    return _churn_scan(force=True)


@app.post("/api/admin/churn-status")
async def admin_churn_status() -> Dict[str, Any]:
    """V229: 查看最近一次扫描结果与心跳覆盖情况。"""
    state = _json_read(_CHURN_STATE_FILE, {})
    beats = _hb_load()
    return {"ok": True, "state": state if isinstance(state, dict) else {},
            "heartbeatCount": len(beats), "thresholdDays": _CHURN_DAYS,
            "scanHour": _CHURN_SCAN_HOUR}


_CHURN_TASK_STARTED = False


async def _churn_scheduler() -> None:
    """V229: 每天凌晨 00:05 执行一次掉线扫描；启动后先补扫一次。"""
    await asyncio.sleep(15)
    while True:
        try:
            _churn_scan()
        except Exception as _e:
            print(f"[churn] 扫描失败：{_e}")
        try:
            now = _dt_cls.now()
            nxt = now.replace(hour=_CHURN_SCAN_HOUR, minute=5, second=0, microsecond=0)
            if nxt <= now:
                nxt = nxt + _td_cls(days=1)
            wait = max(60.0, (nxt - now).total_seconds())
        except Exception:
            wait = 3600.0
        await asyncio.sleep(wait)


@app.on_event("startup")
async def _churn_startup() -> None:
    global _CHURN_TASK_STARTED
    if _CHURN_TASK_STARTED:
        return
    _CHURN_TASK_STARTED = True
    asyncio.create_task(_churn_scheduler())


# ========== V444/V847: 专属微课服务端生成，前端只读取 ==========
# V444：原来微课由前端在用户打开 App 时本地调 AI 生成 → 改服务端每天 05:20 定时为
#       「全国通用版 + 每个有家庭档案的家庭」各预生成一篇（成本随家庭数线性增长）。
# V847：改为按需生成——停掉 05:20 定时全量生成，只有用户点开「今日微课」才请求 /api/daily-lesson，
#       生成结果按 (family_id, date) 入库缓存，当天再点直接读缓存，不再调 AI。
_DL_TABLE_READY = False
_DL_LOCK = asyncio.Lock()
# V847: 单日按需生成次数上限（防反复改画像 / 恶意刷接口把成本打满）
_DL_GEN_MAX_PER_DAY = 3
_DL_GEN_COUNT: Dict[str, int] = {}


def _dl_db():
    global _DL_TABLE_READY
    _FH_DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = _sqlite3.connect(str(_FH_DB_PATH), timeout=10)
    conn.row_factory = _sqlite3.Row
    if not _DL_TABLE_READY:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_lessons (
                family_id    TEXT NOT NULL DEFAULT '*',
                date         TEXT NOT NULL,
                title        TEXT NOT NULL DEFAULT '',
                content      TEXT NOT NULL DEFAULT '',
                weather      TEXT DEFAULT '',
                solar_term   TEXT DEFAULT '',
                family_brief TEXT DEFAULT '',
                created_at   TEXT DEFAULT '',
                PRIMARY KEY (family_id, date)
            )
            """
        )
        conn.commit()
        _DL_TABLE_READY = True
    return conn


def _dl_get(fid: str, day: str) -> Optional[Dict[str, Any]]:
    try:
        conn = _dl_db()
        try:
            row = conn.execute(
                "SELECT * FROM daily_lessons WHERE family_id=? AND date=?", (fid, day)
            ).fetchone()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[daily-lesson] 读取失败: {exc}", flush=True)
        return None
    if not row:
        return None
    return {
        "id": f"dl_{day}",
        "date": row["date"],
        "title": row["title"],
        "content": row["content"],
        "weather": row["weather"] or "",
        "solarTerm": row["solar_term"] or "",
        "familyBrief": row["family_brief"] or "",
        "createdAt": int(time.time() * 1000),
    }


def _dl_save(fid: str, day: str, title: str, content: str, term: str, brief: str) -> None:
    conn = _dl_db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO daily_lessons"
            "(family_id,date,title,content,weather,solar_term,family_brief,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (fid, day, title, content, "", term, brief, _dt_cls.now().isoformat(timespec="seconds")),
        )
        conn.commit()
    finally:
        conn.close()


def _dl_clean(text: str) -> str:
    """医疗词黑名单过滤 + 城市名兜底删除（与面向全国的内容口径一致）。"""
    s = _strip_medical_words(str(text or ""))
    for w in _FH_CITY_HINTS:
        if w in s:
            s = s.replace(w, "")
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def _dl_parse_json(text: str) -> Optional[Dict[str, str]]:
    s = str(text or "").replace("```json", "").replace("```", "").strip()
    a, b = s.find("{"), s.rfind("}")
    if a >= 0 and b > a:
        s = s[a:b + 1]
    try:
        obj = json.loads(s)
    except (json.JSONDecodeError, TypeError):
        return None
    title = str(obj.get("title") or "").strip()
    content = str(obj.get("content") or obj.get("text") or "").strip()
    return {"title": title, "content": content} if title and content else None


async def _dl_generate(fid: str, day: str, brief: str) -> Dict[str, Any]:
    """调用模型生成一篇微课并入库；失败抛异常由调用方兜底。"""
    term = _fh_current_term(day) or "当前时节"
    who = brief or "一个普通的三口之家（含一名学龄儿童）"
    sys = (
        "你是一位家庭营养师，擅长写简短、可执行的家庭饮食微课。只讲营养搭配与日常饮食安排，"
        "严禁使用任何医疗词汇（治疗、治愈、改善、降低、预防、缓解、调理、疗效等一律不用），"
        "也不使用中医功效词（如健脾、养胃、益气、补血、祛湿、活血、降火）。只返回 JSON，不要多余文字。"
    )
    usr = (
        f"今天是{day}，节气是{term}。该家庭有：{who}。\n"
        f"请写一篇 300 字左右的今日微课，标题引人入胜（不超过 16 字）。内容要提醒他们在今天的饮食中注意什么，"
        f"给出具体可执行的食材与搭配建议。不要医疗词汇，只讲营养搭配。\n"
        f"这篇微课会展示给全国各地用户，标题与正文不得出现任何城市/地区名称，也不要用「今天天气」这类需要实时天气的表述。\n"
        f'严格返回 JSON：{{"title":"标题","content":"正文"}}'
    )
    text = await call_qwen(
        [{"role": "system", "content": sys}, {"role": "user", "content": usr}],
        json_mode=True, max_tokens=800, task_type="daily_lesson", timeout=45.0,
    )
    parsed = _dl_parse_json(text)
    if not parsed:
        raise ValueError("AI 返回格式异常")
    parsed["title"] = _dl_clean(parsed["title"])[:40]
    parsed["content"] = _dl_clean(parsed["content"])
    if len(parsed["content"]) < 80:
        raise ValueError(f"正文仅 {len(parsed['content'])} 字，疑似生成被截断")
    _dl_save(fid, day, parsed["title"], parsed["content"], term, brief)
    return {"title": parsed["title"], "content": parsed["content"]}


def _dl_gen_allow(fid: str, day: str) -> bool:
    """V847: 同一家庭（或通用版 *）当天最多按需生成 _DL_GEN_MAX_PER_DAY 次，超限不再调 AI。"""
    key = f"{fid}|{day}"
    n = _DL_GEN_COUNT.get(key, 0)
    if n >= _DL_GEN_MAX_PER_DAY:
        return False
    _DL_GEN_COUNT[key] = n + 1
    if len(_DL_GEN_COUNT) > 2000:  # 防内存膨胀：清掉非今日条目
        for k in [k for k in _DL_GEN_COUNT if not k.endswith("|" + day)]:
            _DL_GEN_COUNT.pop(k, None)
    return True


@app.on_event("startup")
async def _dl_startup() -> None:
    """V847: 只建表，不再启动 05:20 定时生成（微课一律按需生成 + 当天缓存）。"""
    try:
        _dl_db().close()
    except Exception as exc:
        print(f"[daily-lesson] 建表失败: {exc}", flush=True)


class DailyLessonReq(BaseModel):
    familyId: str = Field(default="", max_length=32)
    date: str = Field(default="", max_length=10)
    familyBrief: str = Field(default="", max_length=600)
    memberNames: List[str] = Field(default_factory=list)


@app.post("/api/daily-lesson", dependencies=[Depends(check_ai_quota)])
async def daily_lesson(req: DailyLessonReq) -> Dict[str, Any]:
    """V847: 按需接口——用户点开「今日微课」才调用；当天已生成则直接读缓存，不调 AI。
    有家庭画像则生成专属版（画像与库内不符时按实时画像重生成），否则回落到全国通用版。
    familyBrief 以前端实时传入为准——库内家庭版画像与传入不符（旧备份快照
    生成的过期数据）时，用新画像重新生成，杜绝姓名串号/过期画像。"""
    day = (req.date or "").strip() or _dt_cls.now().strftime("%Y-%m-%d")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        return {"ok": False, "error": "日期格式不正确"}
    fid = re.sub(r"[^A-Z0-9_-]", "", (req.familyId or "").strip().upper())[:32]
    brief = re.sub(r"\s+", " ", (req.familyBrief or "").strip())[:600]
    print(f"[daily-lesson] familyId={fid or '*'}, members={req.memberNames[:12]}, brief={brief or '(未传，回落库内/通用版)'}", flush=True)
    lesson = _dl_get(fid, day) if fid else None
    source = "family" if lesson else ""
    if fid and brief and (not lesson or (lesson.get("familyBrief") or "") != brief):
        # 画像与当前家庭实时数据不符（或还没有家庭版）→ 按实时画像生成一次
        async with _DL_LOCK:
            cur = _dl_get(fid, day)
            if (not cur) or (cur.get("familyBrief") or "") != brief:
                if _dl_gen_allow(fid, day):
                    try:
                        await _dl_generate(fid, day, brief)
                        print(f"[daily-lesson] 已按实时画像生成家庭版 {fid} {day}", flush=True)
                    except Exception as exc:
                        print(f"[daily-lesson] 家庭版生成失败 {fid}: {exc}", flush=True)
                else:
                    print(f"[daily-lesson] {fid} {day} 今日按需生成已达上限（{_DL_GEN_MAX_PER_DAY} 次），沿用已有版本", flush=True)
            lesson = _dl_get(fid, day)
            source = "family" if lesson else ""
    if not lesson:
        lesson = _dl_get("*", day)
        source = "global" if lesson else ""
    if not lesson:
        # 无缓存：按需补生成一版通用内容，避免用户看到空白
        async with _DL_LOCK:
            lesson = _dl_get("*", day)
            if not lesson:
                if not _dl_gen_allow("*", day):
                    return {"ok": False, "error": "今日微课生成次数已达上限，请明天再来"}
                try:
                    await _dl_generate("*", day, "")
                except Exception as exc:
                    return {"ok": False, "error": f"今日微课生成失败：{exc}"}
                lesson = _dl_get("*", day)
            source = "global"
    if not lesson:
        return {"ok": False, "error": "今日微课暂无"}
    return {"ok": True, "source": source, "lesson": lesson}


# ========== V736: 集食录 — 视频/文字/图片 → 食谱 ==========

# 食谱整理 Prompt（多模态/文本通用）
_RECIPE_EXTRACT_PROMPT = (
    "你是一个菜谱整理专家+分类家。请根据以下内容（可能是视频截图里的画面、美食分享文案、或二者结合），\n"
    "提取出一份清晰的菜谱，并自动归入正确的分类。\n\n"
    "严格按以下 JSON 格式返回，不要输出任何 JSON 之外的文字：\n"
    '{\n'
    '  "dish_name": "菜名（如：番茄鸡蛋面）",\n'
    '  "style_tag": "风格标签（快手/清淡/滋补/下饭/面食/汤品 等，选1-2个）",\n'
    '  "difficulty": "难度（简单/中等/复杂）",\n'
    '  "time_minutes": 估算制作时间（数字，分钟）,\n'
    '  "servings": "份量（如 2人份）",\n'
    '  "sub_category": "从以下 9 个中选 1 个最合适的分类名称：家宴/主面食/中式菜/小吃/一人食/西点/汤羹粥/海外风/季节食",\n'
    '  "sub2_category": "该子分类下的细分类（必填，必须从下方列表中选 1 个，不许留空）",\n'
    '  "ingredients": [\n'
    '    {"name": "番茄", "amount": "1个", "note": "切块"},\n'
    '    {"name": "鸡蛋", "amount": "2个", "note": "打散"}\n'
    '  ],\n'
    '  "steps": [\n'
    '    {"step": 1, "action": "番茄切块，鸡蛋打散加盐", "detail": "..."},\n'
    '    {"step": 2, "action": "热锅下油，炒鸡蛋至凝固盛出", "detail": "..."}\n'
    '  ],\n'
    '  "tips": ["小贴士1", "小贴士2"],\n'
    '  "source_note": "用量是 AI 根据画面/文案估算的，建议根据实际情况调整"\n'
    '}\n\n'
    "注意：\n"
    "- dish_name 菜名必须简洁，**不超过 6 个汉字**，去掉修饰词（如'家常' '秘制' '正宗'），只用核心菜名（如'番茄炒蛋'而非'家常番茄炒蛋'）；\n"
    "- 如果文案或画面中没提到具体用量，请根据经验补充合理估算（如'盐适量'→'盐2g'）；\n"
    "- steps 至少 3 步，每步要具体；\n"
    "- ingredients 要全，包括主料、调料；\n"
    "- sub_category 必须从那 9 个名称中选一个，不能自己造；\n"
    "- sub2_category 必填（严禁留空或自造），只能从下列细分类里选 1 个：\n"
    "  · 家宴：凉菜/快手炒/硬菜/鱼虾菜/蒸菜/火锅/烧烤/宴客汤/甜品\n"
    "  · 主面食：主食/包子/饺子/面条/饼/馒头\n"
    "  · 中式菜：楚菜/湘菜/川菜/云贵菜/粤菜/闽菜/江浙菜/徽菜/鲁菜/京菜/东北菜（输出菜系名即可，不用输出大区名）\n"
    "  · 小吃：华东/华南/华中/华北/西南/西北/东北（武汉→华中，严禁华西/东南）\n"
    "  · 一人食：中盖饭/减脂食/素食/日便当/三明治/卷饼\n"
    "  · 西点：面包/蛋糕/饼干/中式糕/沙拉\n"
    "  · 汤羹粥：炖汤/煲粥/羹汤/甜汤/清汤\n"
    "  · 海外风：西餐/日料/韩餐/东南亚/意式/美式/墨西哥\n"
    "  · 季节食：春养阳/夏养心/秋润肺/冬进补\n"
    "- 特殊规则：步骤≤3步或提到10分钟快速 → 强制「家宴·快手炒」；菜名含「炒/小炒/爆炒/干煸」或属于家常快手小炒 → 「家宴·快手炒」；凉拌/冷吃/拍黄瓜 → 「家宴·凉菜」；清蒸/粉蒸 → 「家宴·蒸菜」；单人/带饭/便当/卤肉饭 → 强制「一人食」；火锅/冒菜/麻辣烫/串串 → 强制「家宴·火锅」；烧烤/烤串/烤肉/烤鱼/烤鸭/烧鹅/炭烤/炙烤 → 强制「家宴·烧烤」；全素/素食/无肉 → 强制「一人食·素食」；武汉热干面/周黑鸭 → 「小吃·华中」；红烧肉/炖牛肉/红烧排骨 → 「家宴·硬菜」；鱼/虾/蟹/海鲜/鲈鱼/桂鱼/鱼片/虾仁 → 「家宴·鱼虾菜」；面包/蛋糕/沙拉 → 「西点」。\n"
    "- 如果识别不到任何有效内容，返回 {\"dish_name\": \"\", \"ingredients\": [], \"steps\": [], \"sub_category\": \"家宴\"}。"
)


class RecipeFromTextReq(BaseModel):
    """文字/分享文案 → 食谱"""
    text: str = Field(default="", max_length=20000)
    familyId: str = Field(default="", max_length=40)


class RecipeFromImagesReq(BaseModel):
    """图片 data_url 列表 → 食谱（多模态识别）"""
    images: List[str] = Field(default_factory=list)  # data URL 数组
    familyId: str = Field(default="", max_length=40)


class SaveRecipeReq(BaseModel):
    """保存到我的食谱库"""
    recipe: Dict[str, Any]
    familyId: str = Field(default="", max_length=40)
    source_text: str = Field(default="", max_length=2000)   # 来源文案（原文）
    source_url: str = Field(default="", max_length=500)    # 来源链接
    note: str = Field(default="", max_length=500)


class RecipeDetailReq(BaseModel):
    """获取/删除单个食谱"""
    rid: str = Field(default="", max_length=40)


# ==============================================================================
# 【已废弃 · V830i】本段「我的食谱库」后端实现（collected_recipes 表 + /api/recipes/* 四个接口）
#   前端从未调用，属于死代码。集食录保存走的是 dietKnowledge → localStorage → Supabase family_data，
#   已满足「数据存后端数据库、换手机不丢」的要求，不再需要这套独立的 SQLite 单机表。
#   保留代码仅为避免历史数据丢失与外部调用报错；**不要在此新增功能，也不要让前端接回这里**。
#   待确认无外部依赖后可整段删除（连同 _recipes_db / RecipeDetailReq / 四个路由）。
# ==============================================================================
def _recipes_db():
    """V736: 食谱库 SQLite 连接（带 familyId 隔离）【V830i 已废弃，前端不调用】"""
    _FH_DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = _sqlite3.connect(str(_FH_DB_PATH), timeout=10)
    conn.row_factory = _sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS collected_recipes (
            id           TEXT PRIMARY KEY,
            family_id    TEXT DEFAULT '',
            dish_name    TEXT DEFAULT '',
            recipe_json  TEXT DEFAULT '{}',
            source_text  TEXT DEFAULT '',
            source_url   TEXT DEFAULT '',
            note         TEXT DEFAULT '',
            created_at   TEXT DEFAULT '',
            updated_at   TEXT DEFAULT ''
        )
    """)
    conn.commit()
    return conn


@app.post("/api/recipe_from_text", dependencies=[Depends(check_ai_quota)])
async def recipe_from_text(req: RecipeFromTextReq):
    """V736: 美食分享文案 → 食谱 JSON。
    用户从抖音/小红书复制的分享文案丢进来，AI 整理成结构化菜谱。"""
    text = (req.text or "").strip()
    if len(text) < 3:
        return {"ok": False, "error": "请粘贴美食视频的分享文案或菜谱文字内容"}

    messages = [
        {"role": "system", "content": _RECIPE_EXTRACT_PROMPT},
        {"role": "user", "content": f"请从以下美食内容中整理出菜谱：\n\n{text[:8000]}"}
    ]
    try:
        content = await call_qwen(
            messages, json_mode=True, max_tokens=2500,
            task_type="recipe_extract", timeout=30.0,
        )
    except HTTPException as exc:
        return {"ok": False, "error": exc.detail}

    try:
        recipe = extract_json_object(content)
    except Exception:
        return {"ok": False, "error": "AI 返回内容解析失败，请换一段文案试试"}

    if not recipe.get("dish_name") and not recipe.get("ingredients"):
        return {"ok": False, "error": "未能从这段文字里识别出菜谱内容，请确认是美食视频的分享文案"}

    return {"ok": True, "recipe": recipe}


@app.post("/api/recipe_from_images", dependencies=[Depends(check_ai_quota)])
async def recipe_from_images(req: RecipeFromImagesReq):
    """V736: 视频截图 → 食谱 JSON（多模态大模型看画面识别）。【V830i 已废弃】
    前端「视频截图」Tab 已整体下线，本接口无人调用；保留仅为兼容历史外部调用，确认无依赖后可删除。"""
    images = [i for i in (req.images or []) if i and isinstance(i, str) and i.startswith("data:image/")]
    if not images:
        return {"ok": False, "error": "请先上传至少 1 张视频截图"}
    if len(images) > 5:
        images = images[:5]

    content_parts = []
    for url in images:
        content_parts.append({"type": "image_url", "image_url": {"url": url}})
    content_parts.append({"type": "text", "text": _RECIPE_EXTRACT_PROMPT + "\n\n请仔细看这些图片，识别出菜谱。"})

    messages = [{"role": "user", "content": content_parts}]
    try:
        content, _provider = await route_vision(
            messages, max_tokens=2500, timeout=45.0, task_type="recipe_extract"
        )
    except HTTPException as exc:
        return {"ok": False, "error": exc.detail}
    except Exception as exc:
        return {"ok": False, "error": f"图片识别失败：{exc}"}

    try:
        recipe = extract_json_object(content)
    except Exception:
        return {"ok": False, "error": "AI 返回内容解析失败，请换几张截图试试"}

    if not recipe.get("dish_name") and not recipe.get("ingredients"):
        return {"ok": False, "error": "未能从图片里识别出菜谱内容，请确认是美食视频截图"}

    return {"ok": True, "recipe": recipe}


@app.post("/api/recipes/list")
async def list_recipes(req: Request):
    """V736: 列出该家庭收藏的食谱。POST 避开 GET catch-all（/{path:path} 静态回退）吞路由。【V830i 已废弃】"""
    fid = (req.headers.get("x-family-id") or "").strip()
    if not fid:
        return {"ok": False, "error": "未登录"}
    try:
        conn = _recipes_db()
        rows = conn.execute(
            "SELECT id, dish_name, recipe_json, source_text, source_url, note, created_at "
            "FROM collected_recipes WHERE family_id = ? ORDER BY created_at DESC LIMIT 100",
            (fid,)
        ).fetchall()
        items = []
        for r in rows:
            try:
                recipe = json.loads(r["recipe_json"] or "{}")
            except Exception:
                recipe = {}
            items.append({
                "id": r["id"],
                "dish_name": r["dish_name"] or recipe.get("dish_name", ""),
                "style_tag": recipe.get("style_tag", ""),
                "time_minutes": recipe.get("time_minutes", 0),
                "ingredients_count": len(recipe.get("ingredients", [])),
                "note": r["note"] or "",
                "source_url": r["source_url"] or "",
                "created_at": r["created_at"] or "",
            })
        conn.close()
        return {"ok": True, "items": items}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/recipes/detail")
async def get_recipe(req: Request, body: RecipeDetailReq):
    """V736: 获取单个食谱详情。POST 避开 GET catch-all。【V830i 已废弃】"""
    fid = (req.headers.get("x-family-id") or "").strip()
    rid = body.rid
    if not fid:
        return {"ok": False, "error": "未登录"}
    try:
        conn = _recipes_db()
        r = conn.execute(
            "SELECT * FROM collected_recipes WHERE id = ? AND family_id = ?", (rid, fid)
        ).fetchone()
        conn.close()
        if not r:
            return {"ok": False, "error": "食谱不存在"}
        try:
            recipe = json.loads(r["recipe_json"] or "{}")
        except Exception:
            recipe = {}
        return {"ok": True, "recipe": recipe, "meta": {
            "source_text": r["source_text"] or "",
            "source_url": r["source_url"] or "",
            "note": r["note"] or "",
            "created_at": r["created_at"] or "",
        }}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/recipes/save")
async def save_recipe(req: SaveRecipeReq, request: Request):
    """V736: 保存食谱到库（新存 + 更新）。【V830i 已废弃，前端不调用】"""
    fid = (request.headers.get("x-family-id") or "").strip() or (req.familyId or "").strip()
    if not fid:
        return {"ok": False, "error": "未登录"}
    recipe = req.recipe or {}
    dish_name = (recipe.get("dish_name") or "未命名食谱").strip()[:60]
    rid = recipe.get("_id") or f"rcp_{uuid.uuid4().hex[:16]}"
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn = _recipes_db()
        existing = conn.execute(
            "SELECT id FROM collected_recipes WHERE id = ? AND family_id = ?", (rid, fid)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE collected_recipes SET dish_name=?, recipe_json=?, source_text=?, source_url=?, note=?, updated_at=? "
                "WHERE id=? AND family_id=?",
                (dish_name, json.dumps(recipe, ensure_ascii=False),
                 req.source_text[:2000], req.source_url[:500], req.note[:500], now,
                 rid, fid)
            )
        else:
            conn.execute(
                "INSERT INTO collected_recipes (id, family_id, dish_name, recipe_json, source_text, source_url, note, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, fid, dish_name, json.dumps(recipe, ensure_ascii=False),
                 req.source_text[:2000], req.source_url[:500], req.note[:500], now, now)
            )
        conn.commit()
        conn.close()
        return {"ok": True, "id": rid}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/recipes/delete")
async def delete_recipe(body: RecipeDetailReq, req: Request):
    """V736: 删除食谱。POST 避开 catch-all。【V830i 已废弃】"""
    fid = (req.headers.get("x-family-id") or "").strip()
    rid = body.rid
    if not fid:
        return {"ok": False, "error": "未登录"}
    try:
        conn = _recipes_db()
        conn.execute("DELETE FROM collected_recipes WHERE id = ? AND family_id = ?", (rid, fid))
        conn.commit()
        conn.close()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# V157: 文件末尾补跑别名注册——覆盖定义在本块之后的 /api/daily-tip、/api/weather、
# /api/migration 等 POST 路由（catch-all 仅 GET，POST 别名无被吞风险；已注册路径自动去重）
_register_api_prefix_aliases()

