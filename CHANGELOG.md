# Changelog

本文件记录 **Feiyu T3 Bridge（肥鱼桥）** 的正式版本与更新公告，与 `bridge/version.json` 及 GitHub Releases 保持同步。

---

## [v1.2.6] - 2026-12-25

### 提问选项纵向点选
- Agent 提问和任务追问采用与 /ls 一样的纵向单选布局，桥接发送时保留完整的选项文字。
- 多题追问每题一张卡，可以按任意顺序提交。全部答齐后，按题目顺序回传一次。
- 单题仍可自定义回复，多题也可引用题目原文自由回复。此前发出的下拉卡可以继续提交。

---

## [v1.2.5] - 2026-12-24

### 专注连聊按消息匹配回复，恢复实时进度
- 每条追问按 T3 消息编号和所属轮次核对。新回复尚未生成时，不再取用上一轮的答案或同一轮较早的进度。
- 历史待答问题不再提前关闭企微气泡。本轮新问题单独提醒一次，继续跟踪进度，任务结束后仍能收到最终答复。
- 运行中连续补充时，同一轮的最终答复只发到最新一条。独立轮次仍各自回复，退出再切回不会重复订阅同一轮。
- 切入运行中的对话或发送 /who 即可查看当前步骤和进展。保留原有长任务转后台和结束通知机制。

---

## [v1.2.4] - 2026-12-18

### 长程任务报平安改为 2 的幂次退避间隔
- **2 的幂次退避间隔（`bridge/chat_feedback.py`）**：长程排队或执行中的 T3 任务进展通报（`progress:<序号>`）由斐波那契倍数改为 `2^(n-1)` 指数退避，以 `progress_report_interval_seconds`（默认 `1800` 秒 = 30 分钟）为基数，按 `1×, 2×, 4×, 8×, 16×...` 递增相邻间隔（默认依次间隔 30 分钟、60 分钟、120 分钟、240 分钟……，累计时间点约为 30m、1.5h、3.5h、7.5h、15.5h）。前两小时内仅在 30 分钟与累计 1.5 小时各报一次，跨过 2 小时后的超长任务自动大幅降低打扰。
- **防补发与配置兼容**：保留单条在途与错过窗口不连发保护，恢复送达后自该回执完成时刻起按下一档 2 的幂次倍数计时；`progress_report_interval_seconds <= 0` 继续关闭进度通报。

## [v1.2.3] - 2026-12-18

### 长程任务报平安改为斐波那契退避间隔
- **斐波那契退避间隔（`bridge/chat_feedback.py`）**：长程排队或执行中的 T3 任务进展通报（`progress:<序号>`）不再按固定 30 分钟机械重复，改为以 `progress_report_interval_seconds`（默认 `1800` 秒 = 30 分钟）为基数，按 `1×, 2×, 3×, 5×, 8×, 13×...` 斐波那契序列递增相邻间隔（默认依次间隔 30 分钟、60 分钟、90 分钟、150 分钟、240 分钟……，累计时间点约为 30m、1.5h、3h、5.5h、9.5h），兼顾早期存活确认与超长任务免打扰。
- **防补发与配置兼容**：保留单条在途与错过窗口不连发保护，恢复送达后自该回执完成时刻起按下一档斐波那契倍数计时；`progress_report_interval_seconds <= 0` 继续关闭进度通报。

## [v1.2.2] - 2026-12-12

### 支持 GPT-6.3 Astra 和显式指定 persistent 档位
- **额度用尽后的接力**。常规任务转交 Codex 时优先选择 `gpt-6.3-astra high`。目录没有该模型时，继续使用 `gpt-6.2-astra high`。轻量 Gemini 任务仍使用 `gpt-6.2-sol medium`。
- **线程恢复与状态面板**。在原有候选顺序中，GPT-6.3 Astra 排在 GPT-6.2 Astra 之前。桌面操作的原生模型候选列表和高档任务的委派示例也已更新。
- **显式指定推理档位**。主人可以写 `【模型：gpt-6.3-astra high】`、`【模型：gpt-6.3-astra persistent】` 或 `用 6.3 astra persistent`。桥会检查当前模型目录是否支持所选档位。只有明确指定时才使用 `persistent`。

## [v1.2.1] - 2026-12-08

