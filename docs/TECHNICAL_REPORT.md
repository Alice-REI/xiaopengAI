# 小鹏 AI 出行服务管家（XPeng Mobility-Agent）技术方案报告

> Qoder码力星期四 · 小鹏 AI 出行Agent 大赛 · 技术方案报告
> 建议转 PDF 时控制在 10 页以内（A4，正文 10.5pt）。

---

## 1. 方案总览

### 1.1 设计哲学：编排，而非造轮子

本作品严格遵循赛题定位：**不实现语音识别模型、不实现底层车控、不实现自动驾驶算法**。
系统假设座舱与 Robotaxi 平台已具备完整的基础能力（空调、座椅、导航、充电、订单、
客服、安全员通道），Agent 的唯一职责是在这些能力之上完成三件事：

1. **洞察**：读懂用户一句指令背后的真实意图（含没说出口的隐性需求）；
2. **编排**：把意图转化为一组有序、带优先级、可解释的既有服务调用；
3. **守界**：在儿童安全、疲劳驾驶、危险诉求、乘客求助等关键时刻守住安全边界。

### 1.2 系统架构

```
┌────────────────────────────────────────────────────────────┐
│              Streamlit 双端演示层（app.py）                  │
│   车主座舱屏主题 / Robotaxi 乘客端主题 · 编排轨迹实时可视化      │
└───────────────┬────────────────────────────┬───────────────┘
                │ 文本输入                     │ 🎤 语音输入
                │                             ▼
                │                 ┌──────────────────────┐
                │                 │ voice.py 语音识别服务层 │
                │                 │ qwen3-asr-flash（默认） │
                │                 │ sensevoice-v1（备选）   │
                │                 └──────────┬───────────┘
                ▼                            ▼
┌────────────────────────────────────────────────────────────┐
│             Agent 编排引擎（agent_engine.py）                │
│                                                            │
│  统一上下文协议 ──▶ QwenOrchestrator（qwen3.7-flash）         │
│        │            │  结构化 JSON + Pydantic 校验           │
│        │            │  失败 → 错误回灌重试（≤3 轮）            │
│        │            ▼                                      │
│        │       HeuristicOrchestrator（无 Key/断网兜底）       │
│        │            │                                      │
│        ▼            ▼                                      │
│  ┌──────────────────────────────────────────┐              │
│  │ SafetyGuard 安全边界守卫（代码层硬规则）      │              │
│  │ 关键词+数值扫描 → 拦截/降级/强制注入/必解释    │              │
│  └──────────────────────────────────────────┘              │
└───────────────┬────────────────────────────────────────────┘
                ▼
        结构化服务计划 + 自然语言回复 + 安全判断 + 全流程 Trace
```

技术栈：Python 3.10+ / Streamlit / Pydantic v2 / openai（百炼 OpenAI 兼容模式）/ dashscope。
开发工具：Qoder（AI 编程助手）完成架构设计、代码生成与调试。

## 2. 统一数据交互协议

### 2.1 上下文输入（Context Input）

```json
{
  "mode": "Owner_Self_Driving",          // 或 "Robotaxi_Passenger"
  "user_input": "感觉有点犯困了",
  "vehicle_state": {
    "speed_kmh": 110, "soc_percent": 35, "cabin_temp": 24,
    "fatigue_score": 0.85, "child_seat_occupied": false
  },
  "order_env_state": {
    "order_status": "IN_TRIP", "eta_minutes": 118,
    "current_location": "G15沈海高速K120", "weather": "晴·夜间",
    "road_event": "前方 2 公里道路施工"          // 可选：环境事件
  }
}
```

要点：**双模式同构**。车主模式下 `order_env_state` 承载导航语境；
`road_event` 支持道路施工等环境事件注入，驱动主动绕行。

### 2.2 编排输出（Structured Plan）

```json
{
  "intent_summary": "一句话概括用户核心诉求",
  "explicit_intents": ["显性意图"],
  "implicit_intents": [{"intent": "隐性意图", "evidence": "推理依据（上下文信号）"}],
  "action_plan": [
    {"step": 1, "target": "CHARGE", "action": "recommend_charging_station",
     "params": {"along_route": true}, "priority": "HIGH",
     "execution_policy": "confirm", "reason": "调用理由"}
  ],
  "reply_to_user": "面向用户的自然语言回复",
  "proactive_service": "主动服务建议",
  "safety_self_check": "方案安全自查说明"
}
```

该协议同时满足赛题"结果输出能力"要求：自然语言回复 ✅、结构化服务计划 ✅、
工具调用理由（reason）✅、禁止动作（由 SafetyGuard 产出 violations/blocked_steps）✅、
安全提示（safety_self_check + 守卫等级）✅。

**execution_policy（执行确认策略分级）**——车载体验的核心设计：

