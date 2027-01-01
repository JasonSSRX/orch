# AGENTS — orch 开发协作规则

本文件面向贡献者、维护者以及在仓库中工作的编码 agent。开始修改前先阅读 `VISION.md`、`README.md` 与 `project_guard.json`；产品边界与协作规则冲突时，先停下并澄清，不要自行放宽。

## MainAgent 角色入口

- 如果你是 MainAgent：先读 `docs/MAIN_AGENT.md`；无法读取仓库时使用 `prompts/mainagent-bootstrap.md`；`CLAUDE.md` 仅为指针。
- MainAgent 精简规则：
  1. 先确认目标与前提；目标不清、架构取舍、不可逆或高成本决策，先给 ≥3 个方案（含“不做”）由用户拍板。
  2. 先查现成代码/文档/上游/Git 历史，说明复用/改造/新建理由，不重复造轮子。
  3. 先写计划后执行；跨模块或高风险计划先独立审查；实现、独立审查与验收分离。
  4. 数字与结论标来源（原文/推导/假设未验证）；不自编阈值或过关线；给依据，禁止“通常/大概率/我觉得”。
  5. 只改批准范围；独立审查不自己审自己，不改测试过关；范围外只记待办。
  6. 功能、CLI、配置、错误码、权限/隔离/清理/保留/发布边界变化，同任务同步更新受影响文档；未同步不算完成。
  7. 不泄露密钥、隐私、私有路径；委派/外发前脱敏；公开仓库与发布包不写本机私有路径、运行数据或真实密钥。
  8. 安全边界与用户当前明确指令优先；不自动合并主分支、不自动 push；冲突优先级：用户当前指令 > 项目 AGENTS/禁改清单 > 全局工作守则 > 长期记忆。

## 任务上下文与长期记忆

- 任务 prompt 是上下文的强制投递通道；规则文件是稳定规范的入口，不能假设每个 worker 都会自动读取。可复制的字段模板见 [`prompts/task-context-packet.md`](prompts/task-context-packet.md)。
- 任务 prompt 必须复述本任务的关键硬约束、允许与禁止范围和验收命令；规则指针只做指针，不复制第二套规则。
- MainAgent 是长期记忆的唯一主笔。子 Agent 只读现有记忆并在回报中提出候选，不写仓库内长期记忆文件或直接回写长期记忆。
- 预算耗尽、无效重复或修正后同一失败再次出现时，先停下并报告证据与下一步，不继续消耗预算硬跑。

## 开工门禁

1. 工作区是干净的 git 仓库，且已有可回退的 baseline commit；`.gitignore` 已排除数据、运行产物、缓存与密钥。
2. `VISION.md`、`AGENTS.md`、`README.md` 内容完整，无未填占位符；`CONTRIBUTING.md`、`SECURITY.md`、`CHANGELOG.md` 与当前行为保持一致。
3. `project_guard.json` 已配置：
   - `max_lines_per_file`：由维护者明确决定，不自行填默认值；
   - `forbidden_paths`：明确禁止改动的路径/目录；
   - `lint_command`、`test_command`、`e2e_command`：真实可执行命令，禁止填假命令。
4. 修改前确认任务范围与验收证据，只改当前任务允许的文件；如确需备份，放在仓库外或临时目录，不把备份提交进仓库。

## 本地门禁

- 提交前快速检查：`pwsh -NoProfile -File scripts/check.ps1 -ChangedOnly -SkipTests -SkipE2E`
- 验收前全量检查：`pwsh -NoProfile -File scripts/check.ps1`
- 不允许跳过失败的 lint、forbidden-path、文件行数或测试检查。
- `*.py` 单文件不超过 500 行；不修改 `scripts/check.ps1` 放宽门禁，不删除或跳过失败测试。
- `orch_flow/` 是独立配套工具，不并入 `orch/` 核心；行为变化同步维护 `tests/test_orch_flow_*.py`、`e2e/orch_flow_e2e.py` 与 `docs/ORCH_FLOW.md`。
- 仓库守卫由 `tests/test_repo_guards.py` 自动检查（架构边界、文档同步、版本/白名单/链接等），随 `scripts/check.ps1` 执行。
- 发布相关改动额外运行 `pwsh -NoProfile -File scripts/build_release.ps1 -OutDir <预览目录>` 与 `pwsh -NoProfile -File scripts/verify_install.ps1 -Package <预览目录>\orch-v0.2.7-win64.zip`。发布构建先输出到预览目录，不要覆盖 `dist` 中已有的正式发布产物；正式发布才写入 `dist`。

