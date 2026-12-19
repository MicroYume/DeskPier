"""Test a freshly extracted Windows ZIP using only its own interpreter on random loopback ports."""

import argparse
import hashlib
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path

from build_portable import PRODUCT_NAME

# Pass this over stdin. The child must not import any code or dependencies from the build machine.
CHECK = r"""
import asyncio, json, sys, tempfile
from pathlib import Path
import httpx, pywintypes, win32api, win32con, win32job, win32crypt, win32gui
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from gateway.config import ROOT, Store
from gateway.runtime import Hub, SERVER_VERSION
from gateway.server import bind, serve, protect
from gateway import control

assert ROOT == Path.cwd() and sys.flags.isolated
assert all(Path(p).resolve().is_relative_to(ROOT) for p in sys.path), sys.path
assert Path(sys.executable) == ROOT / 'runtime' / 'python.exe'
assert Path(pywintypes.__file__).resolve().is_relative_to(ROOT)
print('Embedded Python', sys.version.split()[0], 'gateway', SERVER_VERSION, flush=True)

async def check(first):
    store = Store()
    hub = Hub(store)
    sockets = [bind(0) for _ in range(3)]
    local, panel, edge = [s.getsockname()[1] for s in sockets]
    assert {local,panel,edge}.isdisjoint({18766,18767,18768})
    ready = asyncio.Event()
    task = asyncio.create_task(serve(hub,sockets,ready.set))
    try:
        await asyncio.wait_for(ready.wait(),10)
        control.KEY.parent.mkdir(exist_ok=True)
        control.KEY.write_bytes(protect(hub.admin_token))
        assert control.secret() == hub.admin_token
        auth = {'Authorization':'Bearer ' + control.secret()}
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{panel}',headers=auth, trust_env=False, timeout=40) as ui:
            async def api(op, sid='my-demo', **data):
                r = await ui.post('/api/'+op,json={'id':sid,**data})
                assert r.status_code == 200, (op, r.status_code, r.text[:200])
                return r.json()
            state = await api('state')
            assert state['version'] == SERVER_VERSION and state['overview'] is True
            for path in ('/', '/app.js', '/style.css', '/overview.js'):
                assert (await ui.get(path)).is_success
            async with asyncio.timeout(40):
                while hub.backends['demo'].state != 'running':
                    assert not hub.backends['demo'].error,hub.backends['demo'].error
                    await asyncio.sleep(0.1)
            assert (await api('probe','demo'))['count'] == 2
            assert not any(b.grant for b in hub.backends.values())
            if first:
                assert list(hub.backends) == ['demo']
                raw = json.dumps({'mcpServers':{'my-demo':{'command':'{python}', 'args':['-m','gateway.demo'], 'env':{'DEMO_KEY':'PRIVATE_SENTINEL'}}}})
                preview = await api('preview-json',text=raw)
                assert not preview['items'][0]['reason']
                await api('import-json',key='my-demo',text=raw)
                assert 'PRIVATE_SENTINEL' not in str(await api('state')) + str(preview) + store.path.read_text('utf-8')
                assert 'sealed' in json.loads(store.path.read_text('utf-8'))['servers']['my-demo']
            assert hub.backends['my-demo'].state == 'stopped'
            await api('start')
            assert (await api('probe'))['count'] == (0 if first else 1)
            if first:
                await api('tools',allowed=['echo'])
            token = (await api('key'))['value']
            async with (
                httpx.AsyncClient(headers={'Authorization':'Bearer '+token},trust_env=False) as http,
                streamable_http_client(f'http://127.0.0.1:{local}/mcp/my-demo',http_client=http) as streams,
                ClientSession(*streams[:2]) as mcp,
            ):
                await mcp.initialize()
                assert [t.name for t in (await mcp.list_tools()).tools] == ['echo']
                result = await mcp.call_tool('echo',{'text':'中文 smoke test'})
                assert result.structuredContent == {'text':'中文 smoke test'},result
                if not first:
                    await api('tools',allowed=[])
                    assert not (await mcp.list_tools()).tools
                    assert (await mcp.call_tool('echo',{'text':'blocked'})).isError
            if first:
                with tempfile.TemporaryDirectory(prefix='便携工作区 ') as tmp:
                    root = Path(tmp)
                    (root/'tests').mkdir()
                    (root/'tests/test_smoke.py').write_text("import unittest, pathlib\nclass A(unittest.TestCase):\n def test_run(self): pathlib.Path('ran').touch()\n")
                    sid = (await api('add-folder', path=tmp))['id']
                    assert (await api('probe',sid))['count'] == 4
                    await api('tools',sid,allowed=['write_text','request_tests','read_text','request_test_job',
                                                   'find_files','read_log','task_checkpoint','request_tool_check'])
                    key = (await api('key',sid))['value']
                    async with (
                        httpx.AsyncClient(headers={'Authorization':'Bearer '+key},trust_env=False) as http,
                        streamable_http_client(f'http://127.0.0.1:{local}/mcp/{sid}',http_client=http) as streams,
                        ClientSession(*streams[:2]) as client,
                    ):
                        await client.initialize()
                        async def approve(name, args):
                            result = await client.call_tool(name,args)
                            assert not result.isError,result
                            request = json.loads(result.content[0].text)['request_id']
                            pending = await api('review',sid,request_id=request)
                            assert pending['diff']
                            return await api('approve',sid,request_id=request,confirm=pending['confirm'])
                        await approve('write_text',{'path':'便携.txt','text':'修改完成'})
                        assert (root/'便携.txt').read_text('utf8')=='修改完成'
                        assert (await approve('request_tests',{}))['exit_code']==0
                        assert (root/'ran').exists()
                        (root/'app.log').write_bytes(b'line\n' * 150000 + b'ERROR demo\n')
                        async def call(name, **args):
                            value = await client.call_tool(name,args)
                            assert not value.isError, value
                            return json.loads(value.content[0].text)
                        log = (await call('find_files',kind='log'))['items'][0]['path']
                        assert log == 'app.log'
                        assert (await call('read_log',path=log,lines=1))['lines'] == ['ERROR demo']
                        assert (await call('task_checkpoint',note='demo',expected_revision=0))['revision'] == 1
                        assert (await call('task_checkpoint'))['note'] == 'demo'
                        from unittest.mock import patch
                        with patch.dict('os.environ', {'PATH': ''}):
                            check = await approve('request_tool_check',{})
                        assert len(check['tools']) == 6 and not any(check['tools'].values())
                        (root/'demo_component.py').write_text('TIMEOUT = 30\n','utf8')
                        (root/'tests/test_component.py').write_text(
                            'import unittest, demo_component\nclass Check(unittest.TestCase):\n'
                            ' def test_import(self): self.assertEqual(demo_component.TIMEOUT, 30)\n','utf8')
                        request = (await call('request_test_job'))['request_id']
                        confirm = (await api('review',sid,request_id=request))['confirm']
                        assert (await api('approve',sid,request_id=request,confirm=confirm))['status']=='running'
                        for _ in range(100):
                            outcome = await call('request_status',request_id=request)
                            if outcome['status'] != 'running': break
                            await asyncio.sleep(.05)
                        assert outcome == {'status':'completed','exit_code':0}, outcome
                        print('OK embedded diagnostics, checkpoint, fixed PowerShell and background job',flush=True)
                    await api('restart',sid)
                    workspace = hub.backends[sid].workspace
                    entry = workspace.info()['history'][0]['id']
                    preview = await api('history-preview',sid,request_id=entry)
                    await api('undo',sid,request_id=entry,confirm=preview['confirm'])
                    assert not (root/'便携.txt').exists()
                    await api('stop',sid)
                    await api('remove',sid)
                    assert not workspace.journal.path.exists()
                    print('OK embedded workspace, approval, tests and restore',flush=True)
            if not first:
                await api('stop')
                await api('remove')
                assert list(Store().settings.servers) == ['demo']
            await api('shutdown')
    finally:
        hub.shutdown.set()
        await asyncio.wait_for(task,25)
        control.KEY.unlink(missing_ok=True)

asyncio.run(check(sys.argv[1]=='first'))
print('OK',sys.argv[1])
"""


