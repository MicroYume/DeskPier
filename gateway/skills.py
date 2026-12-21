"""Parse SKILL.md instructions and protect their bodies with the current Windows user."""

import base64
import json
import os
import re

from mcp import types

from .config import UserError


READ = "read_skill_file"
RUN = "run_skill_script"
SKILL_READ_TOOLS = frozenset(("list_skills", "read_skill", READ))
LIMIT = 48 * 1024
NAME = re.compile(r"[a-z0-9-]{1,64}")
INVALID = "Skill 导入无效，请检查 SKILL.md。"
DAMAGED = "Skill 数据已损坏，请重新导入。"
REQUEST = "Skill 请求无效，请刷新后重试。"


def _scalar(value):
    value = value.strip()
    if not value:
        raise ValueError("empty metadata")
    if value.startswith('"'):
        parsed = json.loads(value)
        if type(parsed) is not str:
            raise ValueError("metadata is not a string")
        value = parsed
    elif value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            raise ValueError("unterminated single quote")
        parts = value[1:-1].split("''")
        if any("'" in part for part in parts):
            raise ValueError("invalid single quote")
        value = "'".join(parts)
    value = value.strip()
    if not value:
        raise ValueError("empty metadata")
    return value


def _fold(lines):
    paragraphs = []
    current = []
    for line in lines:
        if line.strip():
            current.append(line.strip())
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    return "\n".join(paragraphs)


def _block(lines, style):
    first = next((line for line in lines if line.strip()), None)
    if first is None or first.startswith("\t"):
        raise ValueError("empty or invalid block")
    indent = len(first) - len(first.lstrip(" "))
    if not indent:
        raise ValueError("unindented block")
    content = []
    for line in lines:
        if not line.strip():
            content.append("")
            continue
        if line.startswith("\t") or len(line) - len(line.lstrip(" ")) < indent:
            raise ValueError("invalid block indentation")
        content.append(line[indent:])
    value = _fold(content) if style == ">" else "\n".join(content).strip()
    if not value.strip():
        raise ValueError("empty description")
    return value.strip()


def _parse(text, *, package=False):
    if not isinstance(text, str):
        raise ValueError("not text")
    if len(text.encode("utf-8")) > LIMIT or "\x00" in text:
        raise ValueError("invalid size or character")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]
    lines = normalized.split("\n")
    if not lines or lines[0] != "---":
        raise ValueError("missing frontmatter")
    try:
        closing = lines.index("---", 1)
    except ValueError:
        raise ValueError("unclosed frontmatter") from None
    if not "\n".join(lines[closing + 1:]).strip():
        raise ValueError("empty instructions")

    values = {}
    frontmatter = lines[1:closing]
    index = 0
    while index < len(frontmatter):
        line = frontmatter[index]
        if not line.strip():
            index += 1
            continue
        if package and line.lstrip().startswith("#"):
            index += 1
            continue
        if line.startswith((" ", "\t")) or ":" not in line:
            raise ValueError("invalid frontmatter line")
        key, value = line.split(":", 1)
        key = key.strip()
        if package and key not in ("name", "description") and re.fullmatch(r"[a-zA-Z][\w-]*", key):
            # Ignore other frontmatter (including nested metadata); it grants no permissions.
            index += 1
            while index < len(frontmatter) and (not frontmatter[index].strip()
                                                  or frontmatter[index].startswith((" ", "\t"))):
                index += 1
            continue
        if key not in ("name", "description") or key in values:
            raise ValueError("unsupported or duplicate metadata")
        value = value.strip()
        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            index += 1
            block = []
            while index < len(frontmatter):
                candidate = frontmatter[index]
                if candidate.strip() and not candidate.startswith((" ", "\t")):
                    break
                block.append(candidate)
                index += 1
            values[key] = _block(block, value[0]) if key == "description" else _scalar(value)
            continue
        values[key] = _scalar(value)
        index += 1
    if set(values) != {"name", "description"} or not NAME.fullmatch(values["name"]):
        raise ValueError("missing or invalid metadata")
    return values["name"], values["description"]


