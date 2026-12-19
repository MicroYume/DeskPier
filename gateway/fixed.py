"""Persistent /session capabilities. Only the local console may change their binding.

Keep the credential and approval snapshot together under Windows user DPAPI. A new
in-memory grant is always issued, never a serialized workspace or OAuth session.
"""
import asyncio
import base64
import json
import re
import secrets
import stat
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field, replace

from .config import UserError, digest
from .course_link import WorkspaceLink
from .oauth import Grant
from .workspace.storage import Tree

POLICIES = ('manual', 'forward', 'auto')
STALE = '服务、固定连接或权限已变化，请刷新后重新核对。'
INVALID = '域名、服务身份已变化或凭证不可读，请重置地址或删除固定连接。'


def identity(b):
    spec = b.spec.model_dump(exclude={'title', 'enabled', 'fixed', 'allowed_tools'})
    return digest([b.sid, spec])


def manifest(b):
    """Bind the actual tools, their providers and the encrypted Skill contents."""
    lib = b.hub.library
    selected = lib.selection(b)
    sources = {s.sid: (identity(s), s.allowed(), s.state == 'running')
               for s in b.hub.backends.values() if 'mcp:' + s.sid in selected}
    schemas = {name: tool.model_dump(mode='json') for name, tool in b.tools.items()
               if name in b.spec.allowed_tools}
    extra = {k: route.tool.model_dump(mode='json') for k, route in b.extensions().items()}
    return digest([b.fixed_tools(), schemas, extra, sorted(selected), sources, lib.skills(b)])


def permit_path(b):
    # No credential here: only a fingerprint of the exact encrypted authorization.
    config = b.hub.store.path
    return config.parent / '.state' / ('fixed-' + digest([config.name, b.sid]) + '.permit')


def regular(path, *, directory=False):
    info = path.lstat()
    return (not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)))


def write_permit(b, cipher):
    # Never open a pre-existing path for writing. Only an exact match enables
    # automatic recovery; a missing/interrupted update defaults to paused.
    path = permit_path(b)
    if cipher:
        path.parent.mkdir(mode=0o700, exist_ok=True)
    elif not path.parent.exists():
        return
    if not regular(path.parent, directory=True):
        raise OSError('invalid state directory')
    if not cipher:
        path.unlink(missing_ok=True)
        return
    temp = path.with_suffix('.' + secrets.token_hex(16) + '.tmp')
    stream = temp.open('xb')
    try:
        with stream:
            stream.write(digest(cipher).encode('ascii'))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def retire_permit(b):
    try:
        write_permit(b, None)
    except OSError:
        b.log('自动恢复标记清理失败，请检查固定连接设置。')


def permitted(b):
    try:
        path = permit_path(b)
        if not regular(path.parent, directory=True) or not regular(path):
            return False
        with path.open('rb') as stream:
            return stream.read(65) == digest(b.spec.fixed).encode('ascii')
    except OSError:
        return False


@dataclass(frozen=True)
class Saved:
    key: str = field(repr=False)
    base: str
    owner: str
    scope: str
    policy: str
    approved: bool = False
    paused: bool = False
    version: int = 1

    def seal(self):
        try:
            import win32crypt
            data = json.dumps(asdict(self)).encode()
            blob = win32crypt.CryptProtectData(data, None, None, None, None, 1)
            return base64.b64encode(blob).decode('ascii')
        except Exception:
            raise UserError('无法使用 Windows 账户加密固定连接，未保存。') from None

    @classmethod
    def read(cls, b, *, check_permit=True):
        if not b.spec.fixed:
            return None
        try:
            import win32crypt
            raw = base64.b64decode(b.spec.fixed, validate=True)
            data = json.loads(win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1])
            item = cls(**data)
            if (item.version == 1 and item.policy in POLICIES and type(item.approved) is bool
                    and type(item.paused) is bool and item.owner == identity(b)
                    and re.fullmatch('[A-Za-z0-9_-]{43}', item.key)):
                if check_permit and item.missing_permit(b):
                    return replace(item, paused=True)
                return item
        except Exception:
            pass  # A foreign account or corrupt record must not prevent local startup.
        return None

    def missing_permit(self, b):
        return self.approved and self.policy != 'manual' and not permitted(b)

    def value(self):
        return {'value': f'{self.base}/session/{self.key}'}


