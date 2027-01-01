# Changelog

本项目的所有重要变更都记录在此文件中。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

## [0.2.7] - 2027-01-01

### Added

- `orch-flow land --precheck-report <path>` 支持复用绑定到同一任务、项目、仓库、提交、命令和日志的已通过隔离 gate 证据，减少 `precheck` 到 `land --apply` 的重复全量 gate；无效显式证据在合并前失败，合并后无效或缺失证据仍执行真实主 gate。
- 新增 `timeouts.queue_wait_sec` 配置（默认 `0`）：`0` 禁用等待上限并保持原有无限排队等待，正数（秒，允许小数）启用 queued 任务有界等待；预算耗尽时以 CAS 将任务与 turn 收敛为 `failed/queue_timeout`，并向该 turn 的 `worker.log` 追加含 `queue_timeout` 与 `wait_sec=` 的摘要。新增 `queue_timeout` 错误码（仅作为任务/turn 的 `error_code` 与日志文本，不是 CLI 错误信封，也不同于 `wait_timeout` 与运行 `timeout`），失败后可按既有规则 `task retry`。
- B3 终态与对账可观测：新增 `orch/orphan_ops.py::startup_reconcile_warnings`、`orch/process.py::process_alive_verified` 与 `job_exists`、`orch/task_ops.py::_worker_alive`、`orch/worker.py::_finish_turn`；`task status` 的 `worker_alive`、`task cancel --json` 的条件 `warnings` 与启动对账成功 payload 的 `reconcile_warnings` 及 stderr `WARNING:` 行为见 `README.md`。
- P6 集中状态机：新增薄模块 `orch/state_machine.py`（状态常量、task/turn/group 迁移表、字段白名单、`transition()`/`transition_where()` SQL 前校验与参数绑定），生产代码所有状态 UPDATE 汇聚到该单点入口；`tests/test_state_transitions.py` 覆盖迁移表、参数校验、行为回归与 AST 静态守卫。`README.md` 同步迁移表与残余边界。

### Changed

