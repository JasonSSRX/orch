"""守卫 MainAgent 任务上下文包、规则同步与指针边界。"""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "prompts" / "task-context-packet.md"
PRIVATE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]Users[\\/]|[A-Za-z]:[\\/]Doubao(?:[\\/]|$)|/Users/|/home/)",
    re.IGNORECASE,
)


def read_text(relative_path):
    return (ROOT / relative_path).read_text(encoding="utf-8")


class MainAgentPromptContractTest(unittest.TestCase):
    def test_task_context_template_has_seven_sections_and_required_fields(self):
        self.assertTrue(TEMPLATE.is_file(), "task context template is missing")
        text = TEMPLATE.read_text(encoding="utf-8")
        headings = re.findall(r"^## ([1-7]\. .+)$", text, flags=re.MULTILINE)
        self.assertEqual(
            headings,
            [
                "1. 先读",
                "2. 目标与验收",
                "3. 范围",
                "4. 本任务硬边界（从 AGENTS.md 摘出，仍以原文为准）",
                "5. 本任务相关长期结论（最多 5 条；没有就写“无”）",
                "6. 时间预算与止损",
                "7. 回报",
            ],
        )
        required_fields = (
            "实际打开并阅读",
            "AGENTS.md",
            "唯一规范源",
            "目标：",
            "验收证据：",
            "完成定义：",
            "允许修改：",
            "禁止修改：",
            "明确不做：",
            "工作目录",
            "`git add`",
            "`git commit`",
            "`git push`",
            "定向测试/快速检查命令",
            "不修改测试断言",
            "不删除或跳过测试",
            "相关长期结论",
            "最多 5 条",
            "YYYY-MM-DD",
            "来源",
            "时间预算与止损",
            "实现",
            "定向测试",
            "turn 超时",
            "DONE",
            "BLOCKED",
            "改动文件",
            "已运行命令、结果和耗时",
            "未验证项",
            "记忆候选",
        )
        for field in required_fields:
            with self.subTest(field=field):
                self.assertIn(field, text)

    def test_template_has_no_machine_private_path(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        self.assertIsNone(PRIVATE_PATH_RE.search(text))

    def test_agents_has_stable_delivery_and_memory_rules(self):
        text = read_text("AGENTS.md")
        required = (
            "任务 prompt 是上下文的强制投递通道",
            "关键硬约束",
            "规则指针只做指针",
            "MainAgent 是长期记忆的唯一主笔",
            "子 Agent 只读",
            "回报中提出候选",
            "预算耗尽",
            "无效重复",
            "停下并报告",
            "prompts/task-context-packet.md",
        )
        for phrase in required:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_main_agent_manual_has_operational_contract(self):
        text = read_text("docs/MAIN_AGENT.md")
        required = (
            "prompts/task-context-packet.md",
            "估算，未验证",
            "--timeout",
            "定向测试第一次失败就停下定位",
            "预算过半且没有有效进展",
            "同一失败修正一次仍复现",
            "连续两次超时",
            "审查最多进行 2 轮",
            "1223 秒",
            "accept_*.md",
            "稳定规则和边界写入",
            "重复踩坑写入",
            "长期项目上下文写入",
            "一次性事实、当前状态、路径和密钥不写入长期记忆",
            "先查重再更新",
            "并行 group 的集成 MainAgent 统一回收",
            "WorkBuddy、OpenCode、DSH、Trae",
            "先做只读验证",
        )
        for phrase in required:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_bootstrap_is_standalone_and_points_to_template(self):
        text = read_text("prompts/mainagent-bootstrap.md")
        required = (
            "prompts/task-context-packet.md",
            "七个章节和字段",
            "实际阅读 `AGENTS.md`",
            "目标、验收证据、完成定义",
            "允许修改、禁止修改、明确不做",
            "工作目录、不得自行 git、定向命令",
            "最多 5 条，带来源和日期",
            "实现/定向测试预算、turn 超时",
            "DONE/BLOCKED",
            "0–3 条记忆候选",
            "## 门禁",
            "scripts/check.ps1 -ChangedOnly -SkipTests -SkipE2E",
            "全量门禁只在定稿 tree",
            "MainAgent 是长期记忆的唯一主笔",
            "子 Agent 只读并回传",
            "预算耗尽或无效重复",
            "WorkBuddy、OpenCode、DSH、Trae",
            "只读验证",
        )
        for phrase in required:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_readme_and_contributing_have_concise_sync_notes(self):
        for relative_path in ("README.md", "CONTRIBUTING.md"):
            text = read_text(relative_path)
            with self.subTest(path=relative_path):
                self.assertIn("prompts/task-context-packet.md", text)
                self.assertIn("MainAgent", text)
                self.assertIn("长期记忆", text)
                self.assertIn("预算", text)
                self.assertIn("WorkBuddy、OpenCode、DSH、Trae", text)

    def test_claude_remains_pointer_only(self):
        text = read_text("CLAUDE.md").strip()
        self.assertIn("[AGENTS.md](AGENTS.md)", text)
        self.assertIn("[docs/MAIN_AGENT.md](docs/MAIN_AGENT.md)", text)
        self.assertIn("[prompts/mainagent-bootstrap.md](prompts/mainagent-bootstrap.md)", text)
        self.assertNotIn("任务上下文包", text)
        self.assertNotIn("预算", text)
        self.assertNotIn("长期记忆", text)
        self.assertNotIn("WorkBuddy", text)
        self.assertNotIn("## ", text)


if __name__ == "__main__":
    unittest.main()
