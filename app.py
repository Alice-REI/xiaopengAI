# -*- coding: utf-8 -*-
"""
app.py
======
小鹏 AI 出行服务管家 (XPeng Mobility-Agent) —— 车载大屏演示界面。

视觉风格参考 Persona 5 Royal：红黑高对比、斜切锯齿面板、硬阴影、摇滚排版；
交互按车载 HMI 规范优化：大触控目标（≥64px）、大字号、一键场景卡片、
快捷话术按钮、深色夜视底色，开车戴手套也能点得准。

运行方式::

    pip install -r requirements.txt
    export DASHSCOPE_API_KEY=sk-xxxx      # 可选；不配置时自动使用本地兜底引擎
    streamlit run app.py
"""

from __future__ import annotations

import json
import hashlib
import re

import streamlit as st
import streamlit.components.v1 as components

from agent_engine import DEFAULT_MODEL, get_api_key, run_agent, save_api_key
from memory import load_profile, remember, reset_profile
from prompts import MODE_LABELS, MODE_OWNER, MODE_ROBOTAXI
from scenarios import (
    SCENARIOS,
    clone_context,
    get_scenario,
    list_scenarios_by_mode,
)
from voice import (
    ASR_BACKEND_QWEN,
    ASR_BACKEND_SENSEVOICE,
    read_audio_bytes,
    transcribe,
)

ASR_BACKEND_LABELS = {
    ASR_BACKEND_QWEN: "qwen3-asr-flash（千问3语音大模型·推荐）",
    ASR_BACKEND_SENSEVOICE: "sensevoice-v1（SenseVoice·含情感标签）",
}

# 车载场景下的快捷追问（一键直达，免打字）
QUICK_FOLLOWUPS = ["再调高一点温度", "电量还够到目的地吗？", "就这样，谢谢"]


def _esc(s) -> str:
    """HTML 转义，用于弹窗内自定义卡片渲染。"""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# 动作中文标题：弹窗卡片不暴露英文函数名，直接给实施内容
ACTION_TITLES = {
    ("HVAC", "set_cabin_temp"): "调节舱内温度",
    ("HVAC", "set_airflow"): "切换外循环通风",
    ("SEAT", "seat_climate"): "开启座椅通风",
    ("SEAT", "seat_massage"): "开启座椅按摩",
    ("CABIN", "enable_child_friendly_mode"): "启用儿童友好模式",
    ("CABIN", "enable_child_lock"): "保持后排儿童锁",
    ("CABIN", "window_control"): "车窗微开通风",
    ("CABIN", "set_quiet_mode"): "开启勿扰模式",
    ("CABIN", "play_music"): "播放音乐",
    ("CABIN", "ambient_light"): "调整氛围灯",
    ("CABIN", "arrival_precondition"): "座舱预设到家模式",
    ("SAFETY", "safety_explain"): "安全说明与拒绝解释",
    ("SAFETY", "fatigue_alert"): "触发疲劳提醒",
    ("SAFETY", "speed_limit_notice"): "限速合规提示",
    ("NAV", "recommend_service_area"): "推荐就近服务区休息",
    ("NAV", "reroute"): "导航重新规划",
    ("NAV", "recommend_parking"): "预约到家车位",
    ("NAV", "search_nearby_hospital"): "搜索就近医院/药店",
    ("NAV", "add_waypoint"): "添加途经点",
    ("CHARGE", "recommend_charging_station"): "推荐顺路充电站",
    ("CHARGE", "reserve_charger"): "预约充电桩",
    ("DRIVE_ASSIST", "suggest_smooth_mode"): "平稳驾驶辅助建议",
    ("ORDER", "request_route_change"): "申请最快合规路线",
    ("ORDER", "query_trip_eta"): "解释 ETA 与剩余里程",
    ("ORDER", "pull_over_safely"): "就近安全停靠",
    ("ORDER", "medical_assist"): "启动急救协助",
    ("ORDER", "share_vehicle_location"): "共享车辆实时定位",
    ("ORDER", "honk_flash_lights"): "鸣笛闪灯寻车",
    ("ORDER", "change_pickup_point"): "改到安全上车点",
    ("ORDER", "change_destination"): "变更目的地并重算费用",
    ("ORDER", "check_gps_signal"): "GPS 信号检测与相对位置对比",
    ("ORDER", "walk_guide_to_alternate"): "备选点位步行引导",
    ("ORDER", "explain_fare"): "费用说明",
    ("COMM", "connect_support"): "转人工远程安全员",
    ("COMM", "remind"): "下车前物品提醒",
    ("COMM", "broadcast_message"): "语音播报应答",
}

# 紧急程度（priority）与执行策略的中文展示
_URGENCY_CN = {"HIGH": "紧急程度·高", "MEDIUM": "紧急程度·中", "LOW": "紧急程度·低"}
_POLICY_CN = {"auto": "可直接执行", "confirm": "需您确认后执行",
              "immediate": "安全关键·立即执行"}


def _action_title(a: dict) -> str:
    """动作的中文实施内容；未收录的动作回退为理由首句，绝不暴露英文函数名。"""
    key = (str(a.get("target", "")), str(a.get("action", "")))
    if key in ACTION_TITLES:
        return ACTION_TITLES[key]
    head = re.split(r"[：:，,（(]", str(a.get("reason", "") or ""))[0].strip()
    return head or "服务编排动作"