- queued worker 队列阶段加固：任务/turn 缺失等待 10 秒后不再返回 0 伪装成功，改为返回非零并尽力向已存在任务目录的 `runs/<task_id>/worker_boot.log` 追加 `worker_boot_missing_task ...` 诊断（不创建目录、不写数据库；`task logs` 不读取该文件），后续由既有 `reconcile_dead_workers` 收敛为 `failed/worker_lost`；队列阶段任何数据库/意外异常同样返回非零并尽力追加 `worker_queue_db_error ...`（固定前缀加脱敏摘要），不进入 `fail_worker_error`。正常排队等待行为默认不变（`queue_wait_sec = 0`），但 P7 缺行退出码与队列阶段数据库/意外异常退出行为有变化；把 `queue_wait_sec` 设为 `0` 只关闭排队超时，不恢复旧退出码，完整回退需回退代码提交。`README.md` 已同步配置、排队语义、错误码与升级影响说明。
- B5 方案 A：预拆 `cli.py` 与 `integration.py` 的纯内部辅助模块，行为无变化；worker 仅在 `ensure_home`、`load_config`、`db_connect` 三阶段失败时尽力追加脱敏的 `worker_boot_startup_error` 启动诊断。该诊断不重定向 spawn 的 stdout/stderr，不在每次 spawn 创建 `worker_boot.log`，日志写失败不改变返回码。
- `task submit`、`task continue`、`task retry` 缩短 SQLite `BEGIN IMMEDIATE` 写事务持锁时间：Advisor provider 子进程评估移到事务外，最终事务内重读并复核任务、父组、项目、turn 与显式 prompt 快照后再落盘、写入决策行、应用 timeout、启动 worker 并提交。`task continue`/`task retry` 快照漂移时在事务外最多重评估一次；第二次仍漂移则回滚、重读并重跑普通业务校验并保证零残留，业务状态异常保留既有错误码，业务状态正常而仅快照漂移时返回 `worker_spawn_failed`。`task submit` 的草稿字段在登记前不可变，`project.kind` 变化按登记失败处理（零残留、不重评估）。`recent_task_count` 等非关键统计漂移不触发失败；显式 prompt 内容变化触发单次重评估且不报 `prompt_changed`，stored prompt 变化仍返回 `prompt_changed`。
- `project_guard.json` 默认测试命令按 `AGENTS.md` 回退口径从 `python scripts/run_tests_parallel.py` 切回 `python -m unittest discover -s tests -v`：并行 runner 在最终全量门禁中连续两次出现负载相关时序失败（`task wait`、`precheck` gate 超时和 `cmd` 子进程 pid 文件等待），不再尝试第二轮并行。并行 runner 与 `tests/test_run_tests_parallel.py` 保留为可选工具，后续单独调优后再评估启用。
- P3 启动对账失败不再静默：异常与部分清理错误经脱敏后输出到 stderr 的 `WARNING:` 行，成功 JSON payload 在告警非空时追加 `reconcile_warnings`；错误信封不新增该字段，退出码、成功 JSON 单行 stdout 与 `watch`/`task retry --dry-run` 跳过对账的契约不变，对账失败不阻断主命令。
- P4 worker 收尾写库被拒不再忽略：按真值判定 `_finish_db`，取消态追加 `finish_db_skipped reason=cancelled ...` 并保持 cancelled，非取消态抛 `finish_db_rejected ...` 由 `worker_main` 既有异常处理收敛为 `failed/worker_error`；`fail_worker_error` 改为追加写 `worker.log`，保留既有诊断行与独立新行开始的 traceback。兼容影响：取消竞态不再被静默忽略，日志从覆盖改为追加，错误信封与退出码不变。
- P5 收紧缺 token 的 worker 存活判定与降级取消告警：`process_alive_token(pid, None)` 与 group 锁保守语义保持不变；worker 侧改用 `process_alive_verified`（缺 token 为 False）与 `job_exists`（权限/跨完整性级别访问失败 fail-closed，仅作缺 token 时保守回退），`reconcile_dead_workers` 跳过自身 pid；取消路径在 job 终止失败且缺 token 时不调用裸 PID 终止，返回条件 `warnings`（`worker_kill_unverified`、`agent_kill_unverified`，文本模式 `warnings: [...]`）并追加 `worker_terminate_unverified pid=... reason=missing_token` / `agent_terminate_unverified pid=... reason=missing_token` 日志。兼容影响：无 token 的陈旧 running 行更易被收敛为 `failed/worker_lost`，正常取消与有 token 路径的响应键不变；Windows job 创建失败加缺 token 双重降级仍 fail-closed。

- P6 方案 A（含 U1）状态写入收口：`update_group_fenced` 含 `status` 时仅允许当前 `integrating` 且 run_id 匹配的目标 `verified|needs_integration|failed`，其它目标（含 `integrating`、未知/非字符串）、当前状态非 `integrating` 或 run_id 不匹配统一返回既有 `integration_fenced` 且不写库；不含 `status` 的动态字段更新、CLI 参数/配置/正常路径输出、事务边界、CAS/rowcount 与并发语义不变。不修改 DB schema/`SCHEMA_VERSION`、不加 CHECK/触发器；直接 SQL 或历史遗留未知状态仍可绕过迁移表，作为已知边界记录于 `README.md`。

- 版本升至 `0.2.7`，同步代码、配置、文档与测试中的当前版本引用；历史 `0.2.6` 及更早条目保留。

### Fixed

- 修复 `advisor.mode = "off"` 时 `task submit` 因 prepared decision 缺少顶层 `decision_type` 触发 `KeyError`、被误映射为 `worker_spawn_failed` 的回归；off 模式行为不变，仍不产生决策行与 Advisor 目录。
- 修复启动对账异常静默吞错、worker 终态写库被拒静默忽略与 `fail_worker_error` 覆盖既有 `worker.log` 诊断的问题；缺 token 且无 job 可终止的取消/对账不再以裸 PID 终止，改为留痕与告警。
- 修复 Windows 8.3 短路径下 task inbox 临时目录过滤失效；orch-flow CLI 对 stdout/stderr 采用替换编码错误，避免 cp1252 管道下无子命令 help 崩溃；同步修正相关测试路径断言。

## [0.2.6] - 2026-12-31

