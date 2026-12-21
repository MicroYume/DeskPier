"""One in-memory capability per public route. Never retain the original URL."""

import hashlib
import hmac
import secrets
from time import time

from .config import UserError
from .skills import RUN, SKILL_READ_TOOLS


PROGRESS_STEPS = ("waiting", "reached", "initialize", "initialized", "listed", "active")
OBSERVED_METHODS = frozenset((
    "HEAD", "GET", "OPTIONS", "DELETE", "其他 HTTP",
    "POST 未读取", "POST 未完整观测", "POST 超限", "POST 空请求", "POST 无法解析",
    "POST initialize", "POST notifications/initialized", "POST tools/list", "POST 其他",
))
POST_RETRY_SUCCESS = frozenset(("POST initialize", "POST notifications/initialized"))


def capability_digest(key):
    return hashlib.sha256(key.encode()).digest()


class TemporaryLink:
    def __init__(self, key):
        self.digest = capability_digest(key)
        self.nonce = secrets.token_hex(12)  # Admin UI race guard, never accepted as a credential.
        self.seen = False
        self.active = False
        self.expires = int(time()) + 900
        self._progress = "waiting"
        self._last_error = None

    def observe(self, method, status):
        """Keep only fixed, monotonic diagnostics for this link; never retain request data."""
        if (
            method not in OBSERVED_METHODS
            or not isinstance(status, int)
            or isinstance(status, bool)
            or self.seen
            or self.active
        ):
            return
        status = int(status)
        if method in POST_RETRY_SUCCESS and 200 <= status < 300:
            self._last_error = None
        elif method.startswith("POST ") and status >= 400:
            self._last_error = {"method": method, "status": status}
        elif method == "HEAD":
            post_error = self._last_error and self._last_error["method"].startswith("POST ")
            if status >= 400 and not post_error:
                self._last_error = {"method": method, "status": status}
            elif 200 <= status < 300 and self._last_error and self._last_error["method"] == "HEAD":
                self._last_error = None
        progress = (
            "initialize"
            if method == "POST initialize"
            else "initialized"
            if method == "POST notifications/initialized" and 200 <= status < 300
            else "reached"
        )
        if PROGRESS_STEPS.index(progress) > PROGRESS_STEPS.index(self._progress):
            self._progress = progress

    def matches(self, key):
        return hmac.compare_digest(self.digest, capability_digest(key))

    def expired(self):
        return self.expires is not None and time() >= self.expires

    def _activate(self, lifetime):
        if self.expired() or not self.seen or self.active:
            raise UserError("请先在 Gemini 核对工具清单，再允许访问。")
        self.active = True
        self.expires = None if lifetime is None else int(time()) + lifetime

    def info(self):
        progress = "active" if self.active else "listed" if self.seen else self._progress
        result = {
            "id": self.nonce,
            "seen": self.seen,
            "active": self.active,
            "expires": self.expires,
            "progress": progress,
        }
        if not self.seen and not self.active and self._last_error:
            result["last_error"] = dict(self._last_error)
        return result


class CourseLink(TemporaryLink):
    """Restricted to one no-argument course query."""

    def approve(self):
        self._activate(3600)


