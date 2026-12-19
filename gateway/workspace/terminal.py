"""PowerShell execution and review policy scoped to a workspace connection."""

import hmac
import os
import secrets
import time
import unicodedata
from dataclasses import dataclass

from ..config import UserError
from ..course_link import AddressLink, WorkspaceLink
from .testjob import run_process
from .toolcheck import POWERSHELL

SHELL = 'request_shell'
SCREEN = 'request_screenshot'
OUTPUT_LIMIT = 32768
TIMEOUT = 120
PREAMBLE = '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n'
COMMAND_LIMIT = 8192


def validate_command(value):
    if not isinstance(value, str):
        raise UserError(f'command 必须是 PowerShell 文本，最多 {COMMAND_LIMIT} 个字符。')
    size = f'当前 {len(value)} 个字符，上限 {COMMAND_LIMIT}。'
    if len(value) > COMMAND_LIMIT:
        raise UserError(f'脚本过长：{size}请分段提交，写文件建议使用 write_text。')
    if not value.strip():
        raise UserError(f'命令不能为空或只有空白。{size}')
    # Preserve CRLF and tabs verbatim: rewriting them can change a here-string.
    for index, char in enumerate(value):
        if char in '\n\t' or (char == '\r' and value[index + 1:index + 2] == '\n'):
            continue
        if not char.isprintable() or unicodedata.bidirectional(char) in ('R', 'AL', 'AN'):
            raise UserError(f'第 {index + 1} 个字符 U+{ord(char):04X} 不允许。换行请用 LF 或 CRLF。{size}')


class Output:
    """Drain even after the limit, retaining only a small prefix and never a file."""

    def __init__(self):
        self.data = bytearray()
        self.truncated = False

    def drain(self, fd):
        import _winapi
        import msvcrt

        try:
            available, _ = _winapi.PeekNamedPipe(msvcrt.get_osfhandle(fd), 0)
        except BrokenPipeError:
            return False
        if not available:
            return False
        block = os.read(fd, min(65536, available))
        remaining = OUTPUT_LIMIT - len(self.data)
        self.truncated |= len(block) > remaining
        self.data.extend(block[:remaining])
        return True

    def result(self):
        return {'output': self.data.decode('utf-8', 'replace'), 'truncated': self.truncated}


def run_shell(root, command, cancel, *, share_output, timeout=TIMEOUT):
    validate_command(command)
    argv = [POWERSHELL, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', PREAMBLE + command]
    # Keep the ordinary developer tool search path, not gateway/client secrets.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'COMSPEC', 'PATH', 'PATHEXT', 'USERPROFILE',
        'LOCALAPPDATA', 'APPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA', 'SYSTEMDRIVE',
    }}
    return run_process(root, cancel, argv, env, timeout, Output() if share_output else None)


# Exact, argument-free queries only. Never try to parse a shell program with a prefix rule.
AUTO_QUERIES = frozenset(("$PSVersionTable.PSVersion.ToString()", "[Environment]::Is64BitProcess", "Get-Date -Format o"))


@dataclass(frozen=True)
class AccessReview:
    ticket: str
    deadline: float
    link: WorkspaceLink | None
    session: str | None
    on_approve: bool
    request_id: str | None


