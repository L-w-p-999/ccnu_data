"""验证标注前筛选的证据定位、去重、范围和预算。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from ccnu_selection.labeling import select
from ccnu_selection.intake import assess, priority_sample


class LabelingSelectionTests(unittest.TestCase):
    def test_one_representative_has_required_verbatim_evidence(self):
        policy = {"max_per_question": 1, "questions": [
            {"id": "leave", "question": "怎样办理休学？", "title": "休学", "original_hosts": ["school.ccnu.edu.cn"],
             "required": {"材料": "提交申请表", "审批": "经学院审核"}},
        ]}
        original = "办理休学须提交申请表，经学院审核后生效。"

        def article(host, suffix, body, title="休学办理指南"):
            return dict(url=f"https://{host}.ccnu.edu.cn/{suffix}", title=title,
                        body=body, published="2026-11-24", source="测试来源")

        rows = [article("other", "duplicate", original), article("school", "main", original),
                article("school", "missing", "提交申请表。"),
                article("school", "notice", original, title="休学名单"),
                article("school", "extra", "校内休学需提交申请表，再经学院审核。")]
        decisions, questions = select(rows, policy)
        selected = questions[0]["selected"][0]
        self.assertEqual("https://school.ccnu.edu.cn/extra", selected["url"])
        results = {item["url"].rsplit("/", 1)[-1]: item for item in decisions}
        self.assertEqual("噪声或专用页", results["notice"]["status"])
        self.assertEqual("预算外候选", results["main"]["status"])
        self.assertEqual(results["main"]["url"], results["duplicate"]["duplicate_of"])
        self.assertEqual(["审批"], results["missing"]["missing_roles"])
        for evidence in results["main"]["evidence"]:
            self.assertEqual(original[evidence["start"]:evidence["end"]], evidence["quote"])

    def test_intake_retains_short_standalone_facts_without_a_topic(self):
        fact = "兹定于2026年11月24日下午召开学院教职工大会，地点是二楼报告厅，请全院教职工参加。"
        title = "学院教职工大会通知"
        incomplete = "第六条 学生应当根据相关规定提交对应材料，具体办理材料和格式见附件。"
        bodies = [fact, "https://example.org/original", f"{title}\n上一篇：校园新闻\n下一篇：没有了", incomplete]
        rows = [dict(url=f"https://example.org/{index}", title=title, body=body,
                     source="学院", published="2026-11-24") for index, body in enumerate(bodies)]
        results = assess(rows)
        self.assertEqual(["可引用片段候选", "来源页", "回查原页", "单项证据待核"], [row["status"] for row in results])
        evidence = results[0]["facts"]["带时点的具体安排"]
        self.assertEqual(fact[evidence["start"]:evidence["end"]], evidence["quote"])
        self.assertTrue(results[-1]["facts"]["明确条款"]["requires_context"])
        self.assertEqual([results[0]], priority_sample(results, 3, 20261124))
