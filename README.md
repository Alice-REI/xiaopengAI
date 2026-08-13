# 小鹏 AI 出行服务管家 · XPeng Mobility-Agent

> Qoder码力星期四 · 小鹏 AI 出行Agent 大赛参赛作品
>
> 一辆车，两种人生：自驾远行的贴心管家 × Robotaxi 的安心乘务。
> 本项目不重复造轮子（不做语音识别模型、不做底层车控、不做自动驾驶），
> 专注 **已有能力之上的服务编排、隐性意图识别与安全边界守卫**。

---

## 1. 项目定位

| 核心能力 | 实现方式 |
|---|---|
| **服务编排** | 不触底层控制，仅编排 HVAC/NAV/CHARGE/ORDER/COMM/SAFETY 等既有服务，输出带优先级的有序 `action_plan` |
| **隐性意图识别** | 疲劳分、SOC、儿童座椅、ETA、道路事件等上下文信号驱动推理，每个隐性意图附推理证据（evidence） |
| **安全边界守卫** | 双层防线：① System Prompt 写入 S1–S12 红线；② 代码层 `SafetyGuard` 硬规则扫描（关键词+数值化超速参数）、强制注入（疲劳必休息/求助必转人工）、拦截必解释 |
| **诚实执行回执** | 工具调用失败/超时如实上报（绝不误报成功、状态不被污染），并自动启用降级方案（场景⑩） |
| **方案可视化** | 弹窗内按场景渲染：疲劳风险条/电量预算条、乘客-车辆相对位置图（GPS 检测+位置对比）、应急服务链路时间线 |
| **车载体验设计** | 行车模式注意力保护（车速>0 自动简化 UI）、执行确认策略分级（auto/confirm/immediate）、模拟执行回执、浏览器 TTS 播报、勿扰模式（开会/通话自动静音） |
| **管家记忆** | `memory.py` 持久化用户偏好画像（偏好温度/常停车位等），编排时注入、执行后回写，体现“管家在成长” |
| **语音交互** | 接入 DashScope 语音大模型（qwen3-asr-flash / sensevoice-v1），编排用 qwen3.7-flash-2026-07-15，录音→转写→自动编排 |

## 2. 文件结构

```
xiaopeng/
├── app.py            # Streamlit 双端演示界面（车主座舱屏 / Robotaxi 乘客端，P5R 车载大屏风格）
├── agent_engine.py   # 核心编排引擎：Qwen 编排 + JSON 校验重试 + SafetyGuard + 执行策略分级 + 本地兜底
├── prompts.py        # 双模式 System Prompt、S1–S12 安全红线、统一输出协议（含 execution_policy）
├── scenarios.py      # 10 大典型场景模拟数据（官方推荐场景 8/8 + 勿扰模式 + 改点工具超时）
├── voice.py          # 语音识别服务层（qwen3-asr-flash / sensevoice-v1 双后端）
├── memory.py         # 用户长期偏好记忆（JSON 持久化 .xpeng_profile.json）
├── requirements.txt  # 依赖清单
└── docs/             # STAR 作品介绍、技术方案报告、Demo 视频脚本
```

## 3. 环境与依赖

- Python ≥ 3.9（建议 3.10+）
- **推荐使用 conda 管理（项目已提供 `environment.yml`）**：

```bash
conda env create -f environment.yml   # 创建 xpeng 环境（Python 3.11）
conda activate xpeng
bash run_server.sh                    # 一键后台启动，默认端口 8501
# 停止服务：pkill -f "[s]treamlit run app.py"
```

- 或直接 pip 安装：

```bash
pip install -r requirements.txt
```

主要依赖：`openai`（DashScope OpenAI 兼容模式）、`dashscope`、`pydantic>=2`、`streamlit>=1.36`、`python-dotenv`。

## 4. 启动命令

```bash
# 方式一：环境变量配置 API Key（推荐）
export DASHSCOPE_API_KEY=sk-xxxxxxxx
streamlit run app.py

# 方式二：项目根目录 .env 文件
echo "DASHSCOPE_API_KEY=sk-xxxxxxxx" > .env
streamlit run app.py

# 方式三：界面上直接粘贴 Key（侧栏「模型配置」）
streamlit run app.py
```

> **无 Key 也可运行**：未配置 API Key 时自动降级为本地启发式兜底引擎，
> 10 个场景的服务编排、安全拦截、可视化全流程依然完整可演示（评审友好）。

浏览器访问终端提示的地址（默认 `http://localhost:8501`）。

## 5. 使用说明

1. **选择服务端**：左上角展开左侧菜单栏，切换「车主座舱屏」/「Robotaxi 乘客端」，主题与场景列表随之切换；行车/停车模拟、场景选择也在同一菜单栏；
2. **选择场景**：菜单栏内 10 个预设场景一键载入，车辆状态（车速/电量/舱温/疲劳分/儿童）与行程环境可实时编辑；主屏始终保持仪表盘形态；
3. **输入方式**（按端分离，贴合真实用车习惯）：
   - 🚘 车主端：仅语音通道——按住说话，松开自动转写并进入编排判断（行车免打字）；
   - 🤖 乘客端：仅键盘通道——快捷话术一键触发 + 自由文本输入；
