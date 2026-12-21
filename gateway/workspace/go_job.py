"""Private Windows job protocol; never send commands or output via argv or files."""
import base64
import json
import math
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from time import monotonic

from ..config import ROOT, unique_fields
from .testjob import OUTPUT_LIMIT

RUNNER = ROOT / '.tmp' / 'go-dev' / 'deskpier-job.exe'


def _result(raw, capture):
    value = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(value, dict):
        raise ValueError
    state = value.get('status')
    if state in ('cancelled', 'timed_out') and len(value) == 1:
        return value
    fields = {'status', 'exit_code'} | ({'output', 'truncated'} if capture else set())
    if (state != 'completed' or set(value) != fields or type(value['exit_code']) is not int
            or not 0 <= value['exit_code'] < 2**32):
        raise ValueError
    if capture:
        if not isinstance(value['output'], str):
            raise ValueError
        block = base64.b64decode(value['output'], validate=True)
        if (len(block) > OUTPUT_LIMIT or type(value['truncated']) is not bool
                or value['truncated'] and len(block) != OUTPUT_LIMIT):
            raise ValueError
        value['output'] = block.decode('utf-8', 'replace')
    return value


def run(root, cancel, argv, env, timeout, capture):
    packet = json.dumps(dict(version=1, cwd=str(root), argv=argv, env=env, capture=capture,
                             timeout_ms=math.ceil(timeout * 1000)), ensure_ascii=False).encode() + b'\n'
    if len(packet) >= 512 * 1024 or timeout > 1800:
        raise ValueError
    private = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP') if k in os.environ}
    running = threading.Event()

    def exchange():
        proc.stdin.write(packet)
        proc.stdin.flush()
        if proc.stdout.read(1) != b'Y':
            raise OSError
        # The target is already suspended in an independent Job Object. Only
        # commit if the owner still wants to run it. EOF cancels at any point.
        if cancel.is_set():
            proc.stdin.close()
            proc.wait(timeout=3)
            return {'status': 'cancelled'}
        proc.stdin.write(b'G')
        proc.stdin.flush()
        running.set()
        raw = proc.stdout.read(65537)
        if len(raw) > 65536 or proc.wait(timeout=3):
            raise OSError
        return _result(raw, capture)

    with subprocess.Popen([str(RUNNER)], cwd=ROOT, env=private, shell=False,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW) as proc, ThreadPoolExecutor(1) as io:
        # Supervise both directions, including a failed startup or a blocked
        # pipe. Do not retry: execution could already have taken place.
        try:
            task = io.submit(exchange)
            deadline = monotonic() + 8
            started = False
            while not wait([task], timeout=.025).done:
                if not started and running.is_set():
                    started = True
                    deadline = monotonic() + timeout + 5
                if cancel.is_set():
                    deadline = min(deadline, monotonic() + 3)
                    if started and not proc.stdin.closed:
                        proc.stdin.close()
                if monotonic() >= deadline:
                    raise TimeoutError
            response = task.result()
            return {'status': 'cancelled'} if cancel.is_set() else response
        finally:
            if proc.poll() is None:
                proc.kill()
