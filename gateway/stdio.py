"""Private stdio transport selection; the gateway stays the only authorization boundary."""

import asyncio
import os
import shutil
from contextlib import asynccontextmanager
from contextvars import Context
from pathlib import Path

from anyio import BrokenResourceError, CancelScope, ClosedResourceError, WouldBlock, create_memory_object_stream
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.shared.message import SessionMessage

from .config import ROOT, UserError

WORKER = ROOT / '.tmp' / 'go-dev' / ('deskpier-stdio.exe' if os.name == 'nt' else 'deskpier-stdio')
MUX = 'notifications/deskpier/mux-v1'


def _windows_launch(command, args, cwd):
    from mcp.os.win32.utilities import get_windows_executable_command

    name = Path(command).name.lower()
    kind = name[:-4] if name.endswith('.cmd') else name
    if kind not in ('npx', 'npm'):
        return get_windows_executable_command(command), args

    # Recognize only the standard Node layout by name and file presence. Never
    # read or execute the shim, and never fall back to a cwd/PATH node.exe.
    error = 'Go 模式无法安全启动 npm/npx，请检查 Node.js 安装或改用原启动方式。'
    # shutil.which on Windows can implicitly prepend the process cwd. Only
    # search absolute PATH entries unless the configuration names a directory.
    if os.path.dirname(command):
        folders = [(cwd / command).parent]
    else:
        folders = [Path(p.strip('"')) for p in os.get_exec_path()]
    names = (name,) if name.endswith('.cmd') else (name + '.cmd', name)
    home = next((p for p in folders if p.is_absolute() and any((p / n).is_file() for n in names)), None)
    if home is None:
        raise UserError(error)
    node = home / 'node.exe'
    cli = home / 'node_modules' / 'npm' / 'bin' / (kind + '-cli.js')
    if not node.is_file() or not cli.is_file():
        raise UserError(error)
    return str(node), [str(cli), *args]


def launch_message(params):
    # Match the SDK's executable lookup and environment, without exposing the
    # service's secrets in the worker's command line or ambient environment.
    command, args = params.command, params.args
    cwd = Path(params.cwd or ROOT).absolute()
    if os.name == 'nt':
        command, args = _windows_launch(command, args, cwd)
    elif not os.path.dirname(command):
        command = shutil.which(command) or command
    if not os.path.isabs(command):
        if not os.path.dirname(command):
            raise UserError('找不到 MCP 启动程序，请检查配置。')
        command = str(cwd / command)
    if os.name == 'nt' and Path(command).suffix.lower() in ('.cmd', '.bat', '.ps1'):
        # Never concatenate untrusted arguments into a shell command line.
        raise UserError('Go 模式不直接运行脚本启动器，请指定可执行程序（如 node.exe）或用原方式启动网关。')
    env = get_default_environment()
    for name, value in (params.env or {}).items():
        env[name.upper() if os.name == 'nt' else name] = value
    frame = types.JSONRPCNotification(
        jsonrpc='2.0', method='notifications/deskpier/launch-v1',
        params={'command': command, 'args': args, 'env': env, 'cwd': str(cwd)},
    )
    # Reject before entering the shared transport: an oversized physical
    # line would otherwise tear down the pipe for every healthy peer.
    if len(frame.model_dump_json().encode()) >= 1 << 20:
        raise UserError('MCP 启动参数和环境过大，请缩短后重试。')
    return SessionMessage(types.JSONRPCMessage(frame))


class _Channel:
    """One SDK writer and a bounded, nonblocking reply mailbox per service run."""

    def __init__(self, worker, number):
        self.worker, self.number = worker, number
        self.inbox, self.reader = create_memory_object_stream(16)
        self.closed = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        # The outer context owns shutdown, including on cancelled initialization.
        self.reader.close()

    async def send(self, message):
        await self.write('message', message)

    async def write(self, op, message=None):
        if self.closed.is_set() or self.worker.pipe is None:
            raise ConnectionError
        params = {'channel': self.number, 'op': op}
        if message is not None:
            params['data'] = message.message.model_dump(mode='json', by_alias=True, exclude_none=True)
        outer = types.JSONRPCNotification(jsonrpc='2.0', method=MUX, params=params)
        if op == 'message' and len(outer.model_dump_json().encode()) >= 4 << 20:
            raise ValueError('MCP 消息过大。')
        await self.worker.pipe.send(SessionMessage(types.JSONRPCMessage(outer)))

    def finish(self):
        self.inbox.close()
        self.closed.set()


