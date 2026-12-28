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

## 首轮验收定向返工

在同一工作树与既有提交之上做了以下定向修复与反例验证，未重写历史：

1. **设置验证链路**：`run_verify` 改为非阻塞尝试 `refresh.lock`，整轮刷新占用锁时立即返回 busy，避免设置页 20 秒超时；verify 显式传入许可并受撤权约束，同时检查全局 10 秒与分源冷却、失败等待和 429 退避，成功/实际尝试后记录全局冷却。同身份首次 401/403 现在清缓存并持久写入熔断，跨重启保持；试填与当前身份不同的新凭据失败时不改动旧身份缓存、暂停与退避；验证成功写入同身份结果，随后自动刷新只补到期源（`configureCredential` 成功后改为自动刷新）。修复 `_refresh` 中 Codex 取时偏移 1ms 导致漏记 `manualTs` 的问题：统一使用本轮 `now`，并让 Codex 重验真正消耗全局冷却。
2. **Worker 与单次回退**：`ReportWorker` 记录请求帧是否已写出；写出后遇 EOF、坏包、读超时（含快源已 429 后慢源挂起）只走缓存读取（worker `cached` 或单次 `--json --cached`），不再启动第二次刷新。`runScript` 逻辑抽为 `RefreshRunner`，覆盖 worker 无法启动时的完整单次回退路径；单次脚本启动前复查许可文件，结束时清理 `activeFetchProcess`、关闭管道，应用退出时终止运行中的单次进程。
3. **异步缓存、隐藏与手动意图**：启动与打开菜单改为后台异步读取缓存，主线程不等待 worker/single-shot；worker 正忙时回退到独立的缓存读取进程。缓存每次按当前时间与身份重新裁剪窗口；菜单打开时刷新显示，保留未过期窗口。忙时多次刷新请求合并为一次，且保留手动刷新意图。Codex 跨重启隐藏旧快照，到期后按 `attempt` 时间恢复采样。
4. **Antigravity 身份与暂停**：worker 只有在本进程实际观察过 agy 结果（`ctx.agy_ts`）时才复用/展示缓存，跨进程不认磁盘旧值。明确鉴权失败写入持久 `paused` 状态，自动与手动刷新均不绕过，只有真实重新验证解析成功才清除；设置引导的“立即验证”改为真实执行 `--verify-agy`，仅发现可执行文件不再算验证成功。
5. **Cursor/Grok 独立端点**：主池与 Grok 单端网络失败、429、无权益分开处理：保留另一端的有效结果，同时按部分失败进入失败等待/429 退避；部分或旧值不进入历史采样，也不参与告警提取。
6. **agy 帮助与进程组清理**：`usage --help` 返回码 0 但仅含通用 Usage/用法（即使列出 `--json` 选项）时判定为能力未知并优先尝试 `usage --json`，不再误判旧版或支持；子进程每次启动前复查许可；进程组清理无条件对整个进程组发送 SIGTERM/SIGKILL，即使父进程先退或子进程忽略 SIGTERM 也清理子进程。

定向反例测试位于 `tests/test_refresh_phase1.py`（`VerifyChainTest`、`CursorEndpointTest`、`WindowIdentityVisibilityTest`、`AgyHelpAndCleanupTest` 以及 `AntigravityTest` 的 agy 身份/暂停用例），Swift `WORKER_SELFTEST` 补充了坏包/EOF/超时只读缓存、单次回退与清理、挂起 worker 进程清理、待处理手动意图合并和异步缓存不阻塞调用线程的自测。

## 假时钟验收证据（离线模拟端点，0/300/600 秒）

测试文件：`tests/test_refresh_phase1.py`，由 `python3 lib/report.py --self-test` 一并执行。
全源启用、新建默认配置，假时钟偏移 0 / 300 / 600 秒，单次 `run_refresh` 耗时为本机墙钟实测：