class AccessPolicy:
    """In memory only. Elevation belongs to one reviewed link OR a fresh local credential."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.review = self.key = self.link = self.session_id = None
        self.mode = 'ask'

    def accepts(self, token):
        return bool(self.key and isinstance(token, str) and hmac.compare_digest(token.encode(), self.key.encode()))

    def policy(self, token):
        # Named links own a distinct, immutable policy. Never inherit the legacy grant.
        if isinstance(token, AddressLink):
            return token.review_mode, token.elevation
        return self.mode, self.session_id

    def elevated(self, public, token):
        if public and isinstance(token, AddressLink):
            return token.review_mode == 'full' and self.workspace.backend.check(True, token)
        if public:
            return self.link is not None and token is self.link and self.workspace.backend.check(True, token)
        return self.accepts(token)

    def expire(self):
        if self.link is not None and not self.elevated(True, self.link):
            self.stop()
        if self.review and time.monotonic() >= self.review.deadline:
            self.review = None

    def action(self, op, data):
        self.expire()
        ws = self.workspace
        backend = ws.backend
        if op in ('full-stop', 'review-mode'):
            if data.get('session_id') != self.session_id and (op == 'review-mode' or 'session_id' in data):
                raise UserError('审核方式已变化，请刷新。')
            mode = 'ask' if op == 'full-stop' else data.get('mode')
            if mode not in ('ask', 'auto'):
                raise UserError('请选择要求审核或自动审核。')
            self.stop()
            self.mode = mode
            backend.log('已切换为自动审核' if mode == 'auto' else '已切换为要求审核')
            return {}
        if op == 'full-review':
            return self.preview(data)
        if op != 'full-start' or set(data) - {'id', 'confirm', 'acknowledge', 'run_request'}:
            raise UserError('请重新打开完整访问风险提示后确认。')
        return self.activate(data.get('confirm'), data.get('acknowledge'), run_request=data.get('run_request'))

    def check_ready(self):
        ws = self.workspace
        if SHELL not in ws.backend.allowed() or ws.job or ws.journal.recovery:
            raise UserError('请先开启终端申请，结束现有任务，并处理未完成的恢复。')

    def pending_shell(self, link):
        if link is not None:
            for key, item in self.workspace.pending.items():
                if item['public'] and item['token'] is link and item['change']['op'] == SHELL:
                    return key
        return None

    def preview(self, data):
        self.review = None
        self.workspace.prune()
        self.check_ready()
        backend = self.workspace.backend
        on_approve = data.get('on_approve', False)
        if type(on_approve) is not bool or set(data) - {'id', 'nonce', 'on_approve', 'replace_session'}:
            raise UserError('请重新选择授权目标。')
        link = None
        if 'nonce' in data:
            link = backend.grant and backend.grant.workspace_link
            if (not link or link.nonce != data['nonce'] or not link.continuous or not link.seen
                    or link.active == on_approve or SHELL not in link.tools
                    or not backend.check(True, link, discovery=on_approve)):
                raise UserError('请选择已读取清单且包含终端工具的当前 Gemini 连接。')
        elif on_approve or self.session_id:
            raise UserError('请先关闭完整访问或选择当前 Gemini 连接。')
        if self.link is not None or self.session_id != data.get('replace_session'):
            raise UserError('授权已变化，请刷新后重试。')
        key = self.pending_shell(link)
        self.review = AccessReview(secrets.token_urlsafe(24), time.monotonic() + 90, link,
                                   self.session_id, on_approve, key)
        result = {'confirm': self.review.ticket, 'target': 'link' if link else 'local',
                  'expires': link.expires if link and link.active else None}
        if key:
            result.update(request_id=key, command=self.workspace.pending[key]['change']['command'])
        return result

    def activate(self, ticket, acknowledge, *, approving=None, duration=None, run_request=None,
                 before_approve=None):
        # One ticket is scoped to this link, its activation phase, and the displayed pending command.
        ws = self.workspace
        backend = ws.backend
        ws.prune()
        review, self.review = self.review, None
        self.check_ready()
        if (not review or ticket != review.ticket or acknowledge is not True or review.session != self.session_id
                or review.on_approve != (approving is not None) or review.request_id != run_request
                or review.request_id != self.pending_shell(review.link)):
            raise UserError('授权或待执行命令已变化，请重新核对完整访问。')
        link = review.link
        if link is not None and not backend.check(True, link, discovery=review.on_approve):
            raise UserError('所选连接已失效，请重新确认。')
        if approving is not None:
            if approving is not link:
                raise UserError('连接已变化，请重新确认。')
            # A fixed address saves ordinary consent only. A failed save must not
            # activate either permission, and the review ticket is already spent.
            if before_approve is not None:
                before_approve()
            link.approve(duration)
        if self.session_id:
            self.stop()  # Explicit swap from the local-only credential. Never grant both.
        self.link = link
        self.key = None if link else secrets.token_urlsafe(32)
        self.session_id = secrets.token_urlsafe(12)
        self.mode = 'full'
        if run_request:
            try:
                ws.start_shell(run_request, ws.pending[run_request], True, automatic=True)
            except Exception:
                self.stop()
                raise
            del ws.pending[run_request]
            ws.reviews.pop(run_request, None)
            ws.notify(run_request)
        backend.log('已为当前工作区连接开启完整访问' if link else '已为本机专用密钥开启完整访问')
        backend.hub.update_tray()
        response = {'session_id': self.session_id, 'expires': link.expires if link else None}
        if self.key:
            response['value'] = self.key
        return response

    def stop(self):
        self.review = None
        self.mode = 'ask'
        if not self.session_id:
            return
        session = self.session_id
        self.link = self.key = self.session_id = None
        ws = self.workspace
        if ws.screen:
            ws.screen.stop()
        for request, item in list(ws.results.items()):
            if item.get('elevation') == session:
                if ws.job and ws.job.key == request:
                    ws.job.cancel.set()
                ws.drop_result(request)
        ws.backend.log('已关闭完整访问')
        ws.backend.hub.update_tray()
