"""Safe Windows npm/npx launch resolution and real Go worker coverage."""
import asyncio
import os
import shutil
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from mcp import StdioServerParameters

from gateway.config import Service, Store, UserError
from gateway.runtime import Hub, caller
from gateway.stdio import launch_message

NODE = shutil.which('node.exe') if os.name == 'nt' else None
NODE_ERROR = 'Go 模式无法安全启动 npm/npx，请检查 Node.js 安装或改用原启动方式。'
CLI = r'''
const fs = require('fs');
const readline = require('readline');
function mark(kind) { fs.appendFileSync('events', kind + '\n'); }
fs.writeFileSync('child.pid', String(process.pid));
mark('started');
readline.createInterface({input: process.stdin}).on('line', line => {
  const msg = JSON.parse(line);
  if (msg.id === undefined) return;
  const params = msg.params || {};
  let result = {};
  if (msg.method === 'initialize') {
    result = {protocolVersion: params.protocolVersion, capabilities: {tools: {}},
      serverInfo: {name: 'synthetic-node', version: '1'}};
  } else if (msg.method === 'tools/list') {
    result = {tools: [{name: 'echo', inputSchema: {type: 'object'}, description: 'synthetic'}]};
  } else if (msg.method === 'tools/call') {
    mark('echo');
    const args = params.arguments || {};
    if (args.mode === 'crash') process.exit(7);
    result = {content: [{type: 'text', text: 'node 答复'}], structuredContent: {
      arguments: args, argv: process.argv.slice(2),
      configured: process.env.EXPLICIT === '测试 & 1',
      isolated: !process.env.PRIVATE_PARENT && !process.env.DESKPIER_MCP_ENGINE
    }};
  }
  process.stdout.write(JSON.stringify({jsonrpc: '2.0', id: msg.id, result}) + '\n');
});
'''


def layout(root, kind, node=True, cli=True, launcher=True):
    home = root / ('Node ' + kind + ' 中文 & 路径')
    binary = home / 'node_modules' / 'npm' / 'bin'
    binary.mkdir(parents=True)
    if node:
        (home / 'node.exe').write_bytes(b'parser-only node placeholder')
    if cli:
        (binary / (kind + '-cli.js')).write_text(CLI, encoding='utf-8')
    if launcher:
        (home / (kind + '.cmd')).write_text('@echo off\r\necho bad > fake-shim-executed\r\n', 'ascii')
    return home


def real_node(home):
    target = home / 'node.exe'
    target.unlink()
    try:
        os.link(NODE, target)
    except OSError:
        shutil.copy2(NODE, target)


@unittest.skipUnless(os.name == 'nt', 'Windows Node launch resolution')
class NodeLaunchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='Node parse 中文 & ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cwd = self.root / 'work 空格'
        self.cwd.mkdir()

    def resolve(self, command, home, args):
        params = StdioServerParameters(command=command, args=args, cwd=str(self.cwd),
                                       env={'EXPLICIT': '测试 & 1', 'lower': ' kept '})
        with patch.dict(os.environ, {'PATH': str(home), 'PATHEXT': '.COM;.EXE;.BAT;.CMD;.PS1'}):
            message = launch_message(params)
        return message.message.root.params

    def test_npx_npm_names_case_and_absolute_paths_use_fixed_layout(self):
        args = ['包 名 & 1', '', 'a"b', '--flag=值']
        for kind in ('npx', 'npm'):
            home = layout(self.root, kind)
            commands = [kind, kind.upper(), kind + '.cmd', kind.upper() + '.CMD',
                        str(home / kind), str(home / (kind.upper() + '.CMD'))]
            for command in commands:
                with self.subTest(command=command):
                    original = list(args)
                    frame = self.resolve(command, home, args)
                    self.assertEqual(args, original)
                    self.assertEqual(Path(frame['command']), home / 'node.exe')
                    self.assertEqual(frame['args'], [str(home / 'node_modules' / 'npm' / 'bin' / (kind + '-cli.js')), *args])
                    self.assertEqual(frame['cwd'], str(self.cwd))
                    self.assertEqual(frame['env']['EXPLICIT'], '测试 & 1')
                    self.assertEqual(frame['env']['LOWER'], ' kept ')
                    self.assertFalse((self.cwd / 'fake-shim-executed').exists())

    def test_bare_names_ignore_current_directory_and_relative_path_entries(self):
        good = layout(self.root / 'trusted', 'npx')
        decoy = layout(self.root / 'decoy', 'npx')
        with chdir(decoy):
            for command in ('npx', 'npx.cmd'):
                frame = self.resolve(command, f'.;{good}', [])
                self.assertEqual(Path(frame['command']), good / 'node.exe')
                with self.assertRaises(UserError):
                    self.resolve(command, '.', [])

    def test_missing_components_have_one_sanitized_error_without_cwd_fallback(self):
        for missing in ('launcher', 'node', 'cli'):
            home = layout(self.root / missing, 'npx')
            (self.cwd / 'node.exe').write_bytes(b'wrong node')
            if missing == 'launcher':
                (home / 'npx.cmd').unlink()
            else:
                target = home / 'node.exe' if missing == 'node' else home / 'node_modules' / 'npm' / 'bin' / 'npx-cli.js'
                target.unlink()
            with self.subTest(missing=missing), patch.dict(os.environ, {'PATH': str(home)}):
                with self.assertRaises(UserError) as caught:
                    launch_message(StdioServerParameters(command='npx', args=[], cwd=str(self.cwd)))
                self.assertEqual(str(caught.exception), NODE_ERROR)
                self.assertNotIn(str(home), str(caught.exception))
                self.assertNotIn(str(self.cwd), str(caught.exception))

    def test_explicit_exe_and_other_script_rejections_are_unchanged(self):
        exe = self.root / 'probe.EXE'
        exe.write_bytes(b'not executed')
        frame = self.resolve(str(exe), self.root, ['x'])
        self.assertEqual(frame['command'], str(exe))
        self.assertEqual(frame['args'], ['x'])
        for name in ('other.cmd', 'npx.bat', 'npm.ps1'):
            script = self.root / name
            script.write_text('not executed', 'ascii')
            with self.subTest(name=name), self.assertRaisesRegex(UserError, 'node.exe'):
                self.resolve(str(script), self.root, [])


