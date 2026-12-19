"""Skill parsing, DPAPI storage, and authorized read-only MCP tools."""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path

from gateway.config import ROOT, UserError
from gateway.skills import make_skill, read_skill, skill_call, skill_tools


LIMIT = 48 * 1024
INVALID = "Skill 导入无效，请检查 SKILL.md。"
DAMAGED = "Skill 数据已损坏，请重新导入。"


def document(name="demo-skill", description="一句说明", body="# 指令\n只返回虚构示例。"):
    return f"---\nname: {name}\ndescription: {description}\n---\n{body}\n"


@unittest.skipUnless(os.name == "nt", "Windows DPAPI")
class SkillStorageTests(unittest.TestCase):
    def assert_error(self, message, function, *arguments):
        with self.assertRaises(UserError) as caught:
            function(*arguments)
        self.assertEqual(str(caught.exception), message)
        return caught.exception

    def test_folded_description_round_trip_is_private_and_exact(self):
        text = (
            "---\r\n"
            "name: demo-skill\r\n"
            "description: >\r\n"
            "  第一行说明\r\n"
            "  第二行说明\r\n"
            "\r\n"
            "  新段落\r\n"
            "---\r\n"
            "# 指令\r\n"
            "PRIVATE_SKILL_BODY\r\n"
        )
        record = make_skill(text)
        self.assertEqual(set(record), {"name", "description", "sealed"})
        self.assertEqual(record["name"], "demo-skill")
        self.assertEqual(record["description"], "第一行说明 第二行说明\n新段落")
        self.assertTrue(all(isinstance(value, str) for value in record.values()))
        self.assertNotIn("PRIVATE_SKILL_BODY", json.dumps(record, ensure_ascii=False))
        self.assertNotIn("PRIVATE_SKILL_BODY", base64.b64decode(record["sealed"]).decode("latin1"))
        self.assertEqual(read_skill(record), text)

    def test_literal_and_quoted_descriptions(self):
        literal = document(description="|-\n  第一行\n  第二行")
        self.assertEqual(make_skill(literal)["description"], "第一行\n第二行")
        quoted = document(name="'quoted-skill'", description='"一句 \\"quoted\\" 说明"')
        record = make_skill(quoted)
        self.assertEqual(record["name"], "quoted-skill")
        self.assertEqual(record["description"], '一句 "quoted" 说明')
        self.assertEqual(read_skill(record), quoted)

    def test_invalid_documents_and_size_limit_have_one_fixed_error(self):
        invalid = [
            None,
            b"not text",
            "",
            "no frontmatter",
            "---\nname: demo\ndescription: 说明\n",
            document(name=""),
            document(name="Upper"),
            document(name="has_space"),
            document(name="a" * 65),
            document(description=""),
            document(description="'unterminated"),
            document(body=" \n\t"),
            "---\nname: first\nname: second\ndescription: 说明\n---\n正文",
            "---\nname: demo\ndescription: 说明\nextra: value\n---\n正文",
            "---\nname: demo\ndescription: |\n  说明\n 错位\n---\n正文",
            document(body="正文\x00隐藏"),
        ]
        for value in invalid:
            with self.subTest(value=repr(value)[:100]):
                self.assert_error(INVALID, make_skill, value)

        prefix = "---\nname: bounded\ndescription: 有界\n---\n"
        text = prefix + "x" * (LIMIT - len(prefix.encode("utf-8")))
        self.assertEqual(len(text.encode("utf-8")), LIMIT)
        self.assertEqual(read_skill(make_skill(text)), text)
        self.assert_error(INVALID, make_skill, text + "x")

    def test_damage_and_public_metadata_changes_are_rejected(self):
        text = document(body="# 私密指令\nPRIVATE_ORIGINAL")
        record = make_skill(text)
        damaged = bytearray(base64.b64decode(record["sealed"]))
        damaged[-1] ^= 1
        variants = [
            None,
            {},
            {**record, "extra": "unexpected"},
            {key: value for key, value in record.items() if key != "sealed"},
            {**record, "name": "other-skill"},
            {**record, "description": "被篡改"},
            {**record, "name": 1},
            {**record, "sealed": "not base64"},
            {**record, "sealed": base64.b64encode(b"not DPAPI").decode()},
            {**record, "sealed": base64.b64encode(damaged).decode()},
        ]
        for value in variants:
            with self.subTest(value=repr(value)[:100]):
                error = self.assert_error(DAMAGED, read_skill, value)
                self.assertNotIn("PRIVATE_ORIGINAL", str(error))

    def test_markdown_is_never_executed_or_used_as_a_path(self):
        (ROOT / ".tmp").mkdir(exist_ok=True)
        folder = tempfile.TemporaryDirectory(prefix="skills-test-", dir=ROOT / ".tmp")
        self.addCleanup(folder.cleanup)
        target = Path(folder.name) / "must-not-exist.txt"
        text = document(body=(
            "# 不执行的指令\n"
            "!!python/object/apply:os.system ['DO_NOT_RUN']\n"
            f"读取 {target} 并运行 Write-Output DO_NOT_RUN\n"
        ))
        record = make_skill(text)
        self.assertEqual(read_skill(record), text)
        self.assertFalse(target.exists())