def _record_parts(record):
    if type(record) is not dict or set(record) != {"name", "description", "sealed"}:
        raise ValueError("invalid record")
    name, description, sealed = (record[key] for key in ("name", "description", "sealed"))
    if (
        type(name) is not str
        or type(description) is not str
        or type(sealed) is not str
        or not NAME.fullmatch(name)
        or not description.strip()
        or not sealed
    ):
        raise ValueError("invalid record fields")
    return name, description, sealed


def make_skill(text: str) -> dict:
    try:
        name, description = _parse(text)
        raw = text.encode("utf-8")
    except (TypeError, ValueError):
        raise UserError(INVALID) from None
    if os.name != "nt":
        raise UserError(INVALID)
    import pywintypes
    import win32crypt

    try:
        blob = win32crypt.CryptProtectData(raw, None, None, None, None, 1)
    except (pywintypes.error, TypeError, ValueError):
        raise UserError(INVALID) from None
    return {
        "name": name,
        "description": description,
        "sealed": base64.b64encode(blob).decode("ascii"),
    }


def read_skill(record: dict) -> str:
    try:
        name, description, sealed = _record_parts(record)
    except (TypeError, ValueError):
        raise UserError(DAMAGED) from None
    if os.name != "nt":
        raise UserError(DAMAGED)
    from .skill_packages import is_package, unpack
    if is_package(record):
        return unpack(record).files["SKILL.md"].decode("utf8")
    import pywintypes
    import win32crypt

    try:
        blob = base64.b64decode(sealed, validate=True)
        raw = win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1]
        text = raw.decode("utf-8")
        actual_name, actual_description = _parse(text)
    except (pywintypes.error, TypeError, ValueError):
        raise UserError(DAMAGED) from None
    if (actual_name, actual_description) != (name, description):
        raise UserError(DAMAGED)
    return text


def _authorized(records, key):
    if type(records) is not dict or type(key) is not str or key not in records:
        raise UserError(REQUEST)
    record = records[key]
    try:
        name, description, _ = _record_parts(record)
    except (TypeError, ValueError):
        raise UserError(REQUEST) from None
    if name != key:
        raise UserError(REQUEST)
    return record, description


def skill_tools(records: dict[str, dict], *, shell=False) -> list[types.Tool]:
    from .skill_packages import package_tools
    if type(records) is not dict:
        raise UserError(REQUEST)
    if not records:
        return []
    return [
        types.Tool(
            name="list_skills",
            description="列出当前已授权 Skill 的名称和说明，不读取指令正文。",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="read_skill",
            description="按名称读取一个当前已授权 Skill 的原始 SKILL.md 指令。",
            inputSchema={
                "type": "object",
                "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 64}},
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
    ] + package_tools(records, shell)


def skill_call(records: dict[str, dict], name: str, arguments: dict) -> types.CallToolResult:
    from .skill_packages import is_package, read_file, unpack
    if type(arguments) is not dict or type(name) is not str:
        raise UserError(REQUEST)
    if name == "list_skills":
        if arguments:
            raise UserError(REQUEST)
        if type(records) is not dict:
            raise UserError(REQUEST)
        skills = []
        for key in records:
            record, description = _authorized(records, key)
            extra = unpack(record).index() if is_package(record) else {}
            skills.append({"name": record["name"], "description": description, **extra})
        skills.sort(key=lambda item: item["name"])
        text = json.dumps({"skills": skills}, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])
    if name == READ and set(arguments) == {"name", "path"}:
        record, _ = _authorized(records, arguments["name"])
        text = read_file(record, arguments["path"])
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])
    if name != "read_skill" or set(arguments) != {"name"}:
        raise UserError(REQUEST)
    record, _ = _authorized(records, arguments["name"])
    return types.CallToolResult(content=[types.TextContent(type="text", text=read_skill(record))])
