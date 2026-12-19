"""Local settings. Pin Codex references and protect pasted launch settings with Windows DPAPI."""

import base64
import hashlib
import json
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Literal

from mcp import StdioServerParameters
from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parent.parent
CODEX = Path.home() / ".codex" / "config.toml"
VALID_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}")
LOCAL, ADMIN, EDGE = 18766, 18767, 18768
LOOPBACK = "127.0.0.1"


class UserError(Exception):
    """Messages safe to show in the local UI."""


class Folder(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    identity: str = Field(min_length=1)


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = ""
    public_id: str | None = None
    public_handshake: bool | None = None
    workspace: Folder | None = None
    aggregate: bool = False
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    env_vars: list[str] = Field(default_factory=list)
    cwd: str | None = None
    # A sealed JSON import belongs to this Windows user. Legacy hand-written entries still work.
    sealed: str | None = None
    fixed: str | None = Field(default=None, repr=False)  # Windows user DPAPI, never a raw URL
    adapter: Literal["standard", "xuexitong"] | None = None
    codex: str | None = None
    fingerprint: str | None = None
    enabled: bool = False
    allowed_tools: list[str] = Field(default_factory=list)
    # Accept old drafts but never resume a public session from disk.
    public: bool = False

    @property
    def allow_protocol_probe(self):
        # A workspace exposes only a static protocol response before authorization.
        # Keep existing stdio defaults, and preserve an explicit opt-out on save.
        return (self.workspace is not None or self.aggregate) if self.public_handshake is None else self.public_handshake

    @model_validator(mode="after")
    def source(self):
        if sum(map(bool, (self.command, self.codex, self.sealed, self.workspace, self.aggregate))) != 1 or (
            self.codex and not self.fingerprint
        ):
            raise ValueError("配置需要一个有效的启动程序或导入引用")
        if self.aggregate and (self.adapter != "standard" or self.allowed_tools):
            raise ValueError("全局网关仅使用扩展库授权")
        if self.workspace and self.adapter != "standard":
            raise ValueError("工作区仅支持标准授权")
        if self.public:
            raise ValueError("请在管理面板中临时开启公网")
        return self


class LibrarySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: list[str] = Field(default_factory=list)
    skills: dict[str, dict[str, str]] = Field(default_factory=dict)
    overrides: dict[str, dict[str, Literal["on", "off"]]] = Field(default_factory=dict)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    servers: dict[str, Service]
    addresses: dict[str, str] = Field(default_factory=dict, repr=False)
    library: LibrarySettings = Field(default_factory=LibrarySettings)

    @model_validator(mode="after")
    def names(self):
        if not all(VALID_ID.fullmatch(key) for key in self.servers):
            raise ValueError("服务标识只能使用英文字母、数字、下划线和短横线")
        if sum(s.aggregate for s in self.servers.values()) > 1:
            raise ValueError("只能有一个全局网关")
        lib = self.library
        keys = {"mcp:" + k for k, v in self.servers.items() if not v.workspace and not v.aggregate}
        for name, record in lib.skills.items():
            if (set(record) != {"name", "description", "sealed"} or record["name"] != name
                    or not re.fullmatch(r"[a-z0-9-]{1,64}", name)):
                raise ValueError("Skill 配置无效")
            keys.add("skill:" + name)
        if set(lib.enabled) - keys or any(
            sid not in self.servers or not self.servers[sid].workspace or set(values) - keys
            for sid, values in lib.overrides.items()
        ):
            raise ValueError("扩展引用无效，请检查服务与工作区标识")
        used = set(self.servers)
        for sid, service in self.servers.items():
            alias = service.public_id
            if alias is None or alias == sid:
                continue
            if not VALID_ID.fullmatch(alias) or alias in used:
                raise ValueError("公网标识无效或与其他服务冲突")
            used.add(alias)
        return self


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def unique_fields(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise UserError("JSON 有重复字段，请检查名称。")
        result[k] = v
    return result


def read_servers(text):
    if not isinstance(text, str) or len(text) > 48000:
        raise UserError("请粘贴较小的 MCP JSON 配置。")
    try:
        root = json.loads(text.lstrip("\ufeff"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise UserError("JSON 格式有误，请检查引号、反斜杠和逗号。") from None
    formats = {"mcpServers", "servers", "mcp_servers"}
    if not isinstance(root, dict) or len(root) != 1 or not formats.intersection(root):
        raise UserError("请只粘贴一个包含 mcpServers、servers 或 mcp_servers 的 JSON 对象。")
    items = next(iter(root.values()))
    if not isinstance(items, dict) or not 1 <= len(items) <= 64:
        raise UserError("请提供 1 至 64 个服务。")
    if any(not VALID_ID.fullmatch(k) for k in items):
        raise UserError("服务标识限 1 至 64 个英文字母、数字、下划线和短横线，不能以短横线开头。")
    return items


def launch_settings(entry, *, importing=True):
    if not isinstance(entry, dict) or entry.get("type", "stdio") != "stdio" or "url" in entry:
        raise UserError("目前仅支持本机 stdio 服务。")
    allowed = {"command", "args", "env", "env_vars", "cwd"}
    if set(entry) - allowed - {"type"}:
        raise UserError("只接受 command、args、env、env_vars、cwd 和 type。权限请在面板单独设置。")
    data = {k: v for k, v in entry.items() if k in allowed}
    # Never silently pass editor substitutions or prompt placeholders to a child process.
    if importing and re.search(r"\$\{(?:env:|input:|workspaceFolder[}:])", json.dumps(data)):
        raise UserError("请先把 ${...} 占位符换成实际路径或参数，密钥可通过 env_vars 引用。")
    try:
        service = Service.model_validate(data)
    except ValueError:
        raise UserError("请检查启动程序、字符串参数列表和环境变量格式。") from None
    if not service.command.strip() or any(
        "\x00" in value
        for value in (service.command, service.cwd or "", *service.args, *service.env.values())
    ):
        raise UserError("无效的程序名、工作目录或参数。")
    if any(not v or "=" in v or "\x00" in v for v in (*service.env, *service.env_vars)):
        raise UserError("环境变量名无效。")
    return data


class Store:
    def __init__(self, path=ROOT / "servers.json", codex=CODEX):
        self.path, self.codex = path, codex
        if not path.exists():
            with path.open("x", encoding="utf-8") as f:
                f.write((ROOT / "servers.example.json").read_text("utf-8"))
        self.settings = Settings.model_validate_json(path.read_text("utf-8-sig"))

    def save(self):
        temp = self.path.with_suffix(".json.tmp")
        temp.write_text(self.settings.model_dump_json(indent=2, exclude_defaults=True) + "\n", "utf-8")
        temp.replace(self.path)

    def entries(self):
        try:
            entries = tomllib.loads(self.codex.read_text("utf-8-sig")).get("mcp_servers", {})
            return {k: v for k, v in entries.items() if VALID_ID.fullmatch(k) and isinstance(v, dict)}
        except (OSError, ValueError, AttributeError):
            raise UserError("无法读取 Codex 配置，请检查文件路径和 TOML 格式。") from None

    def preview(self):
        used = {s.codex for s in self.settings.servers.values()}
        aliases = {s.public_id for s in self.settings.servers.values()}
        result = []
        for key, entry in self.entries().items():
            sid = key.replace("-", "_")
            reason = ""
            if not entry.get("command") or entry.get("url"):
                reason = "仅支持 stdio"
            elif sid in self.settings.servers or sid in aliases or key in used:
                reason = "已添加或同名"
            result.append(
                {
                    "key": key,
                    "id": sid,
                    "reason": reason,
                    "fingerprint": digest(entry),
                    "args": len(entry.get("args") or []),
                    "env": len(entry.get("env") or {}) + len(entry.get("env_vars") or []),
                }
            )
        return result

    def add(self, key, fingerprint):
        item = next((i for i in self.preview() if i["key"] == key), None)
        if not item or item["reason"] or item["fingerprint"] != fingerprint:
            raise UserError("配置已变动或服务已存在，请重新预览。")
        sid = item["id"]
        return self.insert(sid, Service(title=key, codex=key, fingerprint=fingerprint, adapter="standard"))

    def insert(self, sid, service):
        if sid in self.settings.servers or any(s.public_id == sid for s in self.settings.servers.values()):
            raise UserError("服务标识已存在，请换一个名称。")
        self.settings.servers[sid] = service
        try:
            self.save()
        except OSError:
            del self.settings.servers[sid]
            raise
        return sid

    def add_json(self, text, key):
        entries = read_servers(text)
        if not isinstance(key, str) or key not in entries:
            raise UserError("请选择一个服务。")
        params = launch_settings(entries[key])
        if os.name != "nt":
            raise UserError("加密导入需要 Windows，其他环境可使用手动配置。")
        import pywintypes
        import win32crypt

        try:
            blob = win32crypt.CryptProtectData(json.dumps(params).encode(), None, None, None, None, 1)
        except pywintypes.error:
            raise UserError("无法使用当前 Windows 账户保护配置。") from None
        return self.insert(
            key, Service(title=key, sealed=base64.b64encode(blob).decode(), adapter="standard")
        )

    def preview_json(self, text):
        items = []
        for key, entry in read_servers(text).items():
            item = {"key": key, "reason": ""}
            try:
                params = launch_settings(entry)
                if key in self.settings.servers or any(
                    s.public_id == key for s in self.settings.servers.values()
                ):
                    raise UserError("已添加或同名")
                item.update(
                    args=len(params.get("args", [])),
                    env=len(params.get("env", {})) + len(params.get("env_vars", [])),
                )
            except UserError as exc:
                item["reason"] = str(exc)
            items.append(item)
        return items

    def params(self, spec):
        if spec.sealed:
            if os.name != "nt":
                raise UserError("请使用原 Windows 账户，或重新导入。")
            import pywintypes
            import win32crypt

            try:
                blob = base64.b64decode(spec.sealed, validate=True)
                data = json.loads(win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1])
                spec = Service(**launch_settings(data, importing=False))
            except (ValueError, pywintypes.error):
                raise UserError("无法解密，请使用原 Windows 账户，或重新导入配置。") from None
        if spec.codex:
            data = self.entries().get(spec.codex)
            if not data or digest(data) != spec.fingerprint:
                raise UserError("Codex 启动配置有变动，请移除引用后重新导入。")
            spec = Service(**{k: data[k] for k in ("command", "args", "env", "env_vars", "cwd") if k in data})
        env = {k: os.environ[k] for k in spec.env_vars if k in os.environ}
        env.update(spec.env)
        command = sys.executable if spec.command == "{python}" else spec.command
        return StdioServerParameters(command=command, args=spec.args, env=env, cwd=spec.cwd or ROOT)
