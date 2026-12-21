"""Opt-in shared MCP tools and encrypted instruction documents. No recursive routing."""

import hashlib
import re
import secrets
from dataclasses import dataclass

from .config import Service, UserError
from .skills import make_skill, skill_tools
from .skill_discovery import LocalImports
from .skill_packages import has_python, is_package


def alias(public_id, name):
    # Stable across reordering and restarts. Keep a digest even for short names:
    # truncation, punctuation and the separator itself can otherwise collide.
    suffix = hashlib.sha256(f"{public_id}\0{name}".encode()).hexdigest()[:12]
    readable = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    return f"mcp_{public_id[:20]}__{readable}"[:51] + "_" + suffix


@dataclass(frozen=True)
class Route:
    tool: object
    target: object = None
    original: str = ""


def ordinary(b):
    return not b.workspace and not b.spec.aggregate


def remove_key(config, key):
    config.enabled = [k for k in config.enabled if k != key]
    for sid, items in list(config.overrides.items()):
        items.pop(key, None)
        if not items:
            del config.overrides[sid]


class Library:
    def __init__(self, hub):
        self.hub = hub
        self.imports = LocalImports()
        self.revision = secrets.randbits(48)

    @property
    def settings(self):
        return self.hub.store.settings.library

    def selection(self, b):
        if ordinary(b):
            return set()
        enabled = set(self.settings.enabled)
        for key, mode in self.settings.overrides.get(b.sid, {}).items():
            if mode == "off":
                enabled.discard(key)
            else:
                enabled.add(key)
        return enabled

    def skills(self, b):
        enabled = self.selection(b)
        return {k: v for k, v in self.settings.skills.items() if "skill:" + k in enabled}

    def routes(self, b):
        if b.state != "running" or ordinary(b):
            return {}
        enabled = self.selection(b)
        if not enabled:
            return {}
        routes = {}
        for sid, src in self.hub.backends.items():
            if "mcp:" + sid not in enabled or not ordinary(src) or src.state != "running":
                continue
            for name in src.allowed():
                tool = src.tools[name]
                key = alias(src.public_id, name)
                if key in routes:
                    raise UserError("扩展工具名称冲突，请调整公网标识。")
                description = f"[{src.public_id}] {tool.description or ''}"
                routes[key] = Route(tool.model_copy(update={"name": key, "description": description}), src, name)
        shell = b.workspace and "request_shell" in b.spec.allowed_tools and "request_shell" in b.tools
        for tool in skill_tools(self.skills(b), shell=shell):
            routes[tool.name] = Route(tool)
        return routes

    def snapshot(self):
        config = self.settings
        backends = self.hub.backends.values()
        return {
            "revision": self.revision,
            "gateway": next((b.sid for b in backends if b.spec.aggregate), None),
            "services": [
                {"id": b.sid, "title": b.spec.title or b.sid, "running": b.state == "running",
                 "count": len(b.allowed()) if b.state == "running" else 0,
                 "enabled": "mcp:" + b.sid in config.enabled}
                for b in backends if ordinary(b)
            ],
            "skills": [{"name": name, "description": v["description"], "enabled": "skill:" + name in config.enabled,
                        **({"package": True, "python": has_python(v)} if is_package(v) else {})}
                       for name, v in config.skills.items()],
            "overrides": {sid: dict(values) for sid, values in config.overrides.items()},
        }

    def changed(self, affected):
        self.imports.clear()
        self.revision += 1
        released = False
        for b in affected:
            b.library_epoch += 1
            if b.grant:
                b.grant = None
                b.log("扩展权限或服务已变化，已撤销公网连接")
                released = True
        if released:
            self.hub.release_tunnel()

    def consumers(self, source):
        key = "mcp:" + source.sid
        return (b for b in self.hub.backends.values() if key in self.selection(b))

    def source_changed(self, source):
        self.changed(self.consumers(source))

    def detach(self, b):
        # Part of the same Store.save transaction as removal of the service.
        config = self.settings.model_copy(deep=True)
        config.overrides.pop(b.sid, None)
        remove_key(config, "mcp:" + b.sid)
        return config

    async def update(self, data):
        if type(data.get("revision")) is not int or data["revision"] != self.revision:
            raise UserError("扩展库已变化，请刷新后重新核对。")
        op = data.get("action")
        fields = set(data) - {"revision", "action"}
        store = self.hub.store
        if op == "create" and not fields:
            if any(b.spec.aggregate for b in self.hub.backends.values()):
                raise UserError("已存在全局网关。")
            ids = set(self.hub.backends) | {b.public_id for b in self.hub.backends.values()}
            sid = "global_mcp" if "global_mcp" not in ids else "global_mcp_" + secrets.token_hex(4)
            store.insert(sid, Service(title="全局网关", aggregate=True, adapter="standard", enabled=True))
            b = self.hub.register(sid)
            await b.action("start", {})
            return {"id": sid}
        if op == "scan-local":
            return await self.imports.run(data, self)
        if op == "import-local":
            packages = await self.imports.run(data, self)
        old = self.settings
        config = old.model_copy(deep=True)
        key = data.get("key")
        if op == "import-local":
            config.skills.update(packages)
        elif op == "import" and fields == {"text"}:
            skill = make_skill(data["text"])
            if skill["name"] in config.skills:
                raise UserError("Skill 已存在，请先删除旧版再导入。")
            config.skills[skill["name"]] = skill
        elif op == "remove" and fields == {"key"} and isinstance(key, str) and key.startswith("skill:"):
            if not config.skills.pop(key[6:], None):
                raise UserError("Skill 不存在。")
            remove_key(config, key)
        elif op == "set" and fields in ({"key", "mode"}, {"key", "mode", "workspace"}):
            mode = data["mode"]
            valid = {"mcp:" + b.sid for b in self.hub.backends.values() if ordinary(b)}
            valid.update("skill:" + name for name in config.skills)
            if not isinstance(key, str) or key not in valid or mode not in ("on", "off", "inherit"):
                raise UserError("请选择可用的扩展和权限。")
            if "workspace" in data:
                sid = data["workspace"]
                b = isinstance(sid, str) and self.hub.backends.get(sid)
                if not b or not b.workspace:
                    raise UserError("请选择有效的工作区。")
                items = config.overrides.setdefault(sid, {})
                if mode == "inherit":
                    items.pop(key, None)
                    if not items:
                        del config.overrides[sid]
                else:
                    items[key] = mode
            elif mode == "inherit":
                raise UserError("全局设置不能继承。")
            elif mode == "on" and key not in config.enabled:
                config.enabled.append(key)
            elif mode == "off" and key in config.enabled:
                config.enabled.remove(key)
        else:
            raise UserError("扩展操作无效。")
        before = {b: self.selection(b) for b in self.hub.backends.values() if not ordinary(b)}
        affected = []
        store.settings.library = config
        try:
            affected = [b for b, enabled in before.items() if enabled != self.selection(b)]
            if any(b.change.locked() for b in affected):
                raise UserError("相关服务正在处理变更，请稍后重试。")
            if op == "remove":
                self.hub.addresses.save_without("skills", key[6:])
            else:
                store.save()
        except Exception:
            store.settings.library = old
            raise
        self.hub.fixed.revoke_auto(affected)
        self.changed(affected)
        if op == "remove" or (op == "set" and key.startswith("skill:")):
            for b in self.hub.backends.values():
                if b.workspace:
                    b.workspace.prune()
        self.hub.log("gateway", "已更新扩展库")
        return {}
