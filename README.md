# orch

**MainAgent 推荐使用豆包工作。**

orch 是一个面向 Windows 的本地多智能体控制层（local multi-agent control layer）：统一登记本地项目，以异步任务方式调度已有编码 agent，在独立 worktree 或目录快照中执行任务，并保留任务产物、diff、续聊、并行 group 集成结果与 Advisor 决策记录。orch 不替代 agent，也不接管 agent 的安装、登录与全局配置；它只通过命令行参数和子进程环境调用你已配置好的 agent。

当前版本为 **v0.2.5**，仅支持 Windows 10/11。长期产品边界见 [`VISION.md`](VISION.md)。

## 在 MainAgent 中启用规则

- [`AGENTS.md`](AGENTS.md) 是仓库根规则入口（在该仓库工作的编码 agent 通常会读取），包含 MainAgent 精简规则。
- [`docs/MAIN_AGENT.md`](docs/MAIN_AGENT.md) 是 MainAgent 完整手册（工作流、规则、验收、文档同步）。
- 当用户自己的 MainAgent/对话入口无法自动读取仓库文档时，把 [`prompts/mainagent-bootstrap.md`](prompts/mainagent-bootstrap.md) 粘贴到自定义指令、系统提示或首条消息即可启用。
- [`CLAUDE.md`](CLAUDE.md) 只是指向 `AGENTS.md` 与 `docs/MAIN_AGENT.md` 的指针，不存第二套规则。
- 文档规则是软约束；orch 的运行时硬边界由代码执行（不自动合并主分支、不自动 push、只读隔离/worktree/权限能力检查等），仓库边界由 [`tests/test_repo_guards.py`](tests/test_repo_guards.py) 与 CI 检查。

## 核心能力

- **项目登记**：支持 `git` 项目（仓库根目录，任务在独立 worktree/分支执行）与 `folder` 项目（只读快照）；`project update` 修改名称、base ref、setup/verify 命令与默认 agent，`project remove` 仅删除没有任务引用的项目。
- **异步任务**：`task submit` 创建并排队任务，由独立 worker 进程执行；任务状态包括 `queued`、`running`、`done`、`failed`、`cancelled`、`timeout`；`--priority high\|normal\|low` 影响排队顺序但不抢占运行中任务。
- **任务观测**：`task status` 提供 `elapsed_sec`、`heartbeat_at`、`heartbeat_age_sec`；`task wait` 轮询到终态；`task logs` 查看指定 turn 的脱敏事件、stderr 与结果尾部。
- **独立 worktree / 快照**：git 任务使用独立 worktree；只读 git 任务使用 detached worktree 并做 fail-closed 隔离校验；folder 只读任务默认复制快照。
- **输出上限与进程回收**：`[output]` 的 `capture_bytes`、`log_bytes`、`tool_bytes` 默认分别为 8 MiB、32 MiB、4 MiB，必须是正整数。超限保留前段、丢弃后续新行、继续排空管道并写入 `output_truncated` 或 `...[output_truncated]` 标记。worker 的 `kill_protection` 为 `job`、`degraded` 或 `token`。
- **续聊**：`task continue` 在同一任务和会话上追加 turn，保留完整 diff 与产物。
- **重试**：`task retry` 复用原任务/worktree 追加新 turn，以新会话重跑 `failed` / `timeout` 任务。
- **并行 group / integrate**：`task group` 组织并行子任务，`task integrate` 在独立 integration worktree/分支上顺序合并并执行项目 `verify_cmd`。
- **Advisor**：记录规则或外部 provider 的决策；`shadow` 只记录，`active` 仅让白名单字段 `timeout_hint_sec` 生效。
- **适配器**：内置 `mock`、`codex`、`trae`、`opencode`、`dsh`，支持 `generic` 配置型适配器与 `ORCH_HOME/adapters/<kind>.py` 本地插件。
- **清理与 retention**：`task cleanup <task_id>` 立即清理指定任务的 worktree/snapshot 或 group integration worktree（没有 `--apply`）；`task prune` 默认 dry-run，`--apply` 才逐个清理候选。CLI 启动会按 3600 秒 grace 对账并清理无 DB 引用的超龄 `runs`、worktree/snapshot 及匹配的 `task/<id>-*` 分支。

## 系统要求与首发限制

- **操作系统**：Windows 10/11。当前版本仅支持 Windows，不提供跨平台进程层。
- **Python**：Python 3.11+，仅使用标准库，无需 `pip install` 运行依赖。
- **Git**：需在 `PATH` 中可用（`git`）。
- **PowerShell**：运行 `scripts/check.ps1`、`scripts/build_release.ps1`、`scripts/verify_install.ps1` 推荐 PowerShell 7（`pwsh`）。
- **首发不支持**：GUI、常驻 daemon、自动合并主分支、自动 push、自动冲突解决、自动修复、跨平台进程层。
- **分发方式**：`git clone` 或解压发布 ZIP；不发布到 PyPI，`pyproject.toml` 仅提供本地元数据。

## 安装

