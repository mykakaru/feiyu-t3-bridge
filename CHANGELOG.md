# Changelog

本文件记录 **Feiyu T3 Bridge（肥鱼桥）** 的正式版本与更新公告，与 `bridge/version.json` 及 GitHub Releases 保持同步。

---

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
