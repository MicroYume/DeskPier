"""One lazy, serial, bytes-only Go scanner per gateway. No filesystem capability is passed."""

import json
import os
import struct
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from ..config import ROOT, UserError, unique_fields
from .go_job import RUNNER

TIMEOUT = 5
ERROR = '工作区文本处理已中断，请重新尝试。'
# A pipe round trip costs more than a small in-process scan. Use the same
# crossover on cold and warm calls so results never depend on process state.
MIN_SEARCH = 64 * 1024
MIN_LOG = 8 * 1024


def new_scanner():
    if os.name == 'nt' and os.environ.get('DESKPIER_MCP_ENGINE') == 'go':
        return Scanner()
    return None


def _exchange(proc, header, raw):
    proc.stdin.write(header)
    proc.stdin.write(raw)
    proc.stdin.flush()
    length, = struct.unpack('!I', proc.stdout.read(4))
    if not 0 < length <= 256 * 1024:
        raise ValueError
    data = proc.stdout.read(length)
    if len(data) != length:
        raise ValueError
    return json.loads(data.decode('utf-8'), object_pairs_hook=unique_fields)


def _validate(value, request):
    if type(value['id']) is not int or value['id'] != request['id']:
        raise ValueError
    status = value['status']
    if status in ('compat', 'encoding') and len(value) == 2:
        return status
    if status != 'ok' or len(value) != 3:
        raise ValueError
    if request['op'] == 'search':
        hits = value['hits']
        if not isinstance(hits, list) or len(hits) > request['limit']:
            raise ValueError
        last = 0
        for item in hits:
            if (set(item) != {'line', 'text'} or type(item['line']) is not int
                    or not last < item['line'] <= request['n'] + 1
                    or not isinstance(item['text'], str) or len(item['text']) > 250):
                raise ValueError
            last = item['line']
        return hits
    page = value['page']
    lines, match, cursor = page['lines'], page['match_index'], page['next']
    context, query = request['context'], request['query']
    if (set(page) != {'lines', 'match_index', 'next', 'clipped'} or type(page['clipped']) is not bool
            or type(cursor) is not int or not request['base'] <= cursor < max(1, request['end'])
            or not isinstance(lines, list) or len(lines) > (2 * context + 1 if query else request['lines'])
            or any(not isinstance(line, str) or len(line) > 4096 for line in lines)
            or sum(map(len, lines)) > 32000
            or (query and lines and (type(match) is not int or not 0 <= match < len(lines)
                                    or max(match, len(lines) - match - 1) > context))
            or (not query or not lines) and match is not None):
        raise ValueError
    return page


class Scanner:
    def __init__(self):
        self.process = None
        self._lock = threading.Lock()
        self._io = ThreadPoolExecutor(1, thread_name_prefix='scan')
        self._closed = False

    def _stop(self, *, failed=False):
        proc, self.process = self.process, None
        if proc is None:
            return
        # Kill before touching a buffered writer when a pipe operation stalled.
        if not failed:
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.stdin.close()
                proc.wait(timeout=1)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        for stream in (proc.stdin, proc.stdout):
            with suppress(OSError):
                stream.close()

    def close(self):
        with self._lock:
            self._closed = True
            self._stop()
        self._io.shutdown()

    def _scan(self, raw, **request):
        if not self._lock.acquire(timeout=TIMEOUT):
            raise UserError(ERROR)
        try:
            if self._closed:
                raise UserError(ERROR)
            if self.process is None or self.process.poll() is not None:
                self._stop(failed=True)
                env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP') if k in os.environ}
                self.process = subprocess.Popen(
                    [str(RUNNER), '--scan'], cwd=ROOT, env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                self._seq = 0
            self._seq += 1
            request.update(id=self._seq, n=len(raw))
            header = json.dumps(request, ensure_ascii=False).encode('utf-8') + b'\n'
            task = self._io.submit(_exchange, self.process, header, raw)
            return _validate(task.result(timeout=TIMEOUT), request)
        except Exception:
            # No retry or silent empty result on a broken/mismatched frame.
            self._stop(failed=True)
            raise UserError(ERROR) from None
        finally:
            self._lock.release()

    def search(self, raw, query, limit):
        if len(raw) < MIN_SEARCH or not query:
            return None
        hits = self._scan(raw, op='search', query=query, limit=limit)
        if hits == 'encoding':
            return []  # search skips non-text files
        return None if hits == 'compat' else hits

    def page(self, raw, *, base, end, size, query, lines, context):
        if len(raw) < MIN_LOG:
            return None
        page = self._scan(raw, op='log', base=base, end=end, size=size, query=query, lines=lines, context=context)
        if page == 'encoding':
            raise UserError('仅支持 UTF-8 文本，请检查编码或从末尾重试。')
        if page == 'compat':
            return None
        return {'bytes': size, 'scanned_bytes': len(raw), 'next_before': page.pop('next') or None,
                **page, 'view': 'disk'}