class WorkspaceLink(TemporaryLink):
    """Tool set fixed at issuance. Only a separately approved background test may run."""

    DEFAULT_MINUTES = 15
    MAX_MINUTES = 30 * 24 * 60
    ADVANCED_TOOLS = ("read_text", "write_text", "edit_text", "draft_status", "draft_batch")
    HYBRID_TOOLS = (
        "list_directory", "read_text", "search_text", "stat_path",
        "write_text", "edit_text", "draft_status", "draft_batch",
        "make_directory", "copy_file", "move_file", "trash_file", "request_status",
        "find_files", "read_log", "task_checkpoint", "vision_probe", "request_tool_check", "request_test_job", "request_image",
        "request_screenshot", "request_shell",
    )
    HYBRID_REQUESTS = frozenset((
        "make_directory", "copy_file", "move_file", "trash_file", "request_tool_check", "request_test_job", "request_image",
        "request_screenshot", "request_shell",
    ))

    def __init__(self, key, tools, mode="standard", advanced=False, *, continuous=False, extra=(),
                 fixed=False, external=False):
        super().__init__(key)
        if mode not in ("standard", "draft", "hybrid"):
            raise UserError("工作区临时地址模式无效。")
        if type(advanced) is not bool or (advanced and mode != "draft"):
            raise UserError("批量草稿参数无效。")
        if type(continuous) is not bool:
            raise UserError("连续调用选项无效。")
        self.continuous = continuous
        self.mode = mode
        self.advanced = advanced
        self.revision = 0
        self.draft = None
        self.log_folder = None
        # One last transport event per blind-test channel, scoped to this link.
        # Never hold the image, URL, credential, or answer here.
        self.vision_probe = {}
        self.tools = tuple(tools)
        self.fixed = fixed
        if fixed:
            self.expires = None
        if external and fixed and self.tools and mode == "standard" and not advanced:
            return  # stdio tool names are opaque, including names reserved by workspaces.
        if not self.tools or "request_tests" in self.tools:
            raise UserError("工作区临时地址需要可用工具，且不能包含旧版 request_tests。")
        if self.advanced and self.tools != self.ADVANCED_TOOLS:
            raise UserError("批量草稿需要三项文本权限及固定的两个高级工具。")
        if self.mode != "hybrid" and not self.advanced and set(self.tools).intersection(self.ADVANCED_TOOLS[3:]):
            raise UserError("高级草稿工具只能用于批量草稿或统一链接。")
        if self.mode == "draft" and not self.advanced:
            allowed = {"read_text", "write_text", "edit_text"}
            if (
                "read_text" not in self.tools
                or not {"write_text", "edit_text"}.intersection(self.tools)
                or not set(self.tools) <= allowed
            ):
                raise UserError("草稿模式需要读取及至少一种文本修改权限，不能增加其他工具。")
        if self.mode == "hybrid":
            if extra and (self.tools[-len(extra):] != tuple(extra) or any(
                not (k.startswith("mcp_") or k in SKILL_READ_TOOLS
                     or (k == RUN and "request_shell" in self.tools)) for k in extra
            )):
                raise UserError("扩展清单无效。")
            selected = set(self.tools) - set(extra)
            requests = bool(selected.intersection(self.HYBRID_REQUESTS))
            if (
                not set(self.ADVANCED_TOOLS) <= selected
                or not selected <= set(self.HYBRID_TOOLS)
                or ("request_status" in selected) != requests
            ):
                raise UserError("统一模式需要完整文本草稿权限，文件申请与状态查询必须同时授权。")

    def discard_draft(self):
        draft, self.draft = self.draft, None
        if draft:
            draft.discard()

    def approve(self, duration=DEFAULT_MINUTES):
        if duration == "until_stop":
            # Valid only while this in-memory grant is attached to the running service.
            return self._activate(None)
        if type(duration) is not int or not 1 <= duration <= self.MAX_MINUTES:
            raise UserError(f"访问时长须为 1 至 {self.MAX_MINUTES} 的整数分钟。")
        self._activate(duration * 60)

    def info(self):
        return {
            **super().info(),
            **({"fixed": True} if self.fixed else {}),
            "max_minutes": self.MAX_MINUTES,
            **({"vision_probe": dict(self.vision_probe)} if self.vision_probe and self.active and not self.expired() else {}),
            "mode": self.mode,
            "log_folder": self.log_folder.path if self.log_folder else None,
            "advanced": self.advanced,
            "continuous": self.continuous,
            "revision": self.revision,
            "tools": list(self.tools),
            "changed_files": len(self.draft._entries) if self.mode in ("draft", "hybrid") and self.draft else 0,
        }


class AddressLink(WorkspaceLink):
    """A separate continuous approval context for each (address, workspace)."""
    def __init__(self, route, backend, names):
        super().__init__(route.item.key, names, fixed=True, continuous=True)
        self.route = route
        self.backend = backend
        self.epoch = backend.run_epoch
        self.active = self.seen = True
        self.review_mode = 'full' if route.full else 'auto' if route.item.mode == 'auto' else 'ask'
        self.elevation = self.nonce if route.full else None

    def live(self):
        b = self.backend
        return (self.active and self.epoch == b.run_epoch and b.state == 'running'
                and b.hub.backends.get(b.sid) is b and self.route.links.get(b.sid) is self)

    def valid(self, backend):
        return self.backend is backend and self.live() and self.route.valid()