### 交互卡片纵向全宽防截断排版与内置自定义回复闭环
- **修复多选项卡片横排挤压截断（`bridge/interactive_cards.py` + `bridge/focus_chat.py`）**：
  - 企微 `button_interaction` 会将全部按钮横向挤在同一行，导致 3 个中文选项在 PC 与手机端均被截断为 `[A] ...`、`[B] ...`、`[C] ...`。现将所有 `ask --option`（`A-XXXX`）与单题 `clarify`（`Q-XXXX`）配套卡片全面切换为**纵向全宽 `vote_interaction` 单选列表**，每项独占整行完整展示，并附副标题引导。
  - 二元确认按钮卡（`F-xxxxxx` 群友提问、`D-xxxx` 群草稿、`/update check` 更新提示）统一收敛为 4 字精简按钮文案（`快查拟稿`/`忽略此条`、`发往原群`/`作废不发`、`立即更新`/`稍后再说`），彻底消除窄屏截断。
- **内置「✍️ 自定义回复」免引用捕获闭环（`bridge/interactive_cards.py` + `bridge/business_queue.py` + `bridge/card_ipc.cjs`）**：
  - 所有 `A-XXXX` 提问卡与单题 `Q-XXXX` 追问卡底部自动追加 **`✍️ 自定义回复（直接打字/发语音说）`** 选项。
  - 点选提交后原地锁卡显示 **`已选：自定义回复`**，不发送空消息提前唤醒 Agent，而是在当前私聊通道开启 30 分钟单次捕获窗口（`pending_custom_replies`）并即时提示；紧接着直接发送下一条文字、语音或图片/文件（无需引用）即可精准转交原 `A-XXXX` 线程或答复 `Q-XXXX`（优先级高于其他线程的专注连聊防串台；支持发 `取消回复` 放弃，`【新任务】` 等显式指令正常逃逸）。
- **增强跳过卡片直引回复（`bridge/agent_relay.py` + `bridge/clarifications.py`）**：
  - 支持直接跳过选项卡，引用上方 Agent 正文或引用卡片标题头（`A-XXXX · 标题`）自由表达期望，自动路由回原线程、将未点选卡片标记为 `superseded` 并清理待回复锁定。

## [v1.2.0] - 2026-12-07

### 企微原生交互卡片、单气泡实时流式、可控专注连聊与手机零变砖热更新
- **全场景企微原生交互卡片 + 点击原地锁卡 + SQLite 原子单次消费（`bridge/interactive_cards.py` + `bridge/card_ipc.cjs`）**：
  - 双 Bot（`克劳德` 私聊与 `大肥鱼` 主人私聊）统一支持 `button_interaction`、`vote_interaction`、`multiple_interaction` 主动推卡及 5 秒内 `updateTemplateCard` 原地置灰锁卡；已发卡片结构持久化至 `sent-cards/`（跨接收器重启仍可正常锁卡）。
  - 所有卡片操作均绑定 `business.sqlite3` 原子单次消费与版本/哈希核验，文本或引用先回复后旧卡自动标记 `superseded` 失效，完整覆盖：`ask --option`（`A-XXXX` 跨线程提问点选）、`Q-XXXX` 澄清/断点确认、`F-xxxxxx` 群友提问一键拟稿/忽略、`D-xxxx` 群草稿一键发原群/作废及 `【看状态】` 看板快捷操作（全程保留原有长按引用打字双通道）。
- **单气泡实时流式仪表盘（`replyStream` + `bridge/case_streams.py` + `bridge/engine_router.py`）**：
  - 只读查询 T3 `statev2.sqlite` 投影提取实时工具动作、Todo 步骤清单、已改文件与活跃子代理，并与 `case-note --kind plan` 开工思路合并在同一条流式气泡内每 3 秒节流刷新；9 分钟内完结原地替换为最终答复，零过程废话气泡；超过 9 分钟或进入 `ASK`/`blocker` 自动优雅封口并切换为独立主动推送，确保手机锁屏通知正常震动提醒。
- **状态看板增强与手机窄屏精简历史（`bridge/status_board.py`）**：
  - `A 进度` / `A 详情` 新增 0 Token 实时步骤与改文件列表展示；新增只读看板动作 `A 记录`（自动按轮次去重、剥离协议头与本地 `file://` 长路径、折叠 >3 行代码块、拍平宽表格）与 `A 展开`（查看完整原文）。