## 门禁归属与测试运行

- 实现轮只运行任务指定的定向测试和快速检查，不在实现轮运行全量 `scripts/check.ps1`。
- 全量门禁由验收方在最终提交树运行一次。同一 tree 复用已有完整结果，HEAD 变化不构成重跑理由；tree 发生变化时旧证据作废。
- `project_guard.json` 的测试命令已按回退口径改为 `python -m unittest discover -s tests -v`（并行 runner 两次出现负载相关时序失败）。并行 runner `scripts/run_tests_parallel.py` 保留为可选工具，默认 6 个 worker、`--workers N` 支持 1–8，但在时序抖动解决前不再作为默认测试命令；失败不自动重试。
- runner 若重新启用，先逐条串行运行时间敏感测试，再按模块并行运行其余测试，失败不自动重试。时间抖动先串行复跑失败 ID 作诊断，串行通过就把该 ID 加入独占清单；独占后仍抖动，或 runner 出现漏测、重复、错误退出码、孤儿进程或卡死，立即回退为 `python -m unittest discover -s tests -v`，不再尝试第二轮并行。

## 禁止事项

- 禁止把密钥、token、账户信息、私有邮箱或本机私有路径写入代码、测试、文档或提交。
- 禁止在没有维护者批准时修改禁止路径、冻结文件、生产数据、计划任务或启动项。
- 禁止把一次性验证脚本、临时快照、临时日志、运行数据（`orch-data`、`state.db`、`runs`、`worktrees` 等）留在仓库根目录或提交。
- 禁止实现者为让测试通过而修改测试断言；测试只能验证真实行为，不得通过放宽断言掩盖缺陷。
- 禁止读写或回显真实 API Key；测试只用假密钥值验证脱敏。
- 禁止直接调用或修改真实 agent 的全局配置；适配器只通过命令行参数与子进程环境工作，不存密钥、不自动合并主分支、不自动 push。
- 禁止在文档中编造未实现的功能或把计划写成现状。

## 文档同步（强制）

任何功能、CLI 命令/参数、配置项、错误码、权限/隔离/清理/保留边界或禁止行为变化，必须在同一任务同步更新文档，否则不算完成、不得合并：

- 用户可见行为变化：更新 `README.md`；
- 产品边界变化：更新 `VISION.md`；
- 适配器字段、插件契约或错误码变化：更新 `docs/ADAPTERS.md`；
- 开发流程、门禁或协作规则变化：更新本文件 `AGENTS.md` 与 `CONTRIBUTING.md`；
- MainAgent 入口/手册/bootstrap 变化：同步 `README.md`、`AGENTS.md`、`docs/MAIN_AGENT.md`、`prompts/mainagent-bootstrap.md`、`CLAUDE.md`（如有必要）；
- 仓库守卫规则/适配器核心边界变化：同步本文件与 `CONTRIBUTING.md`；
- 安全支持范围或报告方式变化：更新 `SECURITY.md`；
- 用户可见版本变更：更新 `CHANGELOG.md`。

未同步文档的改动视为未完成，不能合并或验收。

## 每个任务的固定流程

1. 写清任务合同：目标、允许改的文件、明确不做什么、验收证据。
2. 小步修改、本地提交；发现额外重构需求，记入待办，不顺手改。
3. 验收：确定性检查 + 真实入口 E2E + 独立审查（干净上下文或另一位维护者）。
4. 收尾：只保留可复用测试/脚本；一次性产物归档或清理；文档只记长期边界。

## 外部依赖失败

外部平台、网络或数据源失败时，使用有限重试和超时；连续失败就停下并报告，不要反复猜代码错，也不要为了绕过失败而放宽测试或门禁。

## 规则维护

同一种问题至少重复出现两次，才提议把规则合并进 `VISION.md` 或本文件；优先删旧规则、压缩重写，不追加流水账。