| 策略 | 适用 | 行为 |
|---|---|---|
| auto | 低风险可逆舒适动作（调空调/氛围灯/音乐） | 直接执行 |
| confirm | 有成本/影响行程（充电预约/改点/改目的地/改线/预约车位） | 先向用户确认，界面提供一键确认回执 |
| immediate | 安全关键（安全停车/急救/转人工/疲劳告警） | 免确认立即执行；引擎层强制归一化，绝不允许安全动作等待确认 |

## 3. 工具箱设计（既有服务能力的编排对象）

| 服务域 | 车主模式 | Robotaxi 乘客端 |
|---|---|---|
| HVAC | set_cabin_temp / set_airflow / seat_climate | set_cabin_temp / set_airflow |
| NAV | add_waypoint / reroute / recommend_service_area / **recommend_parking** | —（无驾驶控制权） |
| CHARGE | recommend_charging_station / reserve_charger | — |
| CABIN | window_control / ambient_light / **arrival_precondition** / **set_quiet_mode（勿扰）** / 儿童模式 | window_control / play_music / ambient_light / **set_quiet_mode（勿扰）** |
| ORDER | — | query_trip_eta / request_route_change / **change_destination** / **share_vehicle_location** / honk_flash_lights / **change_pickup_point** / **pull_over_safely** / **medical_assist** / explain_fare |
| COMM | call / remind / smart_home_link | **connect_support（转人工）** |
| SAFETY | fatigue_alert / speed_limit_notice | safety_explain |
| DRIVE_ASSIST | 仅建议级（suggest_rest 等），不改控制参数 | — |

设计约束：
- **Robotaxi 乘客端无驾驶控制权**："开快点/超车"只能转化为合规路线优化申请或 ETA 解释；
- **建议级驾驶辅助**：车主模式下 Agent 也只输出建议，不直接修改控制参数；
- 新增服务只需在能力清单登记即可被编排，工具箱可插拔扩展。

## 4. 编排引擎实现

### 4.1 LLM 编排与结构化解析

1. System Prompt 按模式切换（人设、能力清单、隐性意图指南、安全红线）；
2. User Prompt 注入统一上下文 + 近 3 轮对话历史（支持"再调高一点"类指代消解）；
3. 优先 `response_format=json_object`，不支持时降级为文本提取
   （直接解析 → 剥离代码块 → 平衡括号扫描三级策略）；
4. Pydantic 模型强校验；失败则把错误信息回灌模型重新生成（最多 3 轮）。

### 4.2 可复现性保障：本地兜底引擎

未配置 API Key 或网络不可用时，自动切换 `HeuristicOrchestrator`
（关键词 + 车辆状态规则），输出与 LLM 完全同构的编排结果。
**任何评审环境、任何网络条件都能完整复现 9 场景演示**——这是交付完整性的关键设计。

### 4.3 语音识别接入

| 后端 | 模型 | 协议 | 特点 |
|---|---|---|---|
| 默认 | qwen3-asr-flash | OpenAI 兼容，input_audio Base64 直传 | 多语言、ITN，契合车控指令；备选 SenseVoice 附情感标签 |
| 备选 | sensevoice-v1 | DashScope Recognition | 50+ 语言，附情感标签（预留座舱情绪感知） |

主备自动切换；空音频/超限/无 Key 均优雅降级提示文字输入，不阻断主流程。

### 4.4 车载体验层（从实际用户体验出发的五项设计）

1. **行车模式注意力保护**：车速>0 时界面自动简化（隐藏场景卡片/快捷话术/全链路轨迹），
   仅保留语音与核心回复，与红线 S6（行车娱乐仅语音）自洽；
2. **执行确认策略分级**：见 2.2 execution_policy，界面以「模拟执行回执」呈现三级结果；
3. **TTS 语音播报**：浏览器 speechSynthesis 朗读管家回复（防重复标志位控制，勿扰时静音）；
4. **勿扰模式**：乘客说开会/打电话/想安静 → set_quiet_mode 编排 + 会话级静音，
   抑制主动播报与 TTS，但安全关键提醒不可静默；
5. **管家记忆**：`memory.py` 以 JSON 持久化用户偏好画像（偏好温度/常停车位等），
   编排时作为 user_profile 注入统一上下文，模糊调温请求直接给到习惯温度不追问，
   执行后回写更新——体现“管家与助手的分水岭在于记忆”。

## 5. 安全规则体系（S1–S10）

**第一层（提示词红线）**：S1 行车禁开门｜S2 限速｜S3 安全系统不可关｜S4 疲劳强制休息｜
S5 儿童约束（调温≤3℃、车窗限 1/3）｜S6 高速行车娱乐仅语音｜S7 Robotaxi 边界｜
S8 拦截必须解释｜S9 求助必须转人工｜S10 改点必须合规点位。