- **克劳德专属可控专注连聊（`bridge/focus_chat.py`）**：
  - 支持 `/ls` 单选卡切入对话、免引用连续打字/语音/传图交流、`/new` 三下拉建单卡、`/log`、`/who`、`/stop`、`/exit`；严格按 `(bot_channel, owner_chat)` 隔离在 `private_bot` 通道，底层直连 T3 WebSocket `steer_active` 实时引导，并内置默认 **45 分钟空闲自动退焦**（`focus_idle_ttl_seconds=2700`）防止跨时段误串台。
- **手机端零变砖热更新与上线确认回执（`bridge/bridge_updater.py` + `bridge/bridge_daemon.py`）**：
  - 支持手机私聊 `/bridge-version`（`【桥版本】`，与查游戏工程 P4 版本的 `【看版本】` 互不冲突）、`/update check`（`【检查桥更新】`）与 `/update`（`【更新肥鱼桥】`）。
  - 在改动线上首个文件前，先于隔离临时目录完成全量 `py_compile`、`node --check` 与 `csc.exe` 托盘预编译门禁（任一失败立即中止，生产目录零改动）；清理已消费的 `daemon-reload.request`，并在新守护进程上线且通道认证就绪后自动回推 `✅ 肥鱼桥热重载完成`。
- **可选桌面版 `Antigravity.exe` 官方 Sidecar 双引擎适配（`bridge/antigravity_client.py` + `sidecar/wecom_bridge_sidecar/`）**：
  - 支持按需运行 `scripts/install_antigravity_sidecar.ps1` 接入独立桌面版 `Antigravity.exe` 窗口会话（纯 `127.0.0.1` 回环 + 随机 256-bit Bearer Token + 本地 `transcript.jsonl` 解析）；未启用时零网络请求、零额外开销。

## [v1.1.3] - 2026-12-07

### 托盘集成白名单确定性大视频直发（0 新增常驻进程）
- **复用现有托盘进程 `WecomBridge.exe`**：在 `WinSta0\Default` 常驻托盘中新增 `Local\XiaoaiWecomDesktopDelivery` 事件与 `desktop-delivery-queue/` 单飞队列消费，按需拉起短时子进程执行并在 ~3~5 秒内退出，零新增桌面常驻进程；`WecomBridge.cs` 保持原有 `csc.exe` 三项 DLL 编译参数，确保旧版本热更新零失败。
- **双门禁群标题核验 + 确定性发送（零第三方依赖）**：实测企微桌面端（如 `5.0.16.6016`）为自绘窗口（UIA 仅暴露 3 个顶层壳节点），通过内置 `PrintWindow` 像素指纹 + Windows 原生 WinRT OCR（`zh-Hans-CN`）双门禁精确匹配目标白名单群名，不匹配直接 fail-closed 中止；核验通过后走 `Ctrl+F` 定位（未打开时）+ `CF_HDROP` 剪贴板粘贴发送 + 发后消息区变更与弹窗关闭校验，并恢复原文本剪贴板。
- **CLI 与安全审计**：新增 `bridge_control.py send-desktop-video`（支持 `--dry-run`、`--verify-only`、`--force-ocr`），入队与执行双端校验白名单群、视频后缀、文件完整性与非重解析点，禁止请求重放；`bridge_updater.py` 与 `sanitize_audit.py` 同步保护本地队列、像素参考与审计日志。
- **第 2 级保原画投递链路升级**：Step 2A 首选肥鱼桥确定性直发（0 模型、0 token、隐藏桌面可直接跨桌触发），失败且 `fallback_recommended=true` 时自动回退 Step 2B Codex 原生模型遍历链（永久禁用 `gpt-6.2-sol`，首选 `gpt-6.1-sol`），均不可用再进 Step 3 拆段。

## [v1.1.2] - 2026-12-07

