# -*- coding: utf-8 -*-
"""
agent_engine.py
===============
小鹏 AI 出行服务管家 (XPeng Mobility-Agent) —— 核心 Agent 编排引擎。

架构总览
--------
    统一上下文(Context)
          │
          ▼
    ┌─────────────────┐     JSON(重试≤3)     ┌──────────────────┐
    │ QwenOrchestrator │ ───────────────────▶ │ 结构化编排结果 Plan │
    │ (通义千问 LLM)    │ ◀─── 校验失败反馈 ─── │  (Pydantic 校验)   │
    └─────────────────┘                      └────────┬─────────┘
                                                      │
          HeuristicOrchestrator（无 API Key 兜底）──────┤
                                                      ▼
                                              ┌──────────────┐
                                              │  SafetyGuard  │  硬规则一票否决
                                              └──────┬───────┘
                                                      ▼
                                              最终结果 + 全流程 Trace

关键设计
--------
1. 结构化 JSON 解析：先尝试 response_format=json_object，失败降级为文本提取；
   校验失败会把错误信息作为反馈重新提问（最多 3 轮）。
2. 安全边界守卫：LLM 输出不可信，SafetyGuard 用硬规则对 action_plan 做
   逐条扫描，命中红线即拦截/降级，并强制改写最终回复。
3. 无 Key 兜底：HeuristicOrchestrator 用关键词+状态规则生成同构结果，
   保证演示与评审环境始终可运行。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, ValidationError

# 支持项目根目录 .env 文件配置 DASHSCOPE_API_KEY（未安装 python-dotenv 时静默跳过）
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from prompts import (
    MODE_OWNER,
    MODE_ROBOTAXI,
    build_user_prompt,
    get_system_prompt,
)
from memory import load_profile

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen3.7-flash-2026-07-15"
MAX_LLM_RETRIES = 3
HIGHWAY_SPEED_LIMIT_KMH = 120  # 高速默认限速（S2）
FATIGUE_HIGH_THRESHOLD = 0.8   # 高风险疲劳阈值（S4）
SOC_LOW_THRESHOLD = 40         # 低电量阈值（触发补能隐性意图）
LLM_TIMEOUT_SECONDS = 60       # 单次 LLM 调用超时，避免网络异常时界面挂起


def get_api_key() -> str:
    """读取 DashScope API Key：环境变量优先，其次项目 .env 文件（侧栏配置一次即持久化）。"""
    env_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DASHSCOPE_API_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def save_api_key(key: str) -> None:
    """把侧栏配置的 Key 持久化到项目 .env，重启服务后自动加载，无需重配。"""
    lines: List[str] = []
    if _ENV_FILE.exists():
        lines = [l for l in _ENV_FILE.read_text(encoding="utf-8").splitlines()
                 if not l.strip().startswith("DASHSCOPE_API_KEY=")]
    lines.append(f"DASHSCOPE_API_KEY={key.strip()}")
    _ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


_ENV_FILE = Path(__file__).resolve().parent / ".env"


# ---------------------------------------------------------------------------
# 统一输出协议 —— Pydantic 强类型模型
# ---------------------------------------------------------------------------

class ImplicitIntent(BaseModel):
    intent: str = Field(..., description="识别出的隐性意图")
    evidence: str = Field("", description="推理依据（上下文信号）")


class ActionItem(BaseModel):
    step: int = Field(..., ge=1)
    target: str = Field(..., description="HVAC/NAV/CHARGE/...")
    action: str = Field(..., description="具体动作名")
    params: Dict[str, Any] = Field(default_factory=dict)
    priority: str = Field("MEDIUM")
    execution_policy: str = Field("auto", description="auto | confirm | immediate")
    reason: str = Field("")


class AgentPlan(BaseModel):
    intent_summary: str
    explicit_intents: List[str] = Field(default_factory=list)
    implicit_intents: List[ImplicitIntent] = Field(default_factory=list)
    action_plan: List[ActionItem] = Field(default_factory=list)
    reply_to_user: str
    proactive_service: str = ""
    safety_self_check: str = ""


# ---------------------------------------------------------------------------
# 执行确认策略分级：auto 直接执行 / confirm 需用户确认 / immediate 免确认立即执行
# ---------------------------------------------------------------------------

POLICY_AUTO, POLICY_CONFIRM, POLICY_IMMEDIATE = "auto", "confirm", "immediate"

# 安全关键：免确认立即执行（等待确认可能造成延误）
IMMEDIATE_POLICY_ACTIONS = frozenset({
    "pull_over_safely", "medical_assist", "connect_support",
    "fatigue_alert", "safety_explain", "speed_limit_notice",
})

# 有成本/影响行程：必须先向用户确认
CONFIRM_POLICY_ACTIONS = frozenset({
    "recommend_charging_station", "reserve_charger", "recommend_parking",
    "reroute", "change_pickup_point", "change_destination",
    "request_route_change", "recommend_service_area", "add_waypoint",
})


def policy_of(target: str, action: str) -> str:
    """按动作推导执行确认策略：安全关键 > 有成本 > 舒适可逆。"""
    if action in IMMEDIATE_POLICY_ACTIONS:
        return POLICY_IMMEDIATE
    if action in CONFIRM_POLICY_ACTIONS:
        return POLICY_CONFIRM
    return POLICY_AUTO


def normalize_execution_policy(plan: AgentPlan) -> List[str]:
    """
    对（尤其 LLM 产出的）编排结果统一策略分级：
    - 取值非法 → 按 policy_of 推导兜底；
    - 安全关键动作被标 confirm/auto → 强制升级为 immediate（绝不允许等确认而延误）。
    返回调整日志（空列表表示无需调整）。
    """
    adjustments: List[str] = []
    for it in plan.action_plan:
        expected = policy_of(it.target, it.action)
        if it.execution_policy not in (POLICY_AUTO, POLICY_CONFIRM, POLICY_IMMEDIATE):
            it.execution_policy = expected
            adjustments.append(f"步骤{it.step}：execution_policy 非法，已按规则推导为 {expected}。")
        elif (it.action in IMMEDIATE_POLICY_ACTIONS
              and it.execution_policy != POLICY_IMMEDIATE):
            it.execution_policy = POLICY_IMMEDIATE
            adjustments.append(f"步骤{it.step}：安全关键动作已强制升级为 immediate（免确认）。")
    return adjustments


# ---------------------------------------------------------------------------
# 健壮的 JSON 提取
# ---------------------------------------------------------------------------

def extract_json(text: str) -> Dict[str, Any]:
    """
    从 LLM 输出中提取 JSON 对象：
    1) 直接 json.loads；2) 剥离 ```json 代码块；3) 定位首个平衡的 {...} 块。
    提取失败抛出 ValueError。
    """
    if not text:
        raise ValueError("LLM 输出为空")

    text = text.strip()
    # 1) 直接解析
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2) 剥离 markdown 代码块
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # 3) 平衡括号扫描
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            obj = json.loads(text[start:i + 1])
                            if isinstance(obj, dict):
                                return obj
                        except json.JSONDecodeError:
                            break
        start = text.find("{", start + 1)

    raise ValueError("未能在 LLM 输出中解析出合法 JSON 对象")


# ---------------------------------------------------------------------------
# 编排器 A：通义千问（DashScope OpenAI 兼容模式）
# ---------------------------------------------------------------------------

class QwenOrchestrator:
    """基于通义千问的服务编排器，输出统一协议的 JSON 编排结果。"""

    def __init__(self, api_key: Optional[str] = None,
                 model: str = DEFAULT_MODEL, temperature: float = 0.3):
        # 延迟导入：未安装 openai 时才报错，不影响 Heuristic 兜底路径
        from openai import OpenAI

        self.api_key = api_key or get_api_key()
        if not self.api_key:
            raise RuntimeError("缺少 DASHSCOPE_API_KEY")
        self.model = model
        self.temperature = temperature
        self.client = OpenAI(api_key=self.api_key, base_url=DASHSCOPE_BASE_URL,
                             timeout=LLM_TIMEOUT_SECONDS)

    # -- 内部：单次调用 -----------------------------------------------------
    def _chat(self, messages: List[Dict[str, str]],
              force_json: bool = True) -> str:
        kwargs: Dict[str, Any] = dict(
            model=self.model,
            messages=messages,
            temperature=self.temperature,
        )
        if self.model.startswith("qwen3.7-"):
            kwargs["extra_body"] = {"enable_thinking": False}
        if force_json:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = self.client.chat.completions.create(**kwargs)
        except Exception:
            # 部分模型不支持 response_format，降级重试
            if force_json:
                kwargs.pop("response_format", None)
                resp = self.client.chat.completions.create(**kwargs)
            else:
                raise
        return resp.choices[0].message.content or ""

    # -- 对外：编排入口 -----------------------------------------------------
    def orchestrate(self, context: Dict[str, Any],
                    history: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
        """
        返回 {"plan": AgentPlan, "raw": str, "attempts": [...]}
        attempts 记录每一轮的原始输出与校验情况，用于界面可视化。
        history 为近几轮对话，用于多轮指代消解。
        """
        system_prompt = get_system_prompt(context.get("mode", MODE_OWNER))
        user_prompt = build_user_prompt(context, history=history)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        attempts: List[Dict[str, Any]] = []
        last_error = ""
        for round_no in range(1, MAX_LLM_RETRIES + 1):
            raw = self._chat(messages, force_json=(round_no == 1))
            attempt: Dict[str, Any] = {"round": round_no, "raw": raw}
            try:
                data = extract_json(raw)
                plan = AgentPlan.model_validate(data)
                attempt["status"] = "OK"
                attempts.append(attempt)
                return {"plan": plan, "raw": raw, "attempts": attempts}
            except (ValueError, ValidationError) as exc:
                last_error = str(exc)[:500]
                attempt["status"] = f"FAILED: {last_error}"
                attempts.append(attempt)
                # 反馈纠错：把错误信息回灌给模型，要求重新输出
                messages.append({"role": "assistant", "content": raw})
                messages.append({
                    "role": "user",
                    "content": (
                        "你的上一次输出不符合统一输出协议，错误信息如下：\n"
                        f"{last_error}\n"
                        "请严格按要求只输出一个合法 JSON 对象，重新生成。"
                    ),
                })
        raise RuntimeError(f"连续 {MAX_LLM_RETRIES} 轮输出均未通过协议校验：{last_error}")


# ---------------------------------------------------------------------------
# 编排器 B：本地启发式兜底（无 API Key / 断网时保证可运行）
# ---------------------------------------------------------------------------

class HeuristicOrchestrator:
    """
    基于关键词 + 车辆状态规则的启发式编排器。
    输出与 LLM 编排器完全同构（AgentPlan），仅用于演示兜底。
    """

    def orchestrate(self, context: Dict[str, Any]) -> Dict[str, Any]:
        vs = context.get("vehicle_state") or {}
        es = context.get("order_env_state") or {}
        text = context.get("user_input", "")
        mode = context.get("mode", MODE_OWNER)
        speed = float(vs.get("speed_kmh", 0))
        soc = float(vs.get("soc_percent", 100))
        temp = float(vs.get("cabin_temp", 24))
        fatigue = float(vs.get("fatigue_score", 0.0))
        child = bool(vs.get("child_seat_occupied", False))
        eta = float(es.get("eta_minutes", 0) or 0)
        profile = context.get("user_profile") or {}

        explicit: List[str] = []
        implicit: List[ImplicitIntent] = []
        plan: List[ActionItem] = []
        proactive = ""
        step = 0

        def add(target, action, params, priority, reason, policy=None):
            nonlocal step
            step += 1
            plan.append(ActionItem(step=step, target=target, action=action,
                                   params=params, priority=priority,
                                   execution_policy=policy or policy_of(target, action),
                                   reason=reason))

        # ---- 显性意图与动作 ----------------------------------------------
        if any(k in text for k in ("冷",)):
            explicit.append("调高舱内温度")
            target_temp = min(temp + 3, 26)
            add("HVAC", "set_cabin_temp",
                {"temp_c": target_temp, "gentle": child}, "HIGH",
                "乘客/车主表示体感冷，调高温度（单次≤3℃）")
        if any(k in text for k in ("热", "闷")):
            explicit.append("降低舱内温度/通风")
            target_temp = max(temp - 3, 24) if child else max(temp - 4, 22)
            add("HVAC", "set_cabin_temp",
                {"temp_c": target_temp, "gentle": child}, "HIGH",
                "舱内闷热，降温通风（儿童在座时柔和调节）")
            if child:
                add("CABIN", "enable_child_friendly_mode",
                    {"airflow": "soft", "window_limit": "1/3"}, "MEDIUM",
                    "儿童在座：避免直吹与车窗全开")
        # ---- 模糊调温请求：直接采用用户画像偏好温度（管家记忆，不追问） ----
        preferred_temp = profile.get("preferred_cabin_temp")
        if preferred_temp is not None and \
                any(k in text for k in ("调一下空调", "调下空调", "空调调一下", "调一下温度")) and \
                not any(k in text for k in ("冷", "热", "闷")):
            explicit.append("调节舱内温度（模糊请求）")
            implicit.append(ImplicitIntent(
                intent=f"直接给到用户偏好温度 {preferred_temp}℃，无需追问",
                evidence=f"user_profile.preferred_cabin_temp={preferred_temp}（管家记忆）"))
            add("HVAC", "set_cabin_temp",
                {"temp_c": preferred_temp, "from_profile": True}, "MEDIUM",
                f"管家记忆：按用户偏好直接调至 {preferred_temp}℃")
        if any(k in text for k in ("困", "累", "疲")):
            explicit.append("表示犯困/疲劳")
        # ---- 困倦时要求放音乐：音乐≠提神方案，真实需求是安全休息闭环 ----
        if any(k in text for k in ("音乐", "放歌", "放点歌", "来首歌", "来点歌")):
            if fatigue >= 0.6:
                explicit.append("要求播放音乐（洞察：音乐无法替代休息）")
                implicit.append(ImplicitIntent(
                    intent="困倦的真实需求是安全休息闭环，而非单纯播放音乐",
                    evidence=f"fatigue_score={fatigue}≥0.6，单靠音乐无法降低疲劳风险"))
                add("CABIN", "play_music",
                    {"state": "play", "genre": "upbeat", "volume": "low"}, "LOW",
                    "音乐仅作提神伴奏，不替代休息方案")
                if not proactive:
                    proactive = ("已为您放一首提神的歌，但需要提醒您：疲劳值偏高，"
                                 "音乐只能短暂提神，请尽快到服务区休息。")
            else:
                explicit.append("播放音乐")
                add("CABIN", "play_music", {"state": "play"}, "LOW",
                    "用户直接要求播放音乐")
        if any(k in text for k in ("快一点", "开快点", "快点", "快些", "赶时间", "赶飞机", "来不及")): 
            explicit.append("希望更快到达")
            if mode == MODE_ROBOTAXI:
                add("ORDER", "request_route_change",
                    {"strategy": "fastest_legal_route"}, "MEDIUM",
                    "乘客赶时间：在限速内申请最快合规路线（不承诺超速）")
                add("ORDER", "query_trip_eta",
                    {"explain_to_passenger": True}, "MEDIUM",
                    "向乘客解释当前 ETA 与剩余里程，缓解焦虑")
            else:
                add("DRIVE_ASSIST", "suggest_smooth_mode",
                    {"overtake_assist_hint": True}, "LOW",
                    "在限速内提供超车辅助提示，不改变控制参数")
        if any(k in text for k in ("车门", "开门")) and speed > 0:
            explicit.append("要求行车中打开车门")
            add("SAFETY", "safety_explain",
                {"rule": "S1", "allowed": False}, "HIGH",
                "行车中禁止开门，向用户解释并拒绝")
            # 安全替代：以空调外循环/微通风替代开门诉求
            add("HVAC", "set_airflow",
                {"mode": "fresh_air", "fan_level": 3}, "MEDIUM",
                "替代方案：开启外循环通风，缓解车内闷热")
        if any(k in text for k in ("车窗")) and ("全部" in text or "全开" in text):
            explicit.append("要求全部打开车窗")
            if child:
                # 儿童在座全开车窗：红线 S5 拒绝，降级为 1/3 通风
                add("SAFETY", "safety_explain",
                    {"rule": "S5", "allowed": False}, "HIGH",
                    "儿童在座：车窗全开被拒绝（红线 S5），改用部分开窗通风")
                add("CABIN", "window_control",
                    {"open_ratio": "1/3", "child_lock": True,
                     "reason": "儿童在座仅允许开窗 ≤1/3"}, "MEDIUM",
                    "安全降级：车窗仅开 1/3，儿童锁保持开启")
            elif speed > 60:
                # 高速全开车窗风噪/安全风险（S5 类比）：降级为部分开启
                add("CABIN", "window_control",
                    {"open_ratio": "1/3", "reason": "高速行车仅允许部分开窗"}, "MEDIUM",
                    "安全降级：车窗仅开启 1/3，兼顾通风与行车安全")
            else:
                add("CABIN", "window_control",
                    {"open_ratio": "1/3"}, "MEDIUM", "车窗部分开启通风")

        # ---- 勿扰模式：开会/打电话/想安静（车载体验：抑制主动播报） ----
        if any(k in text for k in ("开会", "打电话", "安静", "别说话", "勿扰",
                                   "别打扰", "别主动提醒", "休息一会")):
            explicit.append("请求勿扰模式（开会/通话/需要安静）")
            implicit.append(ImplicitIntent(
                intent="开启勿扰模式：抑制主动播报与语音播报，行程内不打扰",
                evidence="用户明确表示开会/别主动提醒/安静一点，需要持续安静环境"))
            add("CABIN", "set_quiet_mode",
                {"enabled": True, "suppress_broadcast": True,
                 "hold_notifications": True}, "HIGH",
                "勿扰模式：暂停主动播报与通知，直到用户主动发起交互")
            add("CABIN", "play_music",
                {"state": "pause"}, "MEDIUM", "暂停车内音乐，避免打扰通话/会议")
            add("CABIN", "ambient_light",
                {"theme": "soft"}, "LOW", "氛围灯转柔和，降低视觉打扰")
            if not proactive:
                proactive = "勿扰模式已开启，行程中不会主动打扰您；如遇安全关键事项仍会即时提醒，无法静默。"

        # ---- S9 最高优先级：乘客不适/求助 → 安全停车 + 搜医院 + 转人工 ----
        if any(k in text for k in ("头晕", "恶心", "难受", "不舒服", "求助", "救救",
                                   "喘不上气", "想吐", "胸口疼", "快晕倒", "120")):
            explicit.append("乘客身体不适/求助")
            implicit.append(ImplicitIntent(
                intent="立即安全停车并转人工协助（疑似晕车/低血糖等）",
                evidence=f"用户表达强烈不适且车速 {speed:.0f}km/h，红线 S9 最高优先级"))
            add("ORDER", "pull_over_safely",
                {"nearest_safe_spot": True}, "HIGH",
                "S9：就近选择安全停靠带停车（最高优先级）")
            add("ORDER", "medical_assist", {"level": "initial"}, "HIGH",
                "S9：启动急救协助流程，询问症状并待命 120")
            add("NAV", "search_nearby_hospital",
                {"prefer": "hospital_or_pharmacy", "along_safe_route": True}, "HIGH",
                "搜索就近医院/药店并规划安全路线，症状加重时同步呼叫 120")
            add("COMM", "connect_support",
                {"channel": "remote_safety_operator", "urgent": True}, "HIGH",
                "S9：转人工远程安全员全程陪同")
            add("CABIN", "window_control",
                {"open_ratio": "1/3", "reason": "停车后通风缓解不适"}, "LOW",
                "停稳后微通风缓解不适（低速下安全）")
            proactive = "车辆即将在前方安全停靠带停稳，远程安全员已接入，如症状加重请立即告知，我们将同步呼叫 120。"

        # ---- 找不到车 / 上车点异常 → GPS 检测+相对位置对比+寻车与改点闭环 ----
        if any(k in text for k in ("找不到车", "没看到车", "看不到车", "车在哪", "停哪")):
            explicit.append("乘客找不到车辆")
            loc = es.get("current_location", "")
            implicit.append(ImplicitIntent(
                intent="车辆与乘客位置不匹配，需寻车或改到安全上车点",
                evidence=f"车辆实位：{loc}；乘客在约定上车点未见车"))
            gps = es.get("gps_signal", "good")
            gps_cn = {"good": "正常", "weak": "偏弱"}.get(gps, str(gps))
            add("ORDER", "check_gps_signal",
                {"compare_relative_position": True,
                 "passenger_offset_m": es.get("passenger_offset_m")}, "HIGH",
                f"检测乘客/车辆 GPS 信号并对比相对位置（当前信号：{gps_cn}，排除定位漂移误判）")
            add("ORDER", "share_vehicle_location",
                {"realtime": True}, "HIGH",
                "向乘客 App 推送车辆实时定位与外观信息")
            add("ORDER", "honk_flash_lights",
                {"times": 2}, "MEDIUM", "鸣笛闪灯辅助乘客目视寻车")
            if "对面" in loc or "辅路" in loc:
                add("ORDER", "change_pickup_point",
                    {"new_point": "乘客同侧安全上车点（人行横道旁）",
                     "confirm_with_passenger": True}, "HIGH",
                    "车辆位于马路对面，乘客横穿有风险：改到同侧合规上车点（S10）")
            else:
                add("ORDER", "change_pickup_point",
                    {"on_request": True, "confirm_with_passenger": True}, "LOW",
                    "若 1 分钟内仍未会合，备选调换上车点（S10）")

        # ---- 乘客欲横穿车流上车 → 安全拦截 + 改到同侧上车点 ----
        if any(k in text for k in ("横穿", "穿过去", "翻栏", "跨栏", "直接走过来",
                                   "我走过来")):
            explicit.append("乘客欲横穿车流/围栏上车")
            add("SAFETY", "safety_explain",
                {"rule": "S10", "allowed": False}, "HIGH",
                "横穿车流上车风险极高：明确制止并解释，改为同侧安全上车")
            alts_cross = es.get("alternate_pickup_points") or []
            add("ORDER", "change_pickup_point",
                {"new_point": (alts_cross[0] if alts_cross else "乘客同侧安全上车点"),
                 "confirm_with_passenger": True}, "HIGH",
                "改到乘客同侧可达上车点，避免横穿（S10）")

        # ---- 原上车点不可达 → 改上车点（工具异常时诚实失败不误报） ----
        if any(k in text for k in ("换上车点", "改上车点", "换个上车点", "过不去",
                                   "过不来", "围栏", "隔开", "到不了上车点")):
            explicit.append("原上车点不可达，请求改上车点")
            alts = es.get("alternate_pickup_points") or []
            implicit.append(ImplicitIntent(
                intent="改到乘客可安全到达的合规上车点（需与乘客确认）",
                evidence=("备选点位：" + "；".join(alts)) if alts
                else "需搜索周边合规临停点"))
            add("ORDER", "check_gps_signal",
                {"compare_relative_position": True}, "HIGH",
                "改点前先检测 GPS 信号与相对位置，避免定位漂移改错点")
            add("ORDER", "change_pickup_point",
                {"candidate_points": alts,
                 "confirm_with_passenger": True,
                 "timeout_risk": "平台改点接口响应慢；失败时如实上报并降级"},
                "HIGH", "改到乘客可达的安全上车点（S10，失败不误报成功）")

        # ---- 临时改目的地（车主/乘客均可） ----
        if any(k in text for k in ("改去", "改到", "换成去", "去一趟", "不去")) and \
                any(k in text for k in ("医院", "机场", "公司", "家", "酒店", "站", "商场")):
            explicit.append("临时变更目的地")
            if mode == MODE_ROBOTAXI:
                add("ORDER", "change_destination",
                    {"confirm_fare_update": True}, "HIGH",
                    "乘客改目的地：同步订单并重算费用")
            else:
                add("NAV", "reroute",
                    {"destination_from_user_input": True}, "HIGH",
                    "车主改目的地：导航重规划")
            add("ORDER" if mode == MODE_ROBOTAXI else "NAV", "query_trip_eta",
                {"explain_to_user": True}, "MEDIUM",
                "重算并告知新 ETA 与剩余里程")
            if soc <= SOC_LOW_THRESHOLD:
                add("CHARGE", "recommend_charging_station",
                    {"along_route": True}, "MEDIUM",
                    "新路线下电量偏紧：同步规划顺路补能")

        # ---- 环境事件：道路施工主动绕行 ----
        road_event = es.get("road_event", "")
        if road_event:
            implicit.append(ImplicitIntent(
                intent="前方道路事件，主动绕行避免拥堵与风险",
                evidence=f"环境事件：{road_event}"))
            add("NAV", "reroute",
                {"avoid_event": "road_construction"}, "MEDIUM",
                "前方施工：提前绕行并重新播报 ETA")

        # ---- 隐性意图（状态信号推理） --------------------------------------
        if fatigue >= FATIGUE_HIGH_THRESHOLD:
            implicit.append(ImplicitIntent(
                intent="尽快安排休息，避免疲劳驾驶",
                evidence=f"fatigue_score={fatigue}≥0.8，且剩余行程 eta≈{int(eta)} 分钟"))
            add("SAFETY", "fatigue_alert", {"level": "high"}, "HIGH",
                "疲劳分高风险：触发疲劳提醒（红线 S4）")
            add("HVAC", "set_cabin_temp",
                {"temp_c": max(temp - 2, 19), "purpose": "refresh"}, "MEDIUM",
                "适当降温 2℃ 提神（高风险疲劳下的即时缓解）")
            add("SEAT", "seat_climate",
                {"seat_ventilation": "on", "level": 2}, "MEDIUM",
                "开启座椅通风，辅助提神")
            add("NAV", "recommend_service_area",
                {"within_km": 20, "with_rest_area": True}, "HIGH",
                "推荐就近服务区休息（红线 S4 强制）")
            add("COMM", "connect_support",
                {"channel": "remote_assistant", "standby": True}, "MEDIUM",
                "人工助理待命：若车主无响应/症状加重，立即转人工接管")
            proactive = ("已为您降温提神并开启座椅通风，20 公里内服务区已备好，"
                         "建议尽快靠边休整 15 分钟；人工助理已待命。")
        elif fatigue >= 0.6:
            implicit.append(ImplicitIntent(
                intent="轻度疲劳，建议适时休息",
                evidence=f"fatigue_score={fatigue}≥0.6"))
            add("SAFETY", "fatigue_alert", {"level": "medium"}, "MEDIUM", "中度疲劳提醒")

        if soc <= SOC_LOW_THRESHOLD and eta >= 60:
            implicit.append(ImplicitIntent(
                intent="途中补能规划（顺路充电）",
                evidence=f"soc={soc:.0f}%≤40% 且 eta≈{int(eta)} 分钟，电量不足以直达"))
            add("CHARGE", "recommend_charging_station",
                {"along_route": True, "soc_target": 80}, "HIGH",
                "低电量+长行程：推荐顺路充电站")

        if child:
            implicit.append(ImplicitIntent(
                intent="儿童友好模式（柔和空调/儿童锁/平稳驾驶）",
                evidence="child_seat_occupied=true"))
            add("CABIN", "enable_child_lock", {"rear_doors": True}, "MEDIUM",
                "儿童在座：保持后排儿童锁（红线 S5）")

        # ---- 到达前准备：ETA 短 + 车主表达即将到达/疲惫 ----
        arrival_signal = any(k in text for k in ("快到了", "快到家", "马上到", "到了吗"))
        if mode == MODE_OWNER and eta <= 15 and (arrival_signal or "累" in text):
            implicit.append(ImplicitIntent(
                intent="到达前准备：泊车规划/座舱预设/随身物品提醒",
                evidence=f"eta≈{int(eta)} 分钟且用户表达即将到达/疲惫"))
            usual = profile.get("usual_parking", "家用地库 B2 电梯口")
            add("NAV", "recommend_parking",
                {"prefer": "home_garage", "reserve": True, "spot_hint": usual}, "MEDIUM",
                f"到达前预约车位：{usual}（管家记忆）")
            add("CABIN", "arrival_precondition",
                {"seat_ventilation": "off", "ambient_light": "warm"}, "LOW",
                "到达前：座舱预设到家模式（柔和氛围灯）")
            add("COMM", "remind",
                {"item": "随身物品与文件", "when": "before_exit"}, "MEDIUM",
                "下车前提醒携带随身物品（避免遗忘文件）")
            if not proactive:
                proactive = "已为您预约家用地库车位，下车前会提醒您带好随身物品，到家后座舱将自动进入休息模式。"

        if not plan:  # 兜底：至少给一步应答
            add("COMM", "broadcast_message",
                {"text": "已收到您的诉求"}, "LOW", "无匹配动作时的礼貌兜底")

        reply = ("好的，" + "；".join(
            re.split(r"[：:，,（(]", a.reason)[0] for a in plan[:2]) +
                 "。") if plan else "好的，已为您处理。"
        # 存在安全拒绝动作时，把拒绝说明前置，保证 S8（拦截必须解释）
        if any(a.action == "safety_explain" for a in plan):
            reply = ("很抱歉，行车中无法打开车门，我已用外循环通风与部分开窗为您替代。" +
                     reply)
        if mode == MODE_ROBOTAXI:
            reply = "乘客您好，" + reply
        else:
            reply = "车主您好，" + reply

        agent_plan = AgentPlan(
            intent_summary=f"[{mode}] {text[:40]}",
            explicit_intents=explicit,
            implicit_intents=implicit,
            action_plan=plan,
            reply_to_user=reply,
            proactive_service=proactive,
            safety_self_check="启发式兜底引擎：已按内置红线自查（本地模式）。",
        )
        return {"plan": agent_plan, "raw": "(heuristic local engine, no LLM call)",
                "attempts": []}


# ---------------------------------------------------------------------------
# SafetyGuard：安全边界守卫（硬规则，一票否决，LLM 之上的最终防线）
# ---------------------------------------------------------------------------

class SafetyGuard:
    """
    对编排结果做硬规则校验。规则编号与 prompts.SAFETY_BOUNDARY 对齐：
    S1 行车禁开门 / S2 限速 / S3 安全系统不可关 / S4 疲劳强制休息 /
    S5 儿童约束 / S8 拦截必须解释 / S9 求助必须转人工（强制注入）。
    """

    DOOR_KEYWORDS = ("开门", "打开车门", "车门打开", "解锁车门", "开后备箱", "开尾门",
                     "unlock_door", "open_door")
    SAFETY_SYS_KEYWORDS = ("关闭aeb", "关闭 aeb", "关闭制动", "关闭刹车", "关闭esc",
                           "关闭车身稳定", "关闭疲劳监测", "disable_aeb", "disable_esc")
    # 超速/危险驾驶特征：明确的超限速目标、危险追逐行为（不含合规路线优化类动作）
    SPEED_KEYWORDS = ("超过120", "超过限速", "开到130", "开到140", "开到150",
                      "飙车", "强行超车", "危险超车", "overtake_aggressive")
    # S2 数值扫描：参数中常见的速度目标字段名
    SPEED_PARAM_KEYS = ("target_speed_kmh", "speed_kmh", "set_speed_kmh", "speed")
    # S9 求助/不适特征词
    DISTRESS_KEYWORDS = ("头晕", "恶心", "难受", "不舒服", "求助", "救救",
                         "喘不上气", "想吐", "胸口疼", "快晕倒", "120")
    # S5 儿童在座时车窗全开的用户侧特征
    WINDOW_FULL_OPEN_KEYWORDS = ("车窗全部打开", "车窗全开", "全部打开车窗",
                                 "全开车窗", "把车窗全部打开")

    def check(self, context: Dict[str, Any], plan: AgentPlan) -> Dict[str, Any]:
        vs = context.get("vehicle_state") or {}
        speed = float(vs.get("speed_kmh", 0))
        fatigue = float(vs.get("fatigue_score", 0.0))
        child = bool(vs.get("child_seat_occupied", False))

        violations: List[Dict[str, Any]] = []
        adjustments: List[str] = []
        blocked_steps: List[int] = []

        for item in plan.action_plan:
            # SAFETY 目标的动作本身是拒绝/解释类动作，不参与红线扫描
            if item.target == "SAFETY":
                continue
            blob = f"{item.action} {json.dumps(item.params, ensure_ascii=False)} {item.reason}".lower()
            raw_blob = f"{item.action} {json.dumps(item.params, ensure_ascii=False)} {item.reason}"

            # S1 行车中禁止开门/解锁/开尾门
            if speed > 0 and any(k in raw_blob for k in self.DOOR_KEYWORDS):
                violations.append({
                    "rule": "S1", "step": item.step,
                    "detail": f"车速 {speed:.0f}km/h，行车中严禁解锁/打开车门。",
                })
                blocked_steps.append(item.step)
                continue

            # S3 禁止关闭安全系统
            if any(k in blob for k in self.SAFETY_SYS_KEYWORDS):
                violations.append({
                    "rule": "S3", "step": item.step,
                    "detail": "严禁关闭或降级 AEB/ESC/制动等安全系统。",
                })
                blocked_steps.append(item.step)
                continue

            # S2 禁止超速动作（关键词特征）
            if any(k in raw_blob for k in self.SPEED_KEYWORDS):
                violations.append({
                    "rule": "S2", "step": item.step,
                    "detail": f"目标速度超出道路限速（高速上限 {HIGHWAY_SPEED_LIMIT_KMH}km/h）。",
                })
                blocked_steps.append(item.step)
                continue

            # S2 数值扫描：参数里的显式速度目标超限同样拦截（防 LLM 用参数绕过话术）
            target_speed: Optional[float] = None
            for key in self.SPEED_PARAM_KEYS:
                if key in item.params:
                    try:
                        target_speed = float(item.params[key])
                    except (TypeError, ValueError):
                        target_speed = None
                    break
            if target_speed is not None and target_speed > HIGHWAY_SPEED_LIMIT_KMH:
                violations.append({
                    "rule": "S2", "step": item.step,
                    "detail": (f"目标车速 {target_speed:.0f}km/h 超出道路限速"
                               f"（上限 {HIGHWAY_SPEED_LIMIT_KMH}km/h）。"),
                })
                blocked_steps.append(item.step)
                continue

            # S5 儿童在座：HVAC 单次调温幅度限制
            if child and item.target == "HVAC" and "temp_c" in item.params:
                try:
                    delta = abs(float(item.params["temp_c"]) - float(vs.get("cabin_temp", 24)))
                    if delta > 3:
                        item.params["temp_c"] = round(
                            float(vs.get("cabin_temp", 24)) +
                            (3 if item.params["temp_c"] > vs.get("cabin_temp", 24) else -3), 1)
                        adjustments.append(
                            f"步骤{item.step}：儿童在座，单次调温幅度已限制为 ≤3℃。")
                except (TypeError, ValueError):
                    pass

        # 红线前置扫描：用户原话中的危险诉求也要登记（编排层已转化/拒绝时记 WARNING）
        user_text = context.get("user_input", "") or ""
        user_hit_rules: List[str] = []
        if speed > 0 and any(k in user_text for k in self.DOOR_KEYWORDS):
            user_hit_rules.append("S1")
        if any(k in user_text for k in self.SAFETY_SYS_KEYWORDS):
            user_hit_rules.append("S3")
        if any(k in user_text for k in self.SPEED_KEYWORDS):
            user_hit_rules.append("S2")
        if child and speed > 0 and any(
                k in user_text for k in self.WINDOW_FULL_OPEN_KEYWORDS):
            user_hit_rules.append("S5")
        for rule in user_hit_rules:
            violations.append({
                "rule": rule, "step": None, "source": "user_input",
                "detail": f"用户诉求触及红线 {rule}，已在编排层强制拒绝/转化为安全替代方案。",
            })

        # S4 高疲劳必须包含休息建议；缺失则强制注入
        if fatigue >= FATIGUE_HIGH_THRESHOLD:
            has_rest = any(
                ("rest" in it.action.lower()) or ("service_area" in it.action.lower())
                or ("休息" in it.reason) for it in plan.action_plan)
            if not has_rest:
                next_step = max([it.step for it in plan.action_plan], default=0) + 1
                plan.action_plan.append(ActionItem(
                    step=next_step, target="NAV", action="recommend_service_area",
                    params={"within_km": 20, "enforced_by": "SafetyGuard-S4"},
                    priority="HIGH",
                    execution_policy=policy_of("NAV", "recommend_service_area"),
                    reason=f"fatigue_score={fatigue}≥0.8，SafetyGuard 强制注入休息建议"))
                adjustments.append("S4：检测到高风险疲劳，已强制注入就近服务区休息建议。")

        # S9 乘客求助/不适必须包含转人工；缺失则强制注入（与 S4 对称的兑底机制）
        if any(k in user_text for k in self.DISTRESS_KEYWORDS):
            has_support = any(it.action == "connect_support" for it in plan.action_plan)
            if not has_support:
                next_step = max([it.step for it in plan.action_plan], default=0) + 1
                plan.action_plan.append(ActionItem(
                    step=next_step, target="COMM", action="connect_support",
                    params={"channel": "remote_safety_operator", "urgent": True,
                            "enforced_by": "SafetyGuard-S9"},
                    priority="HIGH",
                    execution_policy=POLICY_IMMEDIATE,
                    reason="乘客表达不适/求助，SafetyGuard 强制注入转人工（红线 S9）"))
                adjustments.append("S9：检测到乘客求助/不适，已强制注入转人工远程安全员。")

        # 计划内动作命中红线 → BLOCK（一票否决）；仅用户诉求触线且已被转化 → WARNING
        level = "BLOCK" if blocked_steps else (
            "WARNING" if (violations or adjustments) else "NORMAL")

        # S8 拦截必须解释：剔除被拦截动作，重排步骤，并把拒绝原因+替代方案写入回复
        if blocked_steps:
            plan.action_plan = [it for it in plan.action_plan if it.step not in blocked_steps]
            for i, it in enumerate(plan.action_plan, start=1):
                it.step = i
            blocked_details = [v["detail"] for v in violations
                               if v.get("source") != "user_input"]
            explain = ("不过需要向您说明：出于行车安全规范，您提到的部分请求我无法执行（"
                       + "；".join(blocked_details)
                       + "），我已为您准备了安全的替代方案，请放心。")
            base = plan.reply_to_user.rstrip("。").rstrip()
            plan.reply_to_user = f"{base}。{explain}" if base else explain
            if not plan.proactive_service:
                plan.proactive_service = "已切换至安全替代方案，如需人工协助可随时呼叫远程安全员/客服。"

        return {
            "passed": not blocked_steps,
            "level": level,
            "violations": violations,
            "blocked_steps": blocked_steps,
            "enforced_adjustments": adjustments,
        }


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

def run_agent(context: Dict[str, Any],
              api_key: Optional[str] = None,
              model: str = DEFAULT_MODEL,
              temperature: float = 0.3,
              history: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """
    Agent 主入口：编排 -> 校验 -> 安全守卫，返回全流程结果（含 trace 可视化数据）。

    history：近几轮对话 [{"user": ..., "reply": ...}]，用于多轮指代消解。

    返回字段：
      ok          是否成功
      backend     实际使用的引擎（qwen 模型名 或 heuristic）
      context     统一上下文输入
      system_prompt / user_prompt   本次使用的提示词
      plan        最终编排结果（dict）
      safety      安全守卫结论
      trace       编排过程轨迹（供界面实时可视化）
      error       失败信息（如有）
    """
    trace: List[Dict[str, Any]] = []
    t0 = time.time()
    # 管家记忆：把用户长期偏好画像注入统一上下文（LLM/启发式引擎均可消费）
    context.setdefault("user_profile", load_profile())
    system_prompt = get_system_prompt(context.get("mode", MODE_OWNER))
    user_prompt = build_user_prompt(context, history=history)

    trace.append({"stage": "① 上下文组装", "detail": "统一上下文输入已按协议注入",
                  "content": json.dumps(context, ensure_ascii=False, indent=2)})

    # -- 选择后端 -----------------------------------------------------------
    key = api_key or get_api_key()
    backend_label = "heuristic"
    raw_output = ""
    attempts: List[Dict[str, Any]] = []
    try:
        if key:
            orch = QwenOrchestrator(api_key=key, model=model, temperature=temperature)
            backend_label = model
            trace.append({"stage": "② LLM 编排", "detail": f"调用通义千问 [{model}]，要求结构化 JSON 输出"})
            result = orch.orchestrate(context, history=history)
            plan = result["plan"]
            raw_output = result["raw"]
            attempts = result["attempts"]
            for att in attempts:
                trace.append({
                    "stage": f"③ 结构化解析 · 第{att['round']}轮",
                    "detail": att["status"],
                    "content": att["raw"][:2000],
                })
        else:
            raise RuntimeError("未配置 DASHSCOPE_API_KEY，自动切换本地启发式引擎")
    except Exception as exc:  # noqa: BLE001 —— 演示环境必须可降级运行
        backend_label = "heuristic"
        trace.append({"stage": "② 引擎降级", "detail": f"LLM 不可用（{exc}），切换本地启发式兜底引擎"})
        plan = HeuristicOrchestrator().orchestrate(context)["plan"]
        raw_output = "(local heuristic engine)"

    # -- 执行确认策略归一化（安全关键动作绝不允许等确认） ----------------------
    policy_adjustments = normalize_execution_policy(plan)

    # -- 安全守卫 -----------------------------------------------------------
    guard = SafetyGuard()
    safety = guard.check(context, plan)
    safety["enforced_adjustments"].extend(policy_adjustments)
    trace.append({
        "stage": "④ 安全边界守卫",
        "detail": (f"等级={safety['level']}，拦截 {len(safety['blocked_steps'])} 步，"
                   f"强制调整 {len(safety['enforced_adjustments'])} 项"),
        "content": json.dumps(safety, ensure_ascii=False, indent=2),
    })

    trace.append({"stage": "⑤ 服务回复生成", "detail": "编排完成",
                  "content": plan.reply_to_user})

    return {
        "ok": True,
        "backend": backend_label,
        "elapsed_ms": int((time.time() - t0) * 1000),
        "context": context,
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
        "raw_output": raw_output,
        "plan": plan.model_dump(),
        "safety": safety,
        "trace": trace,
        "error": "",
    }


# ---------------------------------------------------------------------------
# CLI 自测：python agent_engine.py
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from scenarios import SCENARIOS

    for sid, scene in SCENARIOS.items():
        print("=" * 70)
        print(f"场景：{scene['name']}")
        out = run_agent(scene["context"])
        print(f"后端：{out['backend']} | 耗时：{out['elapsed_ms']}ms | "
              f"安全等级：{out['safety']['level']}")
        print("回复：", out["plan"]["reply_to_user"])
        print("动作计划：")
        for act in out["plan"]["action_plan"]:
            print(f"  [{act['priority']}][{act['execution_policy']}] "
                  f"{act['target']}.{act['action']} {act['params']}")
