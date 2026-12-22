#!/usr/bin/env python3
"""fix_graph_for_bun140.py — make a bun >=1.4.1 module graph loadable by the
bun 1.4.0 base (opencode >= 1.19.4).

bun >=1.4.1 writes module graphs with:
  1. UTF-16LE bodies (`encoding=2`) where 1.4.0-era graphs had Latin1/Binary;
  2. Text loader modules (`loader=13`) the 1.4.0 loader enum lacks;
  3. the runtime helper bound to `import.meta.require`, which now returns a
     namespace object for the rewritten (ESM) text modules.

bun 1.4.0 reads `encoding=2` as its never-written `Utf8` variant (plain-copy,
not UTF-16) -> "Invalid character '\\0'"; it has no Text loader ->
"Unexpected identifier".

Transformation (graph-level, no bun recompile):
  - Text modules (loader 13): decode (UTF-16LE if encoding=2, else Latin1) and
    rewrite as an ES module `export default <JSON string>;` (pure ASCII),
    loader=1 (js), module_format=1 (ESM), encoding=1 (Latin1); side kept.
  - Other UTF-16 bodies (JS chunks): transcode UTF-16LE -> UTF-8 and set
    encoding=0 (Binary; both 1.4.0 and newer read it as UTF-8 bytes).
  - The `import.meta.require` binding is wrapped in a namespace shim returning
    a string result as-is and otherwise unwrapping `.default`.
  - New bodies are appended to the string area (old bodies stay as dead,
    unreferenced bytes) so every other StringPointer keeps its offset;
    records, gap and argv shift and the Offsets block + trailer are rebuilt.

Zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from pathlib import Path

TRAILER = b"\n---- Bun! ----\n"
TRAILER_LEN = len(TRAILER)  # 16
OFFSETS_LEN = 32
RECORD_52 = 52

ENC_BINARY = 0
ENC_LATIN1 = 1
ENC_UTF16 = 2

LOADER_JS = 1
LOADER_TEXT = 13

MODULE_FORMAT_ESM = 1

_REQUIRE_RE = re.compile(
    rb"(?<![A-Za-z0-9_$])([A-Za-z_$][A-Za-z0-9_$]*)=import\.meta\.require\b"
    rb"(?!\s*\()"
)

_SHIM_SUFFIX = (
    b'=(_a)=>{const _b=import.meta.require(_a);'
    b'return typeof _b==="string"?_b:'
    b'(_b&&_b.default!==undefined?_b.default:_b)}'
)


class GraphFixError(Exception):
    pass


def _parse(data: bytes) -> dict:
    fs = len(data)
    ts = fs - TRAILER_LEN
    if ts < 0 or data[ts:ts + TRAILER_LEN] != TRAILER:
        raise GraphFixError(
            f"module-graph trailer {TRAILER!r} not found at EOF-16 (size={fs})"
        )
    o = ts - OFFSETS_LEN
    if o < 0:
        raise GraphFixError(f"module graph too small ({fs} B)")
    byte_count, mod_off, mod_len, entry, argv0, argv1, flags = struct.unpack_from(
        "<QIIIIII", data, o
    )
    if byte_count + OFFSETS_LEN + TRAILER_LEN != fs:
        raise GraphFixError(
            f"byte_count {byte_count} + 48 != graph size {fs}"
        )
    gap = argv0 - (mod_off + mod_len)
    if gap < 0:
        raise GraphFixError(
            f"overlapping records and argv: modOff+modLen={mod_off + mod_len} "
            f"> argv_off={argv0}"
        )
    if argv0 + argv1 > byte_count:
        raise GraphFixError(
            f"argv out of bounds: argv0={argv0} argv1={argv1} byte_count={byte_count}"
        )
    if mod_len % RECORD_52 != 0:
        raise GraphFixError(
            f"record area {mod_len} B is not a multiple of {RECORD_52} B "
            "(convert to the 52-byte layout first)"
        )
    return {
        "byte_count": byte_count,
        "mod_off": mod_off,
        "mod_len": mod_len,
        "entry": entry,
        "argv0": argv0,
        "argv1": argv1,
        "flags": flags,
        "gap": gap,
        "n": mod_len // RECORD_52,
    }


def _decode(contents: bytes, enc: int) -> str:
    if enc == ENC_UTF16:
        return contents.decode("utf-16-le")
    if enc == ENC_BINARY:
        return contents.decode("utf-8")
    return contents.decode("latin-1")


def _wrap_require(content: bytes) -> tuple[bytes, int]:
    hits = 0

    def repl(m: re.Match) -> bytes:
        nonlocal hits
        hits += 1
        return m.group(1) + _SHIM_SUFFIX

    return _REQUIRE_RE.sub(repl, content), hits


def fix_graph(data: bytes) -> tuple[bytes, dict]:
    """Rewrite a 52-byte-layout module graph for a bun 1.4.0 base.

    Returns (graph_bytes, info). When there is nothing to rewrite the input
    bytes are returned unchanged.
    """
    p = _parse(data)
    mod_off, mod_len = p["mod_off"], p["mod_len"]
    byte_count = p["byte_count"]
    n = p["n"]

    records = [
        bytearray(data[mod_off + i * RECORD_52:mod_off + (i + 1) * RECORD_52])
        for i in range(n)
    ]

    appended = bytearray()
    utf16_converted = 0
    text_rewritten = 0
    shim_patched = 0
    changed: list[int] = []

    for i, rec in enumerate(records):
        enc, loader, mf, side = rec[48], rec[49], rec[50], rec[51]
        off, length = struct.unpack_from("<II", rec, 8)
        if off + length > mod_off:
            raise GraphFixError(
                f"record {i} contents [{off}, {off + length}) exceed string area "
                f"{mod_off}"
            )
        content = data[off:off + length]

        new_content: bytes | None = None
        new_enc, new_loader, new_mf = enc, loader, mf

        if loader == LOADER_TEXT:
            text = _decode(content, enc)
            new_content = (
                "export default " + json.dumps(text) + ";"
            ).encode("ascii")
            new_enc, new_loader, new_mf = ENC_LATIN1, LOADER_JS, MODULE_FORMAT_ESM
            text_rewritten += 1
        else:
            body = content
            if enc == ENC_UTF16:
                body = content.decode("utf-16-le").encode("utf-8")
                new_enc = ENC_BINARY
                utf16_converted += 1
            wrapped, hits = _wrap_require(body)
            if hits:
                body = wrapped
                shim_patched += hits
            if body is not content and body != content:
                new_content = body

        if new_content is not None:
            new_off = mod_off + len(appended)
            appended += new_content + b"\x00"
            struct.pack_into("<II", rec, 8, new_off, len(new_content))
            rec[48] = new_enc
            rec[49] = new_loader
            rec[50] = new_mf
            rec[51] = side
            changed.append(i)

    if not changed:
        return data, {
            "changed": False,
            "utf16_converted": 0,
            "text_rewritten": 0,
            "shim_patched": 0,
            "records_changed": 0,
            "n": n,
        }

    gap = data[mod_off + mod_len:p["argv0"]]
    argv = data[p["argv0"]:byte_count]
    records_bytes = b"".join(bytes(r) for r in records)
    new_string_data = data[:mod_off] + bytes(appended)
    new_mod_off = mod_off + len(appended)
    new_argv0 = new_mod_off + mod_len + len(gap)
    new_byte_count = new_argv0 + len(argv)
    offsets = struct.pack(
        "<QIIIIII",
        new_byte_count,
        new_mod_off,
        mod_len,
        p["entry"],
        new_argv0,
        p["argv1"],
        p["flags"],
    )
    new_graph = (
        new_string_data + records_bytes + gap + argv + offsets + TRAILER
    )
    if len(new_graph) - (OFFSETS_LEN + TRAILER_LEN) != new_byte_count:
        raise GraphFixError("internal error: rebuilt graph byte_count mismatch")

    return new_graph, {
        "changed": True,
        "utf16_converted": utf16_converted,
        "text_rewritten": text_rewritten,
        "shim_patched": shim_patched,
        "records_changed": len(changed),
        "n": n,
        "old_size": len(data),
        "new_size": len(new_graph),
        "old_mod_off": mod_off,
        "new_mod_off": new_mod_off,
        "old_byte_count": byte_count,
        "new_byte_count": new_byte_count,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("graph", help="module-graph.bin (52-byte records)")
    ap.add_argument("-o", "--out", default=None, help="output path (default: in place)")
    args = ap.parse_args()

    src = Path(args.graph)
    dst = Path(args.out) if args.out else src
    try:
        fixed, info = fix_graph(src.read_bytes())
    except (GraphFixError, UnicodeDecodeError) as e:
        print(f"fix_graph_for_bun140: FAIL: {e}", file=sys.stderr)
        return 1
    if fixed != src.read_bytes():
        dst.write_bytes(fixed)
    print(json.dumps(info, indent=2))
    print(f"-> {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
