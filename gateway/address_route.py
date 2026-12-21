"""Independent grants per address; only the primary workspace gates the route."""
import asyncio
from collections import Counter
from dataclasses import dataclass, field, replace
from time import monotonic, time

from mcp import types
from mcp.server.lowlevel import Server

from .config import UserError, digest
from .course_link import AddressLink
from .fixed import identity
from .library import alias, ordinary
from .skills import RUN, SKILL_READ_TOOLS, skill_call, skill_tools
from .workspace import TOOLS, connection_tool, permissions, result


@dataclass
class Stats:
    count: int = 0
    success: int = 0
    elapsed: int = 0
    last: int | None = None
    hits: Counter = field(default_factory=Counter)

    def summary(self):
        return dict(count=self.count, success=self.success, elapsed=self.elapsed, last=self.last,
                    top=[f'{name} · {count}' for name, count in self.hits.most_common(5)])


def workspace_tools(backend):
    # New addresses use ordinary, auditable writes. Never include inherited extensions,
    # the diagnostic vision endpoint or the legacy unrestricted test runner.
    return permissions(set(backend.spec.allowed_tools) - {'request_tests', 'vision_probe'})


def descriptor(backend, names):
    return [identity(backend), {n: backend.tools[n].model_dump(mode='json') for n in names}]


def resources(hub, item, *, reviewing=False, previous=None):
    """Pin approved providers independently. Only a local review can approve new manifests."""
    if not item.resources():
        raise UserError('请先编辑固定地址，至少添加一项资源。')
    previous = previous if reviewing else item
    pins = dict(zip(previous.resources(), previous.bindings)) if previous else {}
    workspaces, services, skills = {}, {}, {}
    stamps, legacy = [], []
    for kind, sid in item.resources():
        expected = pins.get((kind, sid))
        if kind == 'skills':
            skill = hub.library.settings.skills.get(sid)
            stamp = digest([sid, skill])
            if not skill or (not reviewing and expected and stamp != expected):
                raise UserError('关联 Skill 已变化，请编辑固定地址。')
            stamps.append(stamp)
            skills[sid] = skill
            continue
        folder = kind == 'workspaces'
        backend = hub.backends.get(sid)
        if not backend or not (backend.workspace if folder else ordinary(backend)):
            raise UserError('关联服务已移除，请编辑固定地址。')
        if backend.state != 'running':
            if item.primary(sid):
                raise UserError('请先启动主要工作区，或编辑地址并将其他工作区设为主要。')
            if not expected:
                raise UserError('首次绑定时请先启动所选工作区和 MCP 服务。')
            stamps.append(expected)
            continue
        names = workspace_tools(backend) if folder else backend.allowed()
        manifest = descriptor(backend, names)
        stamp = digest(manifest)
        if not reviewing and expected and stamp != expected:
            if item.primary(sid):
                raise UserError('主要工作区权限已变化，请重新确认。')
            # A changed optional provider stays isolated until explicitly reviewed.
            stamps.append(expected)
            continue
        if not names:
            raise UserError('请先为选中的工作区或 MCP 服务启用工具。')
        (workspaces if folder else services)[sid] = (backend, names)
        legacy.append(manifest)
        stamps.append(stamp)
    stamps = tuple(stamps)
    if not reviewing:
        expected_scope = digest(stamps) if item.bindings else digest([*legacy, skills])
        if item.scope != expected_scope:
            raise UserError('关联资源已变化，请重新确认固定地址。')
    return replace(item, bindings=stamps, scope=digest(stamps)), workspaces, services, skills


