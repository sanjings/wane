# Wane 隐含不变量：形式化证明与反例分析

本文档系统梳理 Wane 代码库中所有关键隐含不变量，区分：
1. **已发现并修复的 10 个反例（CE1–CE10）**；
2. **全空间有限状态模型检测（100% 完备验证，零抽样盲区）**；
3. **代数与序关系的形式化证明**；
4. **38 个历史已修 Bug 到属性测试（PBT）的完整映射**。

---

## 一、已实证发现并修复的反例（CE1–CE10）

| 编号 | 隐含不变量 | 原反例（HEAD `6288db2` 已复现） | 修复方式与回归验证 |
|---|---|---|---|
| **CE1** | 同一重置周期内重置时间抖动 $\le 300\text{s}$ 时 `same_notice` 不重发通知，且严格对称 | Cursor `cycleEnd` 单位为**毫秒**，`CYCLE_SLACK_SECONDS=300` 按**秒**比较；`cycleEnd` 仅抖动 +1s（+1000ms）即触发重复告警；且 `same_notice` 未检查 `len(new)==4` | `lib/notify.py` 的 `cycle_token` 将 $>10^{12}$ 的毫秒时间戳归一化为秒，`same_notice` 双侧校验 4 段并验证对称性（`tests/test_notify.py`） |
| **CE2** | 凭据通过校验写入 Keychain 后，下轮取数必须读到等价凭据 | Swift `normalizeToken` 未去首尾引号，粘贴 `"sk-..."` 经 `verify_deepseek_key`（去引号）通过后被带引号写入 Keychain，但 `read_deepseek_key` 不去引号导致立报 401；另 Claude 多 `sessionKey=` 时 Swift 正向匹配与 Python 反向匹配不一致 | `lib/report.py` 的 `read_deepseek_key` 统一调用 `normalize_token`；`native/main.swift` 的 `normalizeToken` 统一剥离引号并改用 `.backwards` 匹配 `sessionkey=` |
| **CE3** | `parse_version` 全定义不抛异常，`is_newer` 构成严格弱序 | Python `str.isdigit()` 对 Unicode `"²"` 返回 `True`，`int("²")` 抛出未捕获 `ValueError`（`parse_version("v1.².0")` 崩溃，`v1.0.0-²` 在 `is_newer` 崩溃） | `lib/release_check.py` 引入 `_ascii_digits` 并限定 `_pre_ok` 为 ASCII（`tests/test_release_check.py` 400 组 Unicode PBT） |
| **CE4** | 已过期的 429 退避不再污染防连点回显 | `resolve_guarded(..., skip_fetch=True)` 无条件传递 `backoff["error"]`，未校验 `now < until`，把健康缓存标为 `stale=True, err="HTTP 429"` | 仅当 `0 < until - now <= BACKOFF_MAX_SECONDS` 时视为活跃退避（`tests/test_report.py` 3,840 态全空间模型检测） |
| **CE5** | 系统时钟回拨不导致缓存/冷却/退避永久锁死或历史误清 | `is_fresh` / `agy_cooldown` 在 `now < ts` 时永久命中；`notify.plan_notifications` 在 `now < at` 时永久困住已恢复条目；`append_history_samples` 用全系列最大时间戳作 `reference`，单系列异常未来点会清空其余正常系列 | 全部时间窗改用 `0 <= elapsed < limit`（回拨视为过期/释放）；退避超 `BACKOFF_MAX_SECONDS` 自动清除；历史清理仅以当前 `sample_ts` 为基准 |
| **CE6** | `newest_codex_limits` 窗口合并与文件/行顺序无关（满足交换律） | 原 `anchorReset` 锁定首个遇到的 `resets_at`，链式抖动 `[90%@10000, 80%@10080, 50%@10130]` 正序得 `50%`、逆序得 `80%`，均丢失最高值 `90%` | 改为对全量观测按 `resets_at` 排序后自右向左做 1D 单链接聚类（相邻差 $\le 120\text{s}$ 归同簇），簇内取最大 `used_percent`（见下文证明） |
| **CE7** | ISO-8601 解析在目标运行时（Python 3.9.6）兼容 RFC 3339 | Python 3.9 `fromisoformat` 仅认 0/3/6 位小数且不认小写 `z`，纳秒级时间戳如 `...123456789Z` 解析失败返回 `0`/`None` | 统一 `_parse_iso_epoch` 正则归一化任意小数位至 6 位微秒并兼容 `z`/`Z`（`tests/test_report.py` PBT） |
| **CE8** | 子进程 stdout 管道在任意输出长度下不死锁 | `QuotaNotifier.swift` 与 `UpdateCheck.swift` 先 `while process.isRunning { sleep }` 再读 stdout，输出超 macOS 64KB 管道缓冲必死锁 | 统一抽象为 `ProcessRunner`（`native/UpdateCheck.swift`），并发线程排空管道 + 信号量超时 |
| **CE9** | `normalize_config` 产出必定合法且满足 `warn <= danger` | `cacheSeconds.local`、阈值、`barWidth` 非法类型可令主流程抛 `TypeError`；设置窗允许保存 `warn > danger` 导致 `warn` 状态不可达 | `normalize_config` 全面校验并钳制所有数值字段且强制 `warn <= danger`；`SettingsWindow.swift` 保存前校验并弹窗阻断 |
| **CE10** | 凭据标为 `invalid`（登录已过期）时绝不继续显示旧缓存数值 | 非 `CredentialError` 的 `HttpStatusError(403)` 置 `circuit(403)` 却保留旧缓存返回 `stale=True`，同时 `build_credential_states` 标为 `invalid`，语义冲突 | `resolve_guarded` 将 401/403 熔断与异常统一归为丢缓存且不降级展示旧值（3,840 态全空间证明） |