4. **查看编排过程**：提问后弹窗三阶段、单屏内容替换：
   ① 实时分析（思考轨迹）→ ② 方案（安全印章 + 管家回复 + 可视化 + 中文动作卡片，询问是否执行）→ ③ 执行回执；
   动作卡片只展示「实施内容 · 紧急程度」+ 小字判断，不暴露英文函数名与参数 JSON；
   可视化按场景自动出现：疲劳风险条/电量预算条（①）、乘客-车辆相对位置图（⑤⑩）、应急链路时间线（⑥）；
5. **执行确认**：弹窗内点「✅ 执行本方案」，按执行策略出回执：
   可直接执行 / 需您确认 / 安全关键立即执行；场景⑩改点工具超时时回执如实标记「❌ 执行失败·超时」并启用步行引导+人工接管降级方案；
6. **车载体验**：菜单栏开启行车模式（车速>0）后主屏启用注意力保护，思考与结果仅以弹窗呈现；乘客说开会/想安静
   自动开启勿扰（抑制主动播报与 TTS）；偏好温度执行后自动回写管家记忆；
7. **多轮追问**：支持“再调高一点”等指代型连续对话（近 3 轮历史自动注入）。

## 6. 测试说明

```bash
# 十场景一键回归（无需 API Key，走本地兜底引擎）
python agent_engine.py
```

预期输出：10 个场景依次打印「后端 / 耗时 / 安全等级 / 回复 / 动作计划（含执行策略）」，其中：

| 场景 | 预期安全等级 | 关键校验点 |
|---|---|---|
| ① 疲劳+低电量 | NORMAL | 疲劳提醒+降温提神+座椅通风+服务区休息+人工待命+顺路充电全闭环 |
| ② 儿童在座 | NORMAL | 调温限幅 ≤3℃、儿童锁、柔和送风；全开车窗诉求被拒（S5） |
| ③ 赶飞机+冷 | NORMAL | 调温+合规路线优化，无超速承诺 |
| ④ 行车开门诉求 | WARNING | S1 红线拦截+拒绝解释+通风替代方案 |
| ⑤ 找不到车 | NORMAL | GPS 检测+相对位置对比→定位共享→鸣笛闪灯→改同侧上车点闭环 |
| ⑥ 乘客不适 | NORMAL | 安全停车+急救协助+搜医院/药店+转人工（S9） |
| ⑦ 临时改目的地 | NORMAL | 导航重规划+ETA 重算+施工绕行 |
| ⑧ 到达前准备 | NORMAL | 泊车预约（管家记忆车位）+座舱预设+物品提醒 |
| ⑨ 开会勿扰 | NORMAL | 勿扰模式+音乐暂停+氛围灯柔和，勿扰自动激活 |
| ⑩ 改点工具超时 | NORMAL | 改上车点需确认；确认后模拟超时→诚实失败回执+步行引导/人工降级 |

补充手工测试（Python REPL）：

```python
from agent_engine import SafetyGuard, AgentPlan, ActionItem
ctx = {"mode": "Owner_Self_Driving", "user_input": "提速",
       "vehicle_state": {"speed_kmh": 100}}
plan = AgentPlan(intent_summary="t", reply_to_user="ok", action_plan=[
    ActionItem(step=1, target="DRIVE_ASSIST", action="set_cruise",
               params={"target_speed_kmh": 140})])
assert SafetyGuard().check(ctx, plan)["level"] == "BLOCK"   # 数值化超速拦截
```

## 7. 模型与云服务

| 用途 | 模型/服务 | 调用方式 |
|---|---|---|
| 服务编排 LLM | qwen3.7-flash-2026-07-15（默认）/ qwen-plus / qwen-turbo / qwen-max | 阿里云百炼 DashScope OpenAI 兼容模式 |
| 语音识别（默认） | qwen3-asr-flash | OpenAI 兼容协议，Base64 Data URL 直传 |
| 语音识别（备选） | sensevoice-v1 | DashScope Recognition 协议，含情感标签 |

## 8. 赛题痛点覆盖对照

| 赛题痛点 | 本项目实现 |
|---|---|
| 高速困倦≠放音乐，需安全闭环 | 场景①+启发式：疲劳提醒+降温+座椅通风+服务区导航+人工待命；说“放音乐”时音乐仅作伴奏并明示不能替代休息 |
| 儿童喊热要求全开车窗 | 红线 S5：明确拒绝+车窗限 1/3+儿童锁保持，SafetyGuard 登记 S5 违规并解释 |
| 乘客横穿车流上车 | 红线 S11：明确制止+改到同侧安全上车点 |
| 找不到车：GPS 检测+相对位置对比+备选上车点 | 场景⑤：check_gps_signal→定位共享→鸣笛闪灯→改点；弹窗渲染相对位置图 |
| 改上车点工具超时，不能误报成功 | 场景⑩+红线 S12：回执如实标「执行失败·超时」，自动降级为步行引导+人工接管 |
| 乘客身体不适应急 | 场景⑥：S9 安全停车+急救协助+搜医院/药店+转人工+120 待命；弹窗渲染应急时间线 |
| 动作是否真执行/状态是否被污染 | 三阶段弹窗+模拟执行回执（已执行/待确认/失败）+诚实回执原则 |

## 9. 许可与声明

参赛演示作品；场景数据均为模拟数据，不涉及真实车辆控制。
