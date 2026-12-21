"""Prepare one immutable Python invocation; a Skill cannot grant its own terminal rights."""
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .config import UserError
from .course_link import AddressLink
from .skill_packages import Package, has_python, unpack
from .workspace import terminal, testjob

DENIED = '请使用 list_skills 中已授权的 Python 脚本和独立字符串参数。'
# Isolated mode ignores PYTHONPATH, user site and cwd. Support local helpers even
# in the embedded interpreter. The working directory remains the selected project.
BOOTSTRAP = (
    'import os,runpy,sys;'
    'base,script=sys.argv[1:3];sys.argv=sys.argv[2:];'
    'sys.path[:0]=[os.path.dirname(script),base];'
    'runpy.run_path(script,run_name="__main__")'
)


def available(backend, token):
    if isinstance(token, AddressLink):
        return token.route.skills
    return backend.hub.library.skills(backend)


@dataclass(frozen=True)
class Grant:
    name: str
    sealed: str = field(repr=False)

    def valid(self, backend, token):
        current = available(backend, token).get(self.name)
        return bool(current and current['sealed'] == self.sealed and 'request_shell' in backend.spec.allowed_tools)


@dataclass(frozen=True)
class Invocation:
    grant: Grant
    package: Package = field(repr=False)
    script: str
    args: tuple[str, ...]

    @property
    def preview(self):
        return f'Python Skill · {self.grant.name}\n{self.script}\n参数：{json.dumps(self.args, ensure_ascii=False)}'

    def run(self, root, cancel, share_output, timeout):
        with tempfile.TemporaryDirectory(prefix='deskpier-skill-') as temp:
            base = Path(temp)
            for path, raw in self.package.files.items():
                if cancel.is_set():
                    return {'status': 'cancelled'}
                target = base / path
                target.parent.mkdir(exist_ok=True, parents=True)
                with target.open('xb') as f:
                    f.write(raw)
            argv = [sys.executable, '-I', '-B', '-X', 'utf8', '-c', BOOTSTRAP, temp,
                    str(base / self.script), *self.args]
            env = testjob._environment()
            env['DESKPIER_SKILL_DIR'] = temp
            env['DESKPIER_WORKSPACE'] = str(root)
            return testjob.run_process(root, cancel, argv, env, timeout, terminal.Output() if share_output else None)


def prepare_script(backend, token, params):
    if not isinstance(params, dict) or set(params) - {'name', 'script', 'args'}:
        raise UserError(DENIED)
    name, script, args = params.get('name'), params.get('script'), params.get('args', [])
    if (not isinstance(name, str) or not isinstance(script, str) or type(args) is not list or len(args) > 64
            or any(not isinstance(a, str) or len(a) > 4096 or (a and not a.isprintable()) for a in args)
            or sum(map(len, args)) > 4096):
        raise UserError(DENIED)
    record = available(backend, token).get(name)
    if not record or not has_python(record):
        raise UserError(DENIED)
    package = unpack(record)
    if name != package.name or script not in package.scripts:
        raise UserError(DENIED)
    return Invocation(Grant(name, record['sealed']), package, script, tuple(args))
