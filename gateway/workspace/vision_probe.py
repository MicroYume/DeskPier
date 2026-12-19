"""Blind transport trial. The only image source here is a random geometry generator."""

import asyncio
import base64
import hashlib
import json
import math
import secrets
import struct
import zlib
from contextvars import Context
from dataclasses import dataclass
from time import monotonic

from mcp import McpError, types
from mcp.server.lowlevel.helper_types import ReadResourceContents

from ..config import UserError
from ..course_link import WorkspaceLink
from .image import SIGNATURE, _chunk

NAME = "vision_probe"
TTL = 120
WIDTH, HEIGHT = 512, 128
COLORS = {"红": "df2323", "蓝": "165bea", "绿": "009640", "黄": "ffcf00", "紫": "8c32cd", "黑": "151515"}
SHAPES = ("圆形", "正方形", "三角形", "菱形")
FIELDS = {
    "card_id": {"type": "string"},
    "content_delivery": {"type": "string", "enum": ["mcp_image", "https_once"]},
    "uri": {"type": "string"},
    "width": {"type": "integer"}, "height": {"type": "integer"}, "ttl_seconds": {"type": "integer"},
}
TOOL = types.Tool(
    name=NAME,
    description=("仅在用户要求图传盲测时调用。每次新建一张随机图卡，不截屏、不读取文件。"
                 "mcp 返回图片和 MCP 资源；https 仅在工作区临时连接上返回一次性图片地址。"
                 "看不到像素请直说，不要猜、转发地址或调用本机命令。"),
    inputSchema={"type": "object", "properties": {"channel": {"type": "string", "enum": ["mcp", "https"]}},
                 "required": ["channel"], "additionalProperties": False},
    outputSchema={"type": "object", "properties": FIELDS, "required": list(FIELDS), "additionalProperties": False},
    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=False),
)


def draw_card():
    """Four shuffled silhouettes; unlabelled RGB pixels, no ancillary PNG chunks."""
    rng = secrets.SystemRandom()
    colors = rng.sample(list(COLORS), 4)
    shapes = rng.sample(SHAPES, 4)
    pixels = bytearray()
    for y in range(-64, 64):
        row = bytearray(b'\xff' * (3 * WIDTH))
        spans = {
            "圆形": math.isqrt(47**2 - y**2) if abs(y) <= 47 else -1,
            "正方形": 42 if abs(y) <= 42 else -1,
            "三角形": (y + 49) * 53 // 93 if -49 <= y <= 44 else -1,
            "菱形": 54 - abs(y),
        }
        for i, shape in enumerate(shapes):
            half = spans[shape]
            if half >= 0:
                center = i * 128 + 64
                row[(center - half) * 3:(center + half + 1) * 3] = bytes.fromhex(COLORS[colors[i]]) * (half * 2 + 1)
        pixels.append(0)
        pixels.extend(row)
    header = struct.pack('>IIBBBBB', WIDTH, HEIGHT, 8, 2, 0, 0, 0)
    png = SIGNATURE + _chunk(b'IHDR', header) + _chunk(b'IDAT', zlib.compress(pixels)) + _chunk(b'IEND')
    return png, '、'.join(color + shape for color, shape in zip(colors, shapes))


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def owner(token):
    return digest(token.nonce if isinstance(token, WorkspaceLink) else token)


@dataclass(frozen=True)
class Card:
    id: str
    owner: bytes
    uri_hash: bytes
    deadline: float
    png: bytes
    expiry: asyncio.TimerHandle


class VisionProbe:
    """At most one synthetic card per channel and origin. No session credentials or URLs at rest."""

    def __init__(self, backend):
        self.backend = backend
        self.cards = {}

    def drop(self, slot):
        old = self.cards.pop(slot, None)
        if old:
            old.expiry.cancel()

    def clear(self, public_only=False):
        for slot in list(self.cards):
            if not public_only or slot[0]:
                self.drop(slot)

    def allowed(self, public, token):
        if isinstance(token, WorkspaceLink):
            return NAME in token.tools
        return NAME in self.backend.spec.allowed_tools and not self.backend.full_access(public, token)

    def issue(self, public, token, channel):
        # Called only through Backend.dispatch after allowlist and schema checks.
        https = channel == 'https'
        key = secrets.token_urlsafe(32)
        if https:
            base = self.backend.hub.base
            if not public or not isinstance(token, WorkspaceLink) or not base or not base.startswith('https://'):
                raise UserError('HTTPS 盲测仅适用于已批准的工作区临时连接。')
            uri = f'{base}/vision-probe/{key}.png'
        else:
            uri = f'deskpier-probe://view/{key}'
        png, answer = draw_card()
        slot = (public, channel)
        self.drop(slot)
        # A timer must not keep the caller's credential or request context alive.
        timer = asyncio.get_running_loop().call_later(TTL, self.drop, slot, context=Context())
        card = Card(secrets.token_hex(3), owner(token), digest(uri), monotonic() + TTL, png, timer)
        self.cards[slot] = card
        if isinstance(token, WorkspaceLink):
            token.vision_probe[channel] = {'card_id': card.id, 'stage': 'issued'}
        letter = 'B' if https else 'A'
        self.backend.log(f'图传 {letter} · {card.id} 答案（从左到右）：{answer}')
        data = {'card_id': card.id, 'content_delivery': 'https_once' if https else 'mcp_image', 'uri': uri,
                'width': WIDTH, 'height': HEIGHT, 'ttl_seconds': TTL}
        blocks = [types.TextContent(type='text', text=json.dumps(data))]
        if not https:
            blocks.insert(0, types.ResourceLink(type='resource_link', name='probe.png', uri=uri,
                                                mimeType='image/png', size=len(png)))
            blocks.append(types.ImageContent(type='image', mimeType='image/png', data=base64.b64encode(png).decode()))
        return types.CallToolResult(content=blocks, structuredContent=data)

    def lookup(self, public, token, channel, uri):
        card = self.cards.get((public, channel))
        if not card or not secrets.compare_digest(card.uri_hash, digest(uri)):
            return None
        if monotonic() >= card.deadline:
            self.drop((public, channel))
            return None
        if (self.backend.check(public, token) and self.allowed(public, token)
                and secrets.compare_digest(card.owner, owner(token))):
            return card
        return None

    def read(self, public, token, uri):
        card = self.lookup(public, token, 'mcp', str(uri))
        if not card:
            raise McpError(types.ErrorData(code=-32002, message='图卡不存在或已失效。'))
        if isinstance(token, WorkspaceLink):
            token.vision_probe['mcp'] = {'card_id': card.id, 'stage': 'resources/read'}
        self.backend.log(f'图传 A · {card.id} 收到 resources/read，已返回 PNG')
        return [ReadResourceContents(card.png, 'image/png')]

    def fetch(self, uri, method):
        if (True, 'https') not in self.cards or method not in ('GET', 'HEAD'):
            return None
        grant = self.backend.grant
        link = grant and grant.workspace_link
        if not link:
            return None
        card = self.lookup(True, link, 'https', uri)
        if not card:
            return None
        # No await between check and consume. HEAD (e.g. a URL preflight) is not a download.
        link.vision_probe['https'] = {'card_id': card.id, 'stage': method}
        if method == 'GET':
            self.drop((True, 'https'))
            self.backend.log(f'图传 B · {card.id} 收到 GET，已发出一次性 PNG')
        else:
            self.backend.log(f'图传 B · {card.id} 收到 HEAD，仅检查地址')
        return card.png