### Added

- 新增并行测试 runner `scripts/run_tests_parallel.py`：默认 6 worker、`--workers N` 支持 1–8，时间敏感测试按 ID 独占串行、其余按模块并行，校验 discovery 全集与结构化 worker 报告，内置 1223 秒看门狗、独立 stdio 文件与进程树清理，失败不自动重试；`tests/test_run_tests_parallel.py` 覆盖真实脚本入口与超时/崩溃/诊断等路径。`project_guard.json` 默认测试命令切换为 `python scripts/run_tests_parallel.py`。
- 新增 `prompts/task-context-packet.md` 七章节任务上下文包模板与 `tests/test_mainagent_prompt_contract.py`，同步 `README.md`、`AGENTS.md`、`CONTRIBUTING.md`、`docs/MAIN_AGENT.md`、`prompts/mainagent-bootstrap.md`：任务 prompt 强制投递、MainAgent 长期记忆唯一主笔、预算检查点/止损、验收时间账与 agent 指针政策。
- 新增腾讯 WorkBuddy（底层 CodeBuddy Code CLI）的 `workbuddy` generic 示例、适配器文档与静态加载/参数展开测试；示例说明 `codebuddy` / `cbc` 命令、列表权限映射（含 workspace-write 的 `--allowedTools "Bash,Read"`）以及 `session_id_json` + `session_id_regex` 的 JSON 数组兜底、JSON/resume 字段与受限环境变量名。
- 新增只读 `orch task inbox`，聚合失败任务、group 集成、审查报告与排队容量，支持 `--project`、`--reports-dir`、`--allow-file` 和 JSON/文本输出。命令使用临时稳定快照，不写 home、报告目录或源数据库，不做 reconcile。输出包含脱敏证据、`next_argv`、`next_exec`、`next_command`、`next_env` 与 allow-file 占位符，`next_env` 固定 `ORCH_HOME` 和 `ORCH_CMD`，land 仅提供 preflight 提示。报告、临时 worktree、gate 日志和后续数据库写入由 next 命令负责。路径敏感值会禁用对应 next 执行并追加 `redacted_secret`，`%VAR%` 经 cmd.exe 展开仍是已知限制。
- 新增 `task watch`，逐行输出普通任务的状态、心跳与终态事件，支持 `--json`（NDJSON）、`--terminal-only`、自定义轮询间隔和超时。
- `task retry` 可在省略 `--prompt-file` 时安全复用最近一次 submit/continue/retry 的 prompt，并新增只读 `--dry-run` 预检摘要，报告 agent 配置、prompt 哈希、timeout 与阻止原因。
- 将 `orch-flow` 作为独立配套 CLI 并入仓库与发布包，迁移 precheck、review、dispatch、land、路由配置、E2E 和测试；默认路径改为仓库相对或用户目录并提供环境变量覆盖。`land` 默认 dry-run，显式 `--apply` 只做本地 ff-only 合并且永不 push。
- `orch-flow dispatch` 增加可选容量感知路由。默认 routing 配置启用 least-pressure 选择，报告包含全局容量摘要、逐候选容量指标和 decision。容量配置或任务快照不可用时 fail-closed 返回 `capacity_unavailable`，显式 agent 继续绕过容量检查。
- `orch-flow` 的 precheck 与 `land --apply` gate 改为仓库外 detached 隔离 worktree，支持 setup 复用 gate_timeout 的独立预算与日志（最坏 2×），并在所有退出路径复核清理。review、precheck、land 接入经过幂等证据复核的 verified group integration branch 结果。
- 将配套工具纳入仓库门禁、发布白名单和干净安装验证，并同步使用文档。发布前 `0.2.5` 同版本本地构建仅作未发布预览，不得覆盖已公开的 `dist` 产物。

### Changed

