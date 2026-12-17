"""Offline fixture for validating real stdio, permissions and process-local pagination."""

import secrets
from typing import Any

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Gateway demo")
pages = set()


@mcp.tool()
def get_courses() -> dict[str, Any]:
    """列出两门虚构课程，用于离线测试连接。"""
    return {"courses": ["天文观测入门", "园艺基础"], "demo": True}


@mcp.tool()
def get_todos(cursor: str = "") -> dict[str, Any]:
    """分页查询模拟待办。把 next 原样传入 cursor，直到 complete 为 true。"""
    if not cursor:
        token = secrets.token_urlsafe(18)
        if len(pages) >= 64:
            pages.pop()
        pages.add(token)
        return {"items": ["绘制星图"], "next": token, "complete": False}
    if cursor not in pages:
        raise ValueError("游标已失效，请重新查询")
    pages.remove(cursor)
    return {"items": ["观察叶片"], "next": None, "complete": True}


@mcp.tool()
def echo(text: str) -> dict[str, Any]:
    """原样返回输入的文字，测试权限变更。"""
    return {"text": text}


if __name__ == "__main__":
    mcp.run(transport="stdio")
