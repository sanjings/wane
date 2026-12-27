# Wane 第一阶段刷新优化验收说明

基线：`main` `42c70bbd0728c244dbc43111a2a091003bb3310b`（`42c70bb`）。
本阶段只在本地离线验证，不联网、不读取真实凭据、不操作系统设置或登录项。

## 默认周期与显式配置

| 数据源 | 新建/缺省默认 | 说明 |
|---|---:|---|
| Codex | 300 秒 | 生效周期始终夹在 300–600 秒 |
| Antigravity（agy） | 300 秒 | 优先 `agy usage --json` |
| DeepSeek | 300 秒 | |
| Command Code | 300 秒 | |
| Cursor / Grok Bot | 600 秒 | 共用同一次 Cursor 取数 |
| Claude | 300 秒 | 保持原周期，不进入新的分组默认扩展 |

- 已有的显式 `display.cacheSeconds.fetch`（包括显式 300 秒）保留；旧配置中无法区分旧默认的 300 秒优先按已有设置处理。
- 新建或缺省配置使用分组默认；Codex 无论来自哪个配置路径都夹在 300–600 秒。
- 配置设置窗口保存时不再把旧的缺省 300 写回原本没有显式 `fetch` 的新建配置。

## 刷新生命周期

- 启动/打开菜单通过 `lib/report.py` 的 `cached_payload`（worker `cached` 或单次脚本 `--json --cached`）先展示有效的同身份本地缓存；网络只查询已到期的数据源。
- 缓存按来源身份（凭据 SHA-256）校验；窗口重置后按窗口分别隐藏旧值（Codex 双窗、Claude 各窗与模型窗、Cursor 月度池与 Grok Bot、Command Code 5 小时/周/月度 Form A、Antigravity 各桶）。
- 网络失败保留同身份有效值，并将下一次自动重试间隔按来源周期翻倍，封顶 6 小时；失败等待期间手动刷新同样不会重发。
- 锁屏、睡眠、会话失活、断网、退出通过一轮一授权（permit 文件）暂停刷新；恢复与定时触发同刻时由每源到期检查去重，到期源只补查一次。
- 撤权后所有来源都会在发起请求前、采集结束后复核授权；迟到结果不写入状态。恢复授权后全源重新按身份与窗口复核。
- EOF 不再重发请求；持久 worker 发生 EOF 时返回空结果；Codex app-server 在 EOF 时不重发协议帧。
- 退出时撤销 permit、停止网络监视、终止活动子进程并关闭 worker；worker 收到 SIGTERM 时终止子进程组。

## 手动刷新与保护

- 手动刷新只跳过普通缓存 TTL；每次实际发起尝试后 10 秒全局冷却（单源也有冷却），被 401/403、429、失败等待或撤权拦截时不消耗冷却。
- 401/403 同凭据熔断在自动刷新和普通手动刷新中保持暂停；更换为不同凭据身份，或显式验证成功后才解除。
- 429 退避按 15/30/60 分钟（含 `Retry-After`，60 分钟封顶）持久化，跨重启、手动刷新、重验均不可绕过。
- 保留原有更严保护：时钟回拨清理、401/403 不展示旧值、Retry-After 上限、手动冷却不因撤权消耗等。

## Antigravity

- 先运行本地 `agy usage --help` 判定能力：明确支持时走 `agy usage --json`。
- 只有明确旧版不支持（帮助报未知子命令/参数）时才回退 `agy --print /usage --output-format json`；探测超时或无法判定时仍优先尝试 `usage --json`，不会在失败后同轮改跑旧命令。
- 能力探测按可执行文件指纹缓存，避免每轮都探测。
- 命令失败进入失败等待，不重复请求；解析只接受已观察的 `groups[].buckets[]` 与已知桶字段，遇到未知字段或结构失败，不猜测字段。
- 输出登录提示时立刻结束整个进程组，不留下登录链接或等待 30 秒超时。

## 假时钟验收证据（离线模拟端点，0/300/600 秒）