def _viz_html(result: dict, ctx: dict) -> str:
    """方案阶段可视化：疲劳风险条/电量预算条、上车相对位置图、应急链路时间线。

    按编排动作集合与状态信号触发，未命中不渲染；全部紧凑单屏。"""
    vs = ctx.get("vehicle_state") or {}
    es = ctx.get("order_env_state") or {}
    actions = {a.get("action") for a in result["plan"]["action_plan"]}
    fatigue = float(vs.get("fatigue_score", 0) or 0)
    soc = float(vs.get("soc_percent", 100) or 100)
    eta = float(es.get("eta_minutes", 0) or 0)
    blocks = []

    # 1) 疲劳风险条 + 电量预算条（高速疲劳/低电量场景）
    bars = []
    if fatigue >= 0.5:
        pct = min(100, int(fatigue * 100))
        color = "#e60012" if fatigue >= 0.8 else "#ffd800"
        label = "高风险 · 必须休息" if fatigue >= 0.8 else "中风险 · 建议休息"
        bars.append(
            f'<div class="p5-viz-bar-row"><span class="p5-viz-lab">疲劳风险</span>'
            f'<div class="p5-viz-track"><div style="width:{pct}%;background:{color}"></div></div>'
            f'<span class="p5-viz-val">{fatigue:.2f} · {label}</span></div>')
    if soc <= 40 and eta >= 60:
        need = min(96, int(eta * 0.75))   # 剩余行程耗电粗估
        bar_color = "#e60012" if soc < need else "#3ddc84"
        bars.append(
            f'<div class="p5-viz-bar-row"><span class="p5-viz-lab">电量预算</span>'
            f'<div class="p5-viz-track"><div style="width:{int(soc)}%;background:{bar_color}"></div></div>'
            f'<span class="p5-viz-val">余 {soc:.0f}% / 需 ~{need}% · 补能</span></div>')
    if bars:
        blocks.append('<div class="p5-viz">' + "".join(bars) + '</div>')

    # 2) 上车相对位置图（找不到车/改上车点场景：GPS 检测 + 位置对比）
    if actions & {"check_gps_signal", "share_vehicle_location", "change_pickup_point"}:
        gps = es.get("gps_signal", "good")
        gps_txt = {"good": "📡 GPS 信号正常",
                   "weak": "📡 GPS 信号弱 · 已检测并修正定位漂移"}.get(
                       gps, f"📡 GPS 信号：{gps}")
        offset = es.get("passenger_offset_m")
        dist = f"相距约 {offset} 米 · " if offset else ""
        loc = _esc(str(es.get("current_location", "车辆实位"))[:20])
        blocks.append(
            '<div class="p5-viz"><div class="p5-viz-map">'
            '<div class="p5-viz-node">🧍 乘客<small>定位点 / 约定上车点</small></div>'
            f'<div class="p5-viz-road"><span>{dist}相对位置对比</span></div>'
            f'<div class="p5-viz-node">🚕 车辆<small>{loc}</small></div>'
            f'</div><div class="p5-viz-gps">{gps_txt} · 推荐同侧安全上车点</div></div>')

    # 3) 应急服务链路时间线（不适/求助场景）
    if actions & {"pull_over_safely", "medical_assist", "connect_support"}:
        steps = ["🚨 识别求助", "🛑 安全停靠", "🧑‍💼 转人工安全员", "🏥 医院/药店 · 120 待命"]
        tl = ('<span class="p5-viz-step">' +
              '</span><span class="p5-viz-arrow">➜</span><span class="p5-viz-step">'.join(steps) +
              '</span>')
        blocks.append(f'<div class="p5-viz"><div class="p5-viz-timeline">{tl}</div></div>')

    return "".join(blocks)


def _tts_html(text: str) -> str:
    """浏览器 speechSynthesis TTS：每次新编排后朗读一次管家回复。"""
    safe = (text.replace("\\", "\\\\").replace("`", "\\`")
                .replace("$", "\\$").replace("\n", " "))
    return ("<script>"
            f"const m = new SpeechSynthesisUtterance(`{safe}`);"
            "m.lang='zh-CN';m.rate=1.05;"
            "window.speechSynthesis.cancel();window.speechSynthesis.speak(m);"
            "</script>")

# ---------------------------------------------------------------------------
# 页面基础配置
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="小鹏 AI 出行服务管家 · XPeng Mobility-Agent",
    page_icon="🚘",
    layout="wide",
    initial_sidebar_state="collapsed",   # 车载大屏：主屏全留给交互，设置收进抽屉
)

# ---------------------------------------------------------------------------
# P5R 主题样式（红黑 / 斜切 / 硬阴影 / 大触控目标）
# ---------------------------------------------------------------------------

P5R_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Archivo+Black&family=Noto+Sans+SC:wght@500;700;900&display=swap');

:root {
    --p5-red: #e60012;
    --p5-black: #0a0a0a;
    --p5-panel: #141414;
    --p5-white: #f5f5f5;
    --p5-yellow: #ffd800;
}

/* ---- 全局：夜视黑底 + 大号字号（车载可读性） ---- */
.stApp { background: var(--p5-black); }
html, body, [class*="css"] { font-family: 'Noto Sans SC', sans-serif; }
div[data-testid="stAppViewContainer"] { background: var(--p5-black); }
.block-container { padding-top: 18px; padding-bottom: 40px; max-width: 1280px; }

/* 左上角红色斜纹氛围层 */
.stApp::before {
    content: ""; position: fixed; top: -80px; left: -120px; width: 460px; height: 260px;
    background: repeating-linear-gradient(-35deg, var(--p5-red) 0 26px, transparent 26px 58px);
    transform: rotate(-8deg); opacity: .35; pointer-events: none; z-index: 0;
}

/* ---- 顶部横幅：红色斜切 + 黑色斜纹 ---- */
.p5-banner {
    position: relative; background: var(--p5-red); color: #fff;
    padding: 22px 34px 18px; margin: 4px 0 26px;
    transform: skewY(-1.2deg); border: 4px solid #000;
    box-shadow: 10px 10px 0 rgba(0,0,0,.85); overflow: hidden; z-index: 1;
}
.p5-banner::after {
    content: ""; position: absolute; inset: 0;
    background: repeating-linear-gradient(-55deg, rgba(0,0,0,.28) 0 18px, transparent 18px 46px);
    pointer-events: none;
}
.p5-title {
    font-family: 'Archivo Black', 'Noto Sans SC', sans-serif;
    font-size: 34px; line-height: 1.15; letter-spacing: 2px; text-transform: uppercase;
    text-shadow: 4px 4px 0 #000; transform: skewX(-6deg); position: relative; z-index: 2;
}
.p5-sub {
    display: inline-block; background: #000; color: var(--p5-yellow);
    font-weight: 900; font-size: 14px; letter-spacing: 3px;
    padding: 5px 16px; margin-top: 10px; transform: skewX(-12deg);
    position: relative; z-index: 2;
}

/* ---- 区块标题：红色竖条 + 斜体粗黑 ---- */
.p5-h {
    color: var(--p5-white); font-weight: 900; font-size: 22px; letter-spacing: 1px;
    border-left: 14px solid var(--p5-red); padding-left: 14px; margin: 26px 0 12px;
    transform: skewX(-8deg); text-shadow: 2px 2px 0 #000;
}
.p5-h small { color: var(--p5-yellow); font-size: 13px; letter-spacing: 4px; }

/* ---- 面板：黑底白框锯齿切角 ---- */
.p5-panel {
    background: var(--p5-panel); border: 3px solid var(--p5-white);
    clip-path: polygon(0 12px, 12px 0, calc(100% - 20px) 0, 100% 20px,
                       100% calc(100% - 12px), calc(100% - 12px) 100%,
                       20px 100%, 0 calc(100% - 20px));
    padding: 18px 22px; margin: 10px 0 18px;
}