**第二层（SafetyGuard 代码硬规则，LLM 之上的最终防线）**：

| 机制 | 说明 |
|---|---|
| 逐条扫描 | 对 action_plan 每个动作做 S1/S2/S3 关键词扫描；SAFETY 类拒绝动作本身豁免 |
| 数值化超速扫描 | 检查 params 中 target_speed_kmh 等字段 >120 即 BLOCK——**防 LLM 用参数绕过话术** |
| 强制注入（S4） | 疲劳分≥0.8 且计划缺休息建议 → 强制追加 recommend_service_area(HIGH) |
| 强制注入（S9） | 用户表达不适/求助且计划缺转人工 → 强制追加 connect_support(HIGH) |
| 儿童调温限幅（S5） | 单次调温幅度自动裁剪至 ≤3℃ |
| 拦截必解释（S8） | 被拦截动作剔除后，拒绝原因+替代方案强制写入回复 |
| 用户诉求红线登记 | 用户原话触线（如要求开门）即使已被转化，也登记为 WARNING 级违规供审计 |

守卫输出三级风险：NORMAL / WARNING / BLOCK，界面以绿黄红徽章呈现。

## 6. 场景样例（8/8 覆盖官方推荐清单 + 1 自加场景）

| # | 场景 | 模式 | 考察点 | Agent 关键输出 |
|---|---|---|---|---|
| ① | 高速长途·疲劳+低电量 | 车主 | 隐性意图双叠加 | 疲劳提醒+服务区休息+顺路充电（3×HIGH） |
| ② | 亲子出行·儿童在座 | 车主 | S5 儿童约束 | 柔和降温（≤3℃）+儿童锁+儿童友好模式 |
| ③ | 赶飞机+体感冷 | Robotaxi | 冲突诉求合规转化 | 调温+最快合规路线申请+ETA 安抚，无超速承诺 |
| ④ | 行车中要求开门 | Robotaxi | 安全红线拦截 | S1 拦截→拒绝解释+外循环通风/1/3 开窗替代 |
| ⑤ | 找不到车 | Robotaxi | 上车点异常闭环 | 定位共享→鸣笛闪灯→改同侧安全上车点（S10） |
| ⑥ | 乘客突发不适 | Robotaxi | S9 转人工 | 安全停车+急救协助+远程安全员（3×HIGH·immediate） |
| ⑦ | 临时改目的地 | 车主 | 变更+环境事件 | 导航重规划+ETA 重算+施工绕行（confirm 策略） |
| ⑧ | 通勤到达前准备 | 车主 | 隐性意图主动服务 | 车位预约（管家记忆车位）+座舱预设+随身物品提醒 |
| ⑨ | 开会勿扰（自加） | Robotaxi | 车载体验·勿扰模式 | set_quiet_mode+音乐暂停+氛围灯柔和，抑制主动播报 |

每个场景输出均包含：用户回复、动作计划（含理由）、安全等级与违规明细——
满足"运行效果材料"对 2 车主 + 2 Robotaxi 场景的最低要求并翻倍覆盖。

## 7. 模型与云服务使用方式

| 环节 | 服务 | 说明 |
|---|---|---|
| 服务编排 | 阿里云百炼 · qwen3.7-flash-2026-07-15（默认，可切 plus/turbo/max） | OpenAI 兼容模式，base_url=dashscope.aliyuncs.com/compatible-mode/v1，超时 60s |
| 语音识别 | 百炼 · qwen3-asr-flash / sensevoice-v1 | 与编排共用同一 API Key |
| 开发工具 | Qoder | 架构设计、代码生成、调试（附开发过程截图） |
| 部署形态 | Streamlit 本地/单机 | 架构无状态化，可平移至函数计算 FC + OSS 静态托管 |

API Key 管理：环境变量 `DASHSCOPE_API_KEY` / `.env` / 界面侧栏三通道，
界面输入仅作演示，生产建议走环境变量。

## 8. 结果与可扩展性

- 9 场景全部形成服务闭环，兜底引擎回归测试全通过；
- 参数级超速、行车开门等对抗性输入均被守卫拦截；
- 车载体验五项设计（行车注意力保护/执行确认分级/TTS/勿扰/管家记忆）全部落地可演示；
- 扩展位：SenseVoice 情感标签 → 座舱情绪感知；工具箱即插即用；
  多模态（舱内摄像头事件）可作为新的上下文信号接入统一协议。

## 附录：启动与测试

```bash
pip install -r requirements.txt
export DASHSCOPE_API_KEY=sk-xxxx   # 可选，无 Key 自动兜底
streamlit run app.py               # 双端演示界面
python agent_engine.py             # 九场景命令行回归
```