- `task retry` 的 `--prompt-file` 改为可选。省略时严格校验保存 prompt 文件与最新 turn 的 `prompt_sha256`，新增 `prompt_hash_missing`、`prompt_file_missing`、`prompt_invalid`、`prompt_changed` 错误码；真实 payload 增加 `prompt_source` 与 `prompt_sha256`。
- 拆分 `worker.py` 与 `tasks.py` 的查询、状态辅助到独立模块，并保留原模块导出与测试 patch 兼容性。
- 启动器对有效路径型 `ORCH_PYTHON` 直接执行，减少一次版本预检。设置 `ORCH_PYTHON` 后无效、旧版或缺失候选均 fail-fast，不回退到 `py -3` 或 `python`。裸命令名先用 `where` 检查。直接使用旧版 `python -m orch` 现在通过 stderr 输出两行友好错误并以退出码 1 结束。
- 测试 `wait_task` 首轮与周期保留真实 CLI 对账和完整 payload，等待期间使用只读 SQLite 轮询并限制 CLI 回退频率，降低测试等待开销。
- 全量门禁改为仅在最终 tree 运行一次，同一 tree 复用结果；实现轮只跑定向测试与快速检查 `scripts/check.ps1 -ChangedOnly -SkipTests -SkipE2E`。时间抖动时先串行复跑失败 ID 作诊断，串行通过则加入独占清单；独占后仍抖动，或 runner 出现漏测、重复、错误退出码、孤儿进程或卡死时，立即回退 `python -m unittest discover -s tests -v`，不再尝试第二轮并行；runner 自身失败不自动重试。
- 版本升至 `0.2.6`，同步代码、配置、文档与测试中的当前版本引用；历史 `0.2.5` 及更早条目保留。

### Fixed

- 修复 Windows 非 UTF-8 控制台（如 cp1252）下并行测试 runner 打印非 ASCII 诊断时崩溃，以及 `orch-flow` 测试 fake CLI 输出非 ASCII JSON 时的编码失败；延长 `test_children_not_done_blocks_integrate` 的 mock 运行窗口，避免并行负载下 5 秒时序抖动。

## [0.2.5] - 2026-12-26

### Changed

- 修复只读 symlink 越界与 Git ignored 文件绕过，增加 Job Object 降级进程树回收、`kill_protection`、session id 统一过滤、stdout/stderr/tool 输出上限与 `output_truncated` 标记。日志采用增量 UTF-8 解码并统一为 LF，非法 session 原值不进入 artifacts。CLI 启动新增 3600 秒 grace 的孤儿 runs/worktree 对账，integration 清理改用只读删除并确认 worktree 注册已移除。`task continue` 不再增加 `retry_count`，ownership_lost 写入最小 meta。补充回归测试与安全/适配器文档。

- 真实入口 E2E（`e2e/run_e2e.py`）新增非空 `[folders] exclude`（目录规则与通配）的 folder 只读任务覆盖：验证 copy 快照排除、`isolation.json` 记录 `exclude`、被排除路径写入不触发 `readonly_violation` 与 cleanup，并验证未命中 `exclude` 的路径（如 `rogue.txt`）仍触发 `readonly_violation`。
- 测试维护：将 `tests/test_folder_fast.py` 拆分为 `tests/test_folder_fast.py`（5 个用例）与 `tests/test_folder_hash_isolation.py`（7 个用例），并将 `e2e/run_e2e.py` 的公共常量与辅助函数抽到 `e2e/e2e_support.py`；测试覆盖、运行时行为与 E2E 入口均无变化。
- 发布包必选清单与最终 ZIP 预期条目校验同步纳入 `e2e/e2e_support.py`，仓库守卫测试覆盖两者，防止后续调整白名单或打包校验清单漏打 E2E 公共辅助模块。
- 版本升至 `0.2.5`，同步代码、配置、文档与测试中的当前版本引用；历史 `0.2.4` 及更早条目保留。

## [0.2.4] - 2026-12-26

### Added

- folder 只读快照 `[folders] exclude` 配置（默认 `[]`）：支持按 POSIX 相对路径或任意一层 basename 的 `fnmatch` 模式排除文件、目录整棵子树与通配（如 `.git/`、`node_modules/`、`*.pyc`），copy 快照、hash 模式 baseline 与 `finalize_readonly` 校验共用同一份 exclude 并记录在 `isolation.json`，旧任务缺少该键按 `[]` 兼容；配置校验与运行时共用归一化（去除首尾空白与末尾 `/`，如 `cache /`、`cache/ `、` cache/` 均归一化为目录规则 `cache`），非法配置（含非字符串列表、空串、纯空白或仅斜杠）返回 `config_invalid`（键名 `folders.exclude`）。

