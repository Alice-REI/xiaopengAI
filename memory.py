# -*- coding: utf-8 -*-
"""
memory.py
=========
小鹏 AI 出行服务管家 —— 用户长期偏好记忆。

「管家」与「助手」的分水岭在于记忆：管得久了，就懂你。
本模块以 JSON 文件持久化用户画像（常设温度、常用车位、座椅偏好等），
跨场景、跨会话生效，并在编排时注入上下文、执行后回写更新。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict

PROFILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            ".xpeng_profile.json")

# 初始画像：可视为车主账户开通时的默认偏好
DEFAULT_PROFILE: Dict[str, Any] = {
    "preferred_cabin_temp": 23.0,
    "usual_parking": "家用地库 B2 电梯口",
    "seat_preference": "主驾座椅按摩·低档",
    "quiet_hours": "23:00-07:00 免主动播报",
    "memory_notes": [],   # 最近 5 条记忆更新日志，用于演示"管家在成长"
}


def load_profile() -> Dict[str, Any]:
    """读取用户画像；文件缺失/损坏时回落默认画像。"""
    try:
        with open(PROFILE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        merged = dict(DEFAULT_PROFILE)
        merged.update({k: v for k, v in data.items() if k in DEFAULT_PROFILE})
        return merged
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULT_PROFILE)


def save_profile(profile: Dict[str, Any]) -> None:
    """持久化用户画像（写失败静默降级，不阻断主流程）。"""
    try:
        with open(PROFILE_PATH, "w", encoding="utf-8") as fh:
            json.dump(profile, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def remember(key: str, value: Any, note: str = "") -> Dict[str, Any]:
    """
    记住一条偏好并持久化。

    例如：remember("preferred_cabin_temp", 25.0,
                    "车主在亲子出行场景中手动调至 25℃")
    """
    profile = load_profile()
    profile[key] = value
    stamp = time.strftime("%H:%M:%S")
    entry = f"[{stamp}] {note or f'{key} → {value}'}"
    notes = profile.setdefault("memory_notes", [])
    notes.insert(0, entry)
    profile["memory_notes"] = notes[:5]
    save_profile(profile)
    return profile


def reset_profile() -> Dict[str, Any]:
    """恢复出厂画像（演示用）。"""
    save_profile(dict(DEFAULT_PROFILE))
    return dict(DEFAULT_PROFILE)
