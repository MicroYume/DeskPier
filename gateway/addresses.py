"""Local address manager: independent credentials, reviewed manifests and revocation."""
import asyncio
import hmac
import secrets
from dataclasses import dataclass, replace
from time import monotonic
from types import SimpleNamespace

from .address_record import Address
from .address_route import AddressRoute, Stats, resources
from .config import UserError, digest
from .course_link import capability_digest
from .fixed import permitted, retire_permit, write_permit
from .library import ordinary
from .workspace.storage import Tree

STALE = '固定地址、资源或网络已变化，请刷新后重新确认。'


@dataclass(frozen=True, repr=False)
class Review:
    ticket: str
    deadline: float
    item: Address
    full: bool
    targets: tuple
    enable: tuple

    def validate(self, hub):
        # Comparing just the tool list misses a permission change followed by
        # an undo, or a restart with an identical manifest during confirmation.
        if monotonic() >= self.deadline or any(
            hub.backends.get(b.sid) is not b or b.run_epoch != epoch or b.tools_revision != revision
            or b.state != state for b, epoch, revision, state in self.targets
        ):
            raise UserError(STALE)


class Addresses:
    def __init__(self, hub):
        self.hub = hub
        self.items = {}
        self.active = {}
        self.stats = {}
        self.revision = secrets.randbits(48)
        self.review = None
        self.timer = None
        self.lock = asyncio.Lock()
        self.invalid = set()
        for uid, cipher in self.saved.items():
            try:
                item = Address.read(cipher)
                if item.id != uid:
                    raise UserError(STALE)
                self.unique(item)
                self.items[uid] = item
                if item.policy == 'auto' and not item.paused and not permitted(self.marker(uid)):
                    self.invalid.add(uid)
            except UserError:
                hub.log('gateway', '有固定地址不可读或重复，已禁止其恢复。')

    @property
    def saved(self):
        return self.hub.store.settings.addresses

    def marker(self, uid):
        # A colon cannot occur in a legacy service id. Share the fail-closed permit code.
        return SimpleNamespace(hub=self.hub, sid='address:' + uid,
                               spec=SimpleNamespace(fixed=self.saved.get(uid)),
                               log=lambda message: self.hub.log('gateway', message))

    def unique(self, item):
        for uid, other in self.items.items():
            if uid != item.id and (item.slug == other.slug or hmac.compare_digest(item.key, other.key)):
                raise UserError('短路径或密钥已经使用，请更换。')

    def lookup(self, slug, key):
        return self.lookup_digest(slug, capability_digest(key))

    def lookup_digest(self, slug, fingerprint):
        for route in self.active.values():
            if (route.item.slug == slug and hmac.compare_digest(capability_digest(route.item.key), fingerprint)
                    and route.valid()):
                return route
        return None

    def phase(self, item):
        if item.paused:
            return 'paused'
        if item.id in self.invalid or (self.hub.base and item.base != self.hub.base):
            return 'changed'
        route = self.active.get(item.id)
        if route and route.valid():
            return 'active'
        if item.workspaces and (not (primary := self.hub.backends.get(item.workspaces[0]))
                                or primary.state != 'running'):
            return 'offline'
        try:
            resources(self.hub, item)
        except UserError:
            return 'changed'
        return 'offline'

    def snapshot(self):
        def option(b):
            return {'id': b.sid, 'title': b.spec.title or b.sid, 'running': b.state == 'running'}
        rows = []
        for uid, item in self.items.items():
            route = self.active.get(uid)
            full = bool(route and route.valid() and route.full)
            unavailable = [s for s in (*item.workspaces, *item.services)
                           if route and s not in route.links and s not in route.services]
            rows.append(dict(id=uid, name=item.name, slug=item.slug, tail=item.key[-4:], unavailable=unavailable,
                             workspaces=item.workspaces, services=item.services, skills=item.skills,
                             mode='full' if full else item.mode, remember=item.remember, policy=item.policy,
                             phase=self.phase(item), full=full, **self.stats.get(uid, Stats()).summary()))
        backends = self.hub.backends.values()
        return dict(revision=self.revision, items=rows,
                    workspaces=[option(b) for b in backends if b.workspace],
                    services=[option(b) for b in backends if ordinary(b)],
                    skills=[dict(id=k, title=k, running=True) for k in self.hub.library.settings.skills])

    def clear_review(self):
        if self.timer:
            self.timer.cancel()
        self.review = self.timer = None

    def changed(self):
        self.revision += 1
        self.clear_review()
        self.hub.update_tray()

    def drop(self, uid):
        route = self.active.pop(uid, None)
        if route:
            for link in route.links.values():
                link.active = False
                link.backend.workspace.prune()

    def disconnect(self):
        for uid in list(self.active):
            self.drop(uid)
        self.changed()

    def affected(self, sid):
        return [i for i in self.items.values() if sid in i.workspaces or sid in i.services]

    def offline(self, backend):
        sid = backend.sid
        for route in list(self.active.values()):
            if sid in route.links or sid in route.services:
                if route.item.primary(sid):
                    self.drop(route.item.id)
                else:
                    route.detach(sid)
                self.changed()

    def online(self, backend):
        for item in self.affected(backend.sid):
            route = self.active.get(item.id)
            if route and route.valid() and not item.primary(backend.sid):
                try:
                    route.attach(backend)
                except (OSError, UserError):
                    backend.log('固定地址未重新接入此资源，请检查目录或重新核对工具权限。')
                self.changed()

    def save_without(self, kind, sid):
        """Commit removal, library overrides and reduced grants in a single Store.save()."""
        updates = {}
        for uid, item in self.items.items():
            if sid not in getattr(item, kind):
                continue
            primary = kind == 'workspaces' and item.primary(sid)
            pins = dict(zip(item.resources(), item.bindings))
            item = replace(item, **{kind: tuple(s for s in getattr(item, kind) if s != sid)})
            remaining = item.resources()
            stamps = tuple(pins[k] for k in remaining) if pins else ()
            paused = (item.paused or primary or not stamps or uid in self.invalid
                      or (item.policy == 'auto' and not permitted(self.marker(uid))))
            updates[uid] = replace(item, bindings=stamps, scope=digest(stamps) if stamps else '',
                                   paused=paused, mode=item.mode if item.workspaces else 'ask',
                                   remember=item.remember and bool(item.workspaces))
        if updates:
            self.persist(updates, shrinking=True)
            self.hub.release_tunnel()
        else:
            self.hub.store.save()
            self.clear_review()

    def revoke(self, items):
        if not items:
            return
        for item in items:
            self.drop(item.id)
            self.invalid.add(item.id)
            retire_permit(self.marker(item.id))
        self.changed()
        self.hub.release_tunnel()

    def suspend(self, items):
        updates = {item.id: replace(item, paused=True) for item in items if not item.paused}
        if updates:
            self.revoke(list(updates.values()))
            self.persist(updates)

    def persist(self, updates, *, shrinking=False, enable=()):
        # Never undo an emergency revocation even on an unwritable configuration.
        store = self.hub.store
        old = dict(self.saved)
        enabled = {}
        staged = {}
        try:
            for uid, item in updates.items():
                if item is None:
                    del self.saved[uid]
                    continue
                cipher = item.seal()
                # Service startup is reviewed separately from permission to resume this address.
                if item.policy == 'auto' and not shrinking:
                    for sid in (*item.workspaces, *item.services):
                        if sid in enable:
                            b = self.hub.backends[sid]
                            enabled.setdefault(b, b.spec.enabled)
                            b.spec.enabled = True
                if item.policy == 'auto' and not item.paused:
                    marker = self.marker(uid)
                    previous = old.get(uid) if uid in old and permitted(marker) else None
                    write_permit(marker, cipher)
                    staged[uid] = previous
                self.saved[uid] = cipher
            store.save()
        except Exception:
            store.settings.addresses = old
            for b, was_enabled in enabled.items():
                b.spec.enabled = was_enabled
            for uid, previous in staged.items():
                try:
                    write_permit(self.marker(uid), previous)
                except OSError:
                    self.invalid.add(uid)
            raise
        for uid, item in updates.items():
            if uid not in staged:
                retire_permit(self.marker(uid))
            if shrinking and not item.paused and uid in self.active:
                # Removed backends are stopped and detached before this transaction.
                route = self.active[uid]
                route.item = item
                route.skills = {k: route.skills[k] for k in item.skills}
                route.rebuild()
            else:
                self.drop(uid)
            self.invalid.discard(uid)
            if item:
                self.items[uid] = item
            else:
                self.items.pop(uid)
                self.stats.pop(uid, None)
        self.changed()

    @staticmethod
    def check_folder(backend, full):
        ws = backend.workspace
        folder = ws.journal.spec
        with Tree(folder.path, folder.identity):
            pass
        if ws.journal.load_failed or ws.journal.recovery or (full and (ws.job or ws.pending)):
            raise UserError('请先处理工作区恢复、待审批或运行中的任务。')

    def verify(self, item, full, *, reviewing=False, previous=None):
        if self.hub.shutdown.is_set() or not self.hub.base or self.hub.base != item.base:
            raise UserError('请检测 Tailscale 域名后再连接。')
        approved, workspaces, services, skills = resources(self.hub, item, reviewing=reviewing, previous=previous)
        for sid, (backend, _) in list(workspaces.items()):
            try:
                self.check_folder(backend, full)
            except (OSError, UserError):
                if reviewing or item.primary(sid):
                    raise
                del workspaces[sid]
        return approved, workspaces, services, skills

    async def activate(self, item, review=None):
        full = bool(review and review.full)
        revision = self.revision

        def check():
            if review:
                review.validate(self.hub)
            if revision != self.revision or self.hub.shutdown.is_set() or self.hub.base != item.base:
                raise UserError(STALE)

        def publish():
            check()
            approved, ws, services, skills = self.verify(item, full)
            if review:
                reviewed = {b.sid for b, _, _, state in review.targets if state == 'running'}
                if (ws.keys() | services.keys()) != reviewed:
                    raise UserError(STALE)
            route = AddressRoute(self, approved, ws, services, skills, full=full)
            if review:
                self.persist({item.id: approved}, enable=review.enable)
            else:
                # Upgrade verified legacy manifests in memory, never rewrite on mere startup.
                self.items[item.id] = approved
            self.active[item.id] = route
            self.stats[item.id] = route.stats
            self.changed()
            self.hub.log('gateway', '固定地址已连接 · 完整访问' if full else '固定地址已连接')

        self.verify(item, full)
        if self.hub.tunnel:
            await self.hub.tunnel.ensure(check, publish)
        else:
            publish()

    async def restore(self, sid=None):
        generation = self.hub.fixed.generation
        async with self.lock:
            for item in list(self.items.values() if sid is None else self.affected(sid)):
                if self.hub.shutdown.is_set() or generation != self.hub.fixed.generation:
                    break
                if (item.paused or item.id in self.active or item.policy != 'auto' or item.id in self.invalid
                        or not permitted(self.marker(item.id)) or (item.workspaces and (
                            not self.hub.backends.get(item.workspaces[0])
                            or not self.hub.backends[item.workspaces[0]].spec.enabled))):
                    continue
                try:
                    await self.activate(item)
                except (OSError, UserError):
                    self.hub.log('gateway', '组合固定地址未恢复，请核对网络、资源和工具权限。')

    def prepare(self, op, old, fields):
        base = self.hub.base
        if not base:
            raise UserError('请先在连接总览检测 Tailscale 网络。')
        if op in ('create', 'edit'):
            item = Address.parse(fields, base=base, existing=old)
            self.unique(item)
            full = item.mode == 'full' and not item.paused
            if item.mode == 'full' and not item.remember:
                if item.paused:
                    raise UserError('此地址已暂停，请先启用再选择仅本次完整访问，或保存完整访问偏好。')
                item = replace(item, mode='ask')
        else:
            if old.base != base:
                raise UserError('域名已变化，请重置地址。')
            full = op == 'full'
            if full and (old.mode != 'full' or old.id not in self.active or self.active[old.id].full):
                raise UserError(STALE)
            item = replace(old, paused=False)
        item, workspaces, services, skills = self.verify(item, full, reviewing=True, previous=old)
        groups = [{'name': b.spec.title or sid, 'id': sid, 'tools': names, 'workspace': bool(b.workspace)}
                  for group in (workspaces, services) for sid, (b, names) in group.items()]
        ticket = secrets.token_urlsafe(24)
        self.clear_review()
        targets = tuple((b, b.run_epoch, b.tools_revision, b.state)
                        for b in (self.hub.backends[k] for k in (*item.workspaces, *item.services)))
        offline = [dict(name=b.spec.title or b.sid, workspace=bool(b.workspace), tools=b.spec.allowed_tools)
                   for b, _, _, state in targets if state != 'running']
        # Only newly auto-approved resources may opt into startup; existing choices survive later edits.
        previous = set(old.resources()) if old else set()
        enable = tuple(sid for kind, sid in item.resources()
                       if kind != 'skills' and item.policy == 'auto'
                       and (old is None or old.policy != 'auto' or (kind, sid) not in previous))
        self.review = Review(ticket, monotonic() + 90, item, full, targets, enable)
        self.timer = asyncio.get_running_loop().call_later(90, self.clear_review)
        return dict(ticket=ticket, name=item.name, slug=item.slug, groups=groups, skills=list(skills),
                    startup=[self.hub.backends[sid].spec.title or sid for sid in enable],
                    base=item.base, full=full, mode=item.mode, policy=item.policy, paused=item.paused, offline=offline)

    async def action(self, data):
        async with self.lock:
            fields = data.copy()
            op = fields.pop('action', None)
            rev = fields.pop('revision', None)
            uid = fields.pop('id', None)
            if type(rev) is not int or rev != self.revision or self.hub.shutdown.is_set():
                raise UserError(STALE)
            old = self.items.get(uid) if isinstance(uid, str) else None
            if op == 'confirm':
                review = self.review
                if not review or fields.get('ticket') != review.ticket:
                    raise UserError(STALE)
                self.clear_review()
                if (uid is not None or fields.keys() != {'ticket', 'acknowledge'}
                        or fields['acknowledge'] is not True):
                    raise UserError(STALE)
                review.validate(self.hub)
                item = review.item
                if item.paused:
                    self.verify(item, False)
                    self.persist({item.id: item}, enable=review.enable)
                else:
                    await self.activate(item, review)
                return {'id': item.id}
            if op == 'create' and uid is None:
                return self.prepare(op, None, fields)
            if not old or (fields and op != 'edit'):
                raise UserError(STALE)
            if op in ('edit', 'resume', 'full'):
                return self.prepare(op, old, fields)
            if op == 'copy':
                if self.hub.base and self.hub.base != old.base:
                    raise UserError('Tailscale 域名已变更，请重置地址。')
                return {'value': f'{old.base}/{old.slug}/{old.key}'}
            if op == 'pause':
                # Even a repeated stop supersedes another console's pending resume.
                if old.paused:
                    self.changed()
                else:
                    self.suspend([old])
            elif op == 'delete':
                self.persist({uid: None})
            elif op == 'reset':
                item = replace(old, key=secrets.token_urlsafe(32), base=self.hub.base or old.base, paused=True)
                self.persist({uid: item})
            else:
                raise UserError(STALE)
            self.hub.release_tunnel()
            return {}