### Changed

- 文件 I/O 与 git 收尾性能优化：`orch.security.redact()` 在同一进程缓存敏感环境变量值，并提供 `clear_secret_cache()` / `refresh_secret_cache()` 显式刷新入口；worker 的 stdout/stderr 日志改为约 64KB 缓冲 + 约 0.2s 周期批量 flush，保留逐行脱敏与退出/异常时的完整写盘，超时收尾时停止继续收集并保证已收集行与落盘一致；`task logs --tail` 从文件末尾按块 seek 读取，不再整文件读入；`finalize_git` 改用 `git add -A` + `git diff --cached --quiet` 判断变化，并将 `git diff --stat` 与 `git diff --patch` 合并为单次调用（显式 `--no-color` 且解析 helper 兼容 ANSI 彩色输入）；group 集成的 `diff_artifacts` 同样合并 diff 调用并复用解析 helper。
- folder 只读快照性能优化与安全边界：copy 阶段使用 `shutil.copy2`（恢复 Windows CopyFile2 快速路径与 copy2 元数据，复制失败由 copy2 异常包装为 `snapshot_failed` 且含相对路径）；`with_hash=True` 在复制完成后对稳定的 source 计算 SHA256 并构建 manifest，不再立即读取或 `stat` 新写入的 destination，`with_hash=False` 跳过哈希与 manifest 构建；准备期间要求源目录不被并发修改，哈希后复核源文件 `(st_size, st_mtime_ns)`，变化时清理临时快照并抛 `snapshot_failed`（`source changed during snapshot`），不静默生成不一致基线；`tree_manifest` / `tree_hash` 与 source 哈希在文件数 ≥32 时使用最多 `min(8, CPU 数)` 个标准库线程并行，小目录保持串行，条目排序、哈希值与 `snapshot_failed` 错误语义不变；Windows junction 按目录递归复制与哈希（不视为 symlink），维护祖先目录身份栈检测目录环并以 `snapshot_failed` 失败，并行哈希出错时取消其余待执行 futures；快照元数据契约明确为 copy 阶段用 `copy2`/`copystat` 保留权限/时间，manifest 与完成校验只覆盖内容/路径结构，不承诺 NTFS 扩展元数据；同步更新 `SECURITY.md` 的 exclude/junction 与并发修改隔离边界说明。
- 版本升至 `0.2.4`，同步代码、配置、文档与测试中的当前版本引用；历史 `0.2.3` 及更早条目保留。

## [0.2.3] - 2026-12-25

### Changed

- 拆分测试：`tests/test_readonly_isolation.py` 中 `rmtree_readonly` 相关测试移入 `tests/test_rmtree_readonly.py`；新增重试回调失败时原异常对象传播的直接单测（覆盖 Python 3.12+ `onexc` 异常对象与 Python 3.11 `onerror` `exc_info` tuple，以及 chmod 成功但重试仍失败的情况）。
- 仓库守卫 `tests/test_repo_guards.py`：抽取 `rmtree` 回调 AST 扫描 helper 并补负例自测；校验 `orch/util.py` 中带 `onexc`/`onerror` 的 `rmtree` 调用仅允许出现在 `rmtree_readonly` 内；README 推荐语要求是首个二级标题前、忽略代码围栏后 strip 严格匹配 `**MainAgent 推荐使用豆包工作。**` 的独立行；`_stale_version_refs` 支持 `~=` 版本范围前缀；`_slugify` 支持 HTML 实体解码与 Unicode 组合标记保留。
- `tests/test_observe.py`：把恒真的 `elapsed_sec >= 0` 断言改为 `int` 类型检查。
- `.github/workflows/release.yml`：`gh release view` 的错误匹配从 `release not found|not found|HTTP 404` 收紧为不区分大小写的 `release not found|HTTP 404`。
- 版本升至 `0.2.3`，同步代码、配置、文档与测试中的当前版本引用；历史 `0.2.2` 条目保留。

## [0.2.2] - 2026-12-25

