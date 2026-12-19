"""Independent immutable records for named fixed addresses."""

from __future__ import annotations

import base64
import json
import re
import secrets
from collections import Counter
from dataclasses import asdict, dataclass, field

from .config import VALID_ID, UserError, unique_fields
from .skills import NAME as SKILL

INVALID = "固定地址记录无效，请检查名称、路径、资源和权限。"
ID = re.compile(r"[0-9a-f]{24}")
SLUG = re.compile(r"[a-z][a-z0-9-]{0,31}")
KEY = re.compile(r"[A-Za-z0-9_-]{43}")
BASE = re.compile(r"https://(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?")
LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
RESERVED = frozenset(("session", "mcp", "oauth", "api", "static", "vision-probe", ".well-known"))


def valid_key(value):
    if type(value) is not str or not KEY.fullmatch(value):
        raise UserError(INVALID)
    counts = Counter(value)
    if len(counts) < 8 or counts.most_common(1)[0][1] > len(value) // 3:
        raise UserError(INVALID)
    blocks = [value[index:index + 16] for index in range(len(value) - 15)]
    if len(set(blocks)) != len(blocks):
        raise UserError(INVALID)
    for period in range(1, len(value) // 2 + 1):
        if all(char == value[index % period] for index, char in enumerate(value)):
            raise UserError(INVALID)
    return value


def resources(value, pattern):
    if (type(value) is not list or len(value) > 64
            or any(type(item) is not str or not pattern.fullmatch(item) for item in value)):
        raise UserError(INVALID)
    return tuple(dict.fromkeys(value))


def valid_base(value):
    if type(value) is not str or len(value) > 320:
        raise UserError(INVALID)
    match = BASE.fullmatch(value)
    if not match:
        raise UserError(INVALID)
    host = match["host"]
    if len(host) > 253 or any(not LABEL.fullmatch(label) for label in host.split(".")):
        raise UserError(INVALID)
    port = match["port"]
    if port is not None and not 1 <= int(port) <= 65535:
        raise UserError(INVALID)
    return value


@dataclass(frozen=True)
class Address:
    id: str
    name: str
    slug: str
    key: str = field(repr=False)
    workspaces: tuple[str, ...]
    services: tuple[str, ...]
    skills: tuple[str, ...]
    mode: str
    remember: bool
    policy: str
    base: str
    scope: str
    paused: bool = False
    # Ordered stamps for workspaces, MCP services, then Skills. Empty on legacy records.
    bindings: tuple[str, ...] = field(default=(), repr=False)

    def resources(self):
        return [(kind, key) for kind in ('workspaces', 'services', 'skills') for key in getattr(self, kind)]

    def primary(self, sid):
        return bool(self.workspaces and self.workspaces[0] == sid)

    def _validate(self):
        if (type(self.id) is not str or not ID.fullmatch(self.id)
                or type(self.name) is not str or self.name != self.name.strip()
                or not self.name or len(self.name) > 64 or not self.name.isprintable()
                or type(self.slug) is not str or not SLUG.fullmatch(self.slug) or self.slug in RESERVED
                or type(self.mode) is not str or self.mode not in ("ask", "auto", "full")
                or type(self.remember) is not bool
                or type(self.policy) is not str or self.policy not in ("manual", "auto")
                or type(self.scope) is not str or len(self.scope) > 256
                or type(self.paused) is not bool):
            raise UserError(INVALID)
        valid_key(self.key)
        valid_base(self.base)
        groups = ((self.workspaces, VALID_ID), (self.services, VALID_ID), (self.skills, SKILL))
        for values, pattern in groups:
            if (type(values) is not tuple or len(values) > 64
                    or any(type(value) is not str or not pattern.fullmatch(value) for value in values)
                    or len(set(values)) != len(values)):
                raise UserError(INVALID)
        if (type(self.bindings) is not tuple or (self.bindings and len(self.bindings) != len(self.resources()))
                or any(type(x) is not str or not re.fullmatch('[0-9a-f]{64}', x) for x in self.bindings)):
            raise UserError(INVALID)
        # Deleting the last resource keeps a disabled, editable URL. Creation still requires a resource.
        if ((not self.paused and not any((self.workspaces, self.services, self.skills)))
                or (not self.workspaces and self.mode != "ask")):
            raise UserError(INVALID)
        return self

    def seal(self) -> str:
        self._validate()
        try:
            import win32crypt
            plaintext = json.dumps(asdict(self), separators=(",", ":")).encode("utf-8")
            blob = win32crypt.CryptProtectData(plaintext, None, None, None, None, 1)
            return base64.b64encode(blob).decode("ascii")
        except Exception:
            raise UserError("无法使用 Windows 账户加密固定地址记录，未保存。") from None

    @classmethod
    def read(cls, cipher: str) -> Address:
        try:
            if type(cipher) is not str or not 1 <= len(cipher) <= 131072:
                raise ValueError("invalid ciphertext")
            import win32crypt
            raw = base64.b64decode(cipher, validate=True)
            plaintext = win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1]
            if len(plaintext) > 65536:
                raise ValueError("record too large")
            data = json.loads(plaintext, object_pairs_hook=unique_fields)
            if type(data) is dict:
                data.setdefault("bindings", [])
            if type(data) is not dict or set(data) != set(cls.__dataclass_fields__):
                raise ValueError("invalid fields")
            for kind in ("workspaces", "services", "skills", "bindings"):
                if type(data[kind]) is not list:
                    raise ValueError("invalid resources")
                data[kind] = tuple(data[kind])
            return cls(**data)._validate()
        except Exception:
            raise UserError(INVALID) from None

    @classmethod
    def parse(cls, fields: dict, *, base: str, existing: Address | None = None) -> Address:
        required = {"name", "slug", "workspaces", "services", "skills", "mode", "remember", "policy"}
        allowed = required | ({"key"} if existing is None else set())
        if (type(fields) is not dict or not required <= set(fields) or not set(fields) <= allowed
                or not isinstance(existing, (cls, type(None)))):
            raise UserError(INVALID)
        if existing:
            existing._validate()
        name = fields["name"]
        if type(name) is not str:
            raise UserError(INVALID)
        name = name.strip()
        if not name or len(name) > 64 or not name.isprintable():
            raise UserError(INVALID)
        if (type(fields["remember"]) is not bool
                or type(fields["mode"]) is not str or fields["mode"] not in ("ask", "auto", "full")
                or type(fields["policy"]) is not str or fields["policy"] not in ("manual", "auto")):
            raise UserError(INVALID)
        values = {}
        for kind, pattern in (("workspaces", VALID_ID), ("services", VALID_ID), ("skills", SKILL)):
            values[kind] = resources(fields[kind], pattern)
        if not any(values.values()) or (not values["workspaces"] and fields["mode"] != "ask"):
            raise UserError(INVALID)
        if type(fields["slug"]) is not str:
            raise UserError(INVALID)
        slug = fields["slug"].strip()
        if not slug:
            slug = existing.slug if existing else "a" + secrets.token_hex(7)
        if not SLUG.fullmatch(slug) or slug in RESERVED:
            raise UserError(INVALID)
        valid_base(base)
        key = existing.key if existing else fields["key"] if "key" in fields else secrets.token_urlsafe(32)
        valid_key(key)
        item = cls(
            id=existing.id if existing else secrets.token_hex(12),
            name=name,
            slug=slug,
            key=key,
            **values,
            mode=fields["mode"],
            remember=fields["remember"],
            policy=fields["policy"],
            base=base,
            scope=existing.scope if existing else "",
            paused=existing.paused if existing else False,
        )
        return item._validate()
