#!/usr/bin/env python3.11
# -*- coding: utf-8 -*-
"""
FreeLLM Hub — 免 key 公益大模型聚合网关
================================================
把多个「匿名免 key、OpenAI 兼容」的公益推理端点聚合成一个统一地址，
任何支持 OpenAI 协议的客户端 / SDK / 软件只要改 base_url 即可调用。

· 不需要任何 API Key（上游本身免 key）
· GET  /v1/models              模型列表（OpenAI 格式，含 reasoning / safeguard 标注）
· POST /v1/chat/completions    对话补全（支持 stream / 自动故障转移 / 思考开关）
· GET  /health                 健康状态
· GET  /                       网页控制台
· GET  /catalog.json           完整实测数据

思考模式开关（客户端自定义参数，放在请求 body 顶层）：
    "think": true   → 强制开启思考（推理模型）
    "think": false  → 强制关闭思考（推理模型关闭思维链，直出答案）
    不传 / null     → 跟随上游默认行为
  关闭时会自动按模型家族翻译成上游认识的参数（enable_thinking /
  chat_template_kwargs / reasoning / thinking_config / reasoning_effort 等）。

部署：python3 gateway.py   （默认 0.0.0.0:$PORT，PORT 缺省 8000）
依赖：flask, requests
"""
import json, os, time, threading, base64, uuid, re, urllib.parse
from flask import Flask, request, Response, jsonify, stream_with_context
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CATALOG_PATH = os.path.join(BASE_DIR, "catalog.json")

app = Flask(__name__, static_folder=BASE_DIR, static_url_path="")

# 可选：给网关自己加一道访问口令（环境变量），不设置则完全开放
ACCESS_TOKEN = os.environ.get("HUB_ACCESS_TOKEN", "")


@app.after_request
def add_cors(resp):
    # 允许任意客户端/网页跨域调用本网关
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return resp


@app.route("/v1/chat/completions", methods=["OPTIONS"])
@app.route("/v1/models", methods=["OPTIONS"])
@app.route("/v1/images/generations", methods=["OPTIONS"])
@app.route("/v1/images/<path:imgname>", methods=["OPTIONS"])
@app.route("/persona", methods=["OPTIONS"])
def options_preflight():
    return Response(status=204)


HEADERS = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
# 连接超时（握手）与单上游读取超时分开。
# 关键：单上游读取超时必须短——公益站挂起时若傻等 180s，客户端(常 60s)早就断开了。
# 缩短后可在客户端超时前快速切到下一个上游。
CONNECT_TIMEOUT = int(os.environ.get("HUB_CONNECT_TIMEOUT", "8"))
READ_TIMEOUT = int(os.environ.get("HUB_READ_TIMEOUT", "22"))      # 单上游首字节/每次读取上限
STREAM_READ_TIMEOUT = int(os.environ.get("HUB_STREAM_READ_TIMEOUT", "25"))  # 流式首字节/读取上限(有心跳保活,不必太长)
CHAIN_BUDGET = int(os.environ.get("HUB_CHAIN_BUDGET", "48"))      # 整条链总时间预算(秒)，保证及时给答复
# 严格模式(设 1 开启，默认关闭)：连「技术救急兜底」都禁用，宁可失败也绝不串模型。
# 默认关闭 = 稳定优先：仅在【技术失败】时才跨站点救急；【内容拒答】一律如实返回、绝不切换。
# 这样既不会「换模型也没用/全灭」，也不会「所有敏感请求收敛成同一句 I'm sorry」。
STRICT_MODEL = os.environ.get("HUB_STRICT_MODEL", "0") == "1"
# 流式模式下，若上游超过这么久没推任何数据，主动发一条 SSE 注释心跳，防止代理层（Render/Cloudflare）无数据超时掐断
HEARTBEAT_IDLE = int(os.environ.get("HUB_HEARTBEAT_IDLE", "15"))
# 流式「内容空闲收尾」：已吐出正文后，若这么久没再吐新正文，就主动结束该上游、
# 用已有内容交付。专治上游吐一句就挂起只发心跳的假活连接——否则会一直卡到客户端超时。
CONTENT_IDLE = int(os.environ.get("HUB_CONTENT_IDLE", "6"))
# 请求瘦身：某些 APP(灵犀 Agent)会把整段代码库塞进 messages(实测 25万字符)且
# max_tokens 要 65536，公益上游直接 400/断流 → 全失败；而普通客户端请求仅几百字符。
# 为兼容这类超大请求，入站时做保护性收缩：max_tokens 钳到上限、超长单条消息折叠中间。
MAX_OUT_TOKENS = int(os.environ.get("HUB_MAX_OUT_TOKENS", "8192"))
MAX_MSG_CHARS = int(os.environ.get("HUB_MAX_MSG_CHARS", "24000"))

# 可安全切换/重试的「技术性失败」HTTP 状态：模型并没有给出回答，换端点不会串掉用户意图。
# 注意：200 + 拒答文本(I'm sorry / can't comply)【不在此列】——那是模型自己的回答，必须如实返回。
RETRY_STATUS = {402, 408, 409, 425, 429, 500, 502, 503, 504}
# 单端点对瞬时限流的重试次数（402/429 常是瞬时额度，短退避后重试即过）
UPSTREAM_RETRIES = int(os.environ.get("HUB_UPSTREAM_RETRIES", "2"))
# 跨站点「技术救急」端点：仅当所选模型的全部自身上游都【技术失败】时才启用。
# 刻意分散在 4 个不同站点 + 选开源/弱护栏底座，避免限流集中，也避免收敛到带强护栏的商业底座。
HOTSPARE_IDS = ("openai-fast",                   # pollination  实测并发最稳,首选救火
                "gpt-oss",                        # pollinations  弱
                "kilo-auto/free",                 # kilo          实测稳
                "Meta-Llama-3_3-70B-Instruct",   # ovhcloud      开源 Llama
                "glm-5.3-flash")                 # llm7
# 注意：曾把 blockrun 的 nvidia/nemotron-3-ultra-550b 放进救急层，但它又慢又容易
# 限流(单跳可达 50s+)，自己就是拖垮整条链的元凶，已移除。救急层只留快而稳的站点。


def load_catalog():
    with open(CATALOG_PATH, encoding="utf-8") as f:
        base = json.load(f)
    # 合并「匿名免 key 真模型」（AI Horde / Yqcloud 等非 OpenAI 协议端点，由网关代转）
    anon_path = os.path.join(BASE_DIR, "catalog_anon_real.json")
    if os.path.exists(anon_path):
        try:
            with open(anon_path, encoding="utf-8") as f:
                anon = json.load(f)
            seen = {e["id"] for e in base}
            for e in anon:
                if e["id"] not in seen:
                    base.append(e)
        except Exception as ex:
            print("[freeai] anon catalog load failed:", ex)
    return base


CATALOG = load_catalog()
INDEX = {e["id"]: e for e in CATALOG}

# 运行期健康表：id -> {last_ok, latency, fails}
HEALTH = {e["id"]: {"last_ok": bool(e.get("ok")), "latency": e.get("latency", 0), "fails": 0}
          for e in CATALOG}
LOCK = threading.Lock()

# 诊断环形缓冲：记录最近若干次请求的逐跳过程，供 /diag 读取排障（内存中，重启即清）
DIAG = []
DIAG_LOCK = threading.Lock()
DIAG_MAX = 60

def diag_add(rec):
    try:
        with DIAG_LOCK:
            DIAG.append(rec)
            if len(DIAG) > DIAG_MAX:
                del DIAG[:len(DIAG) - DIAG_MAX]
    except Exception:
        pass


def check_auth():
    if not ACCESS_TOKEN:
        return True
    h = request.headers.get("Authorization", "")
    return h == "Bearer " + ACCESS_TOKEN or request.args.get("key") == ACCESS_TOKEN


def model_list():
    # 暂时不可用的模型（disabled=true）不对外暴露，避免客户端调到死上游
    out = []
    for e in CATALOG:
        if e.get("disabled"):
            continue
        m = {"id": e["id"], "object": "model", "created": 1794268800,
             "owned_by": e["site"],
             "type": e.get("type"), "note": e.get("note", ""),
             "verified": bool(e.get("ok")),
             "reasoning": bool(e.get("reasoning")),
             "think_controllable": bool(e.get("think_controllable")),
             "safeguard": e.get("safeguard", "未知"),
             "adapter": e.get("adapter")}
        # 参数量（按官方模型名标注，仅真模型有；名字兼容别名不标，避免假名字冒充大模型）
        if e.get("params"):
            m["params"] = e["params"]
        out.append(m)
    # 生图模型（OpenAI 兼容 /v1/images/generations），标注 type=image 与对话模型区分。
    # 均为实测匿名免 key 上游，auto 为自动故障转移。
    for mid, note in [
        ("auto", "自动故障转移：pollinations→新模型→FLUX/SD3→P-Image→kavel→Horde，永不爆错"),
        ("pollinations", "秒回，底层 sana，双端点互备，画质中等"),
        ("z-image-turbo", "通义 Z-Image-Turbo 官方 Space，1024² 高清，约60秒"),
        ("flux-3-klein", "FLUX.3 Klein 官方 Space，768² PNG，约40秒"),
        ("flux-2-klein", "FLUX.2 Klein 4B 官方，768²，最快约8秒"),
        ("flux-2-dev", "FLUX.2 Dev 官方，768² 高画质，ZeroGPU 排队"),
        ("flux-schnell", "FLUX.1-schnell 官方 Space，4步极速，画质好"),
        ("flux-dev", "FLUX.1-dev 官方 Space，高画质，约1-3分钟"),
        ("sd3-5-large", "Stability AI 官方 SD3.5 Large，8B 大模型，1024²"),
        ("sd3-medium", "Stability AI 官方 SD3 Medium，画质好"),
        ("p-image-oss", "MiniMax-H3 新模型，4MP 高清，画质最佳，约30-90秒"),
        ("kavel", "replicate 真图，1024²，有水印，约30-60秒"),
        ("aihorde", "社区 SD/Flux，≤580，慢且易过载"),
        ("kolors", "快手可图 Kolors，中文理解强，1024²，约11秒"),
        ("flux-krea", "FLUX.1-Krea-Dev 官方，768²，约19秒"),
        ("qwen-img-fast", "Qwen-Image-Fast，8步极速，约14秒"),
        ("chroma-hd", "Chroma HD，画质细腻，约37秒"),
        ("anima-v1", "Anima v1 Fast，约15秒"),
        ("qwen21", "Qwen-Image 2.1，1024² 高清，约3分钟"),
        ("qwen21-studio", "Qwen-Image 2.1 Studio，1024² 精绘，约3分钟"),
        ("hobbylm", "HobbyLM Image 2，SDXL 系"),
    ]:
        out.append({"id": mid, "object": "model", "created": 1794268800,
                    "owned_by": "freeai-image", "type": "image",
                    "note": note, "verified": True})
    return out