### Added

- MainAgent 入口文档：README 推荐语与启用说明、`AGENTS.md` MainAgent 精简规则、`docs/MAIN_AGENT.md` 完整手册、`prompts/mainagent-bootstrap.md` 可粘贴规则、`CLAUDE.md` 指针。
- `tests/test_repo_guards.py` 仓库守卫：核心层不绑定具体内置 agent、禁止自动 push、版本一致、文档相对链接/锚点、本地路径引用、发布白名单同步与 `CLAUDE.md` 指针边界。

### Changed

- 核心配置层不再硬编码具体内置 agent：默认 limits、显示顺序、初始默认 agent 配置与 generic 校验分发下沉到 `orch/adapters/` 元数据与门面，外部行为不变。
- `examples/agents/claude.toml` 的 `env_allowlist` 增加 `ANTHROPIC_BASE_URL`、`CLAUDE_CODE_OAUTH_TOKEN`、`CLAUDE_CONFIG_DIR`（只写变量名），用于自定义网关/OAuth 配置。
- `.github/workflows/release.yml` 加固：checkout 不持久化凭据、release 并发组、版本字符校验、步骤间通过 env 传值、`gh release view` 区分明确“release not found”与其他错误。
- 版本升至 `0.2.2`，发布白名单与必含文件同步纳入 MainAgent 文档、prompt 与仓库守卫测试。

### Fixed

- Python 3.11 兼容：新增共享 `rmtree_readonly` 清理封装（Python 3.12+ 使用 `onexc`，Python 3.11 使用 `onerror`），修复 Python 3.11 上 worktree/folder 快照清理抛出 `TypeError` 的问题。
- CI 心跳测试竞态：等任务进入 running 且 `agent_pid` 非空（与启动时 `updated_at` 同一次写入）后再捕获初始心跳，保留心跳刷新与 `elapsed_sec >= 5` 断言。
- 测试临时目录清理在 Windows/CI 上因文件句柄短暂占用抛出 `PermissionError` 的抖动：重试后 ignore_errors 兜底。
- Claude 测试清理 `ORCH_GENERIC_CMD` 宿主环境变量，避免宿主环境影响。

## [0.2.1] - 2026-12-25

### Fixed

- `task retry` 在获取 group lock 与创建新 turn 前预检 agent 配置：配置缺失返回 `not_found`，配置损坏返回 `config_invalid`，且不改变任务状态、不产生新 turn 或 run 目录。
- `project update` 的 `--setup-cmd`、`--verify-cmd`、`--default-agent` 统一先 `strip()`：纯空白等价于清空（写入 `None`），非空值保存 trim 后的结果。

### Added

- `examples/agents/claude.toml`：Claude Code CLI 的 `generic` 适配器示例（`json` 输出、`resume` 与权限映射）。
- `.github/workflows/release.yml`：推送 `v*` tag 时自动校验版本、运行全量门禁、构建并干净安装验证发布包，然后创建或更新 GitHub Release 附件（`orch-v<ver>-win64.zip` + `SHA256SUMS`）。

## [0.2.0] - 2026-12-25

### Added

- 优先级排队调度：`--priority` 真正参与 worker claim 顺序（`high` > `normal` > `low`，同优先级 FIFO），按每个候选自身 agent 的并发上限跳过不可行候选，不抢占运行中任务。
- 任务观测：`task wait` 轮询普通任务到终态并返回结果 payload；`task logs` 按 turn 查看 `events.jsonl` / `stderr.log` / `result.md` 的最后 `n` 行脱敏内容。
- 运行时长与心跳：worker 在等待子进程期间每约 5 秒刷新 `tasks.updated_at`；`task status` 新增 `elapsed_sec`、`heartbeat_at`、`heartbeat_age_sec` 及对应文本输出。
- 项目生命周期：`project update` 修改名称、base ref、setup/verify 命令与默认 agent；`project remove` 在无任务引用时删除项目。
- 任务重试：`task retry` 为 `failed` / `timeout` 普通任务追加新 turn，清空 `agent_session_id` 并以新会话执行，同时保留 worktree、分支与历史 turns/runs。
- 新错误码：`wait_timeout`、`task_not_retryable`、`project_in_use`。

