"""Volatile, metadata-only history of calls forwarded to one stdio service."""

import secrets
from time import monotonic, time

from .config import UserError


class ToolCallLog:
    def __init__(self):
        self.revision = secrets.randbits(48)
        self.count = 0
        self._rows = {}

    def summary(self):
        latest = next(reversed(self._rows.values()), None)
        return {
            "call_count": self.count,
            "call_revision": self.revision,
            "call_running": bool(latest and latest["status"] == "running"),
        }

    def begin(self, tool, arguments, source):
        # Arbitrary argument keys can themselves contain secrets. Keep only
        # field names already published in the tool's schema, never values.
        properties = tool.inputSchema.get("properties")
        names = []
        if isinstance(properties, dict):
            for name in arguments:
                if name in properties and 0 < len(name) <= 80 and name.isprintable():
                    names.append(name)
                    if len(names) == 16:
                        break
        key = secrets.token_hex(12)
        self._rows[key] = {
            "id": key, "name": tool.name, "source": source, "started": time(),
            "status": "running", "duration_ms": None,
            "argument_count": len(arguments), "argument_names": names,
            "result_count": None, "structured": False,
        }
        if len(self._rows) > 30:
            del self._rows[next(iter(self._rows))]
        self.count += 1
        self.revision += 1
        return key, monotonic()

    def finish(self, handle, status, result=None):
        key, start = handle
        row = self._rows.get(key)
        if row is None:  # Cleared while the backend was working.
            return
        row["status"] = status
        row["duration_ms"] = max(0, round((monotonic() - start) * 1000))
        if result is not None:
            row["result_count"] = len(result.content)
            row["structured"] = result.structuredContent is not None
        self.revision += 1

    def snapshot(self):
        rows = [{**row, "argument_names": row["argument_names"].copy()}
                for row in reversed(self._rows.values())]
        return {"revision": self.revision, "rows": rows}

    def clear(self, revision):
        if type(revision) is not int or revision != self.revision:
            raise UserError("工具调用记录已更新，请重新核对。")
        self.reset()

    def reset(self):
        self._rows.clear()
        self.count = 0
        self.revision += 1