def verify(package):
    if os.name != "nt":
        raise OSError("The Windows ZIP must run on Windows")
    checksum = package.with_suffix(".zip.sha256").read_text("ascii").split()[0]
    if hashlib.sha256(package.read_bytes()).hexdigest() != checksum:
        raise ValueError("ZIP checksum mismatch")
    work = Path(__file__).resolve().parents[1] / ".tmp"
    work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="便携 网关 ", dir=work) as temp:
        with zipfile.ZipFile(package) as z:
            if z.testzip():
                raise ValueError("Corrupt ZIP")
            z.extractall(temp)
            print("Uncompressed bytes", sum(i.file_size for i in z.infolist()), flush=True)
        folder = Path(temp) / PRODUCT_NAME
        if (folder / "servers.json").exists() or (folder / ".state").exists():
            raise ValueError("Unexpected private state")
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "SYSTEMROOT",
                "WINDIR",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "COMSPEC",
                "PATHEXT",
            }
        }
        env["PATH"] = str(Path(os.environ["SYSTEMROOT"]) / "System32")
        for step in ("first", "reload"):
            subprocess.run(
                [folder / "runtime" / "python.exe", "-X", "utf8", "-", step],
                input=CHECK.encode(),
                cwd=folder,
                env=env,
                check=True,
                timeout=120,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("zip", type=Path)
    verify(parser.parse_args().zip)
