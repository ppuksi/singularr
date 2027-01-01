"""Minimal bencode reader/writer — just enough for a .torrent info dict and its hash."""
from __future__ import annotations

import hashlib


MAX_DEPTH = 64                 # a torrent is 3-4 levels deep; anything deeper is hostile
MAX_STRING = 64 * 1024 * 1024  # a single piece string cannot exceed this in a sane torrent
MAX_INT_DIGITS = 20


def bdecode(data: bytes, i: int = 0, _depth: int = 0):
    if _depth > MAX_DEPTH:
        raise ValueError("bencode nested too deeply")
    c = data[i:i + 1]
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = bdecode(data, i, _depth + 1)
            v, i = bdecode(data, i, _depth + 1)
            out[k] = v
        return out, i + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = bdecode(data, i, _depth + 1)
            out.append(v)
        return out, i + 1
    if c == b"i":
        j = data.index(b"e", i)
        if j - i - 1 > MAX_INT_DIGITS:
            raise ValueError("bencode integer too long")
        return int(data[i + 1:j]), j + 1
    j = data.index(b":", i)
    n = int(data[i:j])
    if n < 0 or n > MAX_STRING:
        raise ValueError("bencode string length out of range")
    if j + 1 + n > len(data):
        raise ValueError("bencode string runs past the end of the data")
    return data[j + 1:j + 1 + n], j + 1 + n


def bencode(o) -> bytes:
    if isinstance(o, int):
        return b"i" + str(o).encode() + b"e"
    if isinstance(o, str):
        o = o.encode()
    if isinstance(o, bytes):
        return str(len(o)).encode() + b":" + o
    if isinstance(o, list):
        return b"l" + b"".join(bencode(x) for x in o) + b"e"
    if isinstance(o, dict):
        items = sorted((k.encode() if isinstance(k, str) else k, v) for k, v in o.items())
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(type(o))


def info_hash(info: dict) -> str:
    """v1 info hash: SHA-1 over the bencoded info dict."""
    return hashlib.sha1(bencode(info)).hexdigest()


def parse_torrent(blob: bytes) -> dict:
    """Torrent bytes -> the parts Singularr keeps. Raises ValueError on a non-torrent."""
    if not blob.startswith(b"d"):
        raise ValueError("not a torrent")
    top, end = bdecode(blob)
    if end != len(blob):
        raise ValueError(f"trailing bytes after the bencode value ({len(blob) - end})")
    info = top.get(b"info")
    if not isinstance(info, dict):
        raise ValueError("no info dict")
    name = info[b"name"].decode("utf-8", "replace")
    if b"files" in info:
        files = [["/".join(p.decode("utf-8", "replace") for p in f[b"path"]), int(f[b"length"])]
                 for f in info[b"files"]]
    elif b"length" in info:
        files = [[name, int(info[b"length"])]]
    else:
        raise ValueError("no files in info dict")
    return {
        "info_hash": info_hash(info),
        "info_name": name,
        "files": files,
        "piece_length": int(info.get(b"piece length", 0)),
        "private": int(info.get(b"private", 0)),
        "source_tag": info[b"source"].decode("utf-8", "replace") if b"source" in info else None,
    }
