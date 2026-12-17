"""Bounded views of executed shell metadata; commands never leave memory."""

from time import monotonic

from ..config import UserError


FIELDS = (
    "id", "preview", "source", "mode", "share_output", "started",
    "status", "exit_code", "duration_ms",
)
MISSING = "命令记录不存在或已清除。"


class CommandLog:
    """In-memory command metadata. The caller supplies only actually started jobs."""

    def __init__(self):
        self.revision = 0
        self._records = {}
        self._total = 0

    def __len__(self):
        return self._total

    @staticmethod
    def _row(record):
        return {name: record[name] for name in FIELDS}

    def begin(self, key, command, *, source, mode, share_output, started):
        if key in self._records:
            raise UserError("命令记录已存在。")
        preview = " ".join(command.splitlines())
        if len(preview) > 110:
            preview = preview[:109] + "…"
        self._records[key] = {
            "id": key,
            "preview": preview,
            "source": source,
            "mode": mode,
            "share_output": share_output,
            "started": started,
            "status": "running",
            "exit_code": None,
            "duration_ms": None,
            "command": command,
            "clock": monotonic(),
        }
        self._total += 1
        if len(self._records) > 30:
            del self._records[next(iter(self._records))]
        self.revision += 1

    def finish(self, key, outcome):
        record = self._records.get(key)
        if record is None:
            return
        status = outcome["status"]
        exit_code = outcome.get("exit_code")
        duration_ms = max(0, round((monotonic() - record["clock"]) * 1000))
        record["status"] = status
        record["exit_code"] = exit_code if type(exit_code) is int else None
        record["duration_ms"] = duration_ms
        self.revision += 1

    def clear(self):
        if not self._records:
            return
        self._records.clear()
        self._total = 0
        self.revision += 1

    def rows(self):
        return [self._row(record) for record in reversed(self._records.values())]

    def detail(self, key):
        record = self._records.get(key) if isinstance(key, str) else None
        if record is None:
            raise UserError(MISSING)
        return {**self._row(record), "command": record["command"]}