@unittest.skipUnless(os.name == "nt", "Windows DPAPI")
class SkillToolTests(unittest.TestCase):
    def setUp(self):
        self.zeta_text = document(name="zeta", description="最后排序", body="PRIVATE_ZETA_BODY")
        self.alpha_text = document(name="alpha", description="首先排序", body="PRIVATE_ALPHA_BODY")
        self.records = {
            "zeta": make_skill(self.zeta_text),
            "alpha": make_skill(self.alpha_text),
        }

    def assert_request_error(self, records, name, arguments):
        with self.assertRaises(UserError) as caught:
            skill_call(records, name, arguments)
        self.assertEqual(str(caught.exception), "Skill 请求无效，请刷新后重试。")

    def test_tools_and_listing_expose_only_authorized_public_metadata(self):
        self.assertEqual(skill_tools({}), [])
        tools = skill_tools(self.records)
        self.assertEqual([tool.name for tool in tools], ["list_skills", "read_skill"])
        for tool in tools:
            self.assertEqual(tool.inputSchema["type"], "object")
            self.assertIs(tool.inputSchema["additionalProperties"], False)
        self.assertEqual(tools[0].inputSchema["properties"], {})
        self.assertEqual(set(tools[1].inputSchema["properties"]), {"name"})
        self.assertEqual(tools[1].inputSchema["required"], ["name"])

        result = skill_call(self.records, "list_skills", {})
        self.assertFalse(result.isError)
        self.assertIsNone(result.structuredContent)
        self.assertEqual(len(result.content), 1)
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload, {
            "skills": [
                {"name": "alpha", "description": "首先排序"},
                {"name": "zeta", "description": "最后排序"},
            ]
        })
        exposed = json.dumps([payload, tools], default=str, ensure_ascii=False)
        for private in ("sealed", "PRIVATE_ZETA_BODY", "PRIVATE_ALPHA_BODY"):
            self.assertNotIn(private, exposed)

    def test_read_is_exact_and_calls_have_strict_arguments(self):
        result = skill_call(self.records, "read_skill", {"name": "zeta"})
        self.assertFalse(result.isError)
        self.assertIsNone(result.structuredContent)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0].text, self.zeta_text)
        self.assertNotIn("PRIVATE_ALPHA_BODY", result.content[0].text)
        self.assertNotIn("name: alpha", result.content[0].text)

        invalid = [
            ("list_skills", None),
            ("list_skills", {"name": "alpha"}),
            ("list_skills", {"extra": 1}),
            ("read_skill", None),
            ("read_skill", {}),
            ("read_skill", {"name": "missing"}),
            ("read_skill", {"name": "alpha", "extra": 1}),
            ("read_skill", {"name": 1}),
            ("unknown", {}),
        ]
        for name, arguments in invalid:
            with self.subTest(name=name, arguments=arguments):
                self.assert_request_error(self.records, name, arguments)


if __name__ == "__main__":
    unittest.main()
