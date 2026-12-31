# 安全策略

## 支持版本

| 版本 | 是否支持安全修复 |
| --- | --- |
| `v0.2.x` | 是 |
| `< 0.2.0` | 否 |

当前版本仅支持 Windows 10/11。

## 漏洞报告

- 请不要在公开 Issue 中粘贴密钥、token、账户信息、完整 prompt、私有路径或可直接利用的漏洞细节。
- 如仓库未提供公开安全邮箱，请通过仓库 Issues 联系维护者并说明需要私下沟通渠道；维护者会再提供适当的私密方式。
- 报告请尽量包含：受影响版本、Windows/Python 版本、最小复现步骤、影响范围，以及已脱敏的日志或配置。
- 维护者会在合理时间内确认收到并评估报告，但不承诺固定 SLA 或修复时限。

## 密钥与凭据边界

- orch 不随包分发真实 agent CLI 或 API Key；目标 agent 的安装、登录和凭据配置由用户自行完成。
- 不要把 API Key、token 或账户信息写入代码、`config.toml`、`agents/*.toml`、prompt、日志、测试或提交。
- agent 子进程只继承最小环境与 `env_allowlist` 中列出的变量名；`env_allowlist` 只写变量名，不写值。
- prompt 正文通过 stdin 投递给 worker/agent，不进入 argv；`prompt.md` 只保存长度、SHA-256 与投递方式元数据，数据库不保存 prompt 正文。
- 输出、错误信息、任务结果与 Advisor 导出会做脱敏，但脱敏不是防止泄密的替代品；请勿把真实密钥放入 prompt 或日志。

## 本地插件安全边界

- 本地插件是**可信代码**：orch 会在需要该 `kind` 时以当前用户权限执行 `ORCH_HOME/adapters/<kind>.py` 的模块顶层代码。
- 插件只从 `ORCH_HOME/adapters/` 按需加载，不会从当前工作目录加载，也不会扫描或执行未请求的插件文件。
- 插件必须导出版本匹配的 `ADAPTER_API_VERSION = 1` 与合法的 `ADAPTER_CLASS`；版本不匹配会被拒绝。
- 只放置你信任来源的插件；不要在插件目录中放入来源不明或从网络下载后未审核的脚本。

## 隔离与执行边界

- git 只读任务使用 detached worktree 并做 fail-closed 检查；检测到任何文件变化、HEAD 变化或检查失败都会标记 `readonly_violation`。
- 只读 copy/hash 与 git detached worktree 都拒绝绝对 symlink、realpath 越出保护根的 symlink，以及指向 excluded 目标的 symlink。直接指向 excluded 目录和通配目录也会拒绝，悬空目标对目录规则按拒绝处理。Git 收尾用 `status --ignored` 识别 `.gitignore` 与 `.git/info/exclude` 中的新增文件。
- folder 项目只允许只读任务；默认复制快照执行。`[folders] readonly_mode = "hash"` 为回退模式，在原目录执行且只做前后摘要校验，不提供写入隔离。
- folder 只读快照准备期间要求源目录不被并发修改；`copy` 模式使用 `copy2` 复制（复制失败由 copy2 异常包装为 `snapshot_failed`）并对稳定 source 计算哈希，若哈希前后发现源文件大小/mtime 变化，会清理临时快照并以 `snapshot_failed` 失败，不静默生成不一致基线。
- folder 只读快照的 `[folders] exclude` 命中项既不复制，也不进入 hash 基线或 `finalize_readonly` 校验；对这些路径的修改不会触发 `readonly_violation`。`exclude` 只按遍历到的逻辑相对路径/basename 匹配，不识别同一对象的其他路径别名（如指向被排除子树的 junction 或硬链接），因此不得将需要保护的目录或 agent 可写目录配置为排除项，也不要在受保护目录放置指向被排除子树的 junction。
- folder 快照按目录递归复制/哈希 Windows junction；指向源目录外部的 junction 会被纳入读取/复制范围，不建议在受保护目录放置指向外部或祖先的 junction；检测到目录环会以 `snapshot_failed` 失败。
- 任务在独立 worktree/分支或目录快照中执行；orch 不自动合并主分支、不自动 push、不自动解决冲突。
- `orch-flow` 是独立配套 CLI；只有用户显式调用 `land --apply` 才会在本地执行 ff-only 合并与主仓库 gate，所有入口都不会 push。
- `task cleanup` / `task prune` 不删除 git 分支、`runs/`、`state.db` 行、`agents/` 或 `advisors/`。
- CLI 启动会以 3600 秒 grace 对账清理无 DB 引用的超龄 prepare 残留，git 孤儿仅删除符合 `task/<id>-*` 的分支。`setup_cmd`、`verify_cmd` 使用 `shell=True`，只能配置可信项目命令。
- Windows Job Object 不可用或绑定失败时记录 `kill_protection=degraded`，使用绝对路径 `SystemRoot\System32\taskkill.exe /T /F` 并回退 token 校验。token 校验与 taskkill 之间存在理论 PID 复用窗口，因此仅作为降级路径。
- stdout/stderr、工具输出与日志均有 `[output]` 上限，超限保留前段并丢弃后续新行，同时继续排空管道。worker 日志使用增量 UTF-8 解码并统一换行。非法 session id 会从结构化事件和文本输出递归清理，原值不会进入 artifacts。Advisor 子进程使用最小环境。
- orch 控制层自身不访问网络；被调用的外部 agent CLI 可能访问网络，请自行评估其权限与配置。
- 如发现插件加载、参数编码、环境继承、脱敏或只读隔离存在绕过风险，请按上面的私密方式报告。
