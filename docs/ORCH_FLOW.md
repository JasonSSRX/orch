# orch-flow 配套工具

`orch-flow` 是随 orch 发布包提供的独立 Python 命令行工具，使用 Python 3.11+ 标准库。它协助执行任务预检、独立只读审查、显式任务分发和收尾流程，不改变 orch 核心代码或调度行为。从仓库或解压后的安装根目录运行 `bin\orch-flow.cmd`。

## 命令

以下 `<task_id>`、`<project_id>`、`<path>` 和 `<agent_id>` 是需要替换的占位符。示例中的预检和收尾命令都提供了范围参数，可以直接按实际值运行。

```powershell
bin\orch-flow.cmd precheck <task_id> --allow "src/*.py" --allow "tests/*.py"
bin\orch-flow.cmd review <task_id> --agent opencode
bin\orch-flow.cmd dispatch --project <project_id> --title "实现功能" --permission workspace-write --prompt-file .\prompt.md
bin\orch-flow.cmd land <task_id> --allow "src/*.py" --allow "tests/*.py"
```

`precheck` 检查任务状态、变更范围、worktree 和项目 gate。需要明确跳过范围检查时可使用 `--no-scope-check`，跳过 gate 可使用 `--no-gate`。项目 gate 在仓库外系统临时目录的 detached worktree 中运行，目标是 branch tip 对应的 `target_commit`，不创建分支。可选 `setup_cmd` 复用 `gate_timeout` 的独立预算，setup 与 verify 最坏耗时为 2×，并写入 `<gate>_setup` 日志，setup 失败不会运行 verify。无论通过、失败、超时或异常都会尝试 remove 两次、强制删除、prune，并用 `worktree list --porcelain` 复核，清理失败会把 gate 置为 failed。gate 与 orch 的 Git 子进程会移除继承的 `GIT_*` 环境变量。隔离 checkout 只包含已提交内容，未跟踪依赖文件不会出现。

`review` 为任务提交只读审查并保存报告和元数据。默认等待结论。`--no-wait` 只提交审查任务，返回 `SUBMITTED`，该结果不能作为 land 所需的 PASS 审查证据。审查任务固定使用 `read-only` 权限。`kind=group` 仅接受 `status=verified` 且带 integration branch、未清理且存在的干净 integration worktree。worktree HEAD 必须等于 branch tip，结果必须带非空 `input_fingerprint`，并通过带超时的幂等 `task integrate --json` 复核和前后 status 快照比较。全只读 group 没有可合并 branch，因此继续拒绝。

`dispatch` 提交任务。省略 `--agent` 或指定 `--agent auto` 时按 `--kind` 路由，kind 未指定时根据 permission 推断。显式指定 `--agent <agent_id>` 会直接透传该 agent，并绕过路由文件、能力探测和候选改派。`--dry-run` 执行路由和能力检查但不提交任务。

默认 `routing.toml` 含有 `[capacity]` 且 `enabled = true`。省略该表或设置为 `false` 会保留旧的顺序 probe 行为。`[capacity]` 若不是 table、缺少 `enabled`、包含未知键或 `enabled` 不是 bool，路由校验以退出码 2 失败，表中只允许 bool 类型的 `enabled`。启用时，自动 dispatch 依次读取 `ORCH_HOME/config.toml` 的 `[limits]`、`orch task list --status running --json` 和 `orch task list --status queued --json`，然后读取 agent 列表并对每个通过能力检查的候选 probe 一次。配置缺失或没有 `[limits]` 时使用核心默认值 `global = 3`、`default_agent_concurrency = 1`、`codex = 3`、`trae = 1`、`opencode = 1`、`dsh = 1`、`mock = 3`。自定义 limits 会与这些值合并，所有值必须是大于等于 1 的整数，布尔值不接受。未设置 `ORCH_HOME` 时按 `LOCALAPPDATA/orch-data`，再回退到 `~/.orch-data` 查找配置。