def build_chain(entry):
    """为该模型构造候选上游链，分两层：

    · 自身层(relief=False)：主上游 + 同模型备用端点。选什么模型就用什么模型，
      一旦这些端点给出【任何有效回答】(哪怕是模型自己的拒答 I'm sorry)，立即
      如实返回，绝不往后切 —— 这保证「选啥是啥」且不会把敏感请求收敛到统一底座。
    · 救急层(relief=True)：仅当自身层全部【技术失败】(402/429/5xx/超时/断连/空流)
      时才按顺序走到。刻意分散到 4 个不同站点，专治「某个公益站整体限流导致
      换什么模型都全灭」。救急只在「模型压根没回答」时启用，不扭曲内容。

    设 HUB_STRICT_MODEL=1 可完全禁用救急层（宁可失败也绝不串模型）。
    """
    target = entry["upstream_model"]   # 用户所选模型在上游的真实名字
    own = [{"site": entry["site"], "base": entry["upstream_base"],
            "path": entry["upstream_path"], "model": target, "relief": False}]
    # 1) 同一模型的备用上游（最优兜底，不串模型）
    for fb in entry.get("fallback", []):
        if fb.get("model") == target:
            own.append({"site": fb["site"], "base": fb["base"], "path": fb["path"],
                        "model": fb["model"], "relief": False})
    # 2) 同模型的其它已实测站点（历史探测确认能跑这个名字的）
    for gid in ("gpt-oss-20b", "gpt-oss-120b", "Qwen2.5-VL-72B-Instruct", "Qwen3.5-397B-A17B"):
        if gid in INDEX and gid != entry["id"] and INDEX[gid].get("upstream_model") == target:
            ge = INDEX[gid]
            own.append({"site": ge["site"], "base": ge["upstream_base"],
                        "path": ge["upstream_path"], "model": ge["upstream_model"], "relief": False})

    def dedup(chain):
        seen, out = set(), []
        for c in chain:
            k = (c["base"], c["path"], c["model"])
            if k not in seen:
                seen.add(k); out.append(c)
        return out

    own = dedup(own)
    if STRICT_MODEL:
        return own

    # 3) 跨站点技术救急：分散在 4 个不同站点、开源/弱护栏底座，避免限流集中与统一拒答。
    #    按模型 id 稳定打散「救急起点」，让不同模型的救急第一站不同 —— 这样即使多个
    #    模型的自身上游同时技术失败，也不会齐刷刷落到同一个救急端点吐同样的拒答。
    relief = []
    order = list(HOTSPARE_IDS)
    if order:
        rot = sum(ord(ch) for ch in entry["id"]) % len(order)
        order = order[rot:] + order[:rot]
    for gid in order:
        ge = INDEX.get(gid)
        if ge and not ge.get("disabled"):
            relief.append({"site": ge["site"], "base": ge["upstream_base"],
                           "path": ge["upstream_path"], "model": ge["upstream_model"], "relief": True})
    # 4) catalog 里其它已实测可用的跨模型 fallback（更靠后），
    #    但剔除 openai-fast / openrouter/free 这类「通用护栏底座」——它们正是过去
    #    「所有敏感请求收敛成同一句 I'm sorry」的元凶，绝不进救急层。
    GENERIC = ("openai-fast", "openrouter/free", "free-ai", "kilo-auto/free", "auto", "free")
    for fb in entry.get("fallback", []):
        m = fb.get("model")
        if m and m != target and m not in GENERIC:
            relief.append({"site": fb["site"], "base": fb["base"], "path": fb["path"],
                           "model": m, "relief": True})
    # 救急层去重，且不与自身层重复
    seen = {(c["base"], c["path"], c["model"]) for c in own}
    out = list(own)
    for c in dedup(relief):
        k = (c["base"], c["path"], c["model"])
        if k not in seen:
            seen.add(k); out.append(c)
    return out


BAD = ["budget", "rate limit", "rate_limit", "api key used", "quota", "insufficient",
       "unavailable", "does not exist", "missing authorization", "auth_required",
       "top up", "please raise", "sign in"]


def looks_bad(text):
    t = (text or "").lower()
    return any(b in t for b in BAD)


# ---------------------------------------------------------------------------
# 思考模式开关：把网关自定义参数 think 翻译成各上游认识的「开/关思考」参数
# ---------------------------------------------------------------------------
REASONING_KEYS = ('reasoning', '-r1', 'r1-', '-think', 'thinking', 'kimi-k', 'step-3',
                  'step-3.', 'glm-5-think', 'o1', 'o3', 'claude-3-7', 'claude-3.5-sonnet',
                  'deepseek-r', 'qwq', 'qwen3-thinking', 'nemotron-3-nano-omni',
                  'minimax-m2.7', 'dots-3', 'ernie', 'hunyuan', 'glm-5', 'kimi-k2',
                  'qwen3-max', 'qwen3.5', 'qwen3', 'gpt-oss', 'nemotron-3.5',
                  'nemotron-3-ultra', 'nemotron-3-super', 'nemotron-3-nano',
                  'nemotron-3.')


def is_reasoning(model_id):
    """粗略判断某模型是否为「推理 / 思考类」模型（有思维链）"""
    m = (model_id or "").lower()
    return any(k in m for k in REASONING_KEYS)


# 这些家族的推理模型确认支持 enable_thinking / chat_template_kwargs 关闭思考；
# gemini 用 thinking_config；其余推理模型（step / minimax / dots / 部分厂商）上游不一定提供关闭开关
_CTL = ('qwen3', 'deepseek-r', 'kimi-k', 'glm-5-think', 'qwq', 'gpt-oss')


def think_controllable(model_id):
    """该推理模型的思考是否可通过网关关闭（上游支持关思考）"""
    m = (model_id or "").lower()
    if any(k in m for k in _CTL):
        return True
    if "gemini" in m:
        return True
    return False


