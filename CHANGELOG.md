# Changelog

本文件记录 **Feiyu T3 Bridge（肥鱼桥）** 的正式版本与更新公告，与 `bridge/version.json` 及 GitHub Releases 保持同步。

---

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