每个候选的 `limit` 取 agent 专属值或 `default_agent_concurrency`，`free_slots` 是 `max(limit-running, 0)`，`full` 表示 `running >= limit`，`pressure` 是 `max(0, running + queued - limit)`。候选按 `(full, pressure, route_index)` 选择，因此同负载保留主路由优先。全局计数包含所有 agent 的 running 和 queued 任务。全局满载不会阻止提交，只增加 `global_concurrency_full` warning。容量读取或任务响应校验失败会 fail-closed，返回 `capacity_unavailable`，不调用 agent list、probe 或 submit。容量快照是本次 dispatch 的非原子选择依据，最终入队仍由 orch 核心调度决定。`task list` 启动时可能执行既有孤儿对账，因此 dry-run 不宣称数据库完全无副作用。

JSON 报告始终含 `capacity_policy` 与 `capacity`。显式 agent 使用 `bypass`，容量未评估的校验或路由失败使用 `not_evaluated`，禁用策略使用 `disabled`，启用策略使用 `least_pressure`。启用成功时 `capacity` 含全局 running、queued、limit、full、去重候选数和选中候选快照。每条启用路径 attempt 含 agent、route_index、decision、reason 与容量指标。reason 包括 `selected_least_pressure`、`not_selected_busier`、`not_selected_route_priority`、`missing_or_disabled`、`capability_mismatch`、`all_candidates_unavailable`、`agent_list_failed`、`capacity_unavailable` 和 `submit_failed` 等。`error` 截断到 300 个字符，并对指定环境变量值做脱敏。报告不写 prompt 正文与凭据，`routing_file` 和 `report_path` 仍保存实际文件路径。

`land` 默认只运行检查并生成报告，不合并、不清理任务，也不写 accept 草稿。只有显式指定 `--apply` 才会复核状态，执行本地 `git merge --ff-only`、在隔离 checkout 运行目标提交的主 gate 或复用已校验的 precheck 证据、请求任务 cleanup 并创建 accept 草稿。gate 失败时会尝试回到合并前的 HEAD。cleanup 失败会记录 warning。land 永不 push，也不删除任务分支或自动解决冲突。group 使用 integration branch tip 作为 `target_commit`，apply 前会重新做 group 证据和 race 复核，cleanup 后 `worktree_cleaned=1`，该 group 一次性消费。

### Gate 证据复用

`precheck` 实际执行且通过隔离 gate 后，会在 gate 对象中记录版本为 1 的证据，包括 task/project、规范化仓库路径、目标提交及其 tree OID、strip 后的 verify/setup 命令 SHA-256，以及 gate/setup 日志 SHA-256。失败、超时、清理失败、`--no-gate` 或未配置 `verify_cmd` 都不会生成可复用证据。

`land --precheck-report <path>` 可显式交接一份 precheck 报告。`land` 不会扫描报告目录。`land` 先完成全部非 gate 检查并校验报告的 `ok`、任务与提交身份、隔离和清理状态、setup 状态、证据版本、实际执行/未复用标记、项目与仓库身份、tree OID、命令哈希和日志文件哈希（worktree 存在/干净等现场检查仍会执行，不会因复用而放行）。校验通过时，precheck gate 与合并后的主 gate 都引用该 gate 结果，不再执行第二次全量 gate；复用视图省略 `tail`，包含 `executed=false`、`reused=true` 和来源报告路径。

显式报告缺失或无效会在合并前以 `gate_evidence_invalid` 失败。没有显式路径时，land 可将本次 precheck 报告用于主 gate 复用；合并后证据缺失或校验失败会记录 warning 并真实执行主 gate，保留 gate 失败 rollback 行为。`output.checks.main_gate_reused` 与 `main_gate.reused` 标识主 gate 是否复用。accept 草稿会标记复用来源、原始耗时和日志。传入显式报告时，worktree gate 行也会说明其复用状态。

证据只从调用方明确给出的报告或本次 precheck 报告读取，不按 `report_dir` 自动发现。SHA-256 用于发现报告与日志不一致，不构成签名或来源认证。报告目录及显式路径应只交接可信、未被非授权修改的本地文件；能同时改写报告和日志的一方也能重算哈希。

## 参数与退出码

四条命令都接受 `--report-dir <path>` 和 `--json`。JSON 模式将机器可读结果输出为一行。完整 gate 日志、审查正文和相关证据保存在报告目录。