测试文件：`tests/test_refresh_phase1.py`，由 `python3 lib/report.py --self-test` 一并执行。
全源启用、新建默认配置，假时钟偏移 0 / 300 / 600 秒，单次 `run_refresh` 耗时为本机墙钟实测：

```
phase1 fake-clock: t=0   triggers=[agy_help, agy_usage, cc_credits, cc_subs, claude_orgs, claude_usage, codex, cursor_grok, cursor_main, deepseek] elapsed_ms=2.76
phase1 fake-clock: t=300 triggers=[agy_usage, cc_credits, cc_subs, claude_orgs, claude_usage, codex, deepseek] elapsed_ms=2.64
phase1 fake-clock: t=600 triggers=[agy_usage, cc_credits, cc_subs, claude_orgs, claude_usage, codex, cursor_grok, cursor_main, deepseek] elapsed_ms=2.89
```

分源触发与端点计数结论：

- t=0：每源各一次；Cursor 主池 + Grok 两个端点各 1 次；Command Code credits/subscriptions 各 1 次；Claude organizations/usage 各 1 次；agy 帮助探测 1 次 + `usage --json` 1 次；Codex 1 次。同一时刻重复触发无新增请求。
- t=300：5 分钟组（Codex、agy、DeepSeek、Command Code）与 Claude 各 1 次；Cursor / Grok 仍命中 600 秒缓存，新增 0 次；agy 能力探测不再重复。
- t=600：全部来源到期；Cursor 主池 + Grok 各 1 次，其余来源各 1 次。
- 显式旧配置 `cacheSeconds.fetch=300` 保留后，Cursor / Grok 在 t=300 即到期并各触发 1 次。

其它离线验证覆盖：缓存不触发网络、身份变化隐藏旧值、逐窗口过期隐藏、失败保留值与重试翻倍、手动跳过普通缓存与 10 秒冷却、401/403 暂停与重验/换凭据恢复、429 15/30/60 分钟跨重启不可绕过、撤权全源复核与迟到结果丢弃、Antigravity 新命令/旧版回退/探测未知/未知字段失败/认证提示即时终止、Codex EOF 不重发。

## Claude 与 Command Code 只读评估（不迁移、不阻塞）

- **Claude**：保持 claude.ai 订阅用量既有两段只读接口（organizations → usage）、Keychain `sessionKey` 边界与 300 秒原周期。只接入通用缓存/窗口隐藏/失败退避保护，不改变接口路径、认证方式或凭据存储，不迁移渠道；单独评估无阻塞项。
- **Command Code**：维持只读 GET `/v1/billing/credits` 与 `/v1/billing/subscriptions`、Bearer API Key 与自定义 User-Agent 边界，默认 300 秒。仅复用通用风控与窗口隐藏逻辑，不调用未批准接口、不读取 CLI 登录文件，不迁移渠道；单独评估无阻塞项。

## 已执行检查与未验证项

已执行（本地离线）：

- `python3 lib/report.py --self-test`
- `python3 lib/notify.py --self-test`
- `python3 lib/release_check.py --self-test`
- `python3 lib/release_workflow_test.py`
- `PYTHONPATH=lib python3 -m unittest discover -s tests -p 'test_*.py'`
- `bash native/build.sh`
- CI 同款 Swift 自测（MenuDetailLayout、SettingsConfig、SettingsFormLayout、OnboardingGuide、AutoStart、QuotaBarView、`-D WORKER_SELFTEST`）

未验证（受约束禁止联网实测/真实凭据/系统操作）：

- 真实 `agy usage --json` 上游字段结构未在目标环境实测；当前只复用已观察的桶字段，结构不符会失败并等待重试，不猜字段。
- 真实网络端点、真实 Keychain、真实系统锁屏/睡眠/断网事件与 App GUI 启动流程未做真机联调。
- Swift 的 `NWPathMonitor` 断网事件与真实菜单交互只做了离屏编译、SessionGate 自测与 worker 自测，未启动应用操作真实系统。
