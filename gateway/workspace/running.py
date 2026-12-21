"""Keep one approved job alive without holding the workspace request lock."""

import asyncio
import threading
from time import monotonic, time

from ..config import UserError
from . import testjob, terminal


OUTPUT_TTL = 120


class RunningJob:
    def __init__(self, workspace, key, item, outcome, timeout, *, share_output=False):
        self.workspace = workspace
        self.key = key
        self.public = item['public']
        self.token = item['token']
        self.command = item['change'].get('command')
        self.invocation = item.get('invocation')
        self.python = self.invocation is not None
        self.share_output = share_output
        self.outcome = outcome
        self.started = int(time())
        self.timeout = timeout
        self.cancel = threading.Event()
        self.task = asyncio.create_task(self.monitor())

    def info(self):
        return {'id': self.key, 'public': self.public, 'started': self.started, 'timeout': self.timeout,
                'stopping': self.cancel.is_set(), **({'python': True} if self.python else {}),
                **{k: v for k, v in self.outcome.items() if k in ('status', 'exit_code')}}

    def check(self):
        if (not self.workspace.backend.check(self.public, self.token)
                or self.invocation and not self.invocation.grant.valid(self.workspace.backend, self.token)):
            self.cancel.set()

    def run(self):
        with self.workspace.journal.tree() as tree:
            if self.invocation:
                return self.invocation.run(tree.root, self.cancel, self.share_output, self.timeout)
            if self.command is not None:
                return terminal.run_shell(tree.root, self.command, self.cancel,
                                          share_output=self.share_output, timeout=self.timeout)
            tree.locate('tests', folder=True)
            return testjob.run_job(tree.root, self.cancel, timeout=self.timeout)

    async def monitor(self):
        try:
            self.check()
            worker = asyncio.create_task(asyncio.to_thread(self.run))
            try:
                while not worker.done():
                    await asyncio.wait([worker], timeout=.20)
                    self.check()
                value = worker.result()
                self.check()
                if self.cancel.is_set():
                    self.outcome.update(status='cancelled')
                else:
                    self.outcome.update(value)
                    if 'output' in value:
                        item = self.workspace.results[self.key]
                        item['output_until'] = monotonic() + OUTPUT_TTL
                        item['output_timer'] = asyncio.get_running_loop().call_later(
                            OUTPUT_TTL, self.workspace.clear_output, self.key
                        )
            except asyncio.CancelledError:
                self.cancel.set()
                await asyncio.gather(worker, return_exceptions=True)
                self.outcome.update(status='cancelled')
                raise
        except Exception:  # Infrastructure errors must not include local paths or output.
            self.outcome.update(status='failed')
        finally:
            if self.workspace.job is self:
                self.workspace.job = None
                if self.key in self.workspace.results and self.workspace.backend.check(self.public, self.token):
                    if self.command is not None:
                        self.workspace.last_shell = self.info()
                    else:
                        self.workspace.last_job = self.info()
            label = '终端命令' if self.command is not None else '后台测试'
            self.workspace.backend.log(f'{label}已结束 · {self.outcome["status"]}')
            if self.command is not None:
                self.workspace.commands.finish(self.key, self.outcome)
            self.invocation = self.command = None
            self.workspace.notify(self.key)

    async def stop(self, key):
        if self.key != key:
            raise UserError('任务已变化，请刷新后重试。')
        self.cancel.set()
        await asyncio.shield(self.task)
        return {"status": self.outcome["status"]}