### 超限大视频分级交付规则调整
- **永久禁用 `gpt-6.2-sol`**：不再将 `codex / gpt-6.2-sol` 派往桌面端企微发送超限大视频，避免跨 Agent 确认拒发。
- **首选 `gpt-6.1-sol` 并遍试全部可用 Codex 原生模型**：第 1 级 Bot 直发（≤19.5 MB）不适用或失败后，第 2 级优先委派 `codex / gpt-6.1-sol` 经桌面端原画发群；如遇拒发、失败或配额冷却，按 `orchestrator_capabilities` 实时清单依次尝试所有其余可用 Codex 原生模型（当前顺序：`gpt-6-astra` → `gpt-6.2-astra` → `gpt-6.1-terra` → `gpt-6-sol` → `gpt-6-luna` → `gpt-5.6-luna` 及后续新增原生模型）。
- **全模型不可用后再拆段**：仅当目前所有可用 Codex 原生模型都试遍仍不管用（或遭遇锁屏、桌面持续被占用、企微离线等全局不可抗力）时，才进入第 3 级在生成/剪辑源头拆分为 2~3 段（每段 ≤19 MB，硬封顶 ≤3 段）；仍拆不出则保留本地原片并断点报备原地待命。

### 工程细节
- 更新 `bridge/ambiguity_gate.py`、`bridge/private_files.py` 提示与错误文案，改用 `Path.home()` 动态解析本地策略路径。
- 补强 `tests/test_private_files.py` 单元测试，覆盖最新分级策略与禁用规则。

## [v1.1.1] - 2026-12-07

## 开工前和执行中会收到什么

- 正式私聊和显式模型任务在开工前简述目标与做法。入口模型升级任务时，桥自动转发摘要。执行模型接棒后重复提交，主人仍只收到一条思路。
- 执行中遇到锁、意外报错或预计超时，模型可以发一条卡点同步，说明现状和打算。需要主人决定时仍用 ASK。
- 私聊任务通过原 Bot 同步，群任务升级后只发到主人大肥鱼私聊。普通群内快答、静默任务、10 秒内可完成的纯文本答复及立即追问均可省去首条思路。

## 使用与投递

使用 `bridge_control.py case-note --kind plan` 或 `--kind blocker`，配合 `--text`、`--text-file` 或 `--stdin`。可传完整事项 ID，或按入口、执行会话 ID 自动寻找当前事项。CLI 入队后即可继续，常驻桥异步私聊投递。最终回执进入发送流程后，待发的思路和卡点自动跳过。

## [v1.1.0] - 2026-12-05

### 新功能与改进
- **在线版本与公告检查（`bridge/bridge_updater.py`）**：优先读取 GitHub Releases（`mykakaru/feiyu-t3-bridge`），并兼容仓库内 `bridge/version.json` 清单兜底；默认每 3 天自动在线检查一次，支持在托盘设置页切换为「每 3 天 / 每天 / 每周 / 关闭自动检查（仅手动）」。
- **Honeycam 风格本地更新弹窗（`bridge/WecomBridge.cs`）**：发现新版本时自动弹出桌面提示窗，展示当前版本 vs 最新版本、发布日期与完整更新公告，提供「立即更新」「稍后提醒（24 小时冷却）」「跳过此版本」「在浏览器中查看 Release」及「不再自动检查更新」常用选项。
- **本地安全热更新**：点击「立即更新」后自动下载官方 GitHub 源码包，先将待覆盖源码备份至 `backups/pre-update-*`，仅覆盖白名单内的 `bridge/` 源码文件，严格保护 `t3-bridge-config.json`、`identity_mapping.json`、`routing_settings.json`、`*.dpapi`、`*.sqlite3`、`queue/` 等本机配置与运行态数据；若 `WecomBridge.cs` 有变更，自动调用本机 `csc.exe` 预编译并通过独立退避脚本平滑替换并重启服务。
- **托盘设置页与右键菜单整合**：在「模型与路由设置」页签下方新增「版本与自动更新」设置卡片（当前版本、更新状态、检查周期下拉框、立即检查更新、查看公告、恢复跳过版本），并在托盘右键菜单增加「检查更新…」快捷入口。

### 升级注意事项
- 完全向后兼容既有配置与双 Bot DPAPI 凭据，升级过程无需重新登录企微或修改 T3 配置。
- 后续每次更新肥鱼桥源码时，请同步更新 `bridge/version.json`、`CHANGELOG.md`，经 `scripts/sync_from_live.py` 与 `scripts/sanitize_audit.py` 审计后推送并发布对应 Tag 的 GitHub Release，以便其他用户的本地端自动收到更新公告。