*(额外加固：1) `scripts/install.sh` 补齐 `.sha256` 文件名校验与 zip 符号链接拒绝；2) `ReportWorker` 改为 `requestLock`/`stateLock` 锁分离 + POSIX self-pipe `poll()` 读超时，退出 `<1ms` 中断 31s 慢请求，设置页校验/写 Keychain 独立走 `ProcessRunner`，入口与 `ProcessRunner` 统一 `signal(SIGPIPE, SIG_IGN)`；3) `lib/release_check.py:apply_cli` 恢复 `--wait-pid` 60 秒等待上限及“失败但完整回滚后重开旧版 App”；4) `WorkerContext` Keychain 缓存改为入线程池前单次校验指纹 + `threading.Lock` 保护。)*

---

## 二、有限状态机全空间穷举证明（100% 完备）

以下状态机已在对应自测中实现**全笛卡尔积状态空间穷举**（非抽样），每次运行 CI 均完整重证：

| 状态机 | 抽象状态空间规模 | 证明的不变量 | 实现位置 |
|---|---:|---|---|
| `resolve_guarded` 风控状态机 | **3,840 态**（`2×4×2×3×4×2×2×5`） | 禁用零调用；`skip_fetch` 零调用且不复活过期退避；跨凭据缓存零泄漏；401/403 熔断与异常必丢缓存且不展示旧值；成功必清熔断与退避；429 退避严格落于 $(0, 3600]$ | [tests/test_report.py](file:///Users/sanjings/Desktop/my-github/wane/tests/test_report.py) |
| `notify.plan_notifications` 账本状态机 | **60 态**（`2×5×2×3`） | 禁用态零投递且不新增已发条目；同周期抖动 $\le 300\text{s}$ 不重发；阈值/级别/跨周期变化立刻发；时钟回拨自动释放已恢复条目 | [tests/test_notify.py](file:///Users/sanjings/Desktop/my-github/wane/tests/test_notify.py) |
| `apply_update` / `_restore` 事务更新 | **20 态**（5 故障点 × 2 回滚态 × 2 配置态） | 成功时保留用户 `config.json` 与 `cache/`；单点失败必字节级完全回滚至原状；回滚失败必置 `rollback_incomplete=True`、保留非空备份目录并落盘恢复说明 | [tests/test_release_check.py](file:///Users/sanjings/Desktop/my-github/wane/tests/test_release_check.py) |
| `AutoStart` 展示与控制转移矩阵 | **170 态**（60 展示 + 10 启动 + 100 切换） | 启动检查与刷新永不调用 `register`/`unregister`；未确认开启绝不在引导中承诺已自启；macOS 12 永远禁用开关；切换后始终以回读系统真实态为准 | [native/AutoStartSelfTest.swift](file:///Users/sanjings/Desktop/my-github/wane/native/AutoStartSelfTest.swift) |

---

## 三、核心代数与几何不变量形式化证明

### 1. SemVer `is_newer` 严格弱序证明（`lib/release_check.py`）
- **定义域**：设 $V = \{ \text{parse\_version}(s) \mid s \in \Sigma^* \} \setminus \{\text{None}\}$。因 `_ascii_digits` 仅接受非空 ASCII 数字且拒绝前导零，`parse_version` 对任意 $s$ 全定义终止，且元素形如 $v = (M, m, p, R) \in \mathbb{N}^3 \times T^*$。
- **嵌入映射**：定义 $\phi(M, m, p, R) = (M, m, p, \mathbb{1}_{R=\emptyset}, [\kappa(r) \mid r \in R])$，其中 $\kappa(r) = (0, \text{int}(r))$ 若 $r$ 为纯 ASCII 数字，否则 $(1, r)$。
- **证明**：`is_newer(a, b)` 精确等价于全序字典序 $\phi(a) >_{\text{lex}} \phi(b)$：
  - 若 $(M,m,p)$ 不等，比较前 3 项；
  - 否则正式版（$\mathbb{1}_{R=\emptyset}=1$）严格大于任何预发布版（$0$）；
  - 若均为预发布版，按元素 $\kappa$ 字典序比较，前缀相同时较长者大。
  - 因为 $\mathbb{N}$、$\{0,1\}$、$\{0,1\}\times(\mathbb{N}\cup\Sigma^*)$ 均为全序，其有限字典序积为严格全序；又 $\phi$ 在 $V$ 上单射，故 `is_newer` 是 $V$ 上的**严格全序（必然满足反自反、非对称、传递性与不可比即相等）**。$\blacksquare$

### 2. Codex 单链接聚类合并的交换律与单调性证明（`lib/report.py`）
- 设有限观测多重集 $S = \{(r_i, p_i, e_i, m_i)\}_{i=1}^n$（均含正 `resets_at`）。
- `_merge_codex_window(S)` 首先按 $r_i$ 排序得到 $r_{(1)} \le \dots \le r_{(n)}$，再从右向左取最大后缀簇 $C(S) = \{x \in S \mid \forall \text{相邻对 } (u,v) \text{ 在 } [x, r_{(n)}] \text{ 间}, v - u \le 120\}$。
- **顺序无关性（交换律）**：多重集排序后的序列 $r_{(1)} \le \dots \le r_{(n)}$ 仅依赖 $S$ 的元素频次，与输入文件和行顺序完全无关；因此簇 $C(S)$ 与顺序无关。簇内最大用量 $\max_{x \in C(S)} (x.\text{pct}, x.\text{reset})$ 及最新时间戳 $\max_{x \in C(S)} (\mathbb{1}_{e\neq\text{None}}, e, m, r)$ 均为全序上的最大值，与输入排列无关。
- **同窗口单调性**：向当前活跃窗口新增任意观测 $y$（满足 $|y.\text{reset} - r_{(n)}| \le 120$）后，$C(S \cup \{y\}) \supseteq C(S) \cup \{y\}$，故 $\max_{x \in C(S\cup\{y\})} x.\text{pct} \ge \max(\max_{x \in C(S)} x.\text{pct}, y.\text{pct})$，用量绝不因抖动倒退。$\blacksquare$

### 3. `normalize_source_order` 幂等性与双射完整性（`lib/report.py` 与 `native/SettingsFormLayout.swift`）
- 设 $D = \text{SOURCE\_ORDER\_DEFAULT}$（$|D| = 6$，元素互异）。函数 $f(L)$ 先按首次出现顺序收集 $L \cap D$，再按 $D$ 顺序追加 $D \setminus (L \cap D)$。
- **完整性**：$f(L)$ 必为 $D$ 的一个排列（无重复、无未知项、长度恒为 6）。
- **幂等性**：对 $f(L)$ 再次应用 $f$ 时，因 $f(L)$ 中所有元素均属 $D$ 且互异，第一轮收集原样保留 $f(L)$，第二轮补齐集为空，故 $f(f(L)) = f(L)$。$\blacksquare$

### 4. `compute_backoff_seconds` 与 `clamp_fetch_cache_seconds` 有界单调性
- 设 $B_0 = 900, B_{\max} = 3600$。对任意 $c \in \mathbb{Z}$，$s = \max(1, c) \ge 1$，则 $d_0(c) = \min(3600, 900 \cdot 2^{\min(s-1,10)}) \in [900, 3600]$ 且随 $c$ 单调不减；叠加非负 `Retry-After` $r \ge 0$ 后 $\min(3600, \max(d_0(c), r)) \in [900, 3600]$ 仍单调不减且严格上界 $3600$。
- `clamp_fetch_cache_seconds(x)` 对非数字/布尔/非有限值返回 $300 \ge 60$，对有限数返回 $\max(60, x) \ge 60$，故值域恒落于 $[60, +\infty)$ 且满足幂等性 $g(g(x)) = g(x)$。$\blacksquare$

### 5. UI 布局与进度轨边界证明（`native/MenuDetailLayout.swift`, `native/SettingsFormLayout.swift`）
- `MenuDetailLayout.fillWidth(w, f, t)`：当 $w \le 0$ 或 $f \le 0$ 返回 $0$；当 $w > 0, f > 0$ 时令 $c = \text{clamp}_{[0,1]}(f)$，返回 $\min(w, \max(t, w \cdot c))$，恒满足 $0 \le \text{fillWidth} \le w$ 且 $f > 0 \implies \text{fillWidth} \ge \min(w, t)$（最小可见圆头不消失且永不溢出轨道）。
- `SettingsFormLayout.actionRowStatusPlacement`：仅当 $\text{inlineMax} = W - w_q - g_{\min} - w_a - w_s - 2\delta > 0$ 且 $w_{\text{status}} \le \text{inlineMax}$ 时返回 `.inline`，此时左侧退出按钮、最小间距 $g_{\min}$、状态标签与右侧双按钮总宽 $\le W$，数学上保证零重叠、不压窄按钮；否则切换 `.aboveRow` 独立换行。$\blacksquare$

---

## 四、38 个历史已修 Bug → 属性测试覆盖索引

| 领域 | 历史修复提交 | 对应属性/契约测试 |
|---|---|---|
| Codex 窗口合并与归档扫描（6） | `06f2a88` `b295452` `27c9fca` `7edcce5` `a232cc0` `de30030` | `tests/test_report.py` (`codex_merge_order_independent_and_monotonic`, `_check_codex_archived_and_incremental`) |
| 刷新节流、熔断、退避与 `lastErrors`（6） | `c1d8d77` `17d3fd7` `7edcce5` `2c76ac5` `e3e3623` `62f99ea` | `tests/test_report.py` (`resolve_guarded_fsm` 3,840 态, `backoff_bounds_and_monotonicity`, `manual_throttled_clock_rollback`) |
| 凭据状态、校验与禁用源隔离（4） | `39ebf2e` `35a39e5` `64ce875` `4c734bc` | `tests/test_report.py` (`_check_credentials_and_disabled_sources`) + `native/SettingsFormLayoutSelfTest.swift` |
| Command Code 窗口与趋势抑制（6） | `ee361b4` `2a80735` `aa93fc7` `9b6ac8d` `e9c2f74` `592931c` | `tests/test_report.py` (`commandcode_window_idle_and_expired`, `_check_commandcode_properties`) |
| 通知去重与重置抖动（1） | `394fd44` | `tests/test_notify.py` (`cycle_jitter_dedup_including_cursor_ms`, `notify_plan_fsm` 60 态, `commit_deliveries_partial_failure`) |
| 自动更新回退与安装安全（6） | `cad4510` `eb940e6` `16a458c` `2625bcc` `90841c0` `f665d95` | `tests/test_release_check.py` (`apply_update_fault_matrix` 20 态, `recovery_dialog_no_script_injection`) + `scripts/install.sh` |
| Swift UI、布局、色彩、退出与自启（9+） | `b0d4399` `2c2613a` `0e98d54` `01b7caa` `ab49c40` `046f6c7` `785f2eb` `83691a6` `64b10fe` `43b6b30` `9ba54dd` `016a8bf` `7092976` `38452ba` `3748ce1` | `native/AutoStartSelfTest.swift` (170 态), `QuotaBarViewSelfTest.swift`, `MenuDetailLayoutSelfTest.swift`, `SettingsFormLayoutSelfTest.swift`, `SettingsConfigSelfTest.swift`, `OnboardingGuideSelfTest.swift` |

*(建模前提说明：`trend_summary` 对陈旧样本 `now > last_ts` 仍按最后采样点的速度外推剩余时长，这是因 Codex/低频轮询在空闲期不产生新消耗，故意不按空闲时长倒扣。)*