def save(changes, *, enable=False):
    """Move a credential between services in one atomic Store replacement."""
    originals = {b: (b.spec.fixed, b.spec.enabled) for b in changes}
    prepared = {}
    try:
        for b, item in changes.items():
            cipher = item.seal() if item else None
            if item and item.policy != 'manual':
                if enable:
                    b.spec.enabled = True
                if item.approved and not item.paused:
                    previous = b.spec.fixed if b.spec.fixed and permitted(b) else None
                    write_permit(b, cipher)
                    prepared[b] = previous
            b.spec.fixed = cipher
        next(iter(changes)).hub.store.save()
    except Exception:
        for b, (cipher, enabled) in originals.items():
            b.spec.fixed, b.spec.enabled = cipher, enabled
        # Roll back a staged permit, but never undo an explicit revocation.
        for b, previous in prepared.items():
            try:
                write_permit(b, previous)
            except OSError:
                b.log('恢复标记保存失败，下次启动请手动恢复。')
        raise
    for b in changes:
        if b not in prepared:
            retire_permit(b)
        b.tools_revision += 1


def validate_target(b):
    if not b.hub.base or b.state != 'running' or not b.fixed_tools():
        raise UserError('请先检测 Tailscale、启动服务并开放需要的工具。')
    if b.workspace:
        folder = b.spec.workspace
        with Tree(folder.path, folder.identity):
            pass
        if b.workspace.journal.recovery or b.workspace.journal.load_failed:
            raise UserError('请先处理工作区的恢复记录。')


def check_handoff(b, link):
    ws = b.workspace
    ws.prune()
    if (b.serial.locked() or ws.job or ws.pending or ws.journal.recovery
            or ws.journal.load_failed or (link and link.draft and link.draft._entries)):
        raise UserError('请先处理草稿、待审批、运行中任务和恢复记录，再切换连接或工作区。')


def new_link(b, item, *, active):
    tools = b.fixed_tools()
    mode = 'hybrid' if b.connection_tools(hybrid=True) else 'standard'
    link = WorkspaceLink(item.key, tools, mode=mode, continuous=bool(b.workspace),
                         extra=tuple(b.extensions()) if mode == 'hybrid' else (),
                         fixed=True, external=not b.workspace)
    link.seen = item.approved  # Gemini may cache tools/list between runs.
    link.active = active and item.approved
    return link