@unittest.skipUnless(os.name == 'nt' and NODE and os.getenv('DESKPIER_MCP_ENGINE') == 'go',
                     'Windows Go worker and real node.exe')
class NodeWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(prefix='Node worker 中文 & ')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.homes, self.cwd = {}, {}
        for key, kind in (('a', 'npx'), ('b', 'npm')):
            self.homes[key] = layout(self.root / key, kind)
            real_node(self.homes[key])
            self.cwd[key] = self.root / key / 'cwd 空格'
            self.cwd[key].mkdir()
        store = Store(self.root / 'servers.json', self.root / 'missing.toml')
        store.settings.servers = {
            'a': Service(command='npx', cwd=str(self.cwd['a']),
                args=['包 名 & 1', '', 'a"b', '--flag=值'], env={'EXPLICIT': '测试 & 1'},
                allowed_tools=['echo'], adapter='standard'),
            'b': Service(command=str(self.homes['b'] / 'NPM.CMD'), cwd=str(self.cwd['b']),
                args=['b 空格 &', 'x"y'], env={'EXPLICIT': '测试 & 1'},
                allowed_tools=['echo'], adapter='standard'),
        }
        self.hub = Hub(store, 'https://example.invalid')
        self.backends = {key: self.hub.backends[key] for key in ('a', 'b')}
        self.addAsyncCleanup(self.hub.close)

    def events(self, key):
        path = self.cwd[key] / 'events'
        return path.read_text('utf-8').splitlines() if path.exists() else []

    async def call(self, key, arguments):
        backend = self.backends[key]
        caller.set((False, backend.local_token))
        return await asyncio.wait_for(backend.call('echo', arguments), 6)

    def assert_result(self, result, key, arguments):
        self.assertFalse(result.isError, result)
        self.assertEqual(result.content[0].text, 'node 答复')
        expected_args = self.backends[key].spec.args
        self.assertEqual(result.structuredContent, {
            'arguments': arguments, 'argv': expected_args, 'configured': True, 'isolated': True,
        })

    async def test_real_node_hello_echo_crash_and_peer_isolation(self):
        environment = {
            'DESKPIER_MCP_ENGINE': 'go', 'PATH': str(self.homes['a']),
            'PATHEXT': '.COM;.EXE;.BAT;.CMD;.PS1', 'PRIVATE_PARENT': 'not-for-child',
        }
        with patch.dict(os.environ, environment):
            await asyncio.wait_for(asyncio.gather(*(b.start() for b in self.backends.values())), 15)
            for key in ('a', 'b'):
                self.assertEqual(self.backends[key].state, 'running')
                self.assertEqual(list(self.backends[key].tools), ['echo'])
            first = {'text': '第一行\n🛠', 'request': 'a-first'}
            self.assert_result(await self.call('a', first), 'a', first)
            peer = int((self.cwd['b'] / 'child.pid').read_text('ascii'))
            crashed = await self.call('a', {'mode': 'crash', 'request': 'do-not-replay'})
            self.assertTrue(crashed.isError)
            await asyncio.wait_for(asyncio.shield(self.backends['a'].task), 6)
            self.assertEqual(self.backends['a'].state, 'error')
            self.assertEqual(self.backends['b'].state, 'running')
            self.assertEqual(self.events('a').count('echo'), 2)
            self.assertEqual(self.events('b').count('echo'), 0)
            second = {'request': 'b-after-peer-crash'}
            self.assert_result(await self.call('b', second), 'b', second)
            self.assertEqual(int((self.cwd['b'] / 'child.pid').read_text('ascii')), peer)
            await asyncio.wait_for(self.backends['a'].action('restart', {}), 10)
            self.assertEqual(self.events('a').count('started'), 2)
            self.assertEqual(self.events('a').count('echo'), 2)
            third = {'request': 'a-explicit-after-restart'}
            self.assert_result(await self.call('a', third), 'a', third)
            self.assertEqual(self.events('a').count('echo'), 3)
            self.assertEqual(self.events('b').count('started'), 1)
            self.assertEqual(self.events('b').count('echo'), 1)
        for key in ('a', 'b'):
            self.assertFalse((self.cwd[key] / 'fake-shim-executed').exists())
            self.assertFalse((self.homes[key] / 'fake-shim-executed').exists())


if __name__ == '__main__':
    unittest.main()