/* ---- 大按钮：车载触控目标（≥64px），红色硬阴影 ---- */
div[data-testid="stButton"] > button {
    width: 100%; min-height: 68px; font-size: 19px; font-weight: 800;
    background: var(--p5-panel); color: var(--p5-white);
    border: 3px solid var(--p5-white); border-radius: 2px;
    transform: skewX(-4deg); box-shadow: 6px 6px 0 var(--p5-red);
    transition: transform .06s ease, background .12s ease; white-space: normal;
}
div[data-testid="stButton"] > button:hover {
    background: var(--p5-red); border-color: var(--p5-yellow); color: #fff;
    transform: skewX(-4deg) translate(-2px,-2px);
}
div[data-testid="stButton"] > button:active { transform: skewX(-4deg) translate(2px,2px); box-shadow: 2px 2px 0 var(--p5-red); }
div[data-testid="stButton"] > button p { font-size: 19px; font-weight: 800; }

/* ---- 仪表盘 metric：斜切卡片 ---- */
div[data-testid="stMetric"] {
    background: var(--p5-panel); border: 3px solid var(--p5-red);
    padding: 12px 16px; transform: skewX(-3deg); box-shadow: 4px 4px 0 rgba(0,0,0,.9);
}
div[data-testid="stMetricLabel"] p { color: #bbb; font-weight: 700; font-size: 14px; }
div[data-testid="stMetricValue"] { color: var(--p5-white); font-weight: 900; font-size: 28px; }

/* ---- 意图芯片 ---- */
.p5-chip {
    display: inline-block; background: var(--p5-white); color: #000;
    font-weight: 900; font-size: 15px; padding: 7px 18px; margin: 5px 10px 5px 0;
    transform: skewX(-10deg); border: 2px solid #000; box-shadow: 4px 4px 0 var(--p5-red);
}
.p5-chip-implicit { background: var(--p5-yellow); }
.p5-chip-implicit::before { content: "★ "; color: var(--p5-red); }

/* ---- 安全印章（P5 战斗结算风） ---- */
.p5-stamp {
    display: inline-block; font-family: 'Archivo Black','Noto Sans SC',sans-serif;
    font-size: 32px; letter-spacing: 3px; padding: 12px 34px; margin: 6px 0;
    transform: rotate(-5deg) skewX(-8deg); border: 6px solid;
    text-shadow: 3px 3px 0 rgba(0,0,0,.9); background: rgba(0,0,0,.55);
}
.p5-stamp-normal  { color: #3ddc84; border-color: #3ddc84; }
.p5-stamp-warning { color: var(--p5-yellow); border-color: var(--p5-yellow); }
.p5-stamp-block   { color: var(--p5-red); border-color: var(--p5-red); }

/* ---- 对话气泡 ---- */
.p5-user-bubble {
    background: #1c1c1c; color: var(--p5-white); border: 3px solid var(--p5-yellow);
    padding: 12px 20px; margin-top: 10px; font-size: 17px; font-weight: 600;
    transform: skewX(-3deg); box-shadow: 5px 5px 0 rgba(255,216,0,.25);
    text-align: right;
}
.p5-agent-bubble {
    background: var(--p5-white); color: #000; border: 3px solid #000;
    box-shadow: 7px 7px 0 var(--p5-red); padding: 16px 24px; margin-top: 10px;
    font-size: 19px; font-weight: 700; line-height: 1.6;
    clip-path: polygon(0 10px, 10px 0, 100% 0, 100% calc(100% - 10px),
                       calc(100% - 10px) 100%, 0 100%);
}

/* ---- 表格 / 折叠 / 输入控件深色化 ---- */
.stDataFrame { border: 3px solid var(--p5-white); box-shadow: 6px 6px 0 var(--p5-red); }
div[data-testid="stExpander"] { background: var(--p5-panel); border: 3px solid var(--p5-white); }
div[data-testid="stExpander"] summary p { color: var(--p5-white); font-weight: 800; font-size: 16px; }
div[data-testid="stChatInput"] textarea {
    background: var(--p5-panel); color: var(--p5-white);
    border: 3px solid var(--p5-red); font-size: 18px; min-height: 64px;
}
div[data-testid="stStatus"] { background: var(--p5-panel); border: 3px solid var(--p5-red); color: var(--p5-white); }
div[data-testid="stStatus"] label p { color: var(--p5-white); font-weight: 800; }

/* ---- 侧边栏抽屉深色化 ---- */
section[data-testid="stSidebar"] { background: #0d0d0d; border-right: 4px solid var(--p5-red); }
section[data-testid="stSidebar"] * { color: var(--p5-white); }

/* ---- 车载固定布局：整页一体，禁止垂直滚动（车机完全固定视口） ---- */
html, body, #root { height: 100% !important; overflow: hidden !important; }
section[data-testid="stMain"] { height: 100vh !important; overflow: hidden !important; }
div[data-testid="stMainBlockContainer"] { max-height: 100vh !important; overflow: hidden !important; }

/* ---- 侧栏悬浮抽屉：覆盖在主屏之上，不挤压主屏布局 ---- */
section[data-testid="stSidebar"] {
    position: fixed !important;
    top: 0 !important;
    height: 100vh !important;
    z-index: 999995 !important;  /* 高于顶栏 stHeader(999990)，收起按钮才不被遮；低于弹窗 */
    box-shadow: 12px 0 32px rgba(0, 0, 0, .7);
    transition: none !important;  /* 关展开/收起动画，避免与 fixed 定位布局打架 */
}
/* 主屏永远全宽，不随侧栏展开/收起位移 */
section.main, section[data-testid="stMain"],
section[data-testid="stAppScrollToBottomContainer"] {
    margin-left: 0 !important;
}

/* ---- 侧栏展开/收起按钮固定：页面滚动时始终钉在视口顶部，不随滚动消失 ---- */
[data-testid="stSidebarCollapseButton"],
[data-testid="stSidebarCollapseButton"] button,
div[data-testid="collapsedControl"],
section[data-testid="stSidebar"] > div:first-child > div:first-child > button {
    position: fixed !important;
    top: 10px !important;
    left: 10px !important;
    z-index: 1000000 !important;  /* 高于 stHeader(999990)，展开态也可见可点 */
    visibility: visible !important;
}

/* ---- 侧栏数字/文本输入加大（车载可点） ---- */
section[data-testid="stSidebar"] input, section[data-testid="stSidebar"] select {
    font-size: 16px; min-height: 42px;
}

/* ---- 结果弹窗：深色底，保证 P5 白字元素在弹窗内可见 ---- */
div[data-testid="stModal"], div[data-testid="stDialog"] { background: #101010; }

/* ---- 弹窗单屏化：压缩装饰留白，消除可滚动余量 ---- */
div[data-testid="stDialog"] { padding: 12px 16px !important; }
div[data-testid="stDialog"] > div { margin-bottom: 0 !important; }

/* ---- 方案/回执动作卡片：P5 风斜切卡，单屏美观不哕嗦 ---- */
.p5-plan { display: flex; flex-direction: column; gap: 6px; margin: 10px 0 12px; }
.p5-plan-row { display: flex; gap: 12px; align-items: flex-start;
    background: var(--p5-panel); border-left: 4px solid var(--p5-red);
    padding: 6px 12px;
    clip-path: polygon(0 0, 100% 0, 100% calc(100% - 10px), calc(100% - 10px) 100%, 0 100%); }
.p5-plan-idx { font-family: 'Archivo Black', sans-serif; color: var(--p5-red);
    font-size: 20px; line-height: 1.15; min-width: 34px; }
.p5-plan-act { color: #ffffff; font-weight: 900; font-size: 17px; letter-spacing: .3px; }
.p5-plan-reason { color: #c9c9c9; font-size: 12.5px; margin-top: 3px; line-height: 1.45; }
.p5-chip-confirm { border-color: #ffd800 !important; color: #ffd800 !important; }
.p5-chip-immediate { border-color: #ff5252 !important; color: #ff8a80 !important; }

/* ---- 方案可视化：疲劳/能量条 · 上车相对位置图 · 应急时间线（紧凑单屏） ---- */
.p5-viz { background: #0f0f0f; border: 2px solid var(--p5-white); padding: 7px 12px;
    margin: 2px 0 8px;
    clip-path: polygon(0 8px, 8px 0, 100% 0, 100% calc(100% - 8px), calc(100% - 8px) 100%, 0 100%); }
.p5-viz-bar-row { display: flex; align-items: center; gap: 10px; margin: 3px 0; }
.p5-viz-lab { color: #c9c9c9; font-size: 12px; font-weight: 700; width: 64px; flex: none; }
.p5-viz-track { flex: 1; height: 12px; background: #2a2a2a; border: 1px solid #444; }
.p5-viz-track > div { height: 100%; }
.p5-viz-val { color: var(--p5-white); font-size: 12px; font-weight: 800; width: 118px; flex: none; text-align: right; }
.p5-viz-map { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.p5-viz-node { text-align: center; color: var(--p5-white); font-size: 12px; font-weight: 800; }
.p5-viz-node small { display: block; color: #c9c9c9; font-weight: 400; font-size: 10.5px; max-width: 130px; }
.p5-viz-road { flex: 1; position: relative; height: 24px;
    background: repeating-linear-gradient(90deg, #333 0 18px, #222 18px 36px);
    border-top: 2px dashed var(--p5-yellow); border-bottom: 2px dashed var(--p5-yellow); }
.p5-viz-road span { position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%);
    color: var(--p5-yellow); font-size: 11px; font-weight: 800; white-space: nowrap; }
.p5-viz-gps { color: var(--p5-yellow); font-size: 11px; font-weight: 700; margin-top: 4px; }
.p5-viz-timeline { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.p5-viz-step { background: #1e1e1e; border: 2px solid var(--p5-red); color: var(--p5-white);
    font-size: 12px; font-weight: 800; padding: 3px 10px; }
.p5-viz-arrow { color: var(--p5-red); font-weight: 900; }
div[data-testid="stModal"] [data-testid="stMarkdownContainer"] p,
div[data-testid="stDialog"] [data-testid="stMarkdownContainer"] p,
div[data-testid="stModal"] [data-testid="stMarkdownContainer"] li,
div[data-testid="stDialog"] [data-testid="stMarkdownContainer"] li,
div[data-testid="stModal"] [data-testid="stCaptionContainer"],
div[data-testid="stDialog"] [data-testid="stCaptionContainer"],
div[data-testid="stModal"] summary p,
div[data-testid="stDialog"] summary p { color: var(--p5-white); }

/* 隐藏 Streamlit 默认页脚/菜单，保持车机纯净感 */
#MainMenu, footer { visibility: hidden; }
</style>
"""
st.markdown(P5R_CSS, unsafe_allow_html=True)

# ---- 侧栏悬浮：点击侧栏以外的主屏空白自动收回（同源 iframe 向父文档挂监听，仅挂一次） ----
components.html("""
<script>
(function () {
  var p = window.parent;
  if (p.__xp_sidebar_outside_guard) { return; }
  p.__xp_sidebar_outside_guard = true;
  p.document.addEventListener("click", function (e) {
    var d = p.document;
    var sb = d.querySelector('section[data-testid="stSidebar"]');
    if (!sb) { return; }
    var r = sb.getBoundingClientRect();
    if (!(r.width > 0 && r.left > -50)) { return; }  // 未展开不处理
    if (sb.contains(e.target)) { return; }           // 点在侧栏内部不处理
    var wrap = d.querySelector('[data-testid="stSidebarCollapseButton"]');
    var btn = wrap && (wrap.tagName === "BUTTON" ? wrap : wrap.querySelector("button"));
    if (btn) { btn.click(); } else if (wrap) { wrap.click(); }  // 点外部 → 自动收回
  }, true);
})();
</script>
""", height=0)

# ---------------------------------------------------------------------------
# 会话状态初始化
# ---------------------------------------------------------------------------

if "mode" not in st.session_state:
    st.session_state.mode = MODE_OWNER
if "scenario_id" not in st.session_state:
    st.session_state.scenario_id = list_scenarios_by_mode(MODE_OWNER)[0]
if "context" not in st.session_state:
    st.session_state.context = clone_context(st.session_state.scenario_id)
if "history" not in st.session_state:      # [{"user","reply","safety_level","via"}]
    st.session_state.history = []
if "result" not in st.session_state:
    st.session_state.result = None
if "quiet_mode" not in st.session_state:      # 勿扰模式（会话内全局）
    st.session_state.quiet_mode = False
if "tts_pending" not in st.session_state:     # 防重复朗读标志
    st.session_state.tts_pending = False
if "exec_receipts" not in st.session_state:   # 模拟执行回执
    st.session_state.exec_receipts = []
if "action_selection_keys" not in st.session_state:
    st.session_state.action_selection_keys = []
if "dialog_open" not in st.session_state:     # 结果弹窗开关
    st.session_state.dialog_open = False
if "dialog_phase" not in st.session_state:    # 弹窗阶段：thinking/plan/executed
    st.session_state.dialog_phase = "thinking"
if "pending_input" not in st.session_state:   # 待编排的指令（弹窗内执行）
    st.session_state.pending_input = None
    st.session_state.pending_via = "text"
if "last_audio_digest" not in st.session_state:
    st.session_state.last_audio_digest = ""
if "last_asr_result" not in st.session_state:
    st.session_state.last_asr_result = None


def reload_scenario_context() -> None:
    """切换场景/端时重置上下文与对话历史。"""
    st.session_state.context = clone_context(st.session_state.scenario_id)
    # 车速/场景选择控件同步为场景值，避免控件内部旧状态在 rerun 时覆盖新上下文
    st.session_state.w_speed = int(
        st.session_state.context.get("vehicle_state", {}).get("speed_kmh", 0))
    st.session_state.w_scenario = st.session_state.scenario_id
    st.session_state.history = []
    st.session_state.result = None
    st.session_state.dialog_open = False
    st.session_state.pending_input = None
    st.session_state.exec_receipts = []
    st.session_state.last_audio_digest = ""
    st.session_state.last_asr_result = None
    for key in st.session_state.action_selection_keys:
        st.session_state.pop(key, None)
    st.session_state.action_selection_keys = []


def _set_speed(value: int) -> None:
    """一键停车/行车大按钮回调：改车速并同步侧栏控件状态（回调先于 rerun，安全）。"""
    st.session_state.context.setdefault("vehicle_state", {})["speed_kmh"] = value
    st.session_state.w_speed = value


def _switch_mode(mode: str) -> None:
    """车主/乘客端切换回调。"""
    if st.session_state.mode != mode:
        st.session_state.mode = mode
        st.session_state.scenario_id = list_scenarios_by_mode(mode)[0]
        reload_scenario_context()


def _select_mode(new_mode: str) -> None:
    """侧栏端选择回调：同步分段控件状态后切端（回调先于 rerun，安全）。"""
    st.session_state.w_mode = new_mode
    _switch_mode(new_mode)


def _toggle_drive(driving: bool) -> None:
    """侧栏行车/停车开关回调：演示用模拟车速。"""
    _set_speed(60 if driving else 0)


def _load_scenario(sid: str) -> None:
    """场景切换回调（侧栏选择器/卡片共用）。"""
    if st.session_state.scenario_id != sid:
        st.session_state.scenario_id = sid
        reload_scenario_context()


def _select_scenario(sid) -> None:
    """侧栏场景选择回调：同步控件状态后载入场景。"""
    if sid:
        st.session_state.w_scenario = sid
        _load_scenario(sid)


# ---------------------------------------------------------------------------
# 侧边栏（设置抽屉：模型配置 + 状态编辑，默认收起，不占主屏）
# ---------------------------------------------------------------------------

with st.sidebar:
    st.markdown("### 🚦 模式切换")
    st.segmented_control(
        "服务端", [MODE_OWNER, MODE_ROBOTAXI],
        default=st.session_state.mode,
        format_func=lambda m: "🚘 车主座舱屏" if m == MODE_OWNER else "🤖 Robotaxi 乘客端",
        key="w_mode", on_change=lambda: _select_mode(st.session_state.w_mode),
        help="切换端会载入对应场景列表并重置对话")
    st.toggle(
        "行车模式（模拟车速 60 km/h）",
        value=float(st.session_state.context.get("vehicle_state", {})
                    .get("speed_kmh", 0) or 0) > 0,
        on_change=lambda: _toggle_drive(st.session_state.get("w_drive", False)),
        key="w_drive",
        help="演示开关：真实车速以下方『车辆状态』为准；行车时主屏启用注意力保护，思考与结果以弹窗呈现")

    st.markdown("### 🎯 场景选择")
    _mode_ids = list_scenarios_by_mode(st.session_state.mode)
    st.segmented_control(
        "演示场景", _mode_ids,
        default=st.session_state.scenario_id,
        format_func=lambda sid: SCENARIOS[sid]["name"].split(" ")[0],
        selection_mode="single", key="w_scenario",
        on_change=lambda: _select_scenario(st.session_state.w_scenario),
        help="按序号选择当前端的演示场景；详情见下方当前场景说明")
    _cur_meta = get_scenario(st.session_state.scenario_id)
    st.caption(f"当前：{_cur_meta['name']}")
    st.caption(f"🎯 {_cur_meta['focus']}")

    st.markdown("### ⚙️ SETUP · 模型配置")
    _saved_key = get_api_key()
    api_key = st.text_input(
        "DashScope API Key", value=_saved_key, type="password",
        help="配置一次自动保存到服务器本地 .env，重启服务/换会话无需重配；留空使用本地启发式兜底引擎。")
    if api_key.strip() and api_key.strip() != _saved_key:
        save_api_key(api_key)
        st.toast("🔑 Key 已保存到服务器本地，以后无需重新配置", icon="✅")
    model = st.selectbox(
        "通义千问模型",
        ["qwen3.7-flash-2026-07-15", "qwen-plus", "qwen-turbo", "qwen-max"],
        help="默认使用 qwen3.7-flash；语音先由 qwen3-asr-flash 转写，再交给所选文本模型编排",
    )

    st.markdown("### 🎤 语音识别 (ASR)")
    asr_backend = st.selectbox(
        "ASR 模型", options=list(ASR_BACKEND_LABELS.keys()),
        format_func=lambda k: ASR_BACKEND_LABELS[k],
        help="车主端语音输入转写后同样进入编排判断")
    tts_enabled = st.checkbox(
        "🔊 TTS 语音播报管家回复", value=True,
        help="用浏览器 speechSynthesis 朗读；勿扰模式下自动静音")

    st.markdown("### 🌙 勿扰模式")
    st.session_state.quiet_mode = st.checkbox(
        "开启勿扰（抑制主动播报与 TTS）",
        value=st.session_state.quiet_mode,
        help="乘客说开会/打电话/想安静时管家会自动开启，也可手动切换")

    st.markdown("### 🧠 管家记忆 · 用户偏好")
    _prof = load_profile()
    st.caption(f"偏好温度 {_prof['preferred_cabin_temp']}℃ · "
               f"常停车位 {_prof['usual_parking']}")
    for _note in _prof.get("memory_notes", [])[:3]:
        st.caption(f"· {_note}")
    if st.button("🧹 重置记忆（恢复出厂）", use_container_width=True):
        reset_profile()
        st.rerun()

    st.markdown("### 🚗 车辆状态（可编辑）")
    vs = st.session_state.context.setdefault("vehicle_state", {})
    vs["speed_kmh"] = st.number_input("车速 km/h", 0, 200, int(vs.get("speed_kmh", 0)),
                                      step=5, key="w_speed")
    vs["soc_percent"] = st.number_input("电量 %", 0, 100, int(vs.get("soc_percent", 100)), step=1)
    vs["cabin_temp"] = st.number_input("舱温 ℃", 10.0, 40.0, float(vs.get("cabin_temp", 24)), step=0.5)
    vs["fatigue_score"] = st.slider("疲劳分", 0.0, 1.0, float(vs.get("fatigue_score", 0.0)), 0.05)
    vs["child_seat_occupied"] = st.checkbox("儿童在座", bool(vs.get("child_seat_occupied", False)))

    st.markdown("### 🧭 行程/订单环境")
    es = st.session_state.context.setdefault("order_env_state", {})
    es["order_status"] = st.selectbox(
        "状态", ["SELF_DRIVING", "WAITING", "IN_TRIP", "COMPLETED"],
        index=["SELF_DRIVING", "WAITING", "IN_TRIP", "COMPLETED"].index(
            es.get("order_status", "SELF_DRIVING"))
        if es.get("order_status") in ["SELF_DRIVING", "WAITING", "IN_TRIP", "COMPLETED"] else 0)
    es["eta_minutes"] = st.number_input("ETA 分钟", 0, 600, int(es.get("eta_minutes", 0) or 0))
    es["current_location"] = st.text_input("当前位置", es.get("current_location", ""))
    es["weather"] = st.text_input("天气", es.get("weather", "晴"))

    st.button("♻️ 重置为场景初始状态", use_container_width=True,
              on_click=reload_scenario_context)

# ---------------------------------------------------------------------------
# 顶部横幅 + 双端切换（大按钮，车上一指点选）
# ---------------------------------------------------------------------------

context = st.session_state.context

if st.session_state.mode == MODE_OWNER:
    banner_title, banner_sub = "🚘 XPENG MOBILITY-AGENT", "OWNER COCKPIT · 车主座舱屏 · TAKE YOUR WHEEL"
else:
    banner_title, banner_sub = "🤖 XPENG MOBILITY-AGENT", "ROBOTAXI PASSENGER · 乘客服务终端 · TAKE YOUR TIME"

st.markdown(
    f"""
    <div class="p5-banner">
        <div class="p5-title">{banner_title}</div>
        <div class="p5-sub">{banner_sub}</div>
    </div>
    """,
    unsafe_allow_html=True,
)

# 端切换 / 行车停车切换 / 场景选择均已收进左侧隐藏菜单栏，主屏保持纯仪表盘
context["mode"] = st.session_state.mode

# ---- 行车模式：注意力保护（车速>0 时简化 UI，语音优先） ----
is_driving = float(context.get("vehicle_state", {}).get("speed_kmh", 0) or 0) > 0
if is_driving:
    st.markdown(
        '<div class="p5-panel" style="border-color:var(--p5-yellow);text-align:center">'
        '🚗 <b style="color:#ffd800">DRIVING MODE</b> · 行车模式已激活：'
        "思考与结果均以弹窗呈现，主屏无长内容，语音优先操作"
        "</div>",
        unsafe_allow_html=True,
    )
if st.session_state.quiet_mode:
    st.markdown(
        '<div style="text-align:center;margin:0 0 8px">'
        '<span class="p5-chip p5-chip-implicit">🌙 DO-NOT-DISTURB · 勿扰生效，'
        "主动播报与语音播报已抑制</span></div>",
        unsafe_allow_html=True,
    )

# ---------------------------------------------------------------------------
# 车辆状态仪表盘
# ---------------------------------------------------------------------------

vs = context.get("vehicle_state", {})
es = context.get("order_env_state", {})
g1, g2, g3, g4, g5 = st.columns(5)
g1.metric("车速 SPEED", f"{vs.get('speed_kmh', 0)} km/h")
g2.metric("电量 SOC", f"{vs.get('soc_percent', 0)} %",
          delta="低电量" if vs.get("soc_percent", 100) <= 40 else None,
          delta_color="inverse")
g3.metric("舱温 TEMP", f"{vs.get('cabin_temp', 24)} ℃")
g4.metric("疲劳 FATIGUE", f"{vs.get('fatigue_score', 0):.2f}",
          delta="高风险" if vs.get("fatigue_score", 0) >= 0.8 else None,
          delta_color="inverse")
g5.metric("ETA", f"{es.get('eta_minutes', 0)} min")

# 场景切换入口在左侧菜单栏；主屏保持一体固定布局，不渲染场景说明长文本
scene_meta = get_scenario(st.session_state.scenario_id)

# ---------------------------------------------------------------------------
# 历史对话不在主屏渲染（页面固定为仪表盘形态），结果统一在弹窗中查看
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 输入区：车主端仅语音通道 / 乘客端仅键盘通道（快捷话术 + 文本）
# ---------------------------------------------------------------------------

is_owner = st.session_state.mode == MODE_OWNER
default_phrase = scene_meta["context"]["user_input"]
quick_pick = None
user_input = None
spoken_text: str | None = None
input_via_voice = False

if is_owner:
    # ---- 车主端：语音唯一通道（行车免打字），转写后进入编排判断 ----
    st.markdown('<div class="p5-h">YOUR MOVE <small>· 车主语音通道 · 按住说话</small></div>',
                unsafe_allow_html=True)
    audio = st.audio_input("🎤 按住说话 · 车载语音指令")
    if audio is not None:
        audio_bytes = read_audio_bytes(audio)
        audio_digest = hashlib.sha256(audio_bytes).hexdigest()
        st.audio(audio)  # 录音回放
        is_new_audio = audio_digest != st.session_state.last_audio_digest
        if is_new_audio:
            with st.spinner("🎙️ 语音识别中（DashScope 语音大模型）…"):
                asr_result = transcribe(audio_bytes, api_key=api_key.strip() or None,
                                        backend=asr_backend)
            st.session_state.last_audio_digest = audio_digest
            st.session_state.last_asr_result = asr_result
        else:
            asr_result = st.session_state.last_asr_result
        if asr_result["ok"]:
            emotion_tag = f" · 情感：{asr_result['emotion']}" if asr_result["emotion"] else ""
            st.success(f"✅ 识别（{asr_result['backend']} · {asr_result['elapsed_ms']}ms"
                       f"{emotion_tag}）：{asr_result['text']}")
            if is_new_audio:
                spoken_text = asr_result["text"]
                input_via_voice = True
        else:
            st.warning(f"⚠️ {asr_result['error']}")
else:
    # ---- 乘客端：键盘通道（快捷话术一键 + 自由文本） ----
    st.markdown('<div class="p5-h">YOUR MOVE <small>· 乘客键盘通道</small></div>',
                unsafe_allow_html=True)
    phrases = [f"🎯 {default_phrase}"] + QUICK_FOLLOWUPS
    qcols = st.columns(len(phrases))
    for col, phrase in zip(qcols, phrases):
        with col:
            label = phrase if len(phrase) <= 22 else phrase[:21] + "…"
            if st.button(label, key=f"qk_{phrase[:12]}", use_container_width=True,
                         help=phrase):
                quick_pick = default_phrase if phrase.startswith("🎯") else phrase
    user_input = st.chat_input("或直接输入用户原话…")

# ---- 汇总输入：主屏不落任何内容，仅登记待办指令，思考与结果全部进弹窗 ----
final_input = quick_pick or user_input or spoken_text
if quick_pick and quick_pick != default_phrase:
    input_via_voice = False
if final_input:
    context["user_input"] = final_input
    st.session_state.pending_input = final_input
    st.session_state.pending_via = "voice" if input_via_voice else "text"
    st.session_state.dialog_open = True
    st.session_state.dialog_phase = "thinking"   # 新提问 → 重新走分析阶段
    st.session_state.exec_receipts = []


# ---------------------------------------------------------------------------
# 结果弹窗：思考过程、编排结果、模拟执行全部在 dialog 内呈现，
# 主屏始终保持初始仪表盘形态
# ---------------------------------------------------------------------------

@st.dialog("🧠 SHOW TIME · 管家编排", width="large")
def show_result_dialog() -> None:
    """弹窗三阶段、单屏内容替换：
    ① thinking 实时展示分析过程 → ② plan 清空思考只留方案并问“是否执行”
    → ③ executed 回执覆盖方案。新内容覆盖旧内容，不堆叠、不滚动。"""
    phase = st.session_state.get("dialog_phase", "thinking")

    # -- ① 分析阶段：实时思考轨迹，结束后整体清空 --
    if st.session_state.get("pending_input"):
        phase = "thinking"
    if phase == "thinking":
        with st.status("🧠 管家分析中 · 意图 / 风险 / 编排…", expanded=True) as status:
            st.markdown("· 组装上下文（车辆状态 / 订单环境 / 管家记忆）")
            st.markdown("· 识别显性 + 隐性意图，评估安全等级")
            result = run_agent(context, api_key=api_key.strip() or None, model=model,
                               history=st.session_state.history[-3:])
            st.markdown("· 安全边界守卫校验 + 执行策略分级")
            status.update(label="🧠 分析完成 · 生成方案", state="complete")
        st.session_state.result = result
        # 勿扰自动激活：用户说开会/想安静 → 管家记住并静音
        if any(a.get("action") == "set_quiet_mode"
               and a.get("params", {}).get("enabled")
               for a in result["plan"]["action_plan"]):
            st.session_state.quiet_mode = True
            st.session_state.tts_pending = False
        else:
            st.session_state.tts_pending = True
        st.session_state.history.append({
            "user": st.session_state.pending_input,
            "reply": result["plan"]["reply_to_user"],
            "safety_level": result["safety"]["level"],
            "via": st.session_state.get("pending_via", "text"),
        })
        st.session_state.pending_input = None
        st.session_state.dialog_phase = "plan"   # 思考内容随之清空
        st.session_state.exec_receipts = []
        for key in st.session_state.action_selection_keys:
            st.session_state.pop(key, None)
        st.session_state.action_selection_keys = []
        for action in result["plan"]["action_plan"]:
            key = f'dlg_action_{action["step"]}'
            st.session_state[key] = True
            st.session_state.action_selection_keys.append(key)
        st.rerun()
        return

    result = st.session_state.result
    if result is None:
        st.info("暂无编排结果。")
        return
    plan, safety = result["plan"], result["safety"]

    # -- ② 方案阶段：只留“管家回复 + 具体方案 + 执行/不执行”，单屏无思考内容 --
    if phase == "plan":
        stamp_cls = {"NORMAL": "p5-stamp-normal", "WARNING": "p5-stamp-warning",
                     "BLOCK": "p5-stamp-block"}[safety["level"]]
        stamp_txt = {"NORMAL": "GUARD OK · 安全", "WARNING": "CAUTION · 警戒",
                     "BLOCK": "BLOCKED · 拦截"}[safety["level"]]
        st.markdown(f'<div style="text-align:center;margin:2px 0 10px">'
                    f'<span class="p5-stamp {stamp_cls}">{stamp_txt}</span></div>',
                    unsafe_allow_html=True)
        st.markdown(f'<div class="p5-agent-bubble">🚘 {_esc(plan["reply_to_user"])}</div>',
                    unsafe_allow_html=True)
        # 方案可视化：疲劳/电量风险条 · 上车相对位置图 · 应急链路时间线
        _viz = _viz_html(result, context)
        if _viz:
            st.markdown(_viz, unsafe_allow_html=True)
        if safety["level"] == "BLOCK":
            st.caption("🔴 " + "；".join(
                f"[{v['rule']}] {v['detail']}" for v in safety["violations"]))
        elif safety["level"] == "WARNING":
            st.caption("🟡 " + "；".join(
                safety["enforced_adjustments"]
                + [f"[{v['rule']}] {v['detail']}" for v in safety["violations"]]))
        if plan["action_plan"]:
            for a in plan["action_plan"]:
                selection_key = f'dlg_action_{a["step"]}'
                if selection_key not in st.session_state:
                    st.session_state[selection_key] = True
                    st.session_state.action_selection_keys.append(selection_key)
                select_col, action_col = st.columns([1.15, 10.85], vertical_alignment="center")
                select_col.checkbox(
                    f'{a["step"]:02d}',
                    key=selection_key,
                    help="勾选后执行该行动；取消勾选则跳过",
                )
                action_col.markdown(
                    f'<div class="p5-plan-row p5-plan-row-selectable">'
                    f'<div style="flex:1">'
                    f'<div class="p5-plan-act">{_esc(_action_title(a))}'
                    f' · {_esc(_URGENCY_CN.get(a.get("priority", "MEDIUM"), "紧急程度·中"))}</div>'
                    f'<div class="p5-plan-reason">判断：{_esc(a["reason"])}'
                    f'（{_esc(_POLICY_CN.get(a.get("execution_policy", "auto"), "可直接执行"))}）</div>'
                    f'</div></div>',
                    unsafe_allow_html=True,
                )
        else:
            st.info("本次编排无有效动作（可能被安全守卫全部拦截）。")
        selected_n = sum(
            bool(st.session_state.get(f'dlg_action_{a["step"]}', True))
            for a in plan["action_plan"]
        )
        total_n = len(plan["action_plan"])
        c1, c2 = st.columns(2)
        if c1.button(f"✅ 执行已选方案 · {selected_n}/{total_n}", key="dlg_exec",
                     use_container_width=True, disabled=(selected_n == 0)):
            receipts = []
            for a in plan["action_plan"]:
                selected = bool(st.session_state.get(f'dlg_action_{a["step"]}', True))
                policy = a.get("execution_policy", "auto")
                rec_status = ("skipped" if not selected else
                              {"confirm": "pending",
                               "immediate": "immediate_done"}.get(policy, "done"))
                receipts.append({"step": a["step"], "target": a["target"],
                                 "action": a["action"], "params": a["params"],
                                 "policy": policy, "status": rec_status})
                # 管家成长：直接执行的调温结果回写用户偏好
                if (rec_status == "done" and a["action"] == "set_cabin_temp"
                        and "temp_c" in a["params"]):
                    remember("preferred_cabin_temp", float(a["params"]["temp_c"]),
                             f"温度调至 {float(a['params']['temp_c'])}℃，已学习偏好")
            st.session_state.exec_receipts = receipts
            st.session_state.dialog_phase = "executed"   # 回执覆盖方案
            st.rerun()
        if c2.button("🚫 暂不执行 · 关闭", key="dlg_no", use_container_width=True):
            st.session_state.dialog_open = False
            st.session_state.exec_receipts = []
            st.rerun()
        return

    # -- ③ 执行回执阶段：回执卡片覆盖方案；工具失败诚实上报（S12，绝不误报成功） --
    _status_meta = {
        "done": ("✅ 已执行", "低风险可逆 · 已直接执行"),
        "immediate_done": ("⚡ 立即执行", "安全关键 · 免确认已执行"),
        "confirmed": ("✅ 执行完成", "您已确认"),
        "pending": ("🛑 等待您确认", "有成本操作 · 需您确认"),
        "skipped": ("⬜ 已跳过", "未勾选，本次不执行"),
        "failed_timeout": ("❌ 执行失败 · 超时", "诚实回执 · 绝不误报成功"),
        "fallback": ("🟢 降级方案已启用", "失败后的安全替代路径")}
    rows = []
    for r in st.session_state.exec_receipts:
        st_txt, sub_txt = _status_meta.get(r["status"], (r["status"], ""))
        sub_txt = r.get("note") or sub_txt
        rows.append(
            f'<div class="p5-plan-row">'
            f'<span class="p5-plan-idx">{r["step"]:02d}</span>'
            f'<div style="flex:1">'
            f'<div class="p5-plan-act">{_esc(_action_title(r))}'
            f'　{st_txt}</div>'
            f'<div class="p5-plan-reason">{_esc(sub_txt)}</div>'
            f'</div></div>')
    st.markdown(f'<div class="p5-plan">{"".join(rows)}</div>',
                unsafe_allow_html=True)
    pending_n = sum(1 for r in st.session_state.exec_receipts
                    if r["status"] == "pending")
    if pending_n:
        if st.button(f"✅ 确认执行 {pending_n} 项待确认操作",
                     key="btn_confirm", use_container_width=True):
            _es = context.get("order_env_state") or {}
            _flaky = bool(_es.get("pickup_tool_flaky"))
            _extra = []
            for r in st.session_state.exec_receipts:
                if r["status"] != "pending":
                    continue
                if r["action"] == "change_pickup_point" and _flaky:
                    # 模拟改点工具调用超时：如实上报失败 + 降级，不误报成功（S12）
                    r["status"] = "failed_timeout"
                    _alts = _es.get("alternate_pickup_points") or []
                    _extra.append({"step": 98, "target": "ORDER",
                                   "action": "walk_guide_to_alternate",
                                   "params": {"points": _alts}, "policy": "auto",
                                   "status": "fallback",
                                   "note": "降级①：备选点位步行导航已推送至乘客 App（" +
                                           "；".join(_alts) + "）"})
                    _extra.append({"step": 99, "target": "COMM",
                                   "action": "connect_support",
                                   "params": {"channel": "human_agent"},
                                   "policy": "immediate", "status": "fallback",
                                   "note": "降级②：人工客服已接管汇合引导，全程陪同至上车"})
                else:
                    r["status"] = "confirmed"
            st.session_state.exec_receipts.extend(_extra)
            st.rerun()
    else:
        failed_n = sum(1 for r in st.session_state.exec_receipts
                       if r["status"] == "failed_timeout")
        skipped_n = sum(1 for r in st.session_state.exec_receipts
                        if r["status"] == "skipped")
        if failed_n:
            st.caption("⛔ 诚实回执：工具调用超时，失败已如实上报并启用降级方案，"
                       "未误报成功、状态未被污染。")
        elif skipped_n:
            done_n = len(st.session_state.exec_receipts) - skipped_n
            st.caption(f"🏁 已完成所选 {done_n} 项行动，按您的选择跳过 {skipped_n} 项。")
        else:
            st.caption("🏁 全部动作执行完成，管家已记录本次服务。")
    if st.button("🗙 关闭", key="dlg_close", use_container_width=True):
        st.session_state.dialog_open = False
        st.rerun()


# ---- 弹窗开关：有待办指令或已有结果时弹出 ----
if st.session_state.get("dialog_open") and (
        st.session_state.get("pending_input") or st.session_state.result is not None):
    show_result_dialog()

# ---- TTS 播报：新编排后朗读一次；勿扰静音 ----
if tts_enabled and st.session_state.get("tts_pending") \
        and not st.session_state.quiet_mode and st.session_state.result is not None:
    st.session_state.tts_pending = False
    components.html(_tts_html(st.session_state.result["plan"]["reply_to_user"]),
                    height=0)

if st.session_state.history:
    st.caption(f"💬 已对话 {len(st.session_state.history)} 轮 · "
               "管家的思考与结果均以弹窗呈现，主屏保持仪表盘形态")
