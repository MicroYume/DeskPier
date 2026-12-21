"""Bounded, disk-only views for diagnostic work. Never load a whole large file."""

import os
import re
from collections import deque

from ..config import UserError
from .storage import handle

if os.name == "nt":
    import pywintypes
    import win32file as win

WINDOW = 512 * 1024
LINE_LIMIT = 4096
TEXT_LIMIT = 32000


def _rows(raw, base):
    """Yield newest first. Offsets are exclusive upper bounds for the previous page."""
    end = len(raw)
    while end:
        stop = end - 1 if raw[end - 1] == 10 else end
        start = raw.rfind(b"\n", 0, stop) + 1
        line = raw[start:stop].removesuffix(b"\r").decode("utf-8")
        if not (base + start):
            line = line.removeprefix("\ufeff")
        yield base + start, line
        end = start


def _clip(text, pos=0):
    start = max(0, min(pos - LINE_LIMIT // 2, len(text) - LINE_LIMIT))
    return text[start:start + LINE_LIMIT]


def read_log(tree, args):
    path = tree.locate(args["path"])
    query = args.get("query")
    with handle(path, read=True, live=True) as (file, folder, size, _):
        if folder:
            raise UserError("请选择 UTF-8 文本文件。")
        end = args.get("before", size)
        if end > size:
            raise UserError("文件已缩短，请从末尾重新读取。")
        # Older query pages look ahead just enough to finish a split literal. The
        # actual character count bounds this overlap. Four bytes per character
        # plus two also survives trimming an incomplete UTF-8 character at the
        # read boundary when only one byte of the match precedes the cursor.
        overlap = min(WINDOW - 4, 4 * len(query) + 2) if query and len(query) > 1 else 0
        read_end = min(size, end + overlap)
        base = max(0, read_end - WINDOW)
        try:
            win.SetFilePointer(file, base, 0)
            raw = win.ReadFile(file, read_end - base)[1] if read_end else b""
        except pywintypes.error:
            raise UserError("读取中断，请从末尾重试。") from None
        if len(raw) != read_end - base:
            raise UserError("读取期间文件发生变化，请从末尾重试。")
    if b"\0" in raw:
        raise UserError("仅支持 UTF-8 文本。")
    if tree.scanner is not None:
        page = tree.scanner.page(raw, base=base, end=end, size=size, query=query or "",
                                 lines=args.get("lines", 60), context=args.get("context", 4))
        if page is not None:
            return page
    scanned = len(raw)
    partial = False
    if base:
        # Move a split line to the previous page. For huge lines make progress by
        # exposing a partial row, keeping the boundary on a UTF-8 character.
        split = raw.find(b"\n", 0, 8192) + 1
        if query and base + split >= end:
            # A newline in the look-ahead must not skip the line that can contain
            # a cross-page hit, nor let next_before move past the logical cursor.
            split = 0
        if not split:
            partial = True
            while split < 3 and 128 <= raw[split] < 192:
                split += 1
        base += split
        raw = raw[split:]
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        if overlap and read_end < size and exc.end == len(raw) and exc.reason == "unexpected end of data":
            raw = raw[:exc.start]
        else:
            raise UserError("仅支持 UTF-8 文本，请检查编码或从末尾重试。") from None
    match = re.compile(re.escape(query), re.IGNORECASE) if query else None
    context = args.get("context", 4)
    following = deque(maxlen=context)
    previous = []
    budget = TEXT_LIMIT
    clipped = False
    cursor = base
    match_index = None
    rows = _rows(raw, base)
    if match:
        for offset, text in rows:
            hit = match.search(text)
            if hit:
                hit_offset = offset + len(text[:hit.start()].encode("utf-8"))
                if offset == 0 and raw.startswith(b"\xef\xbb\xbf"):
                    hit_offset += 3
                if hit_offset < end:
                    # Look-ahead rows may contain the hit just returned by the
                    # newer page. Only an older start can be a new result.
                    focus = _clip(text, hit.start())
                    clipped = focus != text
                    budget -= len(focus)
                    cursor = offset
                    break
            line = _clip(text)
            following.appendleft((line, line != text))
        else:
            following.clear()
            focus = None
    else:
        focus = None
    tail = [] if focus is None else [focus]
    for line, shortened in following:
        if len(line) > budget // 2:
            clipped = True
            break
        budget -= len(line)
        clipped |= shortened
        tail.append(line)
    count = context if match else args.get("lines", 60)
    for offset, text in rows:
        if len(previous) >= count:
            break
        line = _clip(text) if match else text[-LINE_LIMIT:]
        if len(line) > budget:
            clipped = True
            break
        clipped |= line != text
        previous.append(line)
        budget -= len(line)
        if not match:
            cursor = offset
    if focus is not None:
        match_index = len(previous)
    return {
        "bytes": size, "scanned_bytes": scanned, "next_before": cursor or None,
        "lines": previous[::-1] + tail, "match_index": match_index,
        "clipped": clipped or (partial and cursor == base), "view": "disk",
    }