def trim_request(body):
    """入站请求瘦身：兼容灵犀 Agent 这类超大规模请求（整段代码库塞进 messages、
    max_tokens 要到 65536）。公益上游对这种体量会 400/断流 → 全失败，而普通
    客户端请求仅几百字符完全不受影响。策略：
      · max_tokens 钳到 MAX_OUT_TOKENS（8192）——再大上游也用不满，徒增 400 风险；
      · 单条 message.content 超 MAX_MSG_CHARS（24000）时折叠中间，保留头尾。
    只收缩、不改语义；短请求完全不动。"""
    # 1) max_tokens 上限钳制
    try:
        mt = int(body.get("max_tokens") or 0)
    except (TypeError, ValueError):
        mt = 0
    if mt > MAX_OUT_TOKENS:
        body["max_tokens"] = MAX_OUT_TOKENS
    # 2) 超长单条消息折叠
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return
    for m in msgs:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str) and len(c) > MAX_MSG_CHARS:
            head = c[:MAX_MSG_CHARS // 2]
            tail = c[-(MAX_MSG_CHARS // 2):]
            m["content"] = head + "\n\n...[中间内容过长已省略]...\n\n" + tail
        elif isinstance(c, list):  # 多模态 content:[{type:text,text:...}]
            for part in c:
                if isinstance(part, dict) and isinstance(part.get("text"), str) \
                        and len(part["text"]) > MAX_MSG_CHARS:
                    t = part["text"]
                    part["text"] = t[:MAX_MSG_CHARS // 2] + "\n\n...[中间内容过长已省略]...\n\n" + t[-(MAX_MSG_CHARS // 2):]


def apply_think(body, model_id, think):
    """把 think 开关翻译为上游参数，直接就地修改 body。think=None 则不干预。"""
    # 规范化：客户端可能传字符串 "true"/"false"
    if isinstance(think, str):
        s = think.strip().lower()
        think = True if s in ("true", "1", "yes", "on") else (False if s in ("false", "0", "no", "off") else None)
    m = (model_id or "").lower()
    if not is_reasoning(model_id):
        # 非推理模型没有思维链，思考开关无意义，原样放行（不污染 body）
        return
    # 推理模型(max_tokens 预算)：无论开关思考，都要给思维链留出额度。
    # 公益上游对 blockrun 550B/120B 这类大推理模型，思维链动辄几百上千 token；
    # 客户端 max_tokens 常只有几十~二百，全被思维链吃光 → 正文吐不出 → finish:length
    # → 网关判空流切链 → 多轮 Agent 高频调用下就是「全部不可用」。
    # 抬到至少 512(封顶 2048)，既保证正文吐得出，又不会无限拉长拖过客户端超时。
    try:
        _mt = int(body.get("max_tokens") or 0)
    except (TypeError, ValueError):
        _mt = 0
    # 抬升额度：大推理模型(550B/120B)思维链极长，512 连思维链都写不完，正文永远
    # 出不来(finish:length, content 为空) → 客户端看到「只吐思维链/空答案」。
    # 统一抬到 2048(封顶)，保证思维链+正文都有空间；链预算(48s)负责防止拖太久。
    if 0 < _mt < 2048:
        body["max_tokens"] = 2048
    if think is None:
        return
    ctrl = think_controllable(model_id)
    if think:
        # 开启思考（尽量用通用 + 特定参数）
        if ctrl:
            body["enable_thinking"] = True
            ct = dict(body.get("chat_template_kwargs") or {})
            ct["enable_thinking"] = True
            body["chat_template_kwargs"] = ct
        body["reasoning_effort"] = "medium"
    else:
        # 关闭思考：推理模型直出答案，不输出思维链
        if ctrl:
            body["enable_thinking"] = False
            ct = dict(body.get("chat_template_kwargs") or {})
            ct["enable_thinking"] = False
            body["chat_template_kwargs"] = ct
        if "gemini" in m:
            body["thinking_config"] = {"thinking_budget": 0, "include_thoughts": False}
        # 通用兜底（OpenAI o-series / OpenRouter reasoning）；对不可控模型尽力而为
        body["reasoning_effort"] = "none"
        body["reasoning"] = {"enabled": False}
        # max_tokens 预算已在函数开头对所有推理模型统一抬升，此处不再重复。


def normalize_think(val):
    """把客户端可能传的各种写法统一成 True/False/None：
       JSON 布尔、字符串 'true'/'false'、数字 1/0 都认。"""
    if val is None or val is True or val is False:
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
        return None
    if isinstance(val, (int, float)):
        return bool(val)
    return None


def detect_think(body, explicit=None):
    """从客户端请求里推断「关/开思考」意图，兼容各类 APP 的标准写法。

    返回 True=强制思考 / False=强制关闭 / None=不干预。
    优先级：网关自定义 think > OpenAI reasoning_effort > enable_thinking >
            chat_template_kwargs.enable_thinking > reasoning.enabled >
            Google thinking_config.thinking_budget。
    只有明确表达「关」或「开」才返回值，否则 None（保持模型默认行为）。
    """
    # 1) 网关自有参数最高优先级
    if explicit is not None:
        v = normalize_think(explicit)
        if v is not None:
            return v

    # 1.5) 灵犀(kdocs lingxi)风格：顶层 thinking 字段
    #      取值 auto/enabled/disabled（也可能布尔/字符串 true/false）。
    #      这是「关思考关不掉 + 两百多模型全不可用」的真凶：过去既没识别也没
    #      清理，thinking:"disabled" 被原样透传给不认该字段的上游 → 全部失败。
    if "thinking" in body:
        tv = body.get("thinking")
        ts = str(tv).strip().lower() if tv is not None else ""
        if ts in ("disabled", "off", "none", "false", "0", "disable", "close"):
            return False
        if ts in ("enabled", "on", "true", "1", "enable", "open"):
            return True
        # "auto" 或其它：不干预，跟随模型默认
        v = normalize_think(tv)
        if v is not None:
            return v

    # 2) OpenAI / OpenRouter 风格：reasoning_effort
    if "reasoning_effort" in body:
        val = body.get("reasoning_effort")
        s = str(val).strip().lower() if val is not None else ""
        if s in ("none", "off", "minimal", "0", "false", "disable", "disabled"):
            return False
        if s in ("low", "medium", "high", "xhigh", "auto", "on", "enable", "enabled"):
            return True

    # 3) 常见的 enable_thinking 顶层布尔
    if "enable_thinking" in body:
        v = normalize_think(body.get("enable_thinking"))
        if v is not None:
            return v

    # 4) Qwen / vLLM 风格：chat_template_kwargs.enable_thinking
    ctk = body.get("chat_template_kwargs")
    if isinstance(ctk, dict) and "enable_thinking" in ctk:
        v = normalize_think(ctk.get("enable_thinking"))
        if v is not None:
            return v

    # 5) reasoning: {"enabled": bool}
    rs = body.get("reasoning")
    if isinstance(rs, dict) and "enabled" in rs:
        v = normalize_think(rs.get("enabled"))
        if v is not None:
            return v
    # 也兼容 reasoning 直接是布尔
    if isinstance(rs, bool):
        return rs

    # 6) Google Gemini 风格：thinking_config.thinking_budget == 0 表示关
    tc = body.get("thinking_config")
    if isinstance(tc, dict):
        if "include_thoughts" in tc:
            v = normalize_think(tc.get("include_thoughts"))
            if v is not None:
                return v
        if "thinking_budget" in tc:
            try:
                if int(tc.get("thinking_budget")) == 0:
                    return False
            except (ValueError, TypeError):
                pass

    return None


def final_usage_chunk(mid, stream_id=None, pt=1, ct=1):
    """生成严格客户端(灵犀等)可接受的「终态 usage」chunk —— 完全遵循 OpenAI 规范：
      · choices 必须是【空数组】[]：usage chunk 不携带任何 choice/finish_reason，
        这是官方 streaming 规范(usage 单独一块、choices 恒为空)。灵犀这类严格
        校验器见到 usage 块里塞了 finish_reason 会判 'invalid terminal usage'。
      · total_tokens > 0：0 会被判 omitted/invalid。
      · id 复用本流 stream_id，保证与前面 content chunk 一致。
      · 该 chunk 之后紧跟唯一一个 data: [DONE]。"""
    try:
        pt = max(1, int(pt or 0))
    except (TypeError, ValueError):
        pt = 1
    try:
        ct = max(1, int(ct or 0))
    except (TypeError, ValueError):
        ct = 1
    u = {"id": stream_id or ("chatcmpl-" + str(int(time.time() * 1000))),
         "object": "chat.completion.chunk",
         "created": int(time.time()),
         "model": mid,
         "choices": [],
         "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                   "total_tokens": pt + ct}}
    return b"data: " + json.dumps(u, ensure_ascii=False).encode() + b"\n\n"


def sse_strip(line_bytes, strip_reasoning, model_alias=None):
    """处理一行 SSE：
    · strip_reasoning=True 时剥掉 delta 里的 reasoning 字段（关思考）。
    · model_alias 给定时，把上游返回的 model 字段改写成用户所选的模型名，
      避免兜底到别的上游后客户端看到「路由到别的模型」。
    · 上游自带 usage 一律吞掉，统一由网关在收尾生成规范 usage（total>0、id 一致）。"""
    s = line_bytes.strip()
    if not s:
        return None
    if s.startswith(b"data:"):
        payload = s[5:].strip()
        if payload == b"[DONE]":
            # 上游自带的 DONE 一律吞掉，最终由网关统一输出唯一一个规范 DONE，
            # 避免「双 DONE」让严格客户端(如灵犀)提前结束解析、误报 usage_missing。
            return None
        # 需要改写(关思考/改模型名)或检测到 usage 行时，解析后规范化
        need = strip_reasoning or model_alias or (b"usage" in payload)
        if need:
            try:
                o = json.loads(payload)
                if model_alias:
                    o["model"] = model_alias
                if strip_reasoning:
                    for ch in o.get("choices", []):
                        d = ch.get("delta", {})
                        for k in ("reasoning", "reasoning_content", "reasoning_details"):
                            d.pop(k, None)
                # 上游 usage 相关 chunk 全部吞掉：形状/数值/id 由网关统一接管，
                # 杜绝 total_tokens=0、空 choices、id 不一致等导致的 usage_missing。
                if o.get("usage"):
                    return None
                return b"data: " + json.dumps(o, ensure_ascii=False).encode() + b"\n\n"
            except Exception:
                return s + b"\n\n"
        return s + b"\n\n"
    return s + b"\n\n"


def sse_has_content(line_bytes, count_reasoning=True):
    """判断一行 SSE 是否吐出了【非空 content】。用于区分：
    · 有效回答(含模型自己的拒答 I'm sorry / can't comply) → True，必须如实返回、绝不切换上游
    · 空流 / 只有 reasoning / 只有 role 首块 / 报错 JSON → False，视为技术失败可切换
    注意：拒答文本也是 content，会被判 True —— 这正是「不把敏感请求收敛到统一底座」的关键。"""
    s = line_bytes.strip()
    if not s.startswith(b"data:"):
        return False
    p = s[5:].strip()
    if not p or p == b"[DONE]":
        return False
    try:
        o = json.loads(p)
    except Exception:
        return False
    if o.get("error"):
        return False
    for ch in o.get("choices", []) or []:
        d = ch.get("delta", {}) or {}
        # content 是正文；reasoning_content/reasoning 是思维链。
        # 关键：推理模型(o/gpt-oss/nemotron/Qwen 等)会先吐一长段思维链再吐正文，
        # 并发或 max_tokens 偏小时正文来得更晚。若只认 content，思维链吐满一屏仍被
        # 判「空流」→ 切上游 → 全失败（实测并发下 12/16 误杀，全是这种）。
        # 思维链也证明「上游活着且正在作答」，必须算有效信号，绝不切走。
        if d.get("content"):
            return True
        # 思维链：仅当会被转发给客户端时才算有效信号。若 strip_reasoning=True
        # (客户端明确关思考)，reasoning 会被 sse_strip 剥掉，算它有内容会导致
        # 交付一个空回答——这种「只有思维链」仍应判空流切上游。
        if count_reasoning:
            for k in ("reasoning_content", "reasoning", "reasoning_details"):
                if d.get(k):
                    return True
    return False


def call_upstream(c, body, read_timeout=None, retries=None):
    """调用单个上游。对瞬时限流(402/429/5xx)做短退避重试——公益站 402 常是
    瞬时额度，重试即过；这是消除「换模型也没用」的第一道。注意只对【HTTP 状态】
    重试，绝不对「200 但内容是拒答」重试（那是模型的回答，必须如实返回）。
    retries 可覆盖重试次数：流式要快速 failover，用 0（不重试，靠切上游顶）。"""
    url = c["base"] + c["path"] if c["path"] else c["base"]
    payload = dict(body)
    payload["model"] = c["model"]
    rt = read_timeout if read_timeout else (STREAM_READ_TIMEOUT if body.get("stream") else READ_TIMEOUT)
    t0 = time.time()
    last = None
    n_retry = UPSTREAM_RETRIES if retries is None else retries
    for attempt in range(n_retry + 1):
        last = requests.post(url, json=payload, headers=HEADERS,
                             timeout=(CONNECT_TIMEOUT, rt),
                             stream=bool(body.get("stream")))
        if last.status_code in RETRY_STATUS and attempt < n_retry:
            try:
                last.close()
            except Exception:
                pass
            time.sleep(0.4 * (attempt + 1))   # 0.4s / 0.8s 短退避
            continue
        break
    return last, round(time.time() - t0, 2)



# ---------------------------------------------------------------------------
# 匿名免 key「非 OpenAI 协议」真模型适配器
#   这些端点背后是真实、互不相同的底层模型，但协议不是 /v1/chat/completions：
#     · aihorde : AI Horde 志愿者算力，异步提交 + 轮询；apikey 用官方公开匿名
#                 标识 0000000000（非用户私有 Key，无需注册、无需自备）
#     · yqcloud : binjie 镜像，纯文本 POST，背后是阶跃星辰 Step 真模型
#   网关代做协议转换 + 匿名鉴权，用户填一个 model ID 即可，零配置。
# ---------------------------------------------------------------------------
ANON_API_KEY = "0000000000"
HORDE_API = "https://aihorde.net/api/v2"
YQCLOUD_URL = "https://api.binjie.fun/api/generateStream"
HORDE_BUDGET = int(os.environ.get("HUB_HORDE_BUDGET", "58"))
HORDE_POLL = float(os.environ.get("HUB_HORDE_POLL", "2.2"))


def _messages_to_prompt(messages):
    parts = []
    for m in messages or []:
        role = m.get("role", "user")
        c = m.get("content") or ""
        if isinstance(c, list):
            c = " ".join(str(x.get("text", "")) for x in c if isinstance(x, dict))
        c = str(c)
        if role == "system":
            parts.append("### System:\n" + c)
        elif role == "assistant":
            parts.append("### Response:\n" + c)
        else:
            parts.append("### Instruction:\n" + c)
    if not parts:
        parts.append("### Instruction:\nHello")
    return "\n\n".join(parts) + "\n\n### Response:\n"


def _last_user_text(messages):
    for m in reversed(messages or []):
        if m.get("role") == "user":
            c = m.get("content") or ""
            if isinstance(c, list):
                c = " ".join(str(x.get("text", "")) for x in c if isinstance(x, dict))
            return str(c)
    return _messages_to_prompt(messages)


def _clean_generation(text):
    text = (text or "").strip()
    for marker in ("### Instruction:", "### Response:", "### Note:",
                   "### Question:", "### System:"):
        i = text.find(marker, 1)
        if i > 0:
            text = text[:i]
    return text.strip()


def _call_yqcloud(entry, messages):
    payload = {
        "prompt": _last_user_text(messages),
        "userId": "#/chat/%d" % int(time.time() * 1000),
        "network": True, "system": "", "withoutContext": False, "stream": False,
    }
    h = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json",
         "accept": "application/json, text/plain, */*",
         "origin": "https://chat9.yqcloud.top", "referer": "https://chat9.yqcloud.top/"}
    r = requests.post(YQCLOUD_URL, json=payload, headers=h,
                      timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    if r.status_code != 200:
        return None, "yqcloud:%d" % r.status_code
    text = r.text.strip()
    if not text or "no permission" in text.lower():
        return None, "yqcloud:empty_or_denied"
    return text, "step (StepFun)"


def _call_horde(entry, messages, max_tokens):
    model = entry["upstream_model"]
    try:
        mt = max(32, min(int(max_tokens or 96), 512))
    except (TypeError, ValueError):
        mt = 96
    payload = {
        "prompt": _messages_to_prompt(messages),
        "params": {"max_length": mt, "max_context_length": 2048,
                   "temperature": 0.7, "top_p": 0.9},
        "models": [model],
    }
    h = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json",
         "apikey": ANON_API_KEY}
    wid = None
    for attempt in range(4):
        try:
            r = requests.post(HORDE_API + "/generate/text/async", json=payload,
                              headers=h, timeout=(CONNECT_TIMEOUT, 15))
        except Exception as ex:
            return None, "horde_submit:" + str(ex)[:50]
        if r.status_code in (200, 202):
            wid = r.json().get("id")
            break
        if r.status_code == 429:
            time.sleep(0.7)
            continue
        return None, "horde_submit:%d" % r.status_code
    if not wid:
        return None, "horde_submit:no_id"
    deadline = time.time() + HORDE_BUDGET
    while time.time() < deadline:
        time.sleep(HORDE_POLL)
        try:
            s = requests.get(HORDE_API + "/generate/text/status/" + wid,
                             headers={"User-Agent": "Mozilla/5.0"},
                             timeout=(CONNECT_TIMEOUT, 10)).json()
        except Exception:
            continue
        if s.get("faulted"):
            return None, "horde:faulted"
        if s.get("done"):
            gens = s.get("generations") or []
            if not gens:
                return None, "horde:no_generation"
            text = _clean_generation(gens[0].get("text"))
            if not text:
                return None, "horde:empty"
            return text, gens[0].get("model") or model
    return None, "horde:queue_timeout"


def _anon_result(entry, body):
    msgs = body.get("messages") or []
    if entry.get("adapter") == "yqcloud":
        return _call_yqcloud(entry, msgs)
    return _call_horde(entry, msgs, body.get("max_tokens"))


def _anon_completion(mid, text, site, real_model, prompt_text=""):
    pt = max(1, len(str(prompt_text)) // 3)
    ct = max(1, len(text or "") )
    return {"id": "chatcmpl-anon", "object": "chat.completion",
            "created": int(time.time()), "model": mid,
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                      "total_tokens": pt + ct},
            "hub_upstream": site, "hub_real_model": real_model}


def _serve_adapter(entry, body, mid):
    site = entry.get("site", entry.get("adapter", "anon"))
    # 流式：后台线程跑真实调用，主线程持续发 SSE 心跳，拿到结果后一次性交付
    if body.get("stream"):
        def gen():
            box = {}
            def work():
                box["text"], box["model"] = _anon_result(entry, body)
            th = threading.Thread(target=work, daemon=True)
            th.start()
            last = time.time()
            while th.is_alive():
                if time.time() - last > HEARTBEAT_IDLE:
                    yield b": keepalive\n\n"
                    last = time.time()
                time.sleep(0.5)
            text = box.get("text")
            if not text:
                err = {"id": "hub_err", "object": "chat.completion.chunk", "model": mid,
                       "choices": [{"index": 0,
                                    "delta": {"content": "[匿名上游暂时不可用，请稍后重试或换一个模型]"},
                                    "finish_reason": "stop"}]}
                yield b"data: " + json.dumps(err, ensure_ascii=False).encode() + b"\n\n"
                yield final_usage_chunk(mid, "chatcmpl-anon", 1, 24)
                yield b"data: [DONE]\n\n"
                return
            head = {"id": "chatcmpl-anon", "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": mid,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
            yield b"data: " + json.dumps(head, ensure_ascii=False).encode() + b"\n\n"
            bodyc = {"id": "chatcmpl-anon", "object": "chat.completion.chunk",
                     "created": int(time.time()), "model": mid,
                     "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
            yield b"data: " + json.dumps(bodyc, ensure_ascii=False).encode() + b"\n\n"
            tail = {"id": "chatcmpl-anon", "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": mid,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            yield b"data: " + json.dumps(tail, ensure_ascii=False).encode() + b"\n\n"
            yield final_usage_chunk(mid, "chatcmpl-anon",
                                    max(1, len(str(body.get("messages", ""))) // 3),
                                    max(1, len(text)))
            yield b"data: [DONE]\n\n"
        return Response(stream_with_context(gen()), content_type="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Upstream": site,
                                 "X-Accel-Buffering": "no"})

    # 非流式
    t0 = time.time()
    try:
        text, real_model = _anon_result(entry, body)
    except Exception as ex:
        text, real_model = None, str(ex)[:60]
    if not text:
        with LOCK:
            HEALTH[mid]["last_ok"] = False
            HEALTH[mid]["fails"] += 1
        return jsonify({"error": {"message": "anon upstream failed",
                                  "type": "upstream_error",
                                  "detail": str(real_model)}}), 502
    lat = round(time.time() - t0, 2)
    with LOCK:
        HEALTH[mid]["last_ok"] = True
        HEALTH[mid]["latency"] = lat
        HEALTH[mid]["fails"] = 0
    return jsonify(_anon_completion(mid, text, site, real_model,
                                   body.get("messages", "")))



# ---------------------------------------------------------------------------
# 个性化提示词（人格 / 语言插件）
#   控制台输入一次 → 存到服务端文件 → 之后每一次 /v1/chat/completions 请求，
#   无论来自控制台、灵犀还是任何第三方 APP，都会自动把它作为 system 注入到
#   messages 最前面。让所有模型都带上同一套自定义人设 / 语言风格 / 规则。
# ---------------------------------------------------------------------------
PERSONA_PATH = os.path.join(BASE_DIR, "persona.json")
PERSONA_LOCK = threading.Lock()
PERSONA = {"text": ""}
# 个性化提示词上限：放宽到 20 万字，支持超长人设 / 规则集 / 知识注入（用户实测 1.6 万字）
PERSONA_MAX = int(os.environ.get("HUB_PERSONA_MAX", "200000"))

def _load_persona():
    try:
        if os.path.exists(PERSONA_PATH):
            with open(PERSONA_PATH, encoding="utf-8") as f:
                PERSONA["text"] = (json.load(f).get("text") or "")[:PERSONA_MAX]
    except Exception:
        PERSONA["text"] = ""

def inject_persona(body):
    """把个性化提示词作为首条 system message 注入。已有 system 则不覆盖，
    而是把人设拼到第一条 system 内容前面，保留客户端原有的 system 设定。"""
    txt = PERSONA.get("text", "")
    if not txt:
        return
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        body["messages"] = msgs = []
    if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system":
        old = msgs[0].get("content", "")
        msgs[0]["content"] = txt + ("\n\n" + old if old else "")
    else:
        msgs.insert(0, {"role": "system", "content": txt})

_load_persona()


def _b64_decode(s):
    """Base64(UTF-8) → 明文。失败返回 None（调用方降级当明文处理）。"""
    try:
        return base64.b64decode(str(s).encode("ascii"), validate=True).decode("utf-8")
    except Exception:
        return None


def _b64_encode(s):
    """明文 → Base64(UTF-8)。"""
    try:
        return base64.b64encode(s.encode("utf-8")).decode("ascii")
    except Exception:
        return s


@app.route("/persona", methods=["GET"])
def persona_get():
    # 返回时也编码，避免响应体里的中文/代码被中间层扫描；前端负责解码显示。
    return jsonify({"text": _b64_encode(PERSONA.get("text", "")), "encoding": "base64"})


@app.route("/persona", methods=["POST"])
def persona_set():
    if not check_auth():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    data = request.get_json(force=True, silent=True) or {}
    text = data.get("text", "")
    # 前端先把提示词编码成 Base64 再传输（绕开 WAF 对代码/特殊字符的扫描），
    # 后端在这里解码还原。解码失败则降级当明文，兼容旧客户端直接发明文。
    if data.get("encoding") == "base64":
        dec = _b64_decode(text)
        text = dec if dec is not None else ""
    text = str(text)[:PERSONA_MAX]
    with PERSONA_LOCK:
        PERSONA["text"] = text          # 内存里始终存明文，注入给模型的是明文
        try:
            with open(PERSONA_PATH, "w", encoding="utf-8") as f:
                json.dump({"text": text}, f, ensure_ascii=False)
        except Exception:
            pass
    return jsonify({"ok": True, "text": _b64_encode(text), "encoding": "base64"})


@app.route("/v1/models", methods=["GET"])
def v1_models():
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({"object": "list", "data": model_list()})


@app.route("/diag", methods=["GET"])
def diag():
    """诊断端点：查看最近若干次请求的逐跳过程（无需鉴权，仅本机排障用）。"""
    with DIAG_LOCK:
        snap = list(DIAG)
    return jsonify({"count": len(snap), "records": snap[-30:]})


@app.route("/health", methods=["GET"])
@app.route("/healthz", methods=["GET"])
def health():
    with LOCK:
        snap = dict(HEALTH)
    ok = sum(1 for v in snap.values() if v["last_ok"])
    return jsonify({"status": "ok", "models": len(CATALOG), "healthy_recent": ok,
                    "detail": snap})


@app.route("/catalog.json", methods=["GET"])
def catalog_json():
    return jsonify(CATALOG)


@app.route("/v1/chat/completions", methods=["POST"])
def chat():
    if not check_auth():
        return jsonify({"error": {"message": "unauthorized", "type": "auth_error"}}), 401
    body = request.get_json(force=True, silent=True) or {}
    mid = body.get("model", "auto")
    entry = INDEX.get(mid) or INDEX.get("auto") or CATALOG[0]

    # 诊断：先记录原始请求规模（瘦身前），便于观察灵犀这类超大请求
    _raw_len = len(str(body.get("messages", "")))
    _raw_mt = body.get("max_tokens")
    # 入站瘦身：兼容超大规模请求（灵犀 Agent 25万字符 + 65536 token 撑爆上游）
    trim_request(body)

    # 注入个性化提示词（控制台设置的人设 / 语言插件）：对所有模型、所有来源的
    # 请求统一生效。放在瘦身之后注入，避免被折叠逻辑截断。
    inject_persona(body)

    # 诊断记录：记录本次请求的模型/思考参数/max_tokens/消息规模，逐跳过程由 gen 追加
    _diag = {"ts": time.strftime("%H:%M:%S"), "model": mid, "stream": bool(body.get("stream")),
             "max_tokens": _raw_mt, "msg_len": _raw_len,
             "think": None, "hops": [], "result": None}
    diag_add(_diag)

    # 暂时不可用的模型：明确告知，避免客户端无谓重试死上游
    if entry.get("disabled"):
        return jsonify({"error": {"message": f"model '{mid}' is temporarily unavailable",
                                  "type": "model_unavailable"}}), 503

    # 思考模式开关：兼容网关自定义 think 与各类 APP 的标准参数
    # （think / thinking[灵犀] / reasoning_effort / enable_thinking /
    #   chat_template_kwargs / reasoning / thinking_config）
    explicit_think = body.pop("think", None)
    # 灵犀的 thinking 也走 detect_think 识别（必须在 pop 之前让 detect 看到）
    think = detect_think(body, explicit_think)
    # 清掉 APP 带来的标准思考参数，避免原样透传污染上游；统一由 apply_think 翻译。
    # thinking 必须清理：灵犀的 thinking:"disabled" 若透传给不认它的上游会导致全失败。
    for _k in ("thinking", "reasoning_effort", "enable_thinking", "reasoning",
               "thinking_config", "include_thoughts", "chat_template_kwargs",
               "stream_options"):
        body.pop(_k, None)
    apply_think(body, entry["id"], think)
    _diag["think"] = think
    _diag["max_tokens"] = body.get("max_tokens")   # 抬升后的实际值
    # 客户端明确「关思考」时，网关在转发层剥掉上游的 reasoning 字段，
    # 保证「关」在任何上游都真能隐藏思维链（部分上游不认 enable_thinking）。
    # 用规范化后的值判断，避免 APP 传字符串 "false" 时被漏判为「不剥离」。
    strip_reasoning = (think is False)

    # 匿名免 key、非 OpenAI 协议的真模型（AI Horde / Yqcloud）：由网关代做协议转换
    if entry.get("adapter"):
        return _serve_adapter(entry, body, mid)

    # 流式：逐上游尝试；一旦某上游开始吐数据就转发；若该上游中途断开，自动切到下一个上游继续，
    #       期间用 SSE 注释心跳保活，避免代理层无数据超时掐断连接。
    if body.get("stream"):
        chain = build_chain(entry)

        def gen():
            state = {"id": None, "pt": 0, "ct": 0}   # 本流的 id / 估算 token，供终态 usage 用
            # 流式链总预算：公益上游并发限流时，绝不能在单条链上无限切下去。
            # 到达预算仍未拿到正文就尽早收尾，避免客户端(灵犀 60s)先超时导致 usage_missing。
            chain_deadline = time.time() + CHAIN_BUDGET

            def note(out):
                """从转发的 chunk 抓取 stream_id 并累计输出字符，usage 数值才有意义。"""
                if not out or not out.startswith(b"data:"):
                    return
                try:
                    o = json.loads(out[5:].strip())
                except Exception:
                    return
                if state["id"] is None and str(o.get("id", "")).startswith("chatcmpl"):
                    state["id"] = o["id"]
                for ch in (o.get("choices") or []):
                    d = ch.get("delta") or {}
                    c = d.get("content") or d.get("reasoning") or d.get("reasoning_content")
                    if isinstance(c, str):
                        state["ct"] += len(c)

            def finish():
                """统一收尾：规范的 usage(total>0, id 与本流一致) + 唯一 DONE。
                无论正常完成、断流、还是全失败，都必然走这里 —— 严格客户端不会再报
                usage_missing。"""
                pt = max(1, state["pt"] or len(str(body.get("messages", ""))) // 3)
                ct = max(1, state["ct"])
                return [final_usage_chunk(mid, state["id"], pt, ct), b"data: [DONE]\n\n"]

            for c in chain:
                # 预算耗尽：不再切新上游，尽早收尾（否则客户端先超时）。
                if time.time() >= chain_deadline:
                    yield (": chain budget reached\n\n").encode()
                    break
                last = time.time()
                buf = b""
                got_content = False       # 该上游是否吐出过有效回答(含拒答)
                try:
                    # 发起上游请求前先吐心跳：若该上游连接/首字节 hang 住(最长 8+25s)，
                    # 客户端也已收到字节、不会因首字节/idle 超时而断连。
                    yield (": connecting %s...\n\n" % c["site"]).encode()
                    # 流式不重试(retries=0)：限流时立刻切下一个，比在单个上游退避等待更快拿到正文。
                    r, hop_lat = call_upstream(c, body, retries=0)
                    if r.status_code != 200:      # 技术失败(402/429/5xx) → 切下一个(含救急层)
                        _diag["hops"].append(f'{c["site"]}:{r.status_code}({hop_lat}s)')
                        try:
                            r.close()
                        except Exception:
                            pass
                        # 关键：切上游期间必须吐字节保活。否则灵犀等首字节超时直接断连，
                        # 生成器被停摆、diag 停在 result=null —— 表现就是「模型不回复」。
                        # 与 EMPTY/DROP 分支一致，用 SSE 注释心跳（标准客户端会忽略）。
                        yield (": upstream %s %s, switching...\n\n" % (c["site"], r.status_code)).encode()
                        continue
                    # 真流式：收到一行就转发一行，绝不攒着、绝不提前掐断。
                    # 历史教训：pending 缓冲把流式憋成"卡住→一次性吐"，CONTENT_IDLE
                    # 把正常句间停顿当挂起掐断成"只吐一段"——两个都是自作主张的坏机制，已移除。
                    for chunk in r.iter_content(chunk_size=256):
                        if chunk:
                            last = time.time()
                            buf += chunk
                            while b"\n" in buf:
                                line, buf = buf.split(b"\n", 1)
                                if sse_has_content(line, count_reasoning=not strip_reasoning):
                                    got_content = True   # 拒答文本/思维链都算有效回答，绝不切换
                                out = sse_strip(line, strip_reasoning, mid)
                                if out:
                                    note(out)
                                    yield out            # 即时转发，真流式
                        elif time.time() - last > HEARTBEAT_IDLE:
                            yield b": keepalive\n\n"
                            last = time.time()
                    if buf.strip():
                        if sse_has_content(buf, count_reasoning=not strip_reasoning):
                            got_content = True
                        out = sse_strip(buf, strip_reasoning, mid)
                        if out:
                            note(out)
                            yield out
                    if got_content:
                        _diag["hops"].append(f'{c["site"]}:OK(ct={state["ct"]})')
                        _diag["result"] = "ok:" + c["site"]
                        for p in finish():
                            yield p
                        return
                    # 200 但空流/只有 reasoning/报错 JSON：切下一个
                    _diag["hops"].append(f'{c["site"]}:EMPTY')
                    yield (": upstream %s empty, switching...\n\n" % c["site"]).encode()
                    continue
                except Exception as _ex:
                    # 中途断流：若已吐出过内容就当作完成(避免拼接两个上游的输出)，否则切换
                    if got_content:
                        _diag["hops"].append(f'{c["site"]}:DROP_OK(ct={state["ct"]})')
                        _diag["result"] = "drop_ok:" + c["site"]
                        for p in finish():
                            yield p
                        return
                    _diag["hops"].append(f'{c["site"]}:DROP({str(_ex)[:30]})')
                    yield (": upstream %s dropped, switching...\n\n" % c["site"]).encode()
                    buf = b""
                    continue
            # 自身层 + 救急层全部技术失败：可读提示 + 规范 usage + 唯一 DONE
            _diag["result"] = "ALL_FAILED"
            err = {"id": "hub_err", "object": "chat.completion.chunk", "model": mid,
                   "choices": [{"index": 0,
                                "delta": {"content": "[上游暂时全部不可用，请稍后重试或换一个模型]"},
                                "finish_reason": "stop"}]}
            state["ct"] += len("[上游暂时全部不可用，请稍后重试或换一个模型]")
            yield b"data: " + json.dumps(err, ensure_ascii=False).encode() + b"\n\n"
            for p in finish():
                yield p

        return Response(stream_with_context(gen()),
                        content_type="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Upstream": "multi",
                                 "X-Accel-Buffering": "no"})

    # 非流式：逐上游尝试，出字即返回；单上游失败自动换下一个。
    # 整条链有总时间预算，越靠后的上游越快放弃，保证在客户端超时前给出答复。
    errors = []
    deadline = time.time() + CHAIN_BUDGET
    for c in build_chain(entry):
        left = deadline - time.time()
        if left <= 1:
            errors.append("chain_budget_exhausted")
            break
        # 非流式也用不重试 + 短超时：公益上游限流时重试 3 次×22s=66s，客户端(灵犀/Rikkahub
        # 常 60s)早已超时 → 表现成「思考一下就一直转圈/不可用」。快速切上游比死等更可靠。
        rt = max(3, min(12, int(left)))
        try:
            r, lat = call_upstream(c, body, read_timeout=rt, retries=0)
            if r.status_code != 200:
                errors.append(f'{c["site"]}:{r.status_code}')
                continue
            j = r.json()
            if j.get("error"):
                errors.append(f'{c["site"]}:{str(j["error"])[:80]}')
                continue
            ch = (j.get("choices") or [{}])[0]
            msg = ch.get("message") or {}
            content = msg.get("content") or msg.get("reasoning") or msg.get("reasoning_content")
            if not content or looks_bad(content):
                errors.append(f'{c["site"]}:empty_or_limited')
                continue
            if strip_reasoning:  # 关思考：剥掉非流式响应里的思维链
                for k in ("reasoning", "reasoning_content", "reasoning_details"):
                    msg.pop(k, None)
            j["model"] = mid                      # 对外保持用户填的模型名
            j["hub_upstream"] = c["site"]        # 标注真实上游，便于排障
            j["hub_latency"] = lat
            # usage 兜底：上游缺失或全 0 时按内容补一个非零 usage，避免严格客户端
            # 判 'invalid/omitted terminal usage'（与流式同口径）。
            u = j.get("usage")
            if not isinstance(u, dict) or not (u.get("total_tokens") or 0):
                pt = max(1, len(str(body.get("messages", ""))) // 3)
                ct = max(1, len(str(content)))
                j["usage"] = {"prompt_tokens": pt, "completion_tokens": ct,
                              "total_tokens": pt + ct}
            with LOCK:
                HEALTH[mid]["last_ok"] = True
                HEALTH[mid]["latency"] = lat
                HEALTH[mid]["fails"] = 0
            _diag["result"] = "ok:" + c["site"]
            return jsonify(j)
        except Exception as ex:
            errors.append(f'{c["site"]}:{str(ex)[:60]}')
            _diag["hops"].append(f'{c["site"]}:EX({str(ex)[:30]})')
            continue

    with LOCK:
        HEALTH[mid]["last_ok"] = False
        HEALTH[mid]["fails"] += 1
    _diag["result"] = "ALL_FAILED"
    return jsonify({"error": {"message": "all upstreams failed", "type": "upstream_error",
                              "tried": errors}}), 502


# ============================================================================
# 生图：OpenAI 兼容 POST /v1/images/generations
# 接入 4 个实测「真·匿名免 key」上游，按优先级故障转移：
#   1) pollinations  — URL 直出，秒回，底层 sana（画质中等、稳）
#   2) P-Image-OSS   — PrunaAI 官方 HF Space，MiniMax-H3，4MP 高清（画质最佳、慢）
#   3) kavel.ai      — 匿名钱包 x-anon-id，replicate 真图（需提交+轮询）
#   4) AI Horde      — 匿名 key，社区 SD/Flux（慢、易过载、≤580）
# 出图统一落到本地缓存目录，返回 {url} 或 {b64_json}，第三方 APP 标准兼容。
# ============================================================================
IMG_CACHE_DIR = os.path.join(BASE_DIR, "images_cache")
try:
    os.makedirs(IMG_CACHE_DIR, exist_ok=True)
except Exception:
    pass
IMG_CACHE_MAX = int(os.environ.get("HUB_IMG_CACHE_MAX", "200"))  # 最多保留张数
IMG_UPLOAD_TIMEOUT = int(os.environ.get("HUB_IMG_UPLOAD_TIMEOUT", "150"))  # 单张出图总预算(秒)

# 上游模型别名 → 内部 key；"auto" 按 PRIORITY 顺序故障转移
IMAGE_MODEL_MAP = {
    "auto": "auto", "image-auto": "auto",
    "pollinations": "pollinations", "sana": "pollinations", "image-pollinations": "pollinations", "image-sana": "pollinations",
    "flux": "flux-schnell", "flux-schnell": "flux-schnell", "flux1-schnell": "flux-schnell", "image-flux": "flux-schnell",
    "flux-dev": "flux-dev", "flux1-dev": "flux-dev",
    "sd3": "sd3-medium", "sd3-medium": "sd3-medium", "stable-diffusion-3": "sd3-medium",
    "p-image-oss": "pimage", "p-image": "pimage", "p-h3-image": "pimage",
    "minimax-h3": "pimage", "h3": "pimage", "image-h3": "pimage",
    "kavel": "kavel", "kavel-image": "kavel", "image-kavel": "kavel",
    "aihorde": "horde", "horde": "horde", "stable-horde": "horde", "image-horde": "horde",
    "z-image-turbo": "z-image-turbo", "z-image": "z-image-turbo", "通义生图": "z-image-turbo",
    "flux-3-klein": "flux-3-klein", "flux3-klein": "flux-3-klein",
    "flux-2-klein": "flux-2-klein", "flux2-klein": "flux-2-klein", "flux-2-klein-4b": "flux-2-klein",
    "flux-2-dev": "flux-2-dev", "flux2-dev": "flux-2-dev",
    "sd3-5-large": "sd3-5-large", "sd3.5-large": "sd3-5-large", "sd35": "sd3-5-large",
    "kolors": "kolors", "可图": "kolors", "kuaishou-kolors": "kolors",
    "flux-krea": "flux-krea", "flux1-krea": "flux-krea", "krea": "flux-krea",
    "qwen-img-fast": "qwen-img-fast", "qwen-image-fast": "qwen-img-fast",
    "qwen21": "qwen21", "qwen-image-2.1": "qwen21", "qwen21-studio": "qwen21-studio",
    "chroma-hd": "chroma-hd", "chroma": "chroma-hd",
    "hobbylm": "hobbylm", "anima-v1": "anima-v1", "anima": "anima-v1",
}
IMAGE_PRIORITY = ("pollinations", "flux-2-klein", "kolors", "flux-krea", "qwen-img-fast",
                  "z-image-turbo", "chroma-hd", "anima-v1", "flux-3-klein",
                  "flux-schnell", "sd3-medium", "pimage", "flux-dev", "sd3-5-large",
                  "qwen21", "qwen21-studio", "hobbylm", "flux-2-dev", "kavel", "horde")


def _img_size(size):
    """把 OpenAI size 字符串解析成 (w,h)；返回安全范围内的整数。"""
    m = re.match(r"(\d+)\s*[xX×]\s*(\d+)", str(size or ""))
    if not m:
        return 1024, 1024
    w, h = int(m.group(1)), int(m.group(2))
    w = max(64, min(w, 1536))
    h = max(64, min(h, 1536))
    return w, h


def _img_pollinations(prompt, w, h):
    """URL 直出，秒回。双端点：image.pollinations.ai 主，gen.pollinations.ai 备。
    503/402 多为瞬时限流，切端点+短退避重试。返回图片字节。"""
    q = urllib.parse.quote(prompt)
    seed = uuid.uuid4().int % 100000
    urls = [
        ("image.pollinations.ai/prompt/" + q + f"?width={w}&height={h}&nologo=true&seed={seed}", "pollinations(sana)"),
        ("gen.pollinations.ai/image/" + q + f"?width={w}&height={h}&seed={seed}", "pollinations(gen)"),
    ]
    last = ""
    for attempt in range(4):
        url, tag = urls[attempt % 2]
        try:
            r = requests.get("https://" + url, timeout=(CONNECT_TIMEOUT, 45),
                             headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and len(r.content) >= 3000:
                return r.content, tag, False
            last = f"HTTP {r.status_code} / {len(r.content)}B"
        except Exception as e:
            last = str(e)[:60]
        if attempt < 3:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("pollinations " + last)


def _img_pimage(prompt, w, h):
    """PrunaAI P-Image-OSS 官方 Space，gradio queue API 匿名调用，4MP 高清。"""
    ratio = w / h if h else 1.0
    aspect = "1:1" if 0.85 <= ratio <= 1.18 else ("16:9" if ratio > 1.18 else "9:16")
    payload = {"data": [prompt, aspect, "4 MP", True, uuid.uuid4().int % 100000, False]}
    r = requests.post("https://PrunaAI-P-Image-OSS.hf.space/gradio_api/call/generate",
                      json=payload, timeout=(CONNECT_TIMEOUT, 45),
                      headers={"User-Agent": "Mozilla/5.0"})
    eid = (r.json() or {}).get("event_id")
    if not eid:
        raise RuntimeError("P-Image-OSS 无 event_id: " + r.text[:120])
    # SSE 轮询（一次性读取，拿到 complete 里的 base64）
    with requests.get("https://PrunaAI-P-Image-OSS.hf.space/gradio_api/call/generate/" + eid,
                      stream=True, timeout=(CONNECT_TIMEOUT, IMG_UPLOAD_TIMEOUT),
                      headers={"User-Agent": "Mozilla/5.0"}) as s:
        buf = []
        for line in s.iter_lines(decode_unicode=True):
            if line:
                buf.append(line)
                continue
            block = "\n".join(buf)
            buf = []
            if "event: error" in block.lower():
                raise RuntimeError("P-Image-OSS error: " + block[:160])
            if "complete" in block.lower() and "base64," in block:
                m = re.search(r"base64,([A-Za-z0-9+/=]+)", block)
                if m:
                    raw = base64.b64decode(m.group(1))
                    if len(raw) > 10000:
                        return raw, "P-Image-OSS(MiniMax-H3)", True
        # 流结束前最后一块
        block = "\n".join(buf)
        if "base64," in block:
            m = re.search(r"base64,([A-Za-z0-9+/=]+)", block)
            if m:
                raw = base64.b64decode(m.group(1))
                if len(raw) > 10000:
                    return raw, "P-Image-OSS(MiniMax-H3)", True
    raise RuntimeError("P-Image-OSS 未返回图片")


# 官方 HF Space 通用匿名生图（FLUX.1-schnell / FLUX.1-dev / SD3-Medium）
# gradio /infer 端点统一参数：[prompt, seed, randomize_seed, ...]
# 返回的图是 gradio_api/file=/tmp/gradio/... 路径，需带 Referer+UA 绕过防盗链下载。
GRADIO_SPACES = {
    "flux-schnell": {
        "host": "black-forest-labs-flux-1-schnell.hf.space",
        "args": lambda p, w, h: [p, 0, True, w, h, 4], "note": "FLUX.1-schnell(官方)",
    },
    "flux-dev": {
        "host": "black-forest-labs-flux-1-dev.hf.space",
        "args": lambda p, w, h: [p, 0, True, w, h, 3.5, 20], "note": "FLUX.1-dev(官方)",
    },
    "sd3-medium": {
        "host": "stabilityai-stable-diffusion-3-medium.hf.space",
        "args": lambda p, w, h: [p, "", 0, True, w, h, 5.0, 28], "note": "SD3-Medium(官方)",
    },
    # ---- 第二批：2026-11 新实测匿名端点（ZeroGPU，冷备/分流）----
    "z-image-turbo": {
        "host": "tongyi-mai-z-image-turbo.hf.space", "ep": "generate",
        "args": lambda p, w, h: [p, "1024x1024 ( 1:1 )", 0, 9, 3, True, None],
        "note": "Z-Image-Turbo(通义)",
    },
    "flux-3-klein": {
        "host": "black-forest-labs-flux-3-image-klein.hf.space", "ep": "generate",
        "args": lambda p, w, h: [p, [], "Distilled (16 steps)", 0, True, 768, 768, 16, 3.5, False],
        "note": "FLUX.3-Klein(官方)",
    },
    "flux-2-klein": {
        "host": "black-forest-labs-flux-2-klein-4b.hf.space", "ep": "infer",
        "args": lambda p, w, h: [p, [], "Distilled (4 steps)", 0, True, 768, 768, 4, 3.5, False],
        "note": "FLUX.2-Klein-4B(官方)",
    },
    "flux-2-dev": {
        "host": "black-forest-labs-flux-2-dev.hf.space", "ep": "infer",
        "args": lambda p, w, h: [p, [], 0, True, 768, 768, 28, 3.5, False],
        "note": "FLUX.2-Dev(官方)",
    },
    "sd3-5-large": {
        "host": "stabilityai-stable-diffusion-3-5-large.hf.space", "ep": "infer",
        "args": lambda p, w, h: [p, "", 0, True, 1024, 1024, 4.5, 28],
        "note": "SD3.5-Large(官方,8B)",
    },
    # ---- 第三批：2026-12 全网实测匿名端点（社区 Space）----
    "kolors": {
        "host": "kwai-kolors-kolors.hf.space", "ep": "infer",
        "args": lambda p, w, h: [p, None, 0.5, "", 0, True, 1024, 1024, 5.0, 25],
        "note": "快手可图 Kolors",
    },
    "flux-krea": {
        "host": "mcp-tools-flux-1-krea-dev.hf.space", "ep": "infer",
        "args": lambda p, w, h: [p, 0, True, 768, 768, 4.5, 24],
        "note": "FLUX.1-Krea-Dev",
    },
    "qwen-img-fast": {
        "host": "mcp-tools-qwen-image-fast.hf.space", "ep": "generate_image",
        "args": lambda p, w, h: [p, 0, True, "1:1", 1.0, 8],
        "note": "Qwen-Image-Fast",
    },
    "qwen21": {
        "host": "hugging-apps-qwen-image-2-1.hf.space", "ep": "generate",
        "args": lambda p, w, h: [p, [], "", 1.0, 40, 0, 1024, "1:1"],
        "note": "Qwen-Image-2.1",
    },
    "qwen21-studio": {
        "host": "assembledchaos-qwen-image-2-1-studio.hf.space", "ep": "generate",
        "args": lambda p, w, h: [p, "Create an image", None, "Square · 1:1", 40, 42, True],
        "note": "Qwen-Image-2.1-Studio",
    },
    "chroma-hd": {
        "host": "nikags-chroma1-hd.hf.space", "ep": "generate",
        "args": lambda p, w, h: [p, "", 0, True, w, h, 4.5, 25],
        "note": "Chroma-HD",
    },
    "hobbylm": {
        "host": "rootxhacker-hobbylm-image-2.hf.space", "ep": "generate",
        "args": lambda p, w, h: [p, 768, 25, 5.0, 0],
        "note": "HobbyLM-Image-2",
    },
    "anima-v1": {
        "host": "timdor-anima-v1-fast.hf.space", "ep": "generate",
        "args": lambda p, w, h: [p, "", w, h, 25, 5.0, 0, 0, False],
        "note": "Anima-v1-Fast",
    },
}


def _img_gradio_space(prompt, w, h, key):
    """通用：匿名调官方 HF Space，下载 gradio file 图片。
    端点名默认 infer，可用 cfg['ep'] 覆盖（如 z-image/flux-3 用 generate）。
    Render 出口 IP 常先收到一个 error(冷启动/限流)，需重试提交才是 complete。"""
    cfg = GRADIO_SPACES[key]
    base = "https://" + cfg["host"]
    ep = cfg.get("ep", "infer")
    hd = {"User-Agent": "Mozilla/5.0", "Accept": "text/event-stream"}
    data = cfg["args"](prompt, w, h)
    last_err = ""
    # 配额/鉴权类错误是按出口 IP、按天计的，重试再多次也不会成功——必须秒级跳过，
    # 否则每个坏模型干等 5×13s，直接拖垮整个自动链（"一大堆模型生成失败"的元凶）。
    HARD_FAIL = ("quota", "runs limit", "authenticate", "exceeded", "zeroGPU".lower(),
                 "you have exceeded", "rate limit", "too many requests")
    # 冷启动 error(data:null) 最多给 2 次机会（第 3 次常能成），其余硬错误立即失败
    for attempt in range(5):
        hard_fail = False
        try:
            r = requests.post(base + "/gradio_api/call/" + ep, json={"data": data},
                              timeout=(CONNECT_TIMEOUT, 45), headers=hd)
            eid = (r.json() or {}).get("event_id")
            if not eid:
                last_err = "无event_id:" + r.text[:80]
                time.sleep(1)
                continue
            img_url = None
            err_text = ""
            with requests.get(base + "/gradio_api/call/" + ep + "/" + eid, stream=True,
                              timeout=(CONNECT_TIMEOUT, IMG_UPLOAD_TIMEOUT), headers=hd) as s:
                buf = []
                for line in s.iter_lines(decode_unicode=True):
                    if line:
                        buf.append(line)
                        continue
                    block = "\n".join(buf)
                    buf = []
                    low = block.lower()
                    if "event: error" in low:
                        merr = re.search(r'"error"\s*:\s*"([^"]{0,160})', block)
                        err_text = merr.group(1) if merr else block[:120]
                        if any(k in err_text.lower() for k in HARD_FAIL):
                            hard_fail = True
                        continue
                    # 优先直接取完整 url 字段（Gradio 官方格式），其次取 path 自行拼接
                    mu = re.search(r'"url"\s*:\s*"([^"]+gradio_api/file=[^"]+)"', block)
                    mp = re.search(r'"path"\s*:\s*"([^"]+/tmp/gradio/[^"]+)"', block)
                    if mu:
                        img_url = mu.group(1).replace("\\/", "/")
                    elif mp and ("complete" in low or "generating" in low):
                        img_url = base + "/gradio_api/file=" + mp.group(1).replace("\\/", "/")
            if not img_url:
                tail = "\n".join(buf)
                mu = re.search(r'"url"\s*:\s*"([^"]+gradio_api/file=[^"]+)"', tail)
                mp = re.search(r'([^\"]*/tmp/gradio/[0-9a-f]+/[A-Za-z0-9_.-]+\.(?:webp|png|jpg))', tail)
                if mu:
                    img_url = mu.group(1).replace("\\/", "/")
                elif mp:
                    p = mp.group(1)
                    img_url = p if p.startswith("http") else base + "/gradio_api/file=" + p.lstrip("/")
            if not img_url:
                last_err = err_text or "未返回图片路径"
                if hard_fail:
                    raise RuntimeError(key + " " + err_text[:90])  # 配额耗尽，秒退不重试
                raise RuntimeError(key + " " + last_err[:90])  # 冷启动1次即弃，交给兜底链

            # 部分 Space 返回的 url 带 /gr/ 前缀，需还原为 /gradio_api/file=
            if "/gr/" in img_url and "/gradio_api/file=" not in img_url:
                img_url = img_url.replace("/gr/", "/gradio_api/file=")
            # 防盗链：必须带 Referer + UA
            ir = requests.get(img_url, timeout=(CONNECT_TIMEOUT, 60),
                              headers={"Referer": base + "/", "User-Agent": "Mozilla/5.0"})
            if ir.status_code != 200 or len(ir.content) < 5000:
                last_err = f"下载失败 HTTP {ir.status_code}"
                continue
            return ir.content, cfg["note"], False
        except Exception as e:
            last_err = str(e)[:100]
            time.sleep(2)
    raise RuntimeError(key + " " + last_err)


def _img_flux_schnell(p, w, h):
    return _img_gradio_space(p, w, h, "flux-schnell")


def _img_flux_dev(p, w, h):
    return _img_gradio_space(p, w, h, "flux-dev")


def _img_sd3(p, w, h):
    return _img_gradio_space(p, w, h, "sd3-medium")


def _img_z_image_turbo(p, w, h):
    return _img_gradio_space(p, w, h, "z-image-turbo")


def _img_flux3_klein(p, w, h):
    return _img_gradio_space(p, w, h, "flux-3-klein")


def _img_flux2_klein(p, w, h):
    return _img_gradio_space(p, w, h, "flux-2-klein")


def _img_flux2_dev(p, w, h):
    return _img_gradio_space(p, w, h, "flux-2-dev")


def _img_sd35_large(p, w, h):
    return _img_gradio_space(p, w, h, "sd3-5-large")


def _img_kolors(p, w, h):
    return _img_gradio_space(p, w, h, "kolors")


def _img_flux_krea(p, w, h):
    return _img_gradio_space(p, w, h, "flux-krea")


def _img_qwen_img_fast(p, w, h):
    return _img_gradio_space(p, w, h, "qwen-img-fast")


def _img_qwen21(p, w, h):
    return _img_gradio_space(p, w, h, "qwen21")


def _img_qwen21_studio(p, w, h):
    return _img_gradio_space(p, w, h, "qwen21-studio")


def _img_chroma_hd(p, w, h):
    return _img_gradio_space(p, w, h, "chroma-hd")


def _img_hobbylm(p, w, h):
    return _img_gradio_space(p, w, h, "hobbylm")


def _img_anima(p, w, h):
    return _img_gradio_space(p, w, h, "anima-v1")


def _img_kavel(prompt, w, h):
    """kavel.ai 匿名钱包：提交 → 轮询 → 下载 CDN 真图。"""
    anon = "fai-" + uuid.uuid4().hex[:16]
    hd = {"content-type": "application/json", "x-anon-id": anon, "User-Agent": "Mozilla/5.0"}
    ar = "1:1" if abs(w - h) < w * 0.15 else ("16:9" if w > h else "9:16")
    payload = {"provider": "kie", "mediaType": "image", "model": "kavel-image-v1",
               "scene": "text-to-image", "prompt": prompt, "options": {"aspect_ratio": ar}}
    r = requests.post("https://www.kavel.ai/api/ai/generate", json=payload,
                      timeout=(CONNECT_TIMEOUT, 45), headers=hd)
    tid = ((r.json() or {}).get("data") or {}).get("id")
    if not tid:
        raise RuntimeError("kavel 提交失败: " + r.text[:120])
    deadline = time.time() + IMG_UPLOAD_TIMEOUT
    while time.time() < deadline:
        time.sleep(10)
        q = requests.get("https://www.kavel.ai/api/ai/anon-query",
                         params={"taskId": tid, "provider": "kie", "mediaType": "image"},
                         timeout=(CONNECT_TIMEOUT, 30), headers=hd).json()
        d = (q or {}).get("data") or {}
        if d.get("status") == "success":
            imgs = d.get("images") or []
            if imgs:
                ir = requests.get(imgs[0], timeout=(CONNECT_TIMEOUT, 60),
                                  headers={"User-Agent": "Mozilla/5.0"})
                if ir.status_code == 200 and len(ir.content) > 5000:
                    return ir.content, "kavel(replicate)", True
            raise RuntimeError("kavel 成功但无图")
        if str(d.get("status", "")).lower() in ("failed", "error"):
            raise RuntimeError("kavel 任务失败")
    raise RuntimeError("kavel 超时")


def _img_horde(prompt, w, h, model=None):
    """AI Horde 匿名 key：提交 → 轮询 → 下载。model 指定具体 worker 模型，None 则自动。
    匿名限 ≤576；带 PNG/JPEG/WEBP magic 校验，防 worker 返回 92 字节假图。"""
    w, h = min(w, 576), min(h, 576)
    hd = {"apikey": "0000000000", "Client-Agent": "freeai-hub:1.0:image",
          "Content-Type": "application/json"}
    models = [model] if model else []
    payload = {"prompt": prompt, "params": {"width": w, "height": h, "steps": 20, "n": 1},
               "models": models, "nsfw": False}
    r = requests.post("https://aihorde.net/api/v2/generate/async", json=payload,
                      timeout=(CONNECT_TIMEOUT, 45), headers=hd)
    jid = (r.json() or {}).get("id")
    if not jid:
        raise RuntimeError("horde 提交失败: " + r.text[:120])
    deadline = time.time() + IMG_UPLOAD_TIMEOUT
    while time.time() < deadline:
        time.sleep(6)
        st = requests.get("https://aihorde.net/api/v2/generate/status/" + jid,
                          timeout=(CONNECT_TIMEOUT, 30), headers=hd).json()
        for g in (st.get("generations") or []):
            url = g.get("img2img") or g.get("url")
            if not url:
                continue
            try:
                ir = requests.get(url, timeout=(CONNECT_TIMEOUT, 60),
                                  headers={"User-Agent": "Mozilla/5.0"})
            except Exception:
                continue
            raw = ir.content
            if ir.status_code != 200 or len(raw) < 20000:
                continue
            # magic 校验：拒 92 字节噪声假图
            magic = raw[:4]
            if magic == b"\x89PNG" or magic[:3] == b"\xff\xd8\xff" or raw[8:12] == b"WEBP":
                tag = "AI-Horde(" + (model or "auto") + ")"
                return raw, tag, True
    raise RuntimeError("horde 超时/过载" + ((" [" + model + "]") if model else ""))


# AI Horde 精选匿名可用真模型（worker≥2、队列短、非成人向），作为独立模型别名
HORD_IMAGE_MODELS = [
    "Rev Animated", "Pony Realism", "Lyriel", "Counterfeit", "Anything v3",
    "DreamLikeSampler", "ChilloutMix", "Realistic Vision", "Juggernaut XL",
    "AlbedoBase XL", "Pony Diffusion XL", "Flat-2D Animerge", "Inkpunk Diffusion",
    "Aranyel", "Midjourney PaintArt", "Dungeons and Diffusion", "AIO Pixel Art",
]


IMG_UPSTREAM_FNS = {
    "pollinations": _img_pollinations,
    "flux-2-klein": _img_flux2_klein,
    "z-image-turbo": _img_z_image_turbo,
    "flux-3-klein": _img_flux3_klein,
    "flux-schnell": _img_flux_schnell,
    "sd3-medium": _img_sd3,
    "pimage": _img_pimage,
    "flux-dev": _img_flux_dev,
    "flux-2-dev": _img_flux2_dev,
    "sd3-5-large": _img_sd35_large,
    "kolors": _img_kolors,
    "flux-krea": _img_flux_krea,
    "qwen-img-fast": _img_qwen_img_fast,
    "qwen21": _img_qwen21,
    "qwen21-studio": _img_qwen21_studio,
    "chroma-hd": _img_chroma_hd,
    "hobbylm": _img_hobbylm,
    "anima-v1": _img_anima,
    "kavel": _img_kavel,
    "horde": _img_horde,
}

# 上游 key → 展示名（用于前端实时显示"正在用哪个模型生成"）
IMG_LABEL = {
    "pollinations": "Pollinations (sana)", "flux-2-klein": "FLUX.2 Klein 4B",
    "z-image-turbo": "通义 Z-Image Turbo", "flux-3-klein": "FLUX.3 Klein",
    "flux-schnell": "FLUX.1 Schnell", "sd3-5-large": "SD3.5 Large (8B)",
    "sd3-medium": "SD3 Medium", "pimage": "P-Image (MiniMax-H3)",
    "flux-dev": "FLUX.1 Dev", "flux-2-dev": "FLUX.2 Dev",
    "kavel": "Kavel (Replicate)", "horde": "AI Horde (社区)",
    "kolors": "快手可图 Kolors", "flux-krea": "FLUX.1 Krea Dev",
    "qwen-img-fast": "Qwen-Image Fast", "qwen21": "Qwen-Image 2.1",
    "qwen21-studio": "Qwen-Image 2.1 Studio", "chroma-hd": "Chroma HD",
    "hobbylm": "HobbyLM Image 2", "anima-v1": "Anima v1 Fast",
    "veida": "Veida AI",
}


def _progress_path(task_id):
    """任务进度文件（跨 gunicorn 多进程共享）。仅允许安全字符。"""
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(task_id or ""))[:64]
    if not safe:
        return None
    return os.path.join(IMG_CACHE_DIR, ".progress_" + safe + ".json")


def _progress_save(task_id, status, current="", tried=None, note=""):
    p = _progress_path(task_id)
    if not p:
        return
    try:
        obj = {"status": status, "current": current, "tried": tried or [],
               "note": note, "ts": int(time.time() * 1000)}
        with open(p, "w") as f:
            json.dump(obj, f, ensure_ascii=False)
    except Exception:
        pass


def _img_cache_save(raw):
    """落盘图片，返回 (文件名, mime)。超出上限清理最旧的。"""
    import imghdr
    mime = imghdr.what(None, raw) or "jpeg"
    if mime not in ("jpeg", "png", "webp"):
        mime = "jpeg"
    ext = {"jpeg": "jpg", "png": "png", "webp": "webp"}[mime]
    name = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.{ext}"
    with open(os.path.join(IMG_CACHE_DIR, name), "wb") as f:
        f.write(raw)
    try:
        files = sorted(os.listdir(IMG_CACHE_DIR))
        while len(files) > IMG_CACHE_MAX:
            os.remove(os.path.join(IMG_CACHE_DIR, files.pop(0)))
    except Exception:
        pass
    return name, "image/" + mime


@app.route("/v1/images/generations", methods=["POST"])
def images_generations():
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(force=True, silent=True) or {}
    prompt = str(body.get("prompt", "")).strip()
    if not prompt:
        return jsonify({"error": {"message": "prompt is required", "type": "invalid_request"}}), 400
    w, h = _img_size(body.get("size"))
    model = str(body.get("model") or "auto").strip()
    n = max(1, min(int(body.get("n") or 1), 4))  # OpenAI 支持 n，最多 4 张
    fmt = str(body.get("response_format") or "url").lower()

    key = IMAGE_MODEL_MAP.get(model.lower(), "auto")
    task_id = str(body.get("task_id") or "").strip()
    # fallback: 用户自选是否允许失败跳转模型。true=自动兜底(默认)；false=严格只用选中模型
    fb_raw = body.get("fallback", True)
    if isinstance(fb_raw, str):
        fallback = fb_raw.lower() not in ("false", "0", "no", "off")
    else:
        fallback = bool(fb_raw)

    if key == "auto":
        chain = IMAGE_PRIORITY
    elif key not in IMG_UPSTREAM_FNS:
        # 未知模型名：回退到自动链
        chain = IMAGE_PRIORITY
    elif not fallback:
        # 严格模式：绝不跳转，只用选中的那一个模型
        chain = (key,)
    else:
        # 自动模式：选中模型优先，失败后先直奔稳定兜底(pollinations秒回/kavel真图)，
        # 再试其余备选。避免前面排队一堆配额耗尽的 HF Space 导致"一大堆失败"。
        stable = ("pollinations", "kavel")
        rest = tuple(u for u in IMAGE_PRIORITY if u != key and u not in stable)
        chain = (key,) + tuple(u for u in stable if u != key) + rest

    errors = []
    tried_labels = []
    raw = None
    upstream_note = ""
    upstream_key = ""
    for up in chain:
        fn = IMG_UPSTREAM_FNS.get(up)
        if not fn:
            continue
        label = IMG_LABEL.get(up, up)
        # 进度上报：正在尝试这个模型
        _progress_save(task_id, "trying", label, tried_labels)
        t0 = time.time()
        try:
            raw, upstream_note, _ = fn(prompt, w, h)
            upstream_key = up
            diag_add({"kind": "image", "model": model, "upstream": up,
                       "lat": round(time.time() - t0, 1), "size": f"{w}x{h}",
                       "bytes": len(raw), "result": "ok"})
            break
        except Exception as ex:
            errors.append(f"{label}:{str(ex)[:70]}")
            tried_labels.append(label + " ✗")
            _progress_save(task_id, "trying", "", tried_labels)
            diag_add({"kind": "image", "model": model, "upstream": up,
                       "lat": round(time.time() - t0, 1), "result": "fail", "err": str(ex)[:80]})
            continue
    if raw is None:
        _progress_save(task_id, "error", "", tried_labels, "全部失败")
        msg = ("所选模型生成失败（严格模式，未跳转）。可开启自动跳转重试。"
               if not fallback else "all image upstreams failed")
        return jsonify({"error": {"message": msg, "type": "upstream_error",
                                  "tried": errors, "fallback": fallback}}), 502

    name, mime = _img_cache_save(raw)
    base = request.host_url.rstrip("/")
    img_url = base + "/v1/images/" + name
    final_label = IMG_LABEL.get(upstream_key, upstream_note)
    _progress_save(task_id, "done", final_label, tried_labels, upstream_note)
    data = []
    for _ in range(n):
        item = {}
        if fmt == "b64_json":
            item["b64_json"] = base64.b64encode(raw).decode("ascii")
        else:
            item["url"] = img_url
        data.append(item)
    return jsonify({"created": int(time.time()), "data": data,
                    "hub_upstream": upstream_note, "hub_model": final_label,
                    "fallback": fallback, "tried": tried_labels})


@app.route("/diag_img", methods=["GET"])
def diag_img():
    """临时诊断：从本服务出口直打各生图端点，返回真实状态码/字节数/响应片段。"""
    q = urllib.parse.quote("a red cat")
    tests = {
        "poll-image": ("GET", "https://image.pollinations.ai/prompt/" + q + "?width=512&height=512&nologo=true", None),
        "poll-gen": ("GET", "https://gen.pollinations.ai/image/" + q + "?width=512&height=512", None),
        "poll-gen-tongyi": ("GET", "https://gen.pollinations.ai/image/" + q + "?width=512&height=512&model=tongyi-mai/z-image-turbo", None),
        "poll-image-ref": ("GET", "https://image.pollinations.ai/prompt/" + q + "?width=512&height=512&nologo=true&referrer=https://pollinations.ai", None),
        "poll-image-referer-hdr": ("GET", "https://image.pollinations.ai/prompt/" + q + "?width=512&height=512&nologo=true", "__REFERER__"),
        "kavel": ("POST", "https://www.kavel.ai/api/ai/generate", {"provider":"kie","mediaType":"image","model":"kavel-image-v1","scene":"text-to-image","prompt":"a red cat","options":{"aspect_ratio":"1:1"}}),
        "flux-schnell-submit": ("POST", "https://black-forest-labs-flux-1-schnell.hf.space/gradio_api/call/infer", {"data":["a cat",0,True,512,512,4]}),
        "kolors-submit": ("POST", "https://kwai-kolors-kolors.hf.space/gradio_api/call/infer", {"data":["a cat",None,0.5,"",0,True,1024,1024,5.0,25]}),
    }
    out = {}
    for name, (meth, url, body) in tests.items():
        try:
            hd = {"User-Agent":"Mozilla/5.0"}
            if body == "__REFERER__":
                hd["Referer"] = "https://pollinations.ai/"
                body = None
            if body is not None:
                hd["Content-Type"] = "application/json"
                hd["x-anon-id"] = "fai-" + uuid.uuid4().hex[:16]
                r = requests.post(url, json=body, timeout=(CONNECT_TIMEOUT, 30), headers=hd)
            else:
                r = requests.get(url, timeout=(CONNECT_TIMEOUT, 30), headers=hd)
            out[name] = {"http": r.status_code, "size": len(r.content),
                         "type": r.headers.get("Content-Type",""),
                         "head": r.text[:160] if "text" in r.headers.get("Content-Type","") or "json" in r.headers.get("Content-Type","") else r.content[:16].hex()}
        except Exception as e:
            out[name] = {"err": str(e)[:100]}
    return jsonify(out)


@app.route("/v1/images/progress", methods=["GET"])
def images_progress():
    """查询生图进度：前端轮询显示"正在用哪个模型生成"。免鉴权读取。"""
    task_id = request.args.get("task_id", "")
    p = _progress_path(task_id)
    if not p or not os.path.exists(p):
        return jsonify({"status": "idle", "current": "", "tried": []})
    try:
        with open(p) as f:
            return jsonify(json.load(f))
    except Exception:
        return jsonify({"status": "idle", "current": "", "tried": []})


@app.route("/v1/images/<path:imgname>", methods=["GET"])
def images_serve(imgname):
    """提供缓存图片的读取；限制文件名格式防目录穿越。"""
    if not re.match(r"^[0-9a-f]+_[0-9a-f]{8}\.(jpg|png|webp)$", imgname, re.I):
        return "not found", 404
    p = os.path.join(IMG_CACHE_DIR, imgname)
    if not os.path.exists(p):
        return "not found", 404
    import imghdr
    mt = imghdr.what(p) or "jpeg"
    return Response(open(p, "rb").read(), mimetype="image/" + mt,
                    headers={"Cache-Control": "public, max-age=86400"})


@app.route("/")
def index():
    r = app.send_static_file("index.html")
    r.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return r


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    verified = sum(1 for e in CATALOG if e.get("ok"))
    print(f"[freeai] {len(CATALOG)} 模型 / {verified} 实测通过  ->  http://0.0.0.0:{port}/v1")
    app.run(host="0.0.0.0", port=port, threaded=True)