`bin\orch.cmd` 是真实命令行入口。它按 `ORCH_PYTHON` → `py -3` → `python` 顺序查找可用的 Python 3.11+ 解释器，不安装全局 `PATH`，不写计划任务或启动项，也不修改已有 agent 的全局配置。

### 方式一：git clone

```powershell
git clone <repository-url> orch
cd orch
bin\orch.cmd --version
bin\orch.cmd doctor
```

### 方式二：发布 ZIP 解压即用

发布包为 `orch-v0.2.5-win64.zip`，压缩包内顶层目录为 `orch-v0.2.5\`。可先用同目录的 `SHA256SUMS` 校验：

```powershell
Get-FileHash .\orch-v0.2.5-win64.zip -Algorithm SHA256
Get-Content .\SHA256SUMS
Expand-Archive .\orch-v0.2.5-win64.zip -DestinationPath C:\tools\orch
C:\tools\orch\orch-v0.2.5\bin\orch.cmd --version
```

## 数据目录与示例配置

数据目录按以下优先级确定：

1. 环境变量 `ORCH_HOME`
2. `%LOCALAPPDATA%\orch-data`（存在 `LOCALAPPDATA` 时）
3. `~/.orch-data`

首次运行会在数据目录下创建 `agents\`、`advisors\`、`models\`、`datasets\`、`runs\`、`worktrees\` 等目录，并只自动生成以下文件：

- `config.toml`
- `state.db`
- `agents\mock.toml`

只自动生成 `mock`；已有 `agents\*.toml` 不会被覆盖或迁移。`examples\agents\` 目前有 `codex.toml`、`generic.toml` 与 `claude.toml` 三个示例；`trae` / `opencode` / `dsh` 没有示例文件，需按内置适配器字段手工创建 `ORCH_HOME\agents\<id>.toml`。

复制示例配置（PowerShell）：

```powershell
$orchHome = if ($env:ORCH_HOME) {
  $env:ORCH_HOME
} elseif ($env:LOCALAPPDATA) {
  Join-Path $env:LOCALAPPDATA 'orch-data'
} else {
  Join-Path $HOME '.orch-data'
}
New-Item -ItemType Directory -Force "$orchHome\agents" | Out-Null
Copy-Item examples\agents\codex.toml "$orchHome\agents\codex.toml"
```

上述 `$orchHome` 三级回退与 `orch` 的 `ORCH_HOME` 解析逻辑一致；请勿使用与 PowerShell 只读自动变量冲突的变量名。

## 5 分钟 Quickstart

以下流程使用内建 `mock`，不需要外部 CLI、网络或 API Key。`task submit` 与 `task continue` 都是异步的：用 `task wait` 等到终态 `done` / `failed` / `cancelled` / `timeout`，确认 `done` 后再读取结果或续聊。下面整段可在仓库根目录的 PowerShell 7 中直接复制执行；示例路径为 `C:\work`，可按需修改 `$work`。

```powershell
bin\orch.cmd doctor
if ($LASTEXITCODE -ne 0) { throw "doctor failed" }
bin\orch.cmd agent list
if ($LASTEXITCODE -ne 0) { throw "agent list failed" }

$work = 'C:\work'
New-Item -ItemType Directory -Force $work | Out-Null

$project = bin\orch.cmd project create --parent $work --name demo --kind git --verify-cmd "type demo.txt" --json | ConvertFrom-Json
$projectId = $project.id

@'
MOCK_WRITE demo.txt hello from orch
MOCK_FINAL QUICKSTART_OK
'@ | Set-Content -Path (Join-Path $work 'quickstart_prompt.md') -Encoding utf8

$submit = bin\orch.cmd task submit --project $projectId --title "quickstart" --agent mock --prompt-file (Join-Path $work 'quickstart_prompt.md') --json | ConvertFrom-Json
$taskId = $submit.task_id
$status = bin\orch.cmd task wait $taskId --timeout 120s --json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw "task wait failed: $($status.error.code)" }
if ($status.status -ne 'done') { throw "task failed: status=$($status.status) error=$($status.error_code)" }
bin\orch.cmd task result $taskId --full --json

@'
MOCK_WRITE demo2.txt second turn
MOCK_FINAL QUICKSTART_CONTINUE_OK
'@ | Set-Content -Path (Join-Path $work 'quickstart_next.md') -Encoding utf8

$continue = bin\orch.cmd task continue $taskId --prompt-file (Join-Path $work 'quickstart_next.md') --json | ConvertFrom-Json
$status = bin\orch.cmd task wait $taskId --timeout 120s --json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw "task wait failed: $($status.error.code)" }
if ($status.status -ne 'done') { throw "continue failed: status=$($status.status) error=$($status.error_code)" }
bin\orch.cmd task result $taskId --full --json