class _Worker:
    """One inherited pipe. Never reconnect or replay a channel on another worker."""

    def __init__(self):
        self.channels = {}
        self.pipe = None
        self.ready = asyncio.Event()
        # Do not keep the first caller's credentials or cancellation scopes alive.
        self.task = asyncio.create_task(self.run(), name='deskpier-stdio', context=Context())

    def receive(self, message):
        raw = message.message.root
        if not isinstance(raw, types.JSONRPCNotification) or raw.method != MUX:
            raise ConnectionError
        params = raw.params or {}
        number = params.get('channel')
        if type(number) is not int:
            raise ConnectionError
        channel = self.channels.get(number)
        if not channel:
            return
        if params.get('op') == 'closed':
            self.channels.pop(number).finish()
        elif params.get('op') == 'message':
            try:
                inner = types.JSONRPCMessage.model_validate(params.get('data'))
                channel.inbox.send_nowait(SessionMessage(inner))
            except (ValueError, BrokenResourceError, ClosedResourceError, WouldBlock):
                # The session owner will request a stop; keep reading other replies.
                channel.inbox.close()
        else:
            raise ConnectionError

    def retire(self):
        self.pipe = None
        self.ready.set()
        for channel in self.channels.values():
            channel.finish()
        self.channels.clear()

    async def run(self):
        params = StdioServerParameters(command=str(WORKER), cwd=ROOT)
        try:
            with open(os.devnull, 'w') as sink:  # noqa: ASYNC230
                async with stdio_client(params, errlog=sink) as (reader, self.pipe):
                    self.ready.set()
                    try:
                        async for message in reader:
                            self.receive(message)
                            del message
                            if not self.channels:
                                break
                    finally:
                        self.retire()
        except Exception:  # noqa: BLE001 - pipe errors may contain private launch data
            pass
        finally:
            self.retire()


class GoCore:
    """Per-Hub lazy worker. Serialize opening frames, never tool calls or discovery."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.worker = None
        self.sequence = 0

    @asynccontextmanager
    async def connect(self, launch):
        channel = None
        try:
            async with self.lock:
                worker = self.worker
                if worker is None or worker.pipe is None:
                    if worker is not None:
                        await asyncio.wait([worker.task])
                    self.worker = worker = _Worker()
                self.sequence += 1
                channel = worker.channels[self.sequence] = _Channel(worker, self.sequence)
                await worker.ready.wait()
                await channel.write('open', launch)
                del launch
            yield channel.reader, channel
        finally:
            if channel is not None:
                channel.reader.close()
                if not channel.closed.is_set():
                    try:
                        async with asyncio.timeout(3):
                            await worker.ready.wait()
                            if not channel.closed.is_set():
                                await channel.write('close')
                            await channel.closed.wait()
                    except (TimeoutError, ConnectionError, BrokenResourceError, ClosedResourceError):
                        # An unresponsive control pipe cannot guarantee that a child stopped.
                        worker.retire()
                        worker.task.cancel()
                if not worker.channels:
                    await asyncio.wait([worker.task])


class StdioSession(ClientSession):
    """Wake the owner on SDK stream EOF, without waiting for the next idle ping."""

    def __init__(self, streams, engine, stop):
        super().__init__(*streams)
        self.engine, self.stop = engine, stop
        self.disconnected = False
        self._waiters = set()

    async def send_request(self, *args, **kwargs):
        # An explicit stop cancels the SDK reader before its notification can
        # reach a caller in a different HTTP task. Do not keep the serial lock
        # until the full tool timeout, or block calls to a replacement process.
        if self.stop.is_set():
            raise ConnectionError
        with CancelScope() as scope:
            self._waiters.add(scope)
            try:
                return await super().send_request(*args, **kwargs)
            finally:
                self._waiters.discard(scope)
        raise ConnectionError

    def interrupt(self):
        # Calls live in separate HTTP tasks. Unblock them while the SDK can
        # still send the error; do not let a replacement inherit their work.
        if not self.stop.is_set():
            self.disconnected = True
        self.stop.set()
        for scope in self._waiters:
            scope.cancel()

    async def _receive_loop(self):
        try:
            await super()._receive_loop()
        finally:
            self.interrupt()


@asynccontextmanager
async def open_stdio(params, stop, core):
    engine = os.environ.get('DESKPIER_MCP_ENGINE', 'python')
    if engine not in ('go', 'python'):
        raise UserError('MCP 引擎设置无效，请选择 go 或 python。')
    if engine == 'go':
        if not WORKER.is_file():
            raise UserError('未找到 Go 核心，请先按开发说明编译或改用原启动方式。')
        async with core.connect(launch_message(params)) as streams, StdioSession(streams, engine, stop) as session:
            await session.initialize()
            yield session
        return
    with open(os.devnull, 'w') as sink:  # noqa: ASYNC230 - platform null device
        async with stdio_client(params, errlog=sink) as streams:
            async with StdioSession(streams, engine, stop) as session:
                await session.initialize()
                yield session
