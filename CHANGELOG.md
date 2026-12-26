# Changelog

本项目的所有重要变更都记录在此文件中。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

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
