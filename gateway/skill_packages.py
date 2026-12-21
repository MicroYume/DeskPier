"""Bounded Skill snapshots. The only durable content is the DPAPI-protected payload."""
import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import PurePosixPath

from mcp import types

from .config import UserError, unique_fields
from .skills import _parse, DAMAGED, REQUEST, READ, RUN
from .workspace.storage import component, PRIVATE

FILE_LIMIT = 512 * 1024
PACKAGE_LIMIT = 2 * 1024 * 1024
FILE_COUNT = 128
PYTHON = 'pkg1p:'
DATA = 'pkg1d:'
TEXT = frozenset('py pyi md markdown txt json jsonl yaml yml toml ini csv tsv xml html css js mjs ts tsx jsx '
                 'sh ps1 bat cmd sql j2 jinja jinja2 svg rst tex lua rs go rb java c cpp h hpp vue example '
                 'jinja-template template tmpl conf cfg properties lock'.split())
BINARY = frozenset('png jpeg jpg gif webp ico woff woff2 ttf otf'.split())
SKIP = PRIVATE | {'venv', 'env', 'dist', 'build', 'target', 'vendor', 'secrets', 'credentials',
                  'secrets.json', 'secrets.yaml', 'secrets.yml', 'auth.json', 'token.json', 'tokens.json',
                  'config.local.json', 'service-account.json', 'credentials.yaml', 'credentials.yml',
                  'secrets.toml', 'credentials.toml', 'secrets.ini', 'credentials.ini', 'access_token.json'}


def ignored(part):
    return part.startswith('.') or part.casefold() in SKIP


def supported(path):
    return (path.suffix[1:].lower() in (TEXT | BINARY)
            or path.name.lower() in ('license', 'readme', 'notice', 'makefile', 'dockerfile'))


def is_package(record):
    return record['sealed'].startswith((PYTHON, DATA))


def has_python(record):
    return record['sealed'].startswith(PYTHON)


@dataclass(frozen=True)
class Package:
    name: str
    description: str
    files: dict[str, bytes]

    @classmethod
    def validate(cls, files):
        if not 1 <= len(files) <= FILE_COUNT or sum(map(len, files.values())) > PACKAGE_LIMIT:
            raise ValueError('size')
        seen = set()
        for path, raw in files.items():
            parts = path.split('/')
            if len(parts) > 10 or len(path) > 200 or path.casefold() in seen or len(raw) > FILE_LIMIT:
                raise ValueError('invalid path or size')
            seen.add(path.casefold())
            for part in parts:
                component(part)
                if ignored(part) or not part.isprintable():
                    raise ValueError('private entry')
            rel = PurePosixPath(path)
            if not supported(rel):
                raise ValueError('unsupported file')
            if rel.suffix[1:].lower() not in BINARY:
                if '\0' in raw.decode('utf8'):
                    raise ValueError('not text')
        name, description = _parse(files['SKILL.md'].decode('utf8'), package=True)
        if len(description) > 4096:
            raise ValueError('description too long')
        return cls(name, description, files)

    @property
    def scripts(self):
        return sorted(f for f in self.files if f.lower().endswith('.py'))

    def index(self):
        scripts = self.scripts
        return dict(scripts=scripts, files=sorted(set(self.files) - set(scripts) - {'SKILL.md'}),
                    bytes=sum(map(len, self.files.values())))

    def payload(self):
        encoded = {p: base64.b64encode(b).decode('ascii') for p, b in self.files.items()}
        return json.dumps(encoded, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf8')

    def fingerprint(self):
        return hashlib.sha256(self.payload()).digest()

    def seal(self):
        import win32crypt
        blob = win32crypt.CryptProtectData(self.payload(), None, None, None, None, 1)
        prefix = PYTHON if self.scripts else DATA
        return dict(name=self.name, description=self.description, sealed=prefix + base64.b64encode(blob).decode('ascii'))


def unpack(record):
    import win32crypt
    try:
        if not is_package(record) or len(record['sealed']) > 5 * 1024 * 1024:
            raise ValueError('unrecognized package')
        raw = base64.b64decode(record['sealed'].split(':', 1)[1], validate=True)
        payload = win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1]
        data = json.loads(payload.decode('utf8'), object_pairs_hook=unique_fields)
        pkg = Package.validate({k: base64.b64decode(v, validate=True) for k, v in data.items()})
        if (record['name'], record['description'], has_python(record)) != (pkg.name, pkg.description, bool(pkg.scripts)):
            raise ValueError('mismatched record')
        return pkg
    except Exception:
        raise UserError(DAMAGED) from None


def read_file(record, path):
    if not is_package(record) or not isinstance(path, str) or PurePosixPath(path).suffix[1:].lower() in BINARY:
        raise UserError(REQUEST)
    raw = unpack(record).files.get(path)
    if raw is None:
        raise UserError(REQUEST)
    return raw.decode('utf8')


def package_tools(records, shell=False):
    if not any(is_package(r) for r in records.values()):
        return []

    def schema(fields, required):
        return dict(type='object', additionalProperties=False, required=['name', *required],
                    properties=dict(name={'type': 'string'}, **fields))

    tools = [types.Tool(name=READ, description='先 list_skills，再按包内相对路径读取已授权 Skill 的 UTF-8 文件。',
                        inputSchema=schema({'path': {'type': 'string'}}, ['path']))]
    if shell and any(has_python(r) for r in records.values()):
        tools.append(types.Tool(name=RUN, description=(
            '按 list_skills 的 scripts 选择已授权 Python 脚本。args 传独立字符串，不拼接命令。'
            '在工作区磁盘根目录按终端权限运行，可能修改电脑或联网；120 秒上限。'
            '若返回 pending/running，用 request_status 查询。'),
            inputSchema=schema(dict(script={'type': 'string'}, args={'type': 'array', 'maxItems': 64,
                                               'items': {'type': 'string'}}), ['script']),
            annotations=types.ToolAnnotations(destructiveHint=True, openWorldHint=True)))
    return tools