```
phase1 fake-clock: t=0   triggers=[agy_help, agy_usage, cc_credits, cc_subs, claude_orgs, claude_usage, codex, cursor_grok, cursor_main, deepseek] elapsed_ms=2.72
phase1 fake-clock: t=300 triggers=[agy_usage, cc_credits, cc_subs, claude_orgs, claude_usage, codex, deepseek] elapsed_ms=2.60
phase1 fake-clock: t=600 triggers=[agy_usage, cc_credits, cc_subs, claude_orgs, claude_usage, codex, cursor_grok, cursor_main, deepseek] elapsed_ms=2.74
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

## 第二轮定向复验返工

在同一工作树与既有提交之上继续修复，未重写历史、未联网、未使用真实凭据：

1. **验证许可、后台执行与独立等待**：`lib/report.py` 为与当前身份不同的候选凭据建立独立持久等待槽 `verifyGuards`，首个 429/网络失败在 10 秒后与跨重启都不会重发，且不改动旧身份缓存、暂停与退避；Codex 重检在 `recover`/手动路径同时检查全局 10 秒冷却（补充“其他源手动刷新后 1 秒重检”反方向测试）。Swift 侧凭据校验与 agy 校验统一为后台执行的 `VerificationSession`，锁屏/睡眠/离线/退出时统一撤销许可并回收整个子进程组，迟到的校验结果直接丢弃、不写 Keychain、不更新验证状态；刷新结束只撤销本轮刷新许可，不误伤进行中的验证。
2. **超时预算与进程组回收**：Swift 验证外层预算统一为 45 秒（`refreshVerifyBudget`），覆盖 agy 内层探测 5 秒 + 查询 30 秒及余量；单次刷新与验证子进程改为独立进程组启动，超时、取消、父进程先退出或子孙忽略 SIGTERM 时均清理整组并回收僵尸进程。Python 单次验证/刷新路径也安装 SIGTERM/SIGINT 处理，退出前清理被捕获的子进程组。补充外层先超时、父进程先退出、验证取消与单次刷新取消的 Swift 离线自测，以及 SIGTERM 清理子组的 Python 离线测试。
3. **离线菜单与缓存失败**：离线/暂停期间定时刷新改为只读取本地缓存，不发网络刷新请求；按当前时间与身份重新裁剪后的 payload 会同时更新菜单栏与已展开菜单。缓存双失败时清空旧 payload，不再回退复用旧数字；隐藏数字时仍保留设置入口，避免展示旧身份数据。
4. **Antigravity 403 与验证结果映射**：agy 返回 `HTTP 403 Forbidden`（以及 `HTTP 401`）时与 401 鉴权失败一样清空 agy 值并持久暂停，自动/手动刷新与真实重验失败都不能绕过，真实重验成功才恢复；补充常驻 worker 与独立单次验证（`ctx=None`）两种上下文的 1300 验/1301 刷新身份限制测试。安装可执行文件不再等同于配置成功；`OnboardingGuide` 与 `SettingsWindow` 增加真实校验结果映射，区分未安装、暂停、限流、未登录并复用已有错误反馈。
5. **Cursor/Grok 与 Command Code 单端失败**：修正测试中原反向断言；Grok 56% 场景保留原始重置时间 86400 秒。单个端点网络失败或 429 时保留同身份仍有效的旧端点值及原重置时间，更新另一端新值，进入失败等待/429 退避且不采样、不告警；过期、换身份或明确无权益时清除旧值。Command Code credits/subscriptions 单端失败或部分 429 同样保留同身份有效部分与原月度重置时间，并覆盖主池反向失败、部分 429 与 Command Code 同类路径。

用户可见文案记录（Antigravity 引导文案已获批准并应用，其他数据源标题、小标题、布局与行为保持不变）：

- `native/OnboardingGuide.swift` 与 `native/SettingsWindow.swift` 将 Antigravity 引导步骤小标题改为“验证额度”，说明逐字为：“点击『立即验证』时，Wane 会尝试通过 agy 查询 Antigravity 额度。”；其余数据源小标题保持原样（ChatGPT（Codex）为“检查登录状态”，其余为“填入后立即验证”）。
- 校验失败提示复用既有文案：未安装沿用“还没找到 agy 命令：请先安装并登录官方 Antigravity CLI，再验证，或跳过此步。”；暂停沿用“已暂停：锁屏、睡眠或离线期间不验证”/“正在刷新，请稍后重试”；限流沿用“请求受限，稍后自动重试”/“操作过于频繁，请 10 秒后再试”；未登录沿用“未登录”。

## 第三轮定向复验返工

在同一工作树与既有提交之上继续修复，未重写历史、未联网、未使用真实凭据，未新增或调整用户可见文案与布局：

1. **验证恢复、取消与旧身份**：`lib/report.py` 的候选凭据等待校验不再用候选自身 401/403 熔断拦截明确重验，首配或更换凭据的同一候选在全局 10 秒冷却后可重新验证并成功恢复；429 退避、普通失败等待、同身份自动暂停与旧身份缓存/暂停隔离保持不变。Swift 两个验证回调在主线程采纳结果前统一复查 `session.isCancelled`，覆盖 `finish()` 后撤权、恢复、再回调时丢弃迟到结果且不写入 Keychain。
2. **外层强杀与进程组回收**：`native/UpdateCheck.swift` 的进程组清理把 SIGTERM 等待从 0.2 秒放宽到 0.5 秒（覆盖内层信号处理 + 线程池清理 0.1+0.2 秒预算），取消改为后台回收并等待完成，超时/取消/正常退出均补 SIGKILL 并回收僵尸；`VerificationSession.cancel()` 先撤销许可再终止进程组，注册失败通过 `adopt` 执行 cancel+wait。Swift 自测补充 Python 信号处理 + 线程池 + 独立进程组忽略 TERM 替身（取消等待后 400ms 子 PID 消失）、注册失败回收与单次刷新清理。
3. **设置真实验证与结果映射**：Swift 的 Antigravity 真实验证优先经常驻 worker 同上下文执行（worker 不可用再回退单次进程），验证成功后立即自动刷新复用同上下文结果，累计 usage 只查询 1 次；独立单次进程与另一 worker 之间仍保持 `ctx.agy_ts` 跨进程身份保护。`OnboardingGuide` 与 `main.swift` 的结果映射只把明确鉴权失败依据（401/403、未登录、认证失败等）映射为登录已过期；普通超时、解析失败改为未配置状态并保留原始错误反馈，不再经 `agyVerified=false` 误报过期；引导状态与提示同时给出。

本轮未新增或修改用户可见文案；上述 Antigravity 引导文案已获批准并应用，见上文「用户可见文案记录」。

## 第四轮定向复验返工

在同一工作树与既有提交之上继续修复，未重写历史、未联网、未使用真实凭据，未新增或调整用户可见文案与布局（Antigravity 引导文案已获批准并应用，见上文「用户可见文案记录」）：

1. **宿主退出清理**：`ProcessRunner.Handle` 保持普通 `cancel()` 异步回收，新增 `cancelAndWait(timeout:)` 供退出路径先由 `revoke()` 撤销许可，再有界等待进程组清理完成；`RefreshRunner.terminate(waitTimeout:)` 与 `VerificationSession.waitForCleanup` 接入宿主退出路径，测试宿主真实调用 `applicationWillTerminate` 退出后由外部观察者检查刷新父子 PID 均已回收（连续两次），普通撤权 `cancel()` 仍为异步并在 0.1 秒内返回。
2. **agy 验证结果与到期复用**：明确验证成功的结果记录与最近成功时间一致的 `verifiedAt`；随后同一进程或新 worker 进程的立即自动刷新在 TTL 内复用验证结果（验证一次、刷新 +0），刷新成功后接管本进程缓存显示。身份未被本进程观察前 `cached_payload` 仍隐藏旧值；最近成功时间到 TTL 后自动重查且同刻触发只查一次；其他到期源照常查询；刷新新采集的结果不携带 `verifiedAt`，跨进程身份保护保持不变。设置验证回退仅 worker 未启动且验证帧未写出时允许，已写出遇 EOF/超时不重发。
3. **测试覆盖**：修正 `tests/test_refresh_phase1.py` 约 964–985 行反向断言并补充到期/其他源断言；新增真实 `report.py --worker` NDJSON 协议与单次 `--verify-agy` 的离线端到端测试（+1/+0、到期只查一次、常驻正常及 403 恢复后的显示）；Swift `WORKER_SELFTEST` 补充宿主退出外部观察者检查与验证帧已发送 EOF 不重发用例。

## 第五轮定向复验返工

在同一工作树与既有提交之上继续修复，未重写历史、未联网、未使用真实凭据，未新增或调整用户可见文案与布局：

1. **agy 身份隔离与展示/查询资格**：`lib/report.py` 把查询到期判断与展示资格分开：持久化 `agyLastSuccessAt` 记录最近成功调度时间，普通采样与独立验证后新 worker 在 TTL 内不提前查询；第四轮引入的 `verifiedAt == ts` 跨进程复用已撤销，它不再授权显示、失败兜底或回填 `ctx.agy_ts`，磁盘缓存命中也不能认领。只有同一 worker 亲自成功采样（或同上下文验证成功）可展示与复用，无可信交接时隐藏旧值；TTL 到期后的失败、超时与 429 退避不回退旧值。真实 `report.py --worker` NDJSON 与单次 `--verify-agy` 端到端覆盖 A=25% 换 B=35%/403/未知、连续新进程 cached→refresh×2→cached、1/299.99/300/301 秒增量 0/0/1/0、未确认前隐藏、到期失败退避隐藏与同 worker 复用。
2. **退出等待边界**：`native/UpdateCheck.swift` 的 `cancel()`/`cancelAndWait` 统一先异步启动进程组清理，等待改用单调时钟截止时间，主线程不再同步清理或阻塞 `waitpid`；`native/main.swift` 退出时先统一异步撤销刷新与全部验证句柄，再按共享截止时间等待，不再逐句柄累加预算；外部观察者检查宿主退出与全部父子 PID 均带超时。Swift `WORKER_SELFTEST` 补充故意超预算（0.1s 截止约 0.1s 返回，清理随后完成）、多句柄共享 0.2s 截止（约 0.2s 而非逐句柄 0.6s）及宿主退出后外部 PID 检查（刷新父子与两个验证句柄）。

## 引导文案批准与隔离候选包

1. **Antigravity 引导文案**：仅将 Antigravity 引导步骤小标题改为“验证额度”，说明改为已批准的逐字文案“点击『立即验证』时，Wane 会尝试通过 agy 查询 Antigravity 额度。”；其他数据源标题与小标题、引导布局、按钮及验证行为保持不变。`native/OnboardingGuideSelfTest.swift` 同步更新逐字文案断言，并补充其他数据源标题与小标题保持不变断言。
2. **隔离候选包**：使用一次性唯一 bundle id 与 `APP_OUTPUT` 构建到独立候选目录，不覆盖、不启动日常版 Wane.app，不联网、不执行真实查询；构建后仅离线执行 `codesign --verify --deep --strict` 等签名校验，真实查询留给 Checker。

## 第六轮定向复验返工

在原有提交历史之上做最小修复，未重写历史、未联网、未使用真实凭据、未执行真实 `agy`、未启动日常版或候选应用，本轮未新增或修改用户可见文案：

1. **agy 分流域与警告过滤**：`lib/report.py` 的 `_run_process_capture` 与 `_run_agy_usage` 不再拼接 `stdout + stderr` 判断鉴权，而是分别检查两个流，并按行过滤警告内容（`warning`/`warn` 行及 `optional plugin` 等插件警告）。有效额度 JSON 与无关 stderr 警告无论警告先到还是后到，自动刷新与明确验证都保留 25%/45% 结果，不进入暂停，TTL 内不重复查询。
2. **认证与权限反馈边界**：明确登录提示仍立即终止进程组并写入持久 `未登录` 暂停；真实 `HTTP 401`/`HTTP 403 Forbidden` 仍清值并持久暂停，只有真实重新验证成功才恢复。空输出 exit 1、单纯 `permission denied` / `403 permission denied` 与仅含无关 warning 的失败走既有 `没有返回额度` 失败等待与反馈，不报登录已过期、不进入认证暂停。Swift `OnboardingGuide.isAgyAuthFailure` 同样忽略警告行；单纯权限拒绝保留原错误反馈，不映射为未登录/登录已过期；警告行之外的明确登录提示仍映射为未登录。
3. **合成替身测试与前后证据**：新增 `AgyStreamClassificationTest`（真实子进程隔离替身，覆盖空输出 exit 1、403 权限拒绝、明确登录提示+警告仍及时阻断、多种无关 warning、有效 JSON+无关 stderr 先/后到达的自动刷新与明确验证、401/403 清值持久暂停与重验恢复）与 `AgyWorkerProtocolTest.test_worker_ignores_unrelated_stderr_warning_and_keeps_valid_result`（真实 worker NDJSON 子进程）。修复前该组测试失败 9 项（`optional plugin: login required` 被合并流命中导致 `{'ok': False, 'error': '未登录'}` 与持久暂停，worker 输出无 25%/45%）；修复后全部通过。`native/OnboardingGuideSelfTest.swift` 补充权限拒绝、无关警告与混合明确提示映射断言。

说明：此次离线反例与合成替身验证不等于已确定真机根因；真实 `agy` 是否输出该警告及其实际流/退出码仍待真机确认。

## 第七轮定向复验返工

在原有提交历史之上做最小修复，未重写历史、未联网、未使用真实凭据、未执行真实 `agy`、未启动日常版或候选应用，本轮未新增或修改用户可见文案：

1. **警告前缀行分类边界**：`lib/report.py` 仅过滤无关插件警告（`optional plugin` 等），不因 `warn`/`warning` 前缀整行跳过；警告前缀行只用强信号判定认证，`WARNING: HTTP 401 Unauthorized`、`WARNING: HTTP 403 Forbidden`、`[WARN] usage request failed: HTTP 403 Forbidden` 在自动刷新与明确验证中都会清空旧值并持久暂停，重启后自动/手动均不重发，成功重验后恢复；`[WARN] Please log in to continue` 等明确交互提示及时中断。精确 stderr `warning: login required`（无 plugin）仅为弱提示，流式、EOF 与最终判定都不单凭它杀进程或暂停：配 exit 0 有效 JSON 时，警告先/后到达 × 自动刷新与明确验证四组均显示 25%/45%、无 paused、验证成功，TTL 内再刷新累计只请求一次；配 HTTP 429 exit 1 时写入 429 退避而非认证暂停。单纯权限拒绝及带警告前缀的权限拒绝仍使用既有 `没有返回额度` 中性反馈，不报登录已过期并保留既有暂停。`native/OnboardingGuide.swift` 同步移除 `warn` 前缀整行忽略规则，补充 `please log in`/`please login`/`please sign in` 映射，权限拒绝与插件警告仍不映射为未登录。
2. **分流尾行与退出判定**：`_run_process_capture` 按换行拆分已完成行与未完成尾行，流式阶段只对完整行立即分类；未换行的明确交互提示在 0.4 秒有界窗口后中断；流关闭（EOF）与进程结束时统一包含尾行判定，`warning: login required` 无换行尾行同样保持弱提示。`login required` 先到并 flush、150ms 后补 `(optional plugin)` 换行及有效 JSON 时，与整行 `login required (optional plugin)` 一致，显示 25%/45% 且不暂停；覆盖多段切块、EOF 无换行尾行、警告后独立登录提示、`warning: login required` 配成功 JSON 与 429 分块、撤权与分块 401/提示行。
3. **合成替身测试与前后证据**：纠正反向断言后在基线 `77ce30e` 上运行定向 5 项测试记录 9 个子用例失败（`warning: login required` 有效 JSON 在警告先/后 × 刷新/验证四组均被误判、EOF 无换行尾行误判、警告-only exit 1 被误暂停、`warning: login required` 配 HTTP 429 未写入退避）；修复后同组通过，`AgyStreamClassificationTest` 整组 15 项测试通过；`native/OnboardingGuideSelfTest.swift` 补充对应警告前缀、混合提示、权限拒绝与分段插件警告断言，修复前首项新断言失败，修复后通过。

说明：此次离线反例与合成替身验证不等于已确定真机根因；真实 `agy` 是否输出这些文本及其实际流/退出码仍待真机确认。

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

- 离线反例与合成替身不能证明真机根因；真实 `agy` 的警告文本、输出流顺序、退出码及 401/403 实际表现仍待真机确认。
- 真实 `agy usage --json` 上游字段结构未在目标环境实测；当前只复用已观察的桶字段，结构不符会失败并等待重试，不猜字段。
- 真实网络端点、真实 Keychain、真实系统锁屏/睡眠/断网事件与 App GUI 启动流程未做真机联调。
- Swift 的 `NWPathMonitor` 断网事件与真实菜单交互只做了离屏编译、SessionGate 自测与 worker 自测，未启动应用操作真实系统。