- `precheck` 必须给出一个或多个 `--allow <pattern>` / `--allow-file <path>`，或明确传 `--no-scope-check`。常用选项还包括 `--no-gate` 和正整数 `--gate-timeout`。
- `review` 接受 `--agent`、`--allow`、`--allow-file`、`--plan`、`--spec`、正整数 `--timeout`、正整数 `--wait-timeout`、`--no-wait` 和 `--keep-worktree`。
- `dispatch` 必须提供 `--project`、`--title`、`--permission` 和 `--prompt-file`。permission 为 `read-only` 或 `workspace-write`。可选 `--kind`、`--agent`、`--task-type`、`--timeout`、`--priority`、`--scope`、`--base-ref`、`--parent-task`、`--routing-file` 和 `--dry-run`。
- `land` 必须给出一个或多个 `--allow` / `--allow-file`，或明确传 `--no-scope-check`。可选 `--review-report`、`--precheck-report`、`--accept-dir`、`--plan`、正整数 `--gate-timeout` 和 `--apply`。
- 所有正整数 timeout 参数若为零或负数，参数解析以退出码 2 结束。完整参数列表可用 `bin\orch-flow.cmd <command> --help` 查看。

各命令的退出码含义如下。

| 命令 | 0 | 1 | 2 |
| --- | --- | --- | --- |
| `precheck` | 检查通过 | 任务、范围、worktree 或 gate 检查失败 | 参数错误或 orch 调用错误 |
| `review` | 审查 PASS，或 `--no-wait` 提交成功 | 审查非 PASS、来源任务状态或结果不合法、提交审查任务失败，或等待失败 | 参数错误，或读取来源任务、结果等 orch 调用错误 |
| `land` | dry-run 检查通过，或 apply 合并与主 gate 通过；cleanup warning 不改变成功码 | 预检、审查证据、任务上下文 orch 调用、合并、主 gate、accept 或其他检查失败 | 参数错误，包括 allow 文件不可读或缺失，以及缺少 allow 且未使用 `--no-scope-check` |
| `dispatch` | 提交成功或 dry-run 检查通过 | orch 提交失败、agent 列表失败、容量不可用（`capacity_unavailable`）或没有可用路由候选 | 参数、路由配置或 kind 与 permission 不匹配 |

## 默认路径与环境变量

默认 orch 命令为安装根目录中的 `bin\orch.cmd`。`ORCH_CMD` 可指定其他 orch 命令。调用时会读取环境变量。调用方设置的 `ORCH_HOME` 原样传给 orch；未设置时由 orch 自行解析数据目录。

Windows 且设置了 `LOCALAPPDATA` 时，报告默认写入 `%LOCALAPPDATA%\orch-flow\reports`，accept 草稿默认写入 `%LOCALAPPDATA%\orch-flow\accept`。其他系统或未设置 `LOCALAPPDATA` 时，分别使用 `~/.orch-flow/reports` 与 `~/.orch-flow/accept`。`ORCH_FLOW_DIR`、`--report-dir` 可覆盖报告目录；`ORCH_FLOW_ACCEPT_DIR`、`--accept-dir` 可覆盖 accept 目录。

默认路由文件是安装根目录中的 `routing.toml`。`ORCH_FLOW_ROUTING` 或 dispatch 的 `--routing-file` 可覆盖它。入口优先使用 `ORCH_PYTHON` 指定的 Python；未设置时依次尝试 `py -3` 和 `python`。

## 边界

`orch-flow` 是独立配套工具，不修改 orch 核心。自动路由只发生在显式调用 dispatch 且未指定 agent 或指定 `auto` 时。显式 `--agent <agent_id>` 绕过路由。land 默认 dry-run，`--apply` 只执行本地 ff-only 合并和 gate，所有入口永不 push。报告与 accept 草稿写入用户覆盖目录或上述默认目录，不安装 agent、不保存凭据。

group 证据复核会短暂调用 `task integrate --json` 并获取 group 锁，因此不宣称严格零副作用。极短的并发 reset 窗口可能触发重建现场，调用后的 status 快照比较会拒绝继续，但现场写入本身无法回滚。现有字段也无法证明有人同时把 integration branch 和 worktree 一起移动到另一个干净提交就是原验证提交。正常的分支推进、worktree 与 branch 不一致、工作区脏和输入指纹变化都会 fail-closed。
