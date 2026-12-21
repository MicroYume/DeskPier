"""Offline subprocess fixture. Only writes to the test's temporary cwd."""
import json
import os
import sys
from pathlib import Path


def mark(kind):
    with Path('events').open('a', encoding='utf-8') as log:
        log.write(kind + '\n')


def wait_for_release():
    import time
    for _ in range(1200):
        if Path('release').exists():
            break
        time.sleep(0.01)


if os.getenv('MODE') in ('stop-test', 'tree', 'slow-start'):
    Path('child.pid').write_text(str(os.getpid()), 'ascii')
if os.getenv('MODE') == 'tree':
    import subprocess

    child = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import time; time.sleep(45)'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    Path('descendant.pid').write_text(str(child.pid), 'ascii')
mark('started')
if os.getenv('MODE') == 'slow-start':
    wait_for_release()
for line in sys.stdin.buffer:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    method, params = msg['method'], msg.get('params', {})
    reply = {'jsonrpc': '2.0', 'id': msg['id']}
    result = {}
    if method == 'initialize':
        mark(params['clientInfo']['name'])
        result = {'protocolVersion': params['protocolVersion'], 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'fake', 'version': '1'}}
    elif method == 'tools/list':
        cursor = params.get('cursor')
        if cursor:
            assert cursor == '页?=&'
        tool = 'blocked' if cursor and os.getenv('MODE') != 'duplicate' else 'echo'
        result = {'tools': [{'name': tool, 'inputSchema': {'type': 'object'}, 'description': '示例'}]}
        if os.getenv('MODE') == 'annotated':
            result['tools'][0].update(annotations={'title': 'Echo'}, **{'x-extension': 'v1'})
        if not cursor:
            result['nextCursor'] = '页?=&'
    elif method == 'tools/call':
        mark(params['name'])
        args = params['arguments']
        if args.get('mode') == 'crash':
            sys.exit(7)
        if args.get('mode') == 'error':
            reply['error'] = {'code': -32603, 'message': 'PRIVATE_TRANSPORT'}
        if args.get('mode') == 'hold':
            wait_for_release()
        result = {'content': [{'type': 'text', 'text': '答复'},
                              {'type': 'image', 'mimeType': 'image/png', 'data': 'AQID'}],
                  'structuredContent': {'arguments': args, 'configured': os.getenv('EXPLICIT') == '测试 & 1',
                      'isolated': 'PRIVATE_PARENT' not in os.environ and 'DESKPIER_MCP_ENGINE' not in os.environ,
                      'argv': sys.argv[1:]}}
    elif method == 'ping':
        mark('ping')
    if 'error' not in reply:
        reply['result'] = result
    print(json.dumps(reply), flush=True)
    if method == 'ping' and os.getenv('MODE') == 'idle-exit':
        wait_for_release()
        sys.exit(7)