### Changed

- `task status`、`task wait`、`task logs`、`task retry`、`project update`、`project remove` 的 CLI 参数、JSON payload 与文本输出同步扩展；CLI parser 描述移除过时的 `(P0)`。
- `--priority` 从仅入库字段变为实际调度依据；高优先级只影响排队顺序，不抢占运行中任务。

## [0.1.0] - 2026-12-25

### Added

- Windows 首发版本：本地多智能体控制层，支持项目登记、异步任务、独立 git worktree 与 folder 只读快照。
- 任务生命周期：`task submit` / `status` / `list` / `result` / `continue` / `cancel` / `cleanup` / `prune`，以及 SQLite 状态库、产物与 diff 保留。
- 只读隔离：git detached worktree + fail-closed 校验；folder 默认 copy 快照模式与 hash 回退模式；`readonly_violation` 检测。
- 并行 group 与 `task integrate`：独立 integration worktree/分支、顺序合并、项目 `verify_cmd`、冲突/verify 失败现场保留、`--continue` 与 `--reset`。
- Advisor：rule provider、`off` / `shadow` / `active` 模式、决策记录、`status` / `list` / `check` / `export`；`active` 仅应用 `timeout_hint_sec`。
- 适配器：内置 `mock`、`codex`、`trae`、`opencode`、`dsh`；可移植命令发现（`ORCH_<ID>_CMD` / `ORCH_<KIND>_CMD`）与 `command_not_found` 预检。
- `generic` 配置型适配器：仅 TOML 配置，prompt 只走 stdin，支持 `jsonl` / `json` / `text` 输出、session 提取与权限映射。
- 本地插件适配器：`ORCH_HOME/adapters/<kind>.py` 接入，`ADAPTER_API_VERSION = 1` + `ADAPTER_CLASS`，按需懒加载且不覆盖内置/generic。
- 命令行入口 `bin\orch.cmd`：按 `ORCH_PYTHON` → `py -3` → `python` 查找 Python 3.11+，仅使用标准库；支持 `--json` 响应（命令/协议错误返回 error envelope，`doctor` 在配置加载成功后返回 `checks` 等字段，`agent probe`/`smoke` 与 `advisor check` 返回各自业务字段）。
- 脱敏与进程管理：agent 最小环境 + `env_allowlist`、敏感信息脱敏、Windows Job Object 与 creation token 归属校验。
- 清理与 retention：`config.toml` 的 `[retention]`、`task cleanup` 立即清理指定对象、`task prune` 默认 dry-run 与 `--apply` 显式清理；不删除分支、`runs/` 或数据库行。
- 发布与验证基础设施：MIT `LICENSE`、`README.md`、`CONTRIBUTING.md`、`SECURITY.md`、`AGENTS.md`、`VISION.md`、`docs/ADAPTERS.md`、`pyproject.toml` 本地元数据。
- 发布脚本：`scripts/build_release.ps1`（显式白名单打包、版本一致性校验、排除运行数据/缓存/密钥、相对路径与内容敏感扫描、生成 `orch-v0.1.0-win64.zip` 与 `SHA256SUMS`）与 `scripts/verify_install.ps1`（临时环境干净安装验证、ZIP 严格命名与版本推导、禁止生成字节码缓存、临时目录清理失败返回非零）。
- CI：`.github/workflows/ci.yml` 在 `windows-latest` 上运行 Python 3.11 / 3.12 / 3.13 全量门禁，并在 Python 3.12 上构建与验证发布包；验证步骤从 `orch/__init__.py` 推导包名并断言产物存在。

### Limitations

- 首发仅支持 Windows 10/11；不提供 GUI、常驻 daemon 或跨平台进程层。
- 不自动合并主分支、不自动 push、不自动解决冲突、不自动修复；group 集成冲突需人工处理。
- Advisor `active` 模式仅应用白名单字段 `timeout_hint_sec`；`agent_ranking`、`risk_flags`、`labels` 只记录不生效。
- folder `hash` 只读模式不提供写入隔离。
- 不发布到 PyPI；请通过 git clone 或发布 ZIP 使用。
