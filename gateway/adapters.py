"""Optional response handling for existing Xuexitong installations."""

import json

from mcp import types

from .config import Service


def uses_xuexitong(sid: str, spec: Service) -> bool:
    if spec.adapter is not None:
        return spec.adapter == "xuexitong"
    # v1 had a fixed service ID. All new imports explicitly use the standard adapter.
    return sid == "superstar_checker" and not spec.sealed


def gemini_course_list(result: types.CallToolResult) -> types.CallToolResult:
    """Keep the entire FastMCP course list in one JSON text block for Gemini."""
    if result.isError or result.structuredContent is not None:
        return result
    rows = []
    try:
        for block in result.content:
            # Leave other response shapes and per-block metadata intact.
            if not isinstance(block, types.TextContent) or block.model_fields_set - {"type", "text"}:
                return result
            row = json.loads(block.text)
            if (
                not isinstance(row, dict)
                or type(row.get("course_id")) not in (int, str)
                or "class_id" not in row
            ):
                return result
            rows.append(row)
        data = {
            "total_records": len(rows),
            "unique_course_count": len({str(r["course_id"]) for r in rows}),
        }
        if all(isinstance(r.get("active"), bool) for r in rows):
            data["active_records"] = sum(r["active"] for r in rows)
        data["courses"] = rows
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError):
        return result
    return result.model_copy(update={"content": [types.TextContent(type="text", text=text)]})
