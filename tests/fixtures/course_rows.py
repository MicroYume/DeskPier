"""Match Superstar Checker's unstructured FastMCP list, including shared course IDs."""

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Synthetic course rows")


@mcp.tool(structured_output=False)
def get_courses():
    return [
        {
            "course_id": i % 38,
            "class_id": 100 + i,
            "name": f"模拟课程 {i % 38}",
            "teacher": '老师 "甲"',
            "active": i in (2, 16),
        }
        for i in range(40)
    ]


if __name__ == "__main__":
    mcp.run(transport="stdio")