bin\orch.cmd task cleanup $taskId --json
bin\orch.cmd task prune --json
```

`task cleanup` 立即清理指定任务；`task prune` 默认是 dry-run，加 `--apply` 才会逐个清理候选。清理不会删除 git 分支、`runs\`、`state.db` 行、`agents\`、`advisors\`。

## 接入外部 Agent

orch 不随包分发任何真实 agent CLI，也不包含 API Key。请自行安装并登录/配置目标 agent；orch 只读取 `ORCH_HOME/agents/<id>.toml`，通过子进程 argv 和受限环境调用它。

### 内置适配器与 codex 示例

内置 `kind`：`codex`、`trae`、`opencode`、`dsh`、`mock`。首次运行只生成 `mock`；`examples\agents\` 目前有 `codex.toml`、`generic.toml` 与 `claude.toml` 三个示例：

- **codex**：复制 `examples\agents\codex.toml` 到 `$orchHome\agents\codex.toml`。示例支持 `read_only` / `workspace_write` / `full_access` 与 `resume`；`env_allowlist` 只列变量名，不写值。若 `codex` 不在 `PATH`，设置 `ORCH_CODEX_CMD` 为完整可执行路径，或修改配置中的 `command`。
- **trae**：无示例文件，需手工创建 `$orchHome\agents\trae.toml`（至少包含 `id`、`kind = "trae"`、`command = "traecli"`、`enabled`、`capabilities`；`capabilities` 含 `exec_json`、`read_only`、`workspace_write`，workspace-write 续聊需 `resume`）。支持只读与 workspace-write 及 workspace-write 续聊；只读续聊返回 `unsupported_resume`；可设置 `ephemeral = true` 让 CLI 追加 `--ephemeral`（未设置时不追加）。
- **opencode**：无示例文件，需手工创建 `$orchHome\agents\opencode.toml`（至少包含 `id`、`kind = "opencode"`、`command = "opencode"`、`enabled`、`capabilities`；`capabilities` 含 `exec_json`、`read_only`、`workspace_write`、`resume`；可选 `model`）。支持只读、workspace-write 与续聊，默认不声明 full-access。
- **dsh**：无示例文件，需手工创建 `$orchHome\agents\dsh.toml`（至少包含 `id`、`kind = "dsh"`、`command = "dsh"`、`enabled`、`capabilities`；`capabilities` 含 `exec_json`、`read_only`、`workspace_write`、`resume`；可选 `permission_map`，默认 `read-only` / `workspace-write`）。支持只读、workspace-write 与续聊。
- **mock**：内建离线适配器，无需外部程序。

命令发现顺序（读取配置后解析，不改写配置文件）：`ORCH_<ID>_CMD` / `ORCH_<KIND>_CMD` 环境变量覆盖 → `shutil.which()` 解析裸命令名；解析不到时保留原名，由 `agent probe` / `doctor` 给出提示，`task submit` 对内置与 generic 适配器做可执行文件预检并返回 `command_not_found`。

### generic 配置型适配器

复制 `examples\agents\generic.toml` 到 `$orchHome\agents\<id>.toml`，把 `id` 改为与文件名一致即可接入任意非交互式 CLI，无需写 Python。要点：

- prompt **只通过 stdin** 传入，不会进入 argv；`prompt_mode` 只允许 `"stdin"`。
- `capabilities` 必须包含 `exec_json`，可组合 `resume`、`read_only`、`workspace_write`、`full_access`。
- `args_new` / `args_resume` 支持 `{cwd}`、`{permission}`、`{session_id}` 占位符；`permission_map` 必须与权限能力一一对应。
- `output_mode` 支持 `jsonl`、`json`、`text`；可用 `session_id_json` / `session_id_regex` / `final_message_json` 提取结果。
- 完整字段、占位符、session 规则与错误码见 [`docs/ADAPTERS.md`](docs/ADAPTERS.md)。

### Claude Code generic 示例

`examples\agents\claude.toml` 是面向 Claude Code CLI 的 `generic` 示例（`id = "claude"`、`kind = "generic"`、`command = "claude"`）：

- 复制 `examples\agents\claude.toml` 到 `$orchHome\agents\claude.toml`。orch 不捆绑 Claude Code CLI 与凭据，请自行安装并登录/配置 Claude Code CLI。
- 若 `claude` 不在 `PATH`，设置 `ORCH_CLAUDE_CMD` 为完整可执行路径，或修改配置中的 `command`。
- 权限映射：`read-only` → `plan`、`workspace-write` → `acceptEdits`、`full-access` → `bypassPermissions`。`full-access` 对应 `bypassPermissions`，风险高，请仅在可信环境中使用。
- 输出模式为 `json`（`session_id_json = "session_id"`、`final_message_json = "result"`），支持 `resume`；`env_allowlist` 只列变量名（含 `ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`、`CLAUDE_CODE_OAUTH_TOKEN`、`CLAUDE_CONFIG_DIR` 与代理/证书变量），不写任何值。使用自定义网关或 OAuth 登录时，可按需追加相应变量名。
- 接入后先用 `bin\orch.cmd agent probe claude --json` 检查可用性，再用真实小任务（`task submit` + `task wait` / `task result`）验证；示例仅通过静态加载测试，不保证与你本机 Claude Code CLI 版本的行为完全一致。

### 本地插件适配器

在 `ORCH_HOME/adapters/<kind>.py` 放置 Python 插件，并导出：

- `ADAPTER_API_VERSION = 1`
- `ADAPTER_CLASS`：`orch.adapters.base.AgentAdapter` 的子类（类属性 `kind` 必须与请求的 `kind` 一致）

插件只在需要该 `kind` 时按需加载，只从 `ORCH_HOME/adapters/` 读取，不会从当前工作目录加载。**插件是可执行的可信代码**，请只放入可信来源的文件。内置适配器与 generic 永远优先，不会被同名插件覆盖。

## CLI 速查

入口：`bin\orch.cmd <command> [options]`。

除 `--version` 外，命令都接受 `--json`（可放在任意位置），但响应并非只有一种统一格式：

- **命令/协议错误**（资源不存在、参数或配置非法、执行失败等）：返回非零退出码与 `{"ok": false, "error": {"code", "message"}}`。参数解析错误在 `--json` 下同样输出合法 JSON（`invalid_argument`，退出码 2），不向 stderr 打印 usage。
- **检查/探测类命令**：业务结果用各自字段表达，即使结果为否也可能返回 `ok: false` 或 `ok: true`，不一定带 `error` envelope：
  - `doctor --json`：仅在 `ensure_home`、`config.toml` 加载与 `db.connect` 等前置步骤成功后进入 `doctor()`，返回 `{"ok": true|false, "checks": {...}, "agents": [...], "advisor": {...}, "home": ...}`；核心检查结果失败时 `ok: false`、退出码 1，仍返回 `checks` 而不是 error envelope。若 `config.toml` 非法/校验失败，或 `ensure_home`/`db.connect` 等早期步骤失败，则在进入 `doctor()` 前按命令错误返回 `{"ok": false, "error": {"code", "message"}}`（没有 `checks`）。
  - `agent probe --json`：进入探测后返回 `available`、`version`、`error`、`command`、`capabilities` 与可选 `hint`；不可用时退出码 1、`available: false`，payload 仍为 `ok: true` 并带具体 `error`/`hint`。agent 不存在、配置非法或插件加载失败等前置错误才返回 error envelope（`ok: false` + `error`）。
  - `agent smoke --json`：进入执行后返回 `agent_id`、`ok`、`exit_code`、`timed_out`、`final_message`、`session_id`、`duration_ms`、`artifacts_dir`；`ok` 仅在退出码 0、未超时且最终消息非空时为 `true`，否则 `ok: false`、退出码 1（仍返回该 payload，不是 error envelope）。agent 不存在、被禁用、权限不支持或配置/加载错误等前置失败才返回 error envelope。
  - `advisor check --json`：返回 `ok`、`provider`、`checks`、`error`、`model_version`；provider 配置缺失/无效、命令或模型卡检查失败、响应 schema 校验失败时 `ok: false`、退出码 1，仍返回 `checks`/`error` 字段（不是 error envelope）；`config.toml` 非法等早期失败仍返回 error envelope。
- `--version` 直接输出纯文本 `orch 0.2.5`，不使用 `--json` 响应契约。

| 命令 | 常用参数 / 说明 |
| --- | --- |
| `--version` | 纯文本输出 `orch 0.2.5`（不支持 `--json`） |
| `doctor` | 配置加载成功后检查 Python、home 可写、SQLite、Git、配置与 agent 配置；核心项失败时 `ok: false` 且退出非零；`config.toml` 非法或早期失败返回 error envelope（无 `checks`） |
| `agent list` | 列出已发现 agent（`source`: `builtin` / `generic` / `plugin` / `unknown`） |
| `agent probe <agent_id>` | 探测 agent 可用性；不可用时退出非零、`available: false`、`ok: true` 并返回 `error` 与 `hint`；前置错误为 error envelope |
| `agent smoke <agent_id>` | 用 read-only 最小 prompt 冒烟，不创建项目/任务记录；返回 `ok`/`exit_code` 等字段；前置加载/权限错误为 error envelope |
| `project add --path <dir> --kind git\|folder [--name] [--base-ref] [--setup-cmd] [--verify-cmd] [--default-agent]` | 登记已有项目；git 路径必须是仓库顶层目录 |
| `project create --parent <abs-dir> --name <name> --kind git\|folder [--setup-cmd] [--verify-cmd] [--default-agent]` | 在存在的绝对父目录下创建项目并登记 |
| `project update <project_id> [--name NAME] [--base-ref REF] [--setup-cmd CMD] [--verify-cmd CMD] [--default-agent AGENT]` | 至少提供一个选项；`--base-ref` 仅 git 项目且 ref 必须存在；`--setup-cmd` / `--verify-cmd` / `--default-agent` 先 `strip()`，为空或纯空白表示清空为 `None`，非空保存 trim 后的值 |
| `project remove <project_id>` | 仅当项目没有任何任务（含 group/子任务）引用时删除项目记录；否则返回 `project_in_use`，不删除任务历史 |
| `project list` | 列出项目 |
| `task group --project <proj_id> --title <title> [--base-ref <ref>]` | 创建并行 group |
| `task submit --project <proj_id> --title <title> --agent <agent_id> --prompt-file <file> [--task-type edit\|review\|research\|test] [--permission read-only\|workspace-write\|full-access] [--scope a,b] [--parent-task <group_id>] [--base-ref <ref>] [--timeout 30m] [--priority normal\|high\|low]` | 提交异步任务；`task-type` 默认 `edit`，`review`/`research` 默认只读，其余默认 `workspace-write` |
| `task status <task_id>` | 查看状态、branch/worktree、children、latest_turn，以及 `elapsed_sec`、`heartbeat_at`、`heartbeat_age_sec` |
| `task list [--project <proj_id>] [--status <status>]` | 列出任务 |
| `task result <task_id> [--full]` | 查看最终消息、changed_files、diff_stat、产物路径；默认按 `cli.preview_chars` 截断 |
| `task wait <task_id> [--timeout 30m]` | 轮询普通任务直到终态，返回与 `task result` 同构的 payload（附加 `ok: true`）；超时返回 `wait_timeout`，group 返回 `invalid_argument` |
| `task logs <task_id> [--turn <turn_no>] [--tail <n>]` | 读取指定 turn（默认最新）的 `events.jsonl`、`stderr.log`、`result.md` 最后 `n` 行并脱敏；`--tail` 默认 100 且必须为正整数 |
| `task continue <task_id> --prompt-file <file> [--timeout <duration>]` | 在同一任务/会话上续聊；需要 agent 支持 `resume` 且有合法 session id |
| `task retry <task_id> --prompt-file <file> [--timeout <duration>]` | 仅 `failed` / `timeout` 普通任务可重试；重试前预检 agent 配置（缺失 `not_found` / 损坏 `config_invalid`，不改变任务状态、不创建新 turn）；复用任务/worktree 追加新 turn、清空会话并以新会话执行，`retry_count + 1` |
| `task cancel <task_id>` | 取消 queued/running 任务 |
| `task integrate <group_id> [--continue\|--reset]` | 集成 group；`--continue` 仅用于 `needs_integration`，`--reset` 重建现场 |
| `task cleanup <task_id>` | 立即清理任务 worktree/snapshot 或 group integration worktree，不删除分支（没有 `--apply`） |
| `task prune [--project <proj_id>] [--older-than 14d] [--keep-latest 10] [--apply]` | 默认 dry-run；`--apply` 才逐个清理候选 |
| `advisor status` | 查看 Advisor 配置、有效 provider 与决策计数 |
| `advisor list [--task <task_id>]` | 列出决策记录 |
| `advisor check --provider <provider_id>` | 检查 provider 配置/响应，返回 `ok`/`checks`/`error` 等字段；`config.toml` 早期失败为 error envelope |
| `advisor export --out <file> [--since YYYY-MM-DD]` | 导出决策 JSONL（不含 prompt 正文与密钥） |

### 优先级调度与任务观测

- **排队优先级**：只影响 `queued` 候选的 claim 顺序，不抢占已经 `running` 的任务。候选按 `priority` 为 `high` > `normal` > `low`（未知值按 `normal`），同优先级按 `tasks.created_at ASC, tasks.id ASC, task_turns.turn_no ASC`（FIFO）。并发上限沿用 `limits.global`、`limits.default_agent_concurrency` 与 `limits.<agent_id>`；`running` 任务计入占用。调度会按每个候选自身的 agent 检查并发并跳过当前不可行的候选，因此某个满载 agent 的高优先级任务不会阻塞其他 agent 的可行任务。
- **状态与心跳**：worker 等待子进程期间每约 5 秒刷新 `tasks.updated_at` 作为运行心跳。`task status` 的 `elapsed_sec` 在最新 turn 有 `started_at` 时计算运行时长（运行中到当前时间，已结束到 `finished_at`，缺省为当前时间，均不小于 0；无 `started_at` 为 `None`）；`heartbeat_at` 取 `tasks.updated_at`；`heartbeat_age_sec` 仅在 `status == 'running'` 时返回当前时间减 `heartbeat_at` 的整数秒。时间戳均为 UTC `...Z` 格式。
- **`task wait`**：约每 0.5 秒通过 `task_status` 轮询（包含死 worker 回收），到达 `done` / `failed` / `cancelled` / `timeout` 后返回 `task result` 同构 payload；默认超时 `30m`，支持纯数字秒与 `s/m/h/d`。超时返回 `wait_timeout`，`data` 含 `task_id`、最后 `status` 与 `timeout_sec`。
- **`task logs`**：仅普通任务；省略 `--turn` 时取最新 turn，没有 turn 或 turn 不存在返回 `not_found`。文件缺失按空字符串处理；输出字段包含 `events`、`stderr`、`result`、对应 `*_truncated` 布尔值，以及 `task_id`、`turn_id`、`turn_no`、`status`、`run_dir`。
- **日志写入与 tail 读取性能**：worker 写 `events.jsonl` / `stderr.log` 时按约 64KB 缓冲、约 0.2s 周期批量 flush，运行中日志仍近实时可见，进程退出或异常时会 flush 并关闭文件；`task logs --tail` 从文件末尾按块 seek 读取，不再整文件加载。
- **`task retry` 与 `task continue`**：`retry` 用于失败/超时后重新开始，会清空 `agent_session_id` 并用新会话执行，不要求 agent 支持 `resume`；`continue` 在同一会话上续聊。两者都保留原分支、worktree、历史 turns 与 runs；只读隔离被破坏（`readonly_violation`）、worktree 已清理（`worktree_cleaned`）或父 group 已关闭（`group_closed`）时拒绝。

## 安全、边界与限制

- **只读隔离**：git 只读任务使用 detached worktree（无 branch），执行后检查 `git status --porcelain`、`HEAD == base_commit` 与诊断 diff；任何变化或检查失败都会标记 `readonly_violation`，拒绝续聊。folder 只读任务默认 `[folders] readonly_mode = "copy"` 复制快照；`"hash"` 为回退模式，在原目录执行且只做前后目录摘要校验，不提供写入隔离。
- **不自动合并、不自动 push**：任务在独立 worktree/分支执行，源项目和主分支不被自动修改。group `integrate` 在 `integration/<group_id>` 分支和独立 integration worktree 中顺序合并并运行 `verify_cmd`；冲突或 verify 失败保留现场和 `conflict_files`，需人工处理后再 `--continue` 或 `--reset`。
- **prompt 仅走 stdin**：worker 通过 stdin 把 prompt 投递给 agent；`runs\...\prompt.md` 只记录 `prompt_chars`、`prompt_sha256` 与投递元数据，不落正文；数据库不保存 prompt 正文。generic 适配器不允许 prompt 进入 argv。
- **密钥与脱敏**：不要把 API Key、token 或账户信息写入代码、配置、prompt、日志或提交。子进程环境为 `minimal_env` + agent 配置的 `env_allowlist`（只列变量名，不写值）；输出、错误与 Advisor 导出会做脱敏。测试只使用假密钥验证脱敏。
- **插件与命令**：本地插件是可信代码，只从 `ORCH_HOME/adapters/` 按需加载；`.cmd`/`.bat` 命令使用 `cmd.exe /d /s /c` 编码，并拒绝含 `"`、`%`、`!`、CR/LF 的参数。worker 进程通过 Windows Job Object 和 creation token 做归属与回收校验。
- **清理边界**：`task cleanup` 立即清理指定对象；`task prune` 默认 dry-run、加 `--apply` 才清理候选。两者不删除 git 分支或 `runs\`。CLI 启动的孤儿对账仅删除无 DB 引用且超过 3600 秒 grace 的 prepare 残留，并可删除对应 `task/<id>-*` 分支。`state.db` 行、`trae-home`、`agents\`、`advisors\` 不由这些清理删除。没有后台 daemon 或计划任务。
- **Advisor 限制**：`active` 模式仅让白名单字段 `timeout_hint_sec` 生效，且不覆盖显式 `--timeout`；`agent_ranking`、`risk_flags`、`labels` 只记录不生效。
- **配置校验**：`config.toml` 的 limits/timeouts/advisor/git/folders/output/cli/retention 字段类型与范围在加载时校验，非法返回 `config_invalid`；`[output]` 三个上限必须是正整数；`doctor` 的 `agent_configs` 会报告损坏或非法的 `agents/*.toml`。

### folder 只读快照配置与性能

`config.toml` 的 `[folders]` 支持 `readonly_mode` 与 `exclude`：

```toml
[folders]
readonly_mode = "copy"   # "copy"（默认）或 "hash"
exclude = [".git/", "node_modules/", "__pycache__/", "*.pyc"]

[output]
capture_bytes = 8388608
log_bytes = 33554432
tool_bytes = 4194304
```

- **`exclude` 语义**：字符串数组，默认 `[]`（不排除任何条目，保持原有严格校验语义）。每个模式先去除首尾空白：若以 `/` 结尾则仅匹配目录，再逐层去掉末尾 `/` 与相邻空白归一化为匹配模式（如 `cache /`、`cache/ `、` cache/` 均归一化为目录规则 `cache`；`my file.txt`、`sub dir/` 保留内部空格）。模式按 POSIX 相对路径或任意一层条目名（basename）做大小写敏感 `fnmatch` 匹配；命中目录时整棵子树不复制也不参与校验。配置校验要求其为字符串数组且每个元素归一化后非空，否则返回 `config_invalid`（键名 `folders.exclude`）；旧配置缺少该键按 `[]` 兼容。
- **一致性**：`copy` 快照、`hash` 模式 baseline 与 `finalize_readonly` 校验使用同一份 `exclude`；非空 `exclude` 会写入 `runs\<task_id>\isolation.json` 的 `exclude` 字段，旧任务缺少该字段按 `[]` 处理。
- **symlink 与 Git 状态**：只读快照和 hash 会拒绝绝对 symlink、解析后越出根目录的 symlink，以及指向 excluded 目标的 symlink。目标自身命中 excluded 目录规则时同样拒绝，悬空目标按目录规则保守拒绝。git detached 只读创建后也执行同样扫描。收尾状态使用 `--ignored` 检测 `.gitignore` 和 `.git/info/exclude` 中的新增文件。
- **日志编码与 session 清理**：stdout/stderr 以增量 UTF-8 解码并将 `CRLF`/`CR` 统一为 `LF`。非法 session id 会递归从 JSON 事件、文本日志和最终消息中清理，worker 只记录固定的 `invalid_session_id_ignored`，不记录非法原值。
- **测试覆盖**：`e2e/run_e2e.py` 的真实 `bin\orch.cmd` E2E 覆盖非空 `exclude`（目录规则与通配）下的 copy 快照排除、`isolation.json` 记录、被排除路径写入不触发 `readonly_violation` 与快照清理；未命中 `exclude` 的路径写入仍触发 `readonly_violation`。
- **性能、兼容与并发边界**：`copy` 隔离使用 `shutil.copy2` 复制文件（保留 Windows CopyFile2 快速路径与 `copy2` 元数据）；`with_hash=True` 在复制完成后对稳定的 source 计算 SHA256 并构建 manifest，不再立即读取或 `stat` 新写入的 destination；`with_hash=False` 只复制并返回 `Path`，不计算哈希或构建 manifest。`tree_manifest` / `tree_hash` 与 source 哈希在文件数 ≥32 时使用最多 `min(8, CPU 数)` 个标准库线程并行，小目录保持串行。普通文件复制是否成功由 `shutil.copy2` 成功/异常判定（异常统一包装为 `snapshot_failed` 且含相对路径）。folder 只读快照准备期间要求源目录不被并发修改（正常提交任务前提）：哈希完成后会再次校验源文件 `(st_size, st_mtime_ns)`，若发现并发修改则清理临时快照并以 `snapshot_failed` 失败（`source changed during snapshot`），而不是静默生成不一致基线。Windows junction 按目录递归复制与哈希（不视为 symlink），指向源目录外部的 junction 会被纳入读取/复制范围，不建议在受保护目录放置指向外部或祖先的 junction；检测到指回自身或祖先的目录环会以 `snapshot_failed`（`directory cycle detected`）失败。返回条目排序、SHA256 值与 `snapshot_failed`（含相对路径）错误语义不变。
- **快照元数据契约**：copy 阶段通过 `copystat` 保留文件权限与时间等元数据；manifest 与 `finalize_readonly` 完成校验只覆盖内容/路径结构，不校验这些元数据。快照不保证 NTFS 备用数据流（ADS）、Windows 隐藏/系统属性以及 symlink 自身时间戳等扩展元数据（基线 `copy2` 保留的额外元数据不再承诺）。

### 常见错误码

| 错误码 | 含义 |
| --- | --- |
| `invalid_argument` | 参数、路径、时间或 prompt 文件非法；argparse 解析错误退出码为 2 |
| `not_found` / `already_exists` / `target_not_empty` | 项目、任务、agent 不存在；项目重复登记；创建目标非空 |
| `config_invalid` | `config.toml` 或 agent 配置字段非法 |
| `command_not_found` | 内置/generic agent 的命令不存在，或首项为空 |
| `adapter_error` / `adapter_api_incompatible` | 未知 kind、插件加载/实例化失败、`ADAPTER_CLASS`/`kind` 非法，或 `ADAPTER_API_VERSION` 不匹配 |
| `agent_disabled` / `unsupported_permission` / `unsupported_resume` | agent 被禁用、不支持所请求权限或续聊 |
| `session_missing` / `invalid_session_id` | 任务无可用 session id，或 session id 不符合格式约束 |
| `folder_write_forbidden` / `readonly_violation` / `worktree_cleaned` | folder 项目只允许只读任务；只读隔离被破坏；worktree 已清理无法续聊或重试 |
| `cannot_cleanup` / `cleanup_failed` / `cannot_cancel` / `already_running` | 任务仍在运行/group 正在集成；清理失败；任务无法取消；重复运行或重试运行中任务 |
| `wait_timeout` / `task_not_retryable` / `project_in_use` | `task wait` 超时；任务状态不可重试（`done`/`cancelled`）；项目仍被任务引用不能删除 |
| `group_busy` / `group_closed` | group 锁冲突；group 已关闭，不能继续添加、续聊或重试 |
| `no_children` / `children_not_done` / `integration_*` | group 无子任务或子任务未全部完成；集成进行中、需解决、不可续、已过期或失败 |
| `unsafe_command_argument` / `worker_spawn_failed` / `advisor_failed` | `.cmd` 参数不安全；worker 启动/注册失败；Advisor 阶段失败 |
| `internal_error` | 未预期的内部异常（已脱敏） |

更多适配器错误与契约见 [`docs/ADAPTERS.md`](docs/ADAPTERS.md)。

## 测试、发布与开发

- 提交前快速门禁：`pwsh -NoProfile -File scripts/check.ps1 -ChangedOnly -SkipTests -SkipE2E`
- 全量门禁：`pwsh -NoProfile -File scripts/check.ps1`（`compileall` + unittest + `e2e/run_e2e.py`，期望输出 `GATE PASSED`）
- 构建发布包：`pwsh -NoProfile -File scripts/build_release.ps1 -OutDir dist`
  - 参数：`-Version`（默认取 `orch/__init__.py` 的 `__version__`，当前为 `0.2.5`；显式传入时必须与代码版本一致）、`-OutDir`（默认仓库根下 `dist`）、`-NoHash`（跳过写入 `SHA256SUMS`，仍打印 hash）
  - 输出：`dist\orch-v0.2.5-win64.zip`（顶层目录 `orch-v0.2.5\`）与 `dist\SHA256SUMS`（格式 `<lowercase sha256>  orch-v0.2.5-win64.zip`）
  - 仅按显式白名单复制，排除 `.git`、`dist`、`orch-data`、`secrets`、`.ssh`、`state.db`、`runs`、`worktrees`、缓存、`.env*` 与 key/token 文件，并对 staging 的相对路径与文件内容做私有路径/敏感内容扫描。必选清单覆盖 `e2e/run_e2e.py` 与 `e2e/e2e_support.py`。
- 干净安装验证：`pwsh -NoProfile -File scripts/verify_install.ps1 -Package dist\orch-v0.2.5-win64.zip`
  - 参数：`-Package`（ZIP 路径，也支持已解压目录）、`-KeepTemp`（保留临时目录）
  - ZIP 模式要求文件名严格匹配 `orch-v<ver>-win64.zip`（否则直接失败），并校验 `<ver>` 与包内 `orch/__init__.py` 的 `__version__` 一致；目录模式直接从包内 `orch/__init__.py` 推导版本。随后断言 `orch --version` 输出 `orch <ver>`，再验证默认 home 下的 doctor/state.db、默认仅 mock、包内 E2E、`task prune`、临时 generic fake CLI 与本地插件
  - 验证期间切换到安装根目录运行（确保 `-m orch` 导入被验证包自身）并设置 `PYTHONDONTWRITEBYTECODE=1`；结束时恢复原工作目录与环境变量并清理临时目录，最终检查包目录无 `__pycache__`/`*.pyc`；清理失败会打印 WARNING 并返回非零
- CI：`.github/workflows/ci.yml` 在 `windows-latest` 上用 Python 3.11 / 3.12 / 3.13 矩阵运行全量 `scripts/check.ps1`；Python 3.12 额外执行构建与干净安装验证，验证步骤从 `orch/__init__.py` 读取版本构造 `dist\orch-v<ver>-win64.zip` 并断言产物存在。
- Tag 自动发布：`.github/workflows/release.yml` 在推送 `v*` tag 时运行（`windows-latest` + Python 3.12）：校验 tag 与 `orch/__init__.py` 的 `__version__` 一致，执行 `scripts/check.ps1`，构建 `orch-v<ver>-win64.zip`，运行 `scripts/verify_install.ps1`，然后创建或更新 GitHub Release 附件（`orch-v<ver>-win64.zip` + `SHA256SUMS`）。无需额外 secrets，重复运行会幂等覆盖附件。

测试使用临时 `ORCH_HOME`、临时 `LOCALAPPDATA` 与临时 git 仓库，不触碰真实项目、真实用户目录或真实凭据。

- 测试与 E2E 结构：单元测试文件按职责拆分在 `tests/` 下；真实入口 E2E 运行入口仍为 `e2e/run_e2e.py`，公共常量与辅助函数位于 `e2e/e2e_support.py`；测试运行入口与命令不变。

## 文档索引

- [`docs/ADAPTERS.md`](docs/ADAPTERS.md)：适配器契约、generic 字段表、本地插件示例与错误码
- [`docs/MAIN_AGENT.md`](docs/MAIN_AGENT.md)：MainAgent 完整手册（启用方式、规则、工作流、验收与文档同步）
- [`prompts/mainagent-bootstrap.md`](prompts/mainagent-bootstrap.md)：可粘贴到自定义指令/系统提示/首条消息的 MainAgent 规则
- [`CONTRIBUTING.md`](CONTRIBUTING.md)：环境准备、本地门禁、提交/PR 约定、测试与新增适配器
- [`SECURITY.md`](SECURITY.md)：支持版本、漏洞报告方式、密钥与插件安全边界
- [`CHANGELOG.md`](CHANGELOG.md)：版本变更记录
- [`LICENSE`](LICENSE)：MIT 许可证
- [`VISION.md`](VISION.md)：产品目标、非目标与长期边界
- [`AGENTS.md`](AGENTS.md)：贡献者与维护者的开发协作规则
- [`CLAUDE.md`](CLAUDE.md)：指向 `AGENTS.md` 与 `docs/MAIN_AGENT.md` 的指针