class FixedConnections:
    def __init__(self, hub):
        self.hub = hub
        self.lock = asyncio.Lock()
        self.ready = asyncio.Event()
        self.generation = 0

    def revision(self, b):
        return f'{b.tools_revision}:{b.library_epoch}:{self.generation}:{b.run_epoch}:{int(b.spec.enabled)}'

    def info(self, b):
        # Loss of a boot marker prevents future recovery, not current traffic.
        item = Saved.read(b, check_permit=False)
        if not b.spec.fixed:
            phase = 'none'
        elif not item or (self.hub.base and item.base != self.hub.base):
            phase = 'error'
        elif item.paused:
            phase = 'paused'
        elif b.state == 'running' and item.scope != manifest(b):
            phase = 'changed'
        elif b.fixed_link:
            phase = 'active' if b.fixed_link.active else 'waiting'
        elif item.missing_permit(b):
            phase = 'paused'
        else:
            phase = 'offline'
        return {'saved': bool(b.spec.fixed), 'policy': item.policy if item else 'manual',
                'phase': phase, 'revision': self.revision(b), 'tools': b.fixed_tools()}

    def revoke_auto(self, backends):
        # Persisted permission edits, unlike service startup/teardown, must not
        # resurrect the old authorization if the user later restores the same tools.
        for b in backends:
            if b.spec.fixed:
                retire_permit(b)

    def suspend(self, backends):
        updates = {}
        for b in backends:
            item = Saved.read(b, check_permit=False)
            # Independent of servers.json: a failed configuration write should
            # still leave automatic recovery disabled, including for unreadable records.
            if b.spec.fixed:
                retire_permit(b)
            if item and not item.paused:
                updates[b] = replace(item, paused=True)
        if updates:
            save(updates)

    def autostart(self, b, enabled):
        previous = b.spec.enabled
        item = Saved.read(b)
        b.spec.enabled = enabled
        try:
            if not enabled and item and item.policy != 'manual':
                save({b: replace(item, policy='manual')})
            else:
                self.hub.store.save()
        except Exception:
            b.spec.enabled = previous
            raise

    def guard(self, b, revision, confirm):
        if (self.hub.shutdown.is_set() or self.hub.backends.get(b.sid) is not b
                or revision != self.revision(b) or confirm != b.fixed_tools()):
            raise UserError(STALE)

    async def open(self, b, item, *, active, persist):
        """The tunnel makes a route first. Publish the capability only after rechecking."""
        validate_target(b)
        if b.grant or item.base != self.hub.base or item.scope != manifest(b):
            raise UserError(STALE)
        data = {'base': item.base, 'confirm': b.allowed(), 'extension_revision': b.library_epoch,
                'others': [s.sid for s in self.hub.backends.values() if s.grant]}
        generation, revision = self.generation, b.tools_revision
        link = new_link(b, item, active=active)
        if self.hub.tunnel:
            await self.hub.tunnel.connect(b, data)
        else:
            b.open_route(data)
        try:
            validate_target(b)
            if (generation != self.generation or self.hub.shutdown.is_set() or not b.grant
                    or b.tools_revision != revision + 1 or b.library_epoch != data['extension_revision']
                    or item.base != self.hub.base or item.scope != manifest(b)):
                raise UserError(STALE)
            if persist:
                save({b: item}, enable=True)
            elif item != Saved.read(b):
                raise UserError(STALE)
            b.grant.workspace_link = link
        except Exception:
            b.grant = None
            self.hub.release_tunnel()
            raise

    async def restore(self, starts):
        generation = self.generation
        candidates = [(b, b.spec.fixed) for b in self.hub.backends.values() if b.spec.enabled and b.spec.fixed]
        try:
            await asyncio.gather(*starts, return_exceptions=True)
            for b, original in candidates:
                async with self.lock, b.change:
                    if self.hub.shutdown.is_set() or generation != self.generation:
                        break
                    if (self.hub.backends.get(b.sid) is not b or not b.spec.enabled or b.grant
                            or b.spec.fixed != original or b.state != 'running'):
                        continue
                    await self.restore_one(b)
        finally:
            self.ready.set()

    async def restore_one(self, b):
        # Called with the service change lock on startup or a live restart.
        item = Saved.read(b)
        if not item or item.paused or not item.approved or item.policy == 'manual':
            return
        try:
            await self.open(b, item, active=item.policy == 'auto', persist=False)
        except Exception:
            b.log('固定连接未恢复，请检查网络、工作区和工具权限。')
        else:
            b.log('固定连接已恢复' if item.policy == 'auto' else '固定转发已恢复，等待本机批准')

    async def action(self, b, op, data):
        target = self.hub.backends.get(data.get('target')) if op == 'switch' else None
        async with self.lock, AsyncExitStack() as locks:
            for service in sorted({b, target} - {None}, key=lambda s: s.sid):
                await locks.enter_async_context(service.change)
            self.guard(b, data.get('revision'), data.get('confirm'))
            if data.get('base') != self.hub.base:
                raise UserError(STALE)
            item = Saved.read(b)
            link = b.fixed_link
            full = 'full_confirm' in data or 'acknowledge' in data
            if full and (op != 'approve' or not b.workspace):
                raise UserError('仅支持在批准工作区连接时确认完整访问。')
            # Replacing a temporary workspace route requires separate explicit
            # consent. Never promote a previously shared URL to a permanent one.
            replacing = 'replace_nonce' in data
            if replacing:
                if (op not in ('create', 'resume') or not b.workspace or not b.grant or link
                        or b.grant.refresh or b.grant.base != self.hub.base):
                    raise UserError(STALE)
                old = b.grant.workspace_link
                if data['replace_nonce'] != (old.nonce if old else ''):
                    raise UserError(STALE)
                check_handoff(b, old)
            if op == 'forget' and b.spec.fixed:
                save({b: None})
                if link:
                    b.grant = None
                    self.hub.release_tunnel()
                b.log('固定连接已删除')
                return {}
            if op == 'pause' and item:
                if link:
                    b.grant = None
                    self.hub.release_tunnel()
                self.suspend([b])
                b.log('固定连接已暂停')
                return {}
            if op in ('create', 'reset'):
                if bool(b.spec.fixed) != (op == 'reset') or (b.grant and not link and not replacing):
                    raise UserError(STALE)
                policy = data.get('policy') if op == 'create' else (item.policy if item else 'manual')
                if policy not in POLICIES:
                    raise UserError('请选择固定连接的恢复方式。')
                validate_target(b)
                item = Saved(secrets.token_urlsafe(32), self.hub.base, identity(b), manifest(b), policy)
                if link or replacing:
                    self.replace_route(b, item, active=False)
                else:
                    await self.open(b, item, active=False, persist=True)
                b.log('已生成固定地址，等待首次核对')
                return item.value()
            if not item or item.base != self.hub.base:
                raise UserError(INVALID)
            if op == 'copy':
                return item.value()
            if op == 'settings' and data.get('policy') in POLICIES:
                if b.grant and not link:
                    raise UserError('请先关闭此服务的其他公网连接，再调整固定连接的恢复方式。')
                save({b: replace(item, policy=data['policy'])}, enable=True)
                b.log('已更新固定连接恢复方式')
                return {}
            if op == 'resume' and (not b.grant or replacing):
                updated = replace(item, scope=manifest(b), paused=False)
                if replacing:
                    validate_target(b)
                    self.replace_route(b, updated, active=True)
                else:
                    await self.open(b, updated, active=True, persist=True)
                b.log('已恢复固定连接' if item.approved else '固定地址等待首次核对')
                return {'nonce': b.fixed_link.nonce}
            if (not link or not link.matches(item.key) or not b.check(True, link, discovery=True)
                    or item.paused or item.scope != manifest(b)):
                raise UserError(STALE)
            if op == 'approve' and not link.active and link.seen:
                validate_target(b)

                def persist_consent():
                    save({b: replace(item, approved=True)})

                if full:
                    b.workspace.access.activate(data.get('full_confirm'), data.get('acknowledge'),
                                                approving=link, duration='until_stop',
                                                before_approve=persist_consent)
                else:
                    persist_consent()
                    link.approve('until_stop')
                b.log('已允许固定连接访问')
                return {}
            if op == 'switch' and target and target is not b and link.active:
                self.guard(target, data.get('target_revision'), data.get('target_confirm'))
                self.switch(b, target, item, link)
                return {}
            raise UserError('请先在 Gemini 读取工具清单，然后回到这里允许访问。')

    @staticmethod
    def replace_route(b, item, *, active):
        # Reuse the running tunnel. Stage the new grant before touching the
        # current link; saving and publishing are synchronous under b.change.
        grant = Grant(item.base, b.public_id, b.allowed())
        grant.workspace_link = new_link(b, item, active=active)
        save({b: item}, enable=True)
        b.grant = grant

    def switch(self, b, target, item, link):
        if not b.workspace or not target.workspace or target.grant or target.spec.fixed:
            raise UserError('请选择尚未开放公网、没有固定连接的工作区。')
        validate_target(target)
        check_handoff(b, link)
        check_handoff(target, None)
        moved = replace(item, owner=identity(target), scope=manifest(target))
        grant = Grant(item.base, target.public_id, target.allowed())
        grant.workspace_link = new_link(target, moved, active=True)
        # No await between the atomic disk update and the in-memory handoff.
        save({b: None, target: moved}, enable=True)
        b.grant = None
        target.grant = grant
        b.log('固定连接已转出')
        target.log('已切换固定连接到此工作区')