class AddressRoute:
    def __init__(self, registry, item, ws, services, skills, *, full=False):
        self.registry, self.item, self.full = registry, item, full
        self.stats = registry.stats.get(item.id) or Stats()
        self.skills = skills
        self.links = {sid: AddressLink(self, b, names) for sid, (b, names) in ws.items()}
        self.services = services
        self.rebuild()

    def detach(self, sid):
        link = self.links.pop(sid, None)
        if link:
            link.active = False
            link.backend.workspace.prune()
        self.services.pop(sid, None)
        self.rebuild()

    def attach(self, backend):
        sid = backend.sid
        if self.item.primary(sid) or sid in self.links or sid in self.services:
            return
        kind = 'workspaces' if backend.workspace else 'services'
        stamp = dict(zip(self.item.resources(), self.item.bindings)).get((kind, sid))
        names = workspace_tools(backend) if backend.workspace else backend.allowed()
        if not names or stamp != digest(descriptor(backend, names)):
            raise UserError('关联工具已变化，请编辑并重新确认固定地址。')
        if backend.workspace:
            self.registry.check_folder(backend, self.full)
            self.links[sid] = AddressLink(self, backend, names)
        else:
            self.services[sid] = (backend, names)
        try:
            self.rebuild()
        except UserError:
            self.detach(sid)
            raise

    def rebuild(self):
        # Preserve the grant, checkpoints and pending approvals of all unaffected folders.
        item = self.item
        self.links = {sid: self.links[sid] for sid in item.workspaces if sid in self.links}
        services = {sid: self.services[sid] for sid in item.services if sid in self.services}
        self.upstream = {}
        self.tools = {}
        if self.links:
            self.tools['list_workspaces'] = types.Tool(
                name='list_workspaces', description='列出本地址可用工作区、主要工作区和各自的工具。指定 workspace 可跨项目，不改变别的调用。',
                inputSchema={'type': 'object', 'properties': {}, 'additionalProperties': False})
            for name, definition in TOOLS.items():
                allowed = [sid for sid, link in self.links.items() if name in link.tools]
                if not allowed:
                    continue
                tool = connection_tool(definition, True).model_copy(deep=True)
                schema = tool.inputSchema
                schema['properties']['workspace'] = {'type': 'string', 'enum': allowed,
                    'description': '工作区 ID。默认主要工作区；续查申请须使用原工作区。'}
                if item.workspaces[0] not in allowed:
                    schema['required'] = [*schema.get('required', []), 'workspace']
                self.tools[name] = tool
        for sid, (b, names) in services.items():
            for name in names:
                key = alias(b.public_id, name)
                if key in self.tools:
                    raise UserError('存在重复的扩展工具名。')
                original = b.tools[name]
                self.tools[key] = original.model_copy(update={'name': key,
                    'description': f'[{b.public_id}] {original.description or ""}'})
                self.upstream[key] = (b, name)
        executable = [sid for sid, link in self.links.items() if 'request_shell' in link.tools]
        for tool in skill_tools(self.skills, shell=bool(executable)):
            if tool.name == RUN:
                schema = tool.inputSchema
                schema['properties']['workspace'] = {'type': 'string', 'enum': executable}
                if item.workspaces[0] not in executable:
                    schema['required'].append('workspace')
            self.tools[tool.name] = tool

    def valid(self):
        hub = self.registry.hub
        if (self.registry.active.get(self.item.id) is not self or self.item.base != hub.base
                or hub.shutdown.is_set()):
            return False
        if not self.item.workspaces:
            return True
        primary = self.links.get(self.item.workspaces[0])
        return bool(primary and primary.live())

    async def list_tools(self):
        return list(self.tools.values()) if self.valid() else []

    async def dispatch(self, name, args):
        from .runtime import caller
        if name == 'list_workspaces':
            if args:
                raise UserError('列出工作区不接受参数。')
            return result({'primary': self.item.workspaces[0], 'workspaces': [
                {'id': sid, 'title': link.backend.spec.title or sid, 'tools': list(link.tools)}
                for sid, link in self.links.items()]})
        if name in self.upstream:
            b, original = self.upstream[name]
            epoch = b.run_epoch

            def authorized():
                return (self.valid() and self.upstream.get(name) == (b, original)
                        and b.run_epoch == epoch and b.state == 'running'
                        and self.registry.hub.backends.get(b.sid) is b and original in b.allowed())

            async with b.serial:
                if not authorized():
                    raise UserError('MCP 服务授权已撤销。')
                return await b.forward_tool(original, args, True, self, guard=authorized)
        if name in SKILL_READ_TOOLS:
            # Unpacking a library can involve many DPAPI calls. Recheck the exact
            # snapshot after yielding: removing a Skill can keep the route alive.
            selected = self.skills
            response = await asyncio.to_thread(skill_call, selected, name, args)
            if selected is not self.skills or not self.valid():
                raise UserError('Skill 授权已变化，请重新调用。')
            return response
        args = dict(args)
        sid = args.pop('workspace', self.item.workspaces[0] if self.item.workspaces else None)
        link = self.links.get(sid) if isinstance(sid, str) else None
        if link is None or ('request_shell' if name == RUN else name) not in link.tools:
            raise UserError('该工作区未授权此工具。请用 list_workspaces 查看可用范围。')
        guard = caller.set((True, link))
        try:
            return await link.backend.call(name, args)
        finally:
            caller.reset(guard)

    async def call(self, name, arguments):
        from .runtime import failure
        if not self.valid() or name not in self.tools or not isinstance(arguments, dict):
            return failure('固定地址或工具不可用。')
        start = monotonic()
        self.stats.count += 1
        self.stats.hits[name] += 1
        self.stats.last = int(time())
        try:
            response = await self.dispatch(name, arguments)
            if not self.valid():
                return failure('固定地址授权已撤销。')
            self.stats.success += int(not response.isError)
            return response
        except UserError as exc:
            return failure(str(exc))
        except Exception:
            return failure('调用中断，请检查工作区和服务状态。')
        finally:
            self.stats.elapsed += round((monotonic() - start) * 1000)

    async def handle_request(self, scope, receive, send):
        # Stateless SDK managers have a single run() lifetime. A request owns its manager,
        # so revocation never leaves a background SDK task or stale tool cache behind.
        from .runtime import SERVER_VERSION, _HTTPManager
        server = Server(self.item.slug, version=SERVER_VERSION)
        server.list_tools()(self.list_tools)
        server.call_tool(validate_input=False)(self.call)
        manager = _HTTPManager(server)
        async with manager.run():
            await manager.handle_request(scope, receive, send)
