#!/usr/bin/env python3
"""番茄小说网页版字体反混淆解码（零第三方依赖）。

番茄把 372 个常用字符替换成私有区码位（U+E3E8..U+E55B），靠页面
@font-face 自定义字体还原字形；直接抓下来的 TXT 会是一堆豆腐块/乱码。
配套的 fanqie_charset.json 是「偏置位置 -> 真字」对照表，码位减起始值
即为下标。字体是站级固定的（dc027189e0ba4cd 系列），全书/全站通用。

用法：
    python decode_fanqie.py 小说.txt              # 原地解密，自动留 .bak
    python decode_fanqie.py 小说.txt -o 简体.txt   # 另存
    python decode_fanqie.py 小说.txt --mode 0     # 强制模式（默认自动判定）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CHARSET_PATH = os.path.join(HERE, "fanqie_charset.json")
STARTS = (58344, 58345)  # U+E3E8 / U+E3E9，两种编码模式
COMMON = set("的一是了我不人在他有这个上们来到时大地为子中你说生国年着就那和要她出也得里")


def load_tables() -> list[list[str]]:
    if not os.path.exists(CHARSET_PATH):
        # 兜底：从公开仓库取（仅此一处联网，常规使用完全离线）
        import base64
        import urllib.request
        url = ("https://api.github.com/repos/ying-ck/"
               "fanqienovel-downloader/contents/src/charset.json")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        raw = base64.b64decode(payload["content"])
        with open(CHARSET_PATH, "wb") as fh:
            fh.write(raw)
    with open(CHARSET_PATH, encoding="utf-8") as fh:
        tables = json.load(fh)
    if not isinstance(tables, list) or len(tables) < 2:
        raise ValueError("fanqie_charset.json 格式不对，应为两个字符数组")
    return tables


def decode(text: str, tables: list[list[str]], mode: int) -> tuple[str, int, int]:
    start = STARTS[mode]
    arr = tables[mode]
    size = len(arr)
    out = []
    replaced = 0
    unknown = 0
    for ch in text:
        cp = ord(ch)
        if start <= cp < start + size:
            real = arr[cp - start]
            if real and real != "?":
                out.append(real)
                replaced += 1
                continue
            unknown += 1
        out.append(ch)
    return "".join(out), replaced, unknown


def guess_mode(text: str, tables: list[list[str]]) -> int:
    """用常用字密度自动判定编码模式：错的模式会解成一堆生僻字。"""
    sample = text[:12000]
    best, best_score = 0, -1
    for mode in (0, 1):
        decoded, replaced, _ = decode(sample, tables, mode)
        if replaced < 50:
            continue
        score = sum(1 for c in decoded if c in COMMON)
        if score > best_score:
            best, best_score = mode, score
    return best


def main() -> int:
    ap = argparse.ArgumentParser(description="番茄小说 PUA 字体反混淆解码")
    ap.add_argument("input", help="待解密的 TXT")
    ap.add_argument("-o", "--output", help="输出路径（默认原地覆盖，留 .bak）")
    ap.add_argument("--mode", type=int, choices=(0, 1), default=None,
                    help="强制编码模式，默认自动判定")
    ap.add_argument("--no-backup", action="store_true", help="原地覆盖时不留 .bak")
    args = ap.parse_args()

    if not os.path.exists(args.input):
        print(f"找不到文件：{args.input}", file=sys.stderr)
        return 2

    tables = load_tables()
    with open(args.input, encoding="utf-8") as fh:
        text = fh.read()

    pua_before = sum(1 for c in text if 0xE000 <= ord(c) <= 0xF8FF)
    if pua_before == 0:
        print("文本里没有私有区字符，看起来不需要解密。")
        return 0

    mode = args.mode if args.mode is not None else guess_mode(text, tables)
    decoded, replaced, unknown = decode(text, tables, mode)
    pua_after = sum(1 for c in decoded if 0xE000 <= ord(c) <= 0xF8FF)

    out_path = args.output or args.input
    if out_path == args.input and not args.no_backup:
        bak = args.input + ".bak"
        if not os.path.exists(bak):
            shutil.copy2(args.input, bak)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(decoded)

    print(f"编码模式：{mode}（自动判定）" if args.mode is None else f"编码模式：{mode}")
    print(f"还原字符：{replaced:,} 个 | 未映射保留：{unknown:,} 个")
    print(f"私有区残留：{pua_before:,} -> {pua_after:,}")
    print(f"输出：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
