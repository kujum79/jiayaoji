"""多模型路由层：统一管理多个 AI 服务商的配置与调用。

- 配置：PROVIDERS（按 priority 升序即调用优先级）
- 路由：route_chat() 按优先级依次尝试「配置了 API Key」的服务商，
  单家失败（无 Key/超时/HTTP 错误）自动降级到下一家，全部失败才抛异常。
- 通用任务：call_ai(task_type, payload) 支持 text / image / video 等任务类型路由，
  每次调用经 log_ai_call 记录 tokens 到 ai_logs.jsonl（成本分析）。
- 协议：所有服务商统一走 OpenAI 兼容协议（chat/completions、{task}/generations）。
  因此 dashscope 的 base_url 用 compatible-mode/v1（原生 Generation API 不兼容该协议）。

环境变量（也可沿用旧名 ALIYUN_API_KEY）：
    AGNES_API_KEY / SILICONFLOW_API_KEY / DASHSCOPE_API_KEY / DEEPSEEK_API_KEY
    可写在 backend/.env（无需 python-dotenv，启动时自动加载，已有环境变量优先）。
"""
import asyncio
import hashlib
import json
import os
import random
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx


def _load_env_file() -> None:
    """轻量加载 backend/.env（KEY=VALUE，# 注释，已有环境变量优先）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))
    except OSError:
        pass


_load_env_file()

# AI 调用日志文件（JSONL，每行一条）
AI_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_logs.jsonl")

# ========== D5-01: 上游并发闸门与退避策略（环境变量可覆盖）==========
# 同时在途的上游请求上限：超过则排队，而不是直接推给上游触发 429
AI_MAX_CONCURRENCY = max(1, int(os.getenv("AI_MAX_CONCURRENCY", "4") or 4))
# 排队等待上限（秒），超时抛 AIServiceBusy（对外 503），让用户快速感知而非干等
AI_QUEUE_TIMEOUT = max(1.0, float(os.getenv("AI_QUEUE_TIMEOUT", "30") or 30))
# 单模型调用的重试次数（仅对 429 / 5xx / 连接故障生效）
AI_RETRY_MAX = max(0, int(os.getenv("AI_RETRY_MAX", "2") or 2))
# 指数退避基准（秒）：1s → 2s → 4s，附加随机抖动避免惊群
AI_RETRY_BASE = max(0.2, float(os.getenv("AI_RETRY_BASE", "1.0") or 1.0))
# V422: 内容生成类任务（食养堂文章/每日一课/审核）用更耐心的退避档：5s → 20s → 60s
# 交互类任务（聊天/推荐）仍用上面的快档，避免用户端长时间干等
AI_RETRY_MAX_BG = max(AI_RETRY_MAX, int(os.getenv("AI_RETRY_MAX_BG", "3") or 3))
AI_RETRY_SCHEDULE = [1.0, 2.0, 4.0]
AI_RETRY_SCHEDULE_BG = [5.0, 20.0, 60.0]
_RETRY_BG_TASKS = {"daily_tip", "foodhall_draft", "foodhall_audit", "food_hall", "article", "audit"}

_AI_GATE: Optional[asyncio.Semaphore] = None


def _ai_gate() -> asyncio.Semaphore:
    global _AI_GATE
    if _AI_GATE is None:
        _AI_GATE = asyncio.Semaphore(AI_MAX_CONCURRENCY)
    return _AI_GATE


class AIServiceBusy(Exception):
    """D5-01: 并发闸门排队超时——上层统一映射为 HTTP 503 + 明确中文提示。"""

    status_code = 503


# ========== P0-4: 已泄漏 Key 拒绝使用 ==========
# 旧版前端曾明文内置阿里云 DashScope Key（已在 V331 移除，阿里云侧确认 401 失效）。
# 此处只保留该 Key 的 sha256，不落明文；即使有人把它误配回环境变量 / .env，也拒绝参与路由。
_LEAKED_KEY_SHA256 = {
    "0eb268714d6489b5e0204ba8060e3590e38676ce75a9e3b5c605696460ee4137",
}


def is_leaked_api_key(key: str) -> bool:
    """判断给定 Key 是否命中已泄漏黑名单（空值直接返回 False）。"""
    k = (key or "").strip()
    if not k:
        return False
    return hashlib.sha256(k.encode("utf-8")).hexdigest() in _LEAKED_KEY_SHA256


# 模型服务商配置（priority 越小越优先；cost 为每 token 单价，元）
# V119: Agnes 免费模型为首选（apihub 域名），文本先 flash 后 pro；图像/视频端点与 OpenAI 风格有差异，用 *_path 覆盖。
PROVIDERS: Dict[str, Dict[str, Any]] = {
    "agnes": {
        "base_url": "https://apihub.agnes-ai.com/v1",
        "api_key": os.getenv("AGNES_API_KEY", ""),
        "models": {
            "text_fast": "agnes-2.5-flash",   # 日常对话/推荐菜谱/食材知识
            # V137: 原为 agnes-2.5-pro，该 Key 对 pro 模型持续 403（从未成功），强档降为同 flash，省一次必败尝试
            "text_pro": "agnes-2.5-flash",
            "vision": ["agnes-2.5-flash", "agnes-3.0-flash"],  # V131: 视觉理解（image_url 多模态输入，免费flash档实测支持）
            "image": "agnes-image-2.1-flash",
            "video": "agnes-video-2.5",
        },
        "image_path": "/images/generations",
        "video_path": "/videos",
        # V139: agnes-2.5-flash 为推理模型，思维链(reasoning_content)不受控会耗尽全部 max_tokens
        # 导致 content 为空（finish_reason=length，reasoning_tokens=8192/text_tokens=0）。
        # 压制到 low 后 reasoning_tokens≈75，正文正常输出（实测 4 种参数变体均有效，此参数最省额度）。
        "chat_extra": {"reasoning_effort": "low"},
        # V711r: agnes 近期全挂（All connection attempts failed），priority 从 1 降到 99 作为绝对兜底
        # 之前作为首选每次请求先白等 agnes 多次超时再降级，叠加超过 nginx 180s → 504
        "priority": 99,
        "cost": 0,  # 免费
    },
    "siliconflow": {
        "base_url": "https://api.siliconflow.cn/v1",
        "api_key": os.getenv("SILICONFLOW_API_KEY", ""),
        "models": {
            "text": "deepseek-ai/DeepSeek-V4-Pro",
            "text_fast": "deepseek-ai/DeepSeek-V4-Flash",
        },
        # V711r: 提到首位（priority=1）——硅基流动 deepseek 实测稳定可用、速度快
        # V712: siliconflow 402 Payment Required 额度耗尽 → 降为次选（priority=2）
        "priority": 2,
        "cost": 0.0000001,  # 约 0.1元/百万token
    },
    "dashscope": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        # 兼容旧环境变量名 ALIYUN_API_KEY（main.py 历史用法）
        "api_key": os.getenv("DASHSCOPE_API_KEY", "") or os.getenv("ALIYUN_API_KEY", ""),
        "models": {
            "text": "qwen-flash",  # V883: qwen-turbo 已废弃，换成 qwen-flash（快速低成本）
            "vision": "qwen3-vl-plus",  # V740d5o5: DashScope compatible-mode 新版视觉模型
        },
        # V374: 未配置 Key 时彻底禁用——不进入路由、不发起任何请求、不再产生 AI 失败日志；
        # 配置 Key 后才自动启用，且优先级排到最后（仅作显式配置后的兜底）。
        "enabled": bool(os.getenv("DASHSCOPE_API_KEY", "") or os.getenv("ALIYUN_API_KEY", "")),
        # V732: dashscope 长期 429 限流，降为最后兜底（priority=4），不让它每次白等
        "priority": 4,
        "cost": 0.0000003,
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": os.getenv("DEEPSEEK_API_KEY", ""),
        "models": {
            "text": "deepseek-chat",
            "text_fast": "deepseek-chat",  # V732: deepseek-chat 本身已很快(2.8s)，fast档同样用它
        },
        # V732: deepseek-chat 实测最快(2.8s)，提到 priority=0 作首选
        "priority": 0,
        "cost": 0.0000005,
    },
    # V119: 图像兜底（免费无 Key 公共服务，GET /prompt/{prompt} 返回图片二进制）
    "pollinations": {
        "base_url": "https://image.pollinations.ai",
        "api_key": "",
        "public": True,  # 无需 Key 也参与路由（仅图像任务）
        "models": {
            "image": "flux",
        },
        "priority": 5,
        "cost": 0,
        "image_path": "/prompt/{prompt}",  # 占位符由调用分支替换
    },
}


# P0-4: 启动时过滤已泄漏 Key——命中黑名单的服务商视为「未配置」，由路由自动降级到下一家
for _pname, _pcfg in PROVIDERS.items():
    if is_leaked_api_key(_pcfg.get("api_key", "")):
        print(f"[安全] 服务商 {_pname} 的 API Key 命中已泄漏黑名单，已拒绝使用；请在控制台轮换后写入 backend/.env", flush=True)
        _pcfg["api_key"] = ""


def _provider_usable(cfg: Dict[str, Any]) -> bool:
    """V374: 服务商是否可用——显式禁用或未配置 Key（且非公共接口）时完全不参与路由。"""
    if not cfg.get("enabled", True):
        return False
    return bool(cfg.get("api_key") or cfg.get("public"))


# 按优先级排序（V374: 跳过已禁用/未配置 Key 的服务商，避免无意义的下游调用）
def get_provider_order() -> List[Tuple[str, Dict[str, Any]]]:
    return sorted(
        [(name, cfg) for name, cfg in PROVIDERS.items() if _provider_usable(cfg)],
        key=lambda x: x[1]["priority"],
    )


# V119: 场景路由——以下 task_type 用强档模型（审核评分/营养配餐/复杂推理），其余走快速档
PRO_MODEL_TASKS = {"audit", "nutrition_plan"}
# V732: 快档路由——这些任务优先用 fast 模型（首页配餐/每日小贴士等用户体感最敏感的交互）
FAST_MODEL_TASKS = {"quick_meal_plan", "daily_tip"}


def _text_model_sequence(cfg: Dict[str, Any], model_kind: str = "text") -> List[str]:
    """服务商的文本模型尝试序列（V119 同服务商内部先快后强降级）。

    - model_kind="text"：agnes → [flash, pro]；仅有 text 键的服务商 → [text]（行为不变）
    - model_kind="text_pro"（审核/配餐）：agnes → [pro, flash]
    """
    models = cfg.get("models", {})
    order = ["text_pro", "text_fast"] if model_kind == "text_pro" else ["text_fast", "text_pro"]
    seq: List[str] = []
    primary = models.get(model_kind) or models.get("text")
    if primary:
        seq.append(primary)
    for key in order:
        m = models.get(key)
        if m and m not in seq:
            seq.append(m)
    return seq


def get_provider_status() -> Dict[str, Dict[str, Any]]:
    """调试/展示用：每个服务商是否配置了 Key、当前优先级与模型。"""
    return {
        name: {
            "priority": cfg["priority"],
            "has_key": bool(cfg["api_key"]),
            "text_model": cfg["models"].get("text", ""),
            "cost": cfg["cost"],
        }
        for name, cfg in get_provider_order()
    }


async def route_chat(
    messages: List[Dict[str, str]],
    *,
    model_kind: str = "text",
    json_mode: bool = False,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    timeout: float = 60.0,
) -> Tuple[str, str]:
    """按优先级路由一次对话补全，失败自动降级下一家。

    返回 (回复文本, 实际使用的服务商名)。全部服务商不可用时抛 RuntimeError。
    model_kind：模型用途，如 "text"（质量优先）/"text_fast"（速度优先，
    仅配置了该档的服务商支持，缺失时回落到 "text"）。
    """
    errors: List[str] = []
    for name, cfg in get_provider_order():
        api_key = cfg.get("api_key") or ""
        # V119: 同服务商内部先快后强逐个尝试（agnes: flash→pro），失败再降级下一家
        model_seq = _text_model_sequence(cfg, model_kind)
        if not api_key or not model_seq:
            errors.append(f"{name}: 未配置 Key 或模型")
            continue
        last_err: Optional[str] = None
        for model in model_seq:
            try:
                data = await _call_provider_chat(
                    name, cfg, model, messages,
                    json_mode=json_mode, max_tokens=max_tokens,
                    temperature=temperature, timeout=timeout,
                )
                content = data["choices"][0]["message"]["content"]
                if content:
                    return content, name
                last_err = "返回空内容"
            except (httpx.HTTPStatusError, httpx.RequestError, KeyError, IndexError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                log_ai_error(name, model, {"task_type": "chat"}, exc)
        errors.append(f"{name}: {last_err or '全部模型失败'}")
    raise RuntimeError("所有模型服务商均调用失败 -> " + "；".join(errors))


async def route_vision(
    messages: List[Dict[str, Any]],
    *,
    max_tokens: Optional[int] = None,
    timeout: float = 90.0,
    task_type: str = "vision",
) -> Tuple[str, str]:
    """V131: 视觉理解（图片输入）路由——按优先级尝试配置了 vision 模型的服务商，失败自动降级。

    agnes: agnes-2.5-flash / agnes-3.0-flash（免费档实测支持 image_url 多模态）；
    dashscope: qwen-vl-plus 兜底。messages 的 content 可为 OpenAI 多模态数组。
    返回 (回复文本, 服务商名)。全部失败抛 RuntimeError。
    """
    errors: List[str] = []
    # D5-01: 排队预算按「一次请求」计，跨服务商共享
    _queue_deadline = time.monotonic() + AI_QUEUE_TIMEOUT
    for name, cfg in get_provider_order():
        vision_models = cfg.get("models", {}).get("vision")
        api_key = cfg.get("api_key") or ""
        if not vision_models:
            continue
        if not api_key:
            errors.append(f"{name}: 未配置 Key")
            continue
        model_seq: List[str] = vision_models if isinstance(vision_models, list) else [vision_models]
        last_err: Optional[str] = None
        for model in model_seq:
            try:
                data = await _call_with_retry(
                    name, cfg, model, messages,
                    queue_timeout=max(0.5, _queue_deadline - time.monotonic()),
                    max_tokens=max_tokens, timeout=timeout,
                )
                content = data["choices"][0]["message"]["content"]
                if content and str(content).strip():
                    log_ai_call(name, model, {"task_type": task_type}, data)
                    return str(content), name
                last_err = "返回空内容"
            except AIServiceBusy:
                raise
            except (httpx.HTTPStatusError, httpx.RequestError, KeyError, IndexError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                log_ai_error(name, model, {"task_type": task_type}, exc)
        errors.append(f"{name}: {last_err or '全部模型失败'}")
    raise RuntimeError("所有视觉模型服务商均调用失败 -> " + "；".join(errors))


# ========== 通用任务路由（text / image / video）与调用日志 ==========
def _call_provider_chat(
    name: str,
    cfg: Dict[str, Any],
    model: str,
    messages: List[Dict[str, Any]],
    *,
    json_mode: bool = False,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    timeout: float = 60.0,
    extra_body: Optional[Dict[str, Any]] = None,
    queue_timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """单服务商 chat/completions 调用（同步发起由调用方 await），返回完整响应 JSON。

    extra_body：按服务商透传的附加参数（如 agnes 的 reasoning_effort），仅文本链路传入，
    视觉链路不带（避免多模态模型不认识该参数被拒）。
    """
    payload: Dict[str, Any] = {"model": model, "messages": messages}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if temperature is not None:
        payload["temperature"] = temperature
    if extra_body:
        payload.update(extra_body)

    async def _post() -> Dict[str, Any]:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{cfg['base_url'].rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {cfg.get('api_key') or ''}"},
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()

    async def _gated_post() -> Dict[str, Any]:
        """D5-01: 全局并发闸门——同时在途的上游请求不超过 AI_MAX_CONCURRENCY。"""
        wait_s = AI_QUEUE_TIMEOUT if queue_timeout is None else max(0.5, queue_timeout)
        try:
            await asyncio.wait_for(_ai_gate().acquire(), timeout=wait_s)
        except asyncio.TimeoutError:
            raise AIServiceBusy(f"AI 服务繁忙：排队超过 {int(AI_QUEUE_TIMEOUT)} 秒，请稍后重试") from None
        try:
            return await _post()
        finally:
            _ai_gate().release()

    return _gated_post()


def save_ai_log(log_entry: Dict[str, Any]) -> None:
    """追加写入 JSONL 日志文件（后端无 localStorage，文件即最轻存储，便于成本分析）。"""
    try:
        with open(AI_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"save_ai_log failed: {exc}")


def log_ai_call(provider: str, model: str, payload: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
    """记录每次 AI 调用，便于成本分析（tokens 来自响应 usage）。"""
    usage = result.get("usage", {}) if isinstance(result, dict) else {}
    log_entry = {
        "provider": provider,
        "model": model,
        "tokens": usage.get("total_tokens", 0),
        "timestamp": time.time(),
        "task": payload.get("task_type", ""),
    }
    save_ai_log(log_entry)
    return log_entry


def log_ai_error(provider: str, model: str, payload: Dict[str, Any], error: Any) -> None:
    """V132: 记录 AI 调用失败（tokens=0 + error 字段），供用量面板异常监控与超管提醒。"""
    entry = {
        "provider": provider,
        "model": model,
        "tokens": 0,
        "timestamp": time.time(),
        "task": str(payload.get("task_type", "") or ""),
        "error": str(error)[:200],
    }
    save_ai_log(entry)


# ========== V118: 月度预算与用量监控 ==========
BUDGET_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_budget.json")


def load_budget() -> Dict[str, Any]:
    """读取月度预算（元）；0 = 未设置不限制。"""
    try:
        with open(BUDGET_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return {"monthly": float(data.get("monthly", 0) or 0)}
    except (OSError, ValueError):
        return {"monthly": 0}


def save_budget(monthly: float) -> None:
    try:
        with open(BUDGET_PATH, "w", encoding="utf-8") as f:
            json.dump({"monthly": float(monthly)}, f, ensure_ascii=False)
    except OSError as exc:
        print(f"save_budget failed: {exc}")


def _month_key(ts: float) -> str:
    t = time.localtime(float(ts or 0))
    return f"{t.tm_year:04d}-{t.tm_mon:02d}"


def _read_ai_logs() -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    if not os.path.exists(AI_LOG_PATH):
        return entries
    try:
        with open(AI_LOG_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return entries


def _log_entry_cost(entry: Dict[str, Any]) -> float:
    tokens = entry.get("tokens", 0) or 0
    unit = PROVIDERS.get(str(entry.get("provider", "")), {}).get("cost", 0) or 0
    return float(tokens) * float(unit)


def get_ai_cost_summary(month: Optional[str] = None, recent_limit: int = 0) -> Dict[str, Any]:
    """成本统计：读 ai_logs.jsonl 按服务商/任务汇总调用次数、tokens 与估算成本（元）。

    month 形如 "2026-10"；None 统计全部。recent_limit>0 时附时间倒序明细。
    成本 = tokens × PROVIDERS[provider].cost（免费服务商为 0）。
    """
    summary: Dict[str, Any] = {
        "month": month or "all",
        "total_calls": 0,
        "total_tokens": 0,
        "total_cost": 0.0,
        "total_errors": 0,
        "errors_recent": [],
        "by_provider": {},
        "by_task": {},
        "recent": [],
    }
    entries = _read_ai_logs()
    if month:
        entries = [e for e in entries if _month_key(e.get("timestamp", 0)) == month]
    for entry in entries:
        provider = str(entry.get("provider", "?"))
        task = str(entry.get("task", "?"))
        error = str(entry.get("error") or "")
        if error:
            # V374: 已禁用/未配置 Key 的服务商（如未配置的阿里百炼），历史失败不再计入本月异常
            _cfg = PROVIDERS.get(provider)
            if _cfg is not None and not _provider_usable(_cfg):
                continue
            # V132: 失败调用单独统计（不计入 calls/tokens/cost）
            summary["total_errors"] += 1
            for key, name2 in (("by_provider", provider), ("by_task", task)):
                b2 = summary[key].setdefault(name2, {"calls": 0, "tokens": 0, "cost": 0.0})
                b2["errors"] = b2.get("errors", 0) + 1
            continue
        tokens = entry.get("tokens", 0) or 0
        cost = _log_entry_cost(entry)
        summary["total_calls"] += 1
        summary["total_tokens"] += tokens
        summary["total_cost"] += cost
        for key, name in (("by_provider", provider), ("by_task", task)):
            bucket = summary[key].setdefault(name, {"calls": 0, "tokens": 0, "cost": 0.0})
            bucket["calls"] += 1
            bucket["tokens"] += tokens
            bucket["cost"] += cost
    summary["total_cost"] = round(summary["total_cost"], 6)
    for bucket in summary["by_provider"].values():
        bucket["cost"] = round(bucket["cost"], 6)
    for bucket in summary["by_task"].values():
        bucket["cost"] = round(bucket["cost"], 6)
    if recent_limit > 0 and entries:
        ok_entries = [e for e in entries if not e.get("error")]
        for entry in ok_entries[-recent_limit:][::-1]:
            summary["recent"].append({
                "provider": str(entry.get("provider", "?")),
                "model": str(entry.get("model", "?")),
                "tokens": entry.get("tokens", 0),
                "cost": round(_log_entry_cost(entry), 6),
                "timestamp": entry.get("timestamp", 0),
                "task": str(entry.get("task", "")),
            })
    # V132: 最近 20 条失败明细（时间倒序），供用量面板异常区块与超管提醒
    err_entries = [e for e in entries if e.get("error")]
    if err_entries:
        for entry in err_entries[-20:][::-1]:
            summary["errors_recent"].append({
                "provider": str(entry.get("provider", "?")),
                "model": str(entry.get("model", "?")),
                "task": str(entry.get("task", "")),
                "error": str(entry.get("error", "")),
                "timestamp": entry.get("timestamp", 0),
            })
    return summary


def get_budget_status() -> Dict[str, Any]:
    """本月预算状态：ratio = used/预算 → ok(<80%) / warn(80~100%) / over(≥100%，call_ai 只走免费)。"""
    budget = load_budget().get("monthly", 0)
    month = _month_key(time.time())
    used = get_ai_cost_summary(month=month)["total_cost"]
    ratio = (used / budget) if budget > 0 else 0.0
    status = "ok" if ratio < 0.8 else ("warn" if ratio < 1.0 else "over")
    return {"monthly": budget, "month": month, "used": round(used, 4), "ratio": round(ratio, 4), "status": status}


# ========== V285 + V710s: 服务商健康熔断（公测加强版） ==========
# 某服务商连续失败达到阈值后，短时间内直接跳过。旧逻辑里 agnes 免费档偶发 ReadTimeout 时，
# 每次请求都要先等满 timeout 才降级，叠加多家服务商后单次请求可拖到 60s+（首页食养堂 1 分钟空白）。
# V710s 公测加强：阈值降到 1、429 立即熔断 15s、熔断冷却 60s（原来 180s）——流量暴登时降级更快。
_PROVIDER_HEALTH: Dict[str, Dict[str, float]] = {}
PROVIDER_FAIL_THRESHOLD = 1      # V710s: 连续失败 1 次就熔断（原来 2）
PROVIDER_COOLDOWN_SEC = 60.0    # V710s: 熔断冷却 60 秒（原来 180s，更快恢复）


def _provider_cooling(name: str) -> bool:
    st = _PROVIDER_HEALTH.get(name) or {}
    return float(st.get("until") or 0) > time.time()


def _mark_provider_fail(name: str) -> None:
    st = _PROVIDER_HEALTH.setdefault(name, {"fails": 0, "until": 0})
    st["fails"] = float(st.get("fails") or 0) + 1
    if st["fails"] >= PROVIDER_FAIL_THRESHOLD:
        st["until"] = time.time() + PROVIDER_COOLDOWN_SEC


def _mark_provider_ok(name: str) -> None:
    _PROVIDER_HEALTH.pop(name, None)


# ========== D5-01: 429 / 5xx 指数退避重试 ==========
def _is_rate_limited(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429


# 上游明确限流（429）后的短熔断时长：并发中的其他请求据此改走下一家，不再扎堆重试
# V710s: 15 秒（原来 30s）——限流窗口一般 10-60s，15s 足够避开峰值又不耽误正常恢复
RATE_LIMIT_COOLDOWN_SEC = 15.0


def _cool_down(name: str, seconds: float) -> None:
    st = _PROVIDER_HEALTH.setdefault(name, {"fails": 0, "until": 0})
    st["until"] = max(float(st.get("until") or 0), time.time() + seconds)


def _is_retryable(exc: Exception) -> bool:
    """429 与 5xx 重试；连接层故障也重试。

    读超时不重试：长生成（如 7 天计划 150s）超时多为上游确实慢，重试只会成倍拉长等待。
    V710s: 空 content（agnes reasoning 耗尽 tokens）→ 不重试，直接降级；
           402 Payment Required（siliconflow 没钱）→ 不重试，熔断该 provider。
    """
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429 or code >= 500:
            return True
        return False  # 4xx 客户端错误一律不重试（401/402/403/404 等）
    # Agnes/V139: 返回空内容（reasoning_tokens 耗尽 max_tokens）
    if isinstance(exc, ValueError) and "返回内容为空" in str(exc):
        return False
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError))


# V710s: 402 Payment Required 视为「永久不可用」——立即熔断 300s，不再白费请求
def _is_payment_required(exc: Exception) -> bool:
    return (isinstance(exc, httpx.HTTPStatusError) 
            and exc.response.status_code in (401, 402, 403)
            and "siliconflow" in str(exc).lower())


def _retry_plan(task_type: Optional[str]) -> tuple:
    """V422: 按任务类型返回 (最大重试次数, 退避等待序列, 单次等待上限)。

    内容生成类任务容忍更久（5s → 20s → 60s），交互类任务保持 1s → 2s → 4s。
    """
    if str(task_type or "").strip() in _RETRY_BG_TASKS:
        return AI_RETRY_MAX_BG, AI_RETRY_SCHEDULE_BG, 60.0
    return AI_RETRY_MAX, AI_RETRY_SCHEDULE, 8.0


def _retry_after(exc: Exception, fallback: float, cap: float = 8.0) -> float:
    """优先遵从上游 Retry-After，并限幅到 cap，避免被上游拖死。"""
    if isinstance(exc, httpx.HTTPStatusError):
        raw = exc.response.headers.get("retry-after")
        if raw:
            try:
                return max(0.0, min(float(raw), cap))
            except ValueError:
                pass
    return max(0.0, min(fallback, cap))


async def _call_with_retry(
    name: str,
    cfg: Dict[str, Any],
    model: str,
    messages: List[Dict[str, Any]],
    *,
    queue_timeout: Optional[float] = None,
    task_type: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """D5-01: 单模型调用 + 指数退避重试（交互 2 次 1s/2s；内容生成 3 次 5s/20s/60s）。

    queue_timeout：本请求剩余可排队时长（跨服务商共享一个总预算），避免逐家等待叠加。
    task_type：V422 用于选择退避档位。
    """
    max_retries, schedule, cap = _retry_plan(task_type)
    attempt = 0
    while True:
        try:
            return await _call_provider_chat(name, cfg, model, messages, queue_timeout=queue_timeout, **kwargs)
        except AIServiceBusy:
            raise  # 闸门排队超时属系统级过载，换服务商无意义，直接上抛
        except Exception as exc:
            # V710s: 立即熔断——空内容 Agnes、没钱 siliconflow，别再白费下一个请求
            if isinstance(exc, ValueError) and "返回内容为空" in str(exc):
                _cool_down(name, 90.0)  # agnes reasoning 耗尽 → 熔断 90s
                raise
            if _is_payment_required(exc):
                # V715: 402 Payment Required 只记 fail 不熔断！
                # 原因：用户随时可能充值，让每次请求都有机会探测到已充值
                # 之前 300s 熔断导致充值后还要等 5 分钟才能恢复，体验差
                st = _PROVIDER_HEALTH.setdefault(name, {"fails": 0, "until": 0})
                st["fails"] = float(st.get("fails") or 0) + 1
                raise
            if attempt >= max_retries or not _is_retryable(exc):
                if _is_rate_limited(exc):
                    _cool_down(name, RATE_LIMIT_COOLDOWN_SEC)
                raise
            fallback = schedule[attempt] if attempt < len(schedule) else schedule[-1]
            wait = _retry_after(exc, fallback + random.uniform(0, 0.4), cap)
            print(f"retry {name}/{model} in {wait:.1f}s (attempt {attempt + 1}/{max_retries}): {type(exc).__name__}")
            await asyncio.sleep(wait)
            attempt += 1


def get_provider_health() -> Dict[str, Dict[str, Any]]:
    """调试用：各服务商当前熔断状态。"""
    now = time.time()
    return {
        name: {
            "cooling": float(st.get("until") or 0) > now,
            "fails": int(st.get("fails") or 0),
            "remaining": max(0, int(float(st.get("until") or 0) - now)),
        }
        for name, st in _PROVIDER_HEALTH.items()
    }


async def call_ai(task_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """多模型路由（通用任务入口）。

    task_type: text / image / video（服务商 models 表需配置对应档位）。
    payload（text）: { messages, json_mode?, max_tokens?, temperature?, timeout?, task_type? }
      - V119 场景路由：payload.task_type ∈ PRO_MODEL_TASKS（audit/nutrition_plan）→ 强档模型
        （agnes: text_pro），其余 → 快速档（agnes: text_flash）；同服务商先快后强，失败降级下一家。
    payload（image/video）: { prompt, ...其他生成参数, timeout? }，另可带 task_type 字段供日志用。
    返回 { provider, model, content?, usage?, result? }；全部失败抛 Exception("All providers failed -> ...")。
    """
    errors: List[str] = []
    # V118: 预算熔断——本月成本达到预算时，只允许免费服务商（80% 提醒由 /ai/usage 状态字段提示）
    restrict_free = False
    try:
        _b = load_budget().get("monthly", 0)
        if _b > 0 and get_budget_status()["used"] >= _b:
            restrict_free = True
    except Exception as _be:
        print(f"budget check failed: {_be}")
    # V732: 文本场景路由档位 — FAST_MODEL_TASKS 优先走 fast 模型；PRO_MODEL_TASKS 走强档；其余默认 text
    _tt = str(payload.get("task_type") or "")
    if _tt in PRO_MODEL_TASKS:
        text_model_kind = "text_pro"
    elif _tt in FAST_MODEL_TASKS:
        text_model_kind = "text_fast"
    else:
        text_model_kind = "text"
    # V285: 熔断中的服务商直接跳过（全部熔断时兜底按原顺序尝试，避免整体不可用）
    _order = get_provider_order()
    _active = [(n, c) for n, c in _order if not _provider_cooling(n)]
    # D5-01: 排队预算按「一次请求」计，跨服务商共享，避免每家各等一次把响应拖到分钟级
    _queue_deadline = time.monotonic() + AI_QUEUE_TIMEOUT
    for name, config in (_active or _order):
        # public 服务商（pollinations）无需 Key 也参与路由
        if not config.get("api_key") and not config.get("public"):
            continue
        if restrict_free and float(config.get("cost", 0) or 0) > 0:
            errors.append(f"{name}: 已达月度预算，跳过付费服务商")
            continue
        # V119: 文本任务按场景档位取模型序列（agnes: [flash, pro] / [pro, flash]），图像/视频单模型
        # 注意：agnes models 只有 text_fast/text_pro（无 text 键），文本任务不能再用键存在性判断
        if task_type == "text":
            model_seq = _text_model_sequence(config, text_model_kind)
            if not model_seq:
                continue
        else:
            if task_type not in config.get("models", {}):
                continue
            model_seq = [config["models"][task_type]]
        for model in model_seq:
            try:
                if task_type == "text":
                    data = await _call_with_retry(
                        name, config, model,
                        payload.get("messages") or [],
                        queue_timeout=max(0.5, _queue_deadline - time.monotonic()),
                        json_mode=bool(payload.get("json_mode")),
                        max_tokens=payload.get("max_tokens"),
                        temperature=payload.get("temperature"),
                        timeout=payload.get("timeout", 60.0),
                        task_type=payload.get("task_type"),
                        extra_body=config.get("chat_extra"),
                    )
                    # V139: 空 content 视为该服务商失败（如推理模型思维链耗尽 max_tokens 时
                    # content=""，finish_reason=length），自动降级下一家，而不是把空串当成功返回
                    _content = data["choices"][0]["message"]["content"]
                    if not (_content or "").strip():
                        _finish = data["choices"][0].get("finish_reason")
                        raise ValueError(f"返回内容为空(finish_reason={_finish})")
                    result: Dict[str, Any] = {
                        "provider": name,
                        "model": model,
                        "content": _content,
                        "usage": data.get("usage", {}),
                    }
                else:
                    # image/video 生成任务：端点可按服务商覆盖（agnes: /images/generations、/videos）
                    path = config.get(f"{task_type}_path") or f"/{task_type}/generations"
                    headers = {"Authorization": f"Bearer {config['api_key']}"} if config.get("api_key") else {}
                    async with httpx.AsyncClient(timeout=payload.get("timeout", 120.0)) as client:
                        if "{prompt}" in path:
                            # V119: pollinations 免费图像兜底（GET /prompt/{prompt} → 图片二进制 → base64）
                            from urllib.parse import quote
                            url = config["base_url"].rstrip("/") + path.replace("{prompt}", quote(str(payload.get("prompt") or "")))
                            resp = await client.get(
                                url, headers=headers,
                                params={"width": payload.get("width", 1024), "height": payload.get("height", 1024), "nologo": "true"},
                            )
                            resp.raise_for_status()
                            import base64 as _b64
                            data = {"data": [{"b64_json": _b64.b64encode(resp.content).decode()}]}
                        else:
                            body = {"model": model}
                            body.update({k: v for k, v in payload.items() if k not in ("task_type", "messages")})
                            resp = await client.post(
                                config["base_url"].rstrip("/") + path,
                                headers=headers,
                                json=body,
                            )
                            resp.raise_for_status()
                            data = resp.json()
                    result = {"provider": name, "model": model, "result": data}
                # 日志缺 task_type 时补当前任务类型（image/video 直调不传 task_type 也能正确归类）
                log_payload = dict(payload)
                log_payload.setdefault("task_type", task_type)
                log_ai_call(name, model, log_payload, result)
                _mark_provider_ok(name)
                return result
            except AIServiceBusy:
                raise
            except Exception as e:
                print(f"{name}/{model} failed: {e}")
                errors.append(f"{name}/{model}: {type(e).__name__}: {e}")
                log_ai_error(name, model, payload, e)
                _mark_provider_fail(name)
                continue
    msg = "All providers failed -> " + "；".join(errors)
    # V710s: 前端友好降级——如果至少有一家是 429 限流，给个明确的"稍后恢复"提示
    if any("429" in e or "rate" in e.lower() or "limit" in e.lower() for e in errors):
        msg = "AI 服务商限流中，15 秒后自动恢复（重试即可）-> " + "；".join(errors[:3])
    if task_type == "video":
        msg = "视频暂不可用（" + msg + "）"
    raise Exception(msg)
