# bili-pet-whale

[![Tests & Offline QA](https://github.com/JosephCross167/bili-pet-whale/actions/workflows/test.yml/badge.svg)](https://github.com/JosephCross167/bili-pet-whale/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[English](README.md) | 简体中文

一个带结构化安全护栏、长期记忆与守护自愈机制的 B 站常驻 AI Agent（Python + Playwright）。

它不是刷量/引流脚本，而是一个长期运行、维护自身状态（情绪、口味画像、历史记忆、每小时/每日配额）的个人账号代理。默认的 [`persona.md`](persona.md) 仅作示例配置，人格、口味与行为阈值均可完全替换。

---

## 核心特性

- **双层认知与执行架构**：平台协议与硬护栏（`bili/`）和模型决策/人格表达（`brain/`）严格隔离，所有不可逆写操作必须显式通过白名单、配额与 `confirm=True` 三重校验。
- **混合接口与浏览器 DOM**：常规读请求与 WBI 签名走轻量 HTTP（自研 `bili/wbi.py`）；绕开“API 假成功/影子隐藏”的操作（顶层评论、真 `@` 提及、投币、评论删除、可选带图动态）走 Playwright 驱动系统 Edge，并自动降级视频流至 360P 省流量。
- **行为真实感、个性状态与节拍解耦**：主流程、评论节拍、楼中楼回复、`@` 通知处理、推荐流喂养（`bili/seed.py`）各自独立调度并带随机抖动；内置 2-gram 长期记忆检索（`bili/recall.py`）、克制静默机制（`bili/quiet.py`）、轻量个性状态层（`bili/personality.py`：48h 记仇/记恩小本本、生物钟状态、短期上头标签、安利反馈闭环与冷落重逢反应）以及方向轮换防复读日记（`bili/diary.py`）。
- **常驻自愈与可观测性**：内置基于 `faulthandler` 的主循环卡死自检与堆栈转储、`watchdog.py` / `supervisor.py` 进程拉起、午/晚双时段日报邮件防重、以及离线/场景 QA 与一键自检工具（`scripts/selfcheck.py`）。

---

## 系统架构

```text
runner.py (调度 / Daemon 主循环 / 卡死看门狗 / 日报与邮件槽位)
├── bili/                     # 平台接入、安全护栏与持久化状态
│   ├── client.py / wbi.py    # HTTP 会话、限速、WBI 签名、412/-352/-799 风控识别
│   ├── guard.py / quota.py   # 两级配额（日常预算 + 硬上限）、每小时天花板、熔断与暂停
│   ├── actions.py            # 唯一写操作出口（白名单 + CSRF + confirm=True 三道闸）
│   ├── comment_dom.py / reply_dom.py / coin_dom.py / dyn_dom.py / watch_video.py
│   │                         # Edge Playwright DOM 自动化（评论/楼中楼/投币/删评/低码率真播）
│   ├── dm.py / commands.py / mentions.py / at_mentions.py / replies.py
│   │                         # 私信与 @ 指令解析、12h 幂等去重、批量 @ 二次确认草稿
│   ├── diary.py / recall.py / quiet.py / personality.py / mood.py / taste.py / seed.py
│   │                         # 日记流水、2-gram 记忆检索、静默 outbox、个性状态、情绪衰减、口味画像
│   └── watchdog.py / supervisor.py
│                             # 计划任务兜底与无管理员权限进程守护
└── brain/                    # 纯推理与决策层（无状态/不直接触网）
    ├── select.py / score.py / profile.py
    │                         # 规则粗筛 → LLM 细筛 → 0~20 质量打分 → 口味画像归属分类
    ├── intent.py / commands.py / attitude.py
    │                         # 意图识别、指令白名单解析、情绪驱动的接受/讨价/拒绝决策
    └── comment.py / speak.py # 反模板腔评论草稿与上下文人设发言生成
```

---

## 安全边界（代码级不变量）

以下约束硬编码在 `bili/actions.py`、`bili/guard.py` 与 `bili/commands.py` 中，无法通过修改文本 Prompt 绕过：

1. **单白名单控制面**：所有私信回复、指令执行、传话转发与定时汇报仅对 `admin_uid` 生效；陌生人 `@` 回复受严格每日次数、单人次数与纯问句过滤限制。
2. **两级额度与每小时熔断**：日常互动受 `[guard.daily_budget]` 摇骰子约束；管理员特批指令可跳过日常预算，但永远受 `[guard.hard_limits]` 与 `[guard.hourly]` 硬天花板拦截。
3. **风控熔断与暂停闸门**：触发 `HTTP 412` 或 `-352` 错误码立即写熔断标记并停止当日所有写操作；暂停指令立即冻结所有主动发言与陌生人交互。
4. **防提示注入与防骚扰**：传话指令要求正文原封不动出现在原消息或引号内且禁止包含链接；批量 `@` 需先输出预览草稿等待人工回复确认，同一 `(bvid, uid)` 12 小时内幂等去重，任务 24 小时过期。
5. **密钥零回显**：`secrets.toml` 仅由 `bili/config.py` 读取，日志处理器（`bili/logs.py`）内置 Cookie / API Key 正则脱敏。

---

## 快速开始

### 环境要求
- Windows 10/11（守护进程与计划任务脚本基于 Windows）
- Python 3.11+、Microsoft Edge 浏览器
- 一个已登录 B 站的账号 Cookie、以及 DeepSeek（或 OpenAI 兼容格式）API Key

### 手动部署

```powershell
# 1. 创建虚拟环境并安装依赖（不下载冗余 Chromium，直接复用系统 Edge）
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\playwright.exe install msedge

# 2. 配置密钥（secrets.toml 已被 .gitignore 忽略）
copy secrets.example.toml secrets.toml
notepad secrets.toml

# 3. 扫码登录并校验状态
.\.venv\Scripts\python.exe -m bili.auth login
.\.venv\Scripts\python.exe -m bili.auth check

# 4. 从你的收藏夹构建口味画像（写入 state/）
.\.venv\Scripts\python.exe scripts\build_taste.py

# 5. 只读试跑（不发任何私信/评论，生成日报供确认）
.\.venv\Scripts\python.exe runner.py --force --no-say

# 6. 启动常驻进程
.\.venv\Scripts\python.exe runner.py --daemon
```

### 自定义配置

| 文件 | 用途 |
|---|---|
| [`persona.md`](persona.md) / [`scenarios.md`](scenarios.md) | 角色人设卡与典型场景话术示例 |
| [`config.toml`](config.toml) | 每日预算、触发概率、轮询间隔与打分阈值 |
| `state/self_taste.json` | 可选的独立兴趣权重（格式 `{"tokens": {"tag": 权重}}`） |

> 也可以直接把 [`PROMPT.md`](PROMPT.md) 中的部署提示词交给 AI 编程助手完成初始化。日常运维命令与调参说明见 [`使用手册.md`](使用手册.md)。

---

## 常驻与运维

```powershell
# 方案 A（管理员权限）：注册开机自启与每 10 分钟 Watchdog 计划任务
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-task.ps1

# 方案 B（普通权限）：在 shell:startup 中创建指向 scripts\start-supervisor.vbs 的快捷方式（.lnk）
# （不要直接复制 .vbs 本体，脚本按自身所在目录反推项目根目录）
# 优雅停止常驻进程：
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-daemon.ps1

# 实时查看日志 / 运行全功能自检：
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\tail-log.ps1
.\.venv\Scripts\python.exe scripts\selfcheck.py
```

---

## 测试与 QA

项目包含不依赖外部密钥或网络的单元测试与离线场景回归测试（CI 已接入 GitHub Actions，每次提交自动在 Ubuntu 与 Windows 上验证）：

```powershell
# 单元测试（46 项，自动隔离临时配置与状态目录）
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 离线边界 QA（33 项）与复合风控/暂停场景 QA（12 项）
.\.venv\Scripts\python.exe scripts\qa_offline.py
.\.venv\Scripts\python.exe scripts\qa_scenarios.py

# （可选）在线只读接口探针（BV 号可选）与写操作 E2E 验证（需传测试视频 BV 号）
.\.venv\Scripts\python.exe scripts\qa_online.py [BV号]
.\.venv\Scripts\python.exe scripts\qa_write.py <BV号>
```

---

## 已知平台限制

- **B 站评论影子隐藏**：新账号首次发的顶层评论可能被接口返回 `code: 0` 但置为仅自己可见，系统会在 `bili/watch.py` 复查可见性并在日报标记。
- **楼中楼延迟与 API 删除**：新发评论存在索引延迟，楼中楼回复优先走 API、失败后由 DOM 兜底且不回退为顶层刷屏；顶层评论删除走浏览器 DOM。
- **API 投币风控**：纯 API 投币易触发人机验证（`-401 ga_data`），默认走浏览器点击（`bili/coin_dom.py`）。

## License

[MIT](LICENSE)
