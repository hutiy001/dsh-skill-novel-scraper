#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
novel_grab.py —— 通用网页小说抓取器（零第三方依赖）

按章节抓取网页小说正文，合并输出为单个 TXT 文档。

用法：
    # 探测模式：只看能不能识别目录，不抓正文
    python novel_grab.py <目录页URL> --probe

    # 抓整本
    python novel_grab.py <目录页URL> -o 书名.txt

    # 只抓区间
    python novel_grab.py <目录页URL> -o 书名.txt --start 1 --end 50

    # 只抓单章
    python novel_grab.py <章节页URL> -o 单章.txt

    # 自动识别失败时手动指定
    python novel_grab.py <URL> -o a.txt --chapter-selector ".list a" --content-selector "#content"

设计要点：
  * 仅依赖 Python 标准库；检测到 requests 时优先使用（连接复用更快）
  * 目录页 / 章节页自动判别：页面内可识别章节链接 >= 3 视为目录页
  * 正文靠"文本长度 x 链接密度 x 段落数"打分择优，不依赖固定 id
  * 每章落盘缓存，中断后重跑自动跳过已完成章节
"""

from __future__ import annotations

import argparse
import gzip
import io
import os
import random
import re
import sys
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlparse
from urllib.request import Request, urlopen

# ---------------------------------------------------------------------------
# 输出编码修正（Windows 控制台默认 GBK，中文进度会炸）
# ---------------------------------------------------------------------------
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

# 块级元素：提文本时在前后插入换行，保住段落
BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "div", "dl", "dd", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
    "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}

SKIP_TAGS = {"script", "style", "noscript", "iframe", "svg", "head", "template"}


# ---------------------------------------------------------------------------
# 极简 DOM
# ---------------------------------------------------------------------------
class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs=None, parent=None):
        self.tag = tag
        self.attrs = dict(attrs or ())
        self.children: list = []
        self.parent = parent

    # -- 便捷属性 ---------------------------------------------------------
    @property
    def id(self) -> str:
        return self.attrs.get("id", "") or ""

    @property
    def cls(self) -> str:
        return self.attrs.get("class", "") or ""

    def get(self, key, default=""):
        return self.attrs.get(key, default) or default

    def iter(self):
        """先序遍历自身及所有后代元素节点。"""
        yield self
        for c in self.children:
            if isinstance(c, Node):
                yield from c.iter()

    def find_all(self, tag: str | None = None):
        for n in self.iter():
            if n is not self and (tag is None or n.tag == tag):
                yield n

    def __repr__(self):
        return f"<{self.tag} id={self.id!r} class={self.cls!r}>"


class DOMBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)


def parse_html(html: str) -> Node:
    builder = DOMBuilder()
    try:
        builder.feed(html)
        builder.close()
    except Exception:
        pass
    return builder.root


# ---------------------------------------------------------------------------
# 文本抽取
# ---------------------------------------------------------------------------
def node_text(node: Node, skip_links: bool = False) -> str:
    """抽取节点纯文本；块级元素前后补换行以保留段落边界。

    skip_links=True 时跳过正文容器内夹杂的短链接文字（广告/导航），
    但保留被 <a> 包裹的大段文本（少数站点会把正文整段做成链接）。
    """
    buf: list[str] = []

    def walk(n):
        if isinstance(n, str):
            buf.append(n)
            return
        if n.tag in SKIP_TAGS:
            return
        if skip_links and n.tag == "a":
            if len(re.sub(r"\s", "", node_text(n))) <= 60:
                return
        if n.tag == "br":
            buf.append("\n")
            return
        is_block = n.tag in BLOCK_TAGS
        if is_block:
            buf.append("\n")
        for c in n.children:
            walk(c)
        if is_block:
            buf.append("\n")

    walk(node)
    return "".join(buf)


def link_text_length(node: Node) -> int:
    total = 0
    for a in node.find_all("a"):
        total += len(re.sub(r"\s+", "", node_text(a)))
    return total


def normalize_lines(raw: str) -> list[str]:
    """把原始文本切成干净的行：去空白、压空行、剥掉行首引用标记。"""
    raw = raw.replace("\u3000", " ").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in raw.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", line).strip()
        # 少数站把正文包成引用块，行首挂着 "> " / ">>" / "»"，留着会污染首句
        line = re.sub(r"^(?:[>＞›»]\s*)+", "", line).strip()
        if line:
            lines.append(line)
    return lines


# ---------------------------------------------------------------------------
# 广告 / 导航噪声清洗
#
# 分三层，逐层收紧：
#   第 1 层 整行噪声    —— 整行就是广告/导航（"上一章""返回目录"）
#   第 2 层 段内嵌广告  —— 广告句夹在正文段落中间，删掉片段保留正文
#   第 3 层 重复水印    —— 同一行被站点灌了 4 次以上，只留一次
# ---------------------------------------------------------------------------

# ---- 第 1 层：整行噪声 ---------------------------------------------------
NOISE_PATTERNS = [
    # 导航
    r"^上一[章页节]$", r"^下一[章页节]$", r"^返回目录$", r"^章节目录$", r"^目\s*录$",
    r"^加?入?书签$", r"^投推荐票$", r"^最[新新]章[节]?$", r"^全文阅读$", r"^TXT下载$",
    r"^章节(内容)?(错误|报错)$", r"^举报(本章|错误)?$", r"^回(到)?顶部$",
    r"^上[一1]页$", r"^下[一1]页$", r"^第\s*\d+\s*页$", r"^展开全文$",
    # 站点口号
    r"^手机(版|阅读|用户)", r"^请记住本[书站]", r"^本站(域名|网址|地址)",
    r"^最新网址[：:]", r"^[（(]?本站", r"^笔趣阁", r"^顶点小说", r"^无弹窗",
    r"^一秒记住", r"^天才一秒", r"^免费阅读", r"^全文阅读", r"^更新最快",
    r"^[wW]{3}\.", r"^https?://", r"^www\.", r"^[A-Za-z0-9-]+\.(com|net|cc|la|xyz|top)\b",
    # 章节尾
    r"^本章未完", r"^未完待续", r"^[（(]?本章完[）)]?$", r"^[（(]?全文完[）)]?$",
    r"^[（(]?(本章|全文)[^）)]{0,8}(完|结束)[）)]?$",
    # 求票/互动
    r"^求(收藏|推荐|月票|订阅|打赏|票票?)$", r"^码字不易",
    r"^[（(]?(作者|PS|ps)[：:].{0,40}[）)]?$",
    r"^关注(微信)?公众号", r"^本章由", r"^[（(]?广告[）)]?$", r"^\[?广告\]?$",
    # 试读/引流占位提示（整章被站点换成这类文案时，逐行清空即可判定占位页）
    r"^您?当[前下]浏览的是?试读", r"^您正在阅读的是?试读", r"^试读内容$",
    r"^更多精彩尽在", r"^一键收藏[，,]?\s*随时畅读", r"^随时畅读$",
    r"^您观看的内容不完整", r"^前往.{0,20}[，,]?首发网$", r"^搜索书名继续阅读",
    # 纯符号行：翻页箭头、分隔装饰（"← →" "《《" "-----"）
    r"^[←→↑↓<>《》«»‹›\[\]()（）\s　|｜/\\_=~—\-+.·]+$",
]
NOISE_RE = re.compile("|".join(NOISE_PATTERNS))

AD_KEYWORDS = ("最新章节", "无弹窗", "请记住", "一秒记住", "手机阅读", "免费阅读",
               "更新最快", "小说网", "看书网", "顶点", "笔趣阁", "广告", "微信",
               "公众号", "QQ群", "加入书架", "域名", "网址")


def is_noise_line(line: str) -> bool:
    if len(line) <= 1:
        return True
    if NOISE_RE.search(line):
        return True
    # 短行 + 广告关键词 + 无标点 -> 判为导航/广告条
    if len(line) < 60 and any(k in line for k in AD_KEYWORDS):
        if line.count("，") + line.count("。") == 0:
            return True
    return False


# ---- 第 2 层：段内嵌广告 -------------------------------------------------
# 广告片段一旦命中就整段删掉，再用 cleanup_fragments 收尾
_INLINE_RAW = [
    # URL 与域名
    r"https?://[^\s，。！？、；;：:）)】」』\"']+",
    r"(?<![A-Za-z0-9])www\.[A-Za-z0-9._-]+\.[A-Za-z]{2,}[^\s，。！？、；;）)】]*",
    r"(?<![A-Za-z0-9])[A-Za-z0-9-]{2,}\.(?:com|net|org|cc|cn|la|info|xyz|top|vip|me|tv|co|biz)\b"
    r"[^\s，。！？、；;）)】]*",
    # 手机版引导
    r"[（(【\[]?\s*(?:手机|移动)(?:版|用户|端)?(?:请|可|用户)?(?:浏览|访问|阅读)[^。！？\n]{0,35}[）)】\]]?",
    r"[（(【\[]?\s*(?:手机|移动)版阅读[^。！？\n]{0,25}[）)】\]]?",
    # 记住 / 收藏本站
    r"[，,、；;：:]?\s*(?:请|务必|一定要?|烦请|劳烦)?(?:记住|收藏|保存)(?:一下)?"
    r"(?:本站|本书|本网站|本站网址|本站域名|本站地址|本书网址)[^。！？\n]{0,35}",
    r"[（(【\[]?\s*(?:天才|一秒|一秒鐘|一秒钟)?\s*一秒?记住[^。！？\n]{0,35}[）)】\]]?",
    # 换域名
    r"[（(【\[]?\s*(?:本站|网站)(?:域名|网址|地址)?(?:已)?(?:更换|换新|变更|迁移)"
    r"[^。！？\n]{0,35}[）)】\]]?",
    r"[（(【\[]?\s*(?:最新|最快|新)(?:网址|域名|地址)[：:]?[^。！？\n]{0,35}[）)】\]]?",
    # 站名口号
    r"[（(【\[]?\s*(?:笔趣阁|顶点小说|无弹窗|免费阅读全文|第一时间更新|更新最快)"
    r"[^。！？\n]{0,20}[）)】\]]?",
    # 搜索引擎引导（必须带冒号，避免吞正文）
    r"[（(【\[]?\s*(?:百度|搜狗|谷歌|UC)(?:搜索)?[：:][^。！？\n]{0,25}[）)】\]]?",
    # 章节未完 / 完
    r"[（(【\[]?\s*(?:本章|全文)未完[^。！？\n）)】\]]{0,18}[）)】\]]?",
    r"[（(【\[]?\s*(?:本章|全文)完[）)】\]]?",
    # 求票 / 公众号 / 提供方
    r"[（(【\[]?\s*(?:求收藏|求推荐|求月票|求订阅|求打赏|求票票?|码字不易)"
    r"[^。！？\n]{0,20}[）)】\]]?",
    r"[（(【\[]?\s*(?:关注|添加)(?:微信)?公众号[^。！？\n]{0,25}[）)】\]]?",
    r"[（(【\[]?\s*[^。！？\n]{0,10}(?:提供|整理|发布)(?:章节|小说|全文)[）)】\]]?",
    # 试读/引流
    r"您?当[前下]浏览的是?试读[^。！？\n]{0,20}",
    r"(?:更[多精]彩|完整版|后续内容)尽在[^\s。！？\n]{0,25}[。！？]?",
    r"一键收藏[，,]?\s*随时畅读[。！？]?",
    r"您观看的内容不完整[^。！？\n]{0,10}",
    r"前往[^\s，。！？\n]{1,20}[，,]?\s*首发网[。！？]?",
    r"搜索书名继续阅读[^。！？\n]{0,20}",
    # 正文首句被站点前缀粘连（"热门推荐：罗越国…"），只剥前缀留正文
    r"^(?:热门推荐|推荐阅读|相关推荐|本书链接|本书地址|笔名|首发)[：:]\s*",
]
INLINE_AD_RES = [re.compile(p) for p in _INLINE_RAW]

# 删除广告后残留的标点碎片
FRAGMENT_RULES = [
    (re.compile(r"[（(【\[]\s*[）)】\]]"), ""),      # 空括号
    (re.compile(r"[，、；;：:]{2,}"), "，"),
    (re.compile(r"[，、；;：:]\s*。"), "。"),
    (re.compile(r"。{2,}"), "。"),
    (re.compile(r"^\s*[，。、；;：:]+"), ""),
    (re.compile(r"[，、；;：:]+\s*$"), ""),
    (re.compile(r"[ \t]{2,}"), " "),
]


def cleanup_fragments(text: str) -> str:
    for pat, repl in FRAGMENT_RULES:
        text = pat.sub(repl, text)
    return text.strip()


def strip_inline_ads(line: str) -> str:
    """删掉段落内嵌的广告片段，保留正文；广告占比过高则整段丢弃。

    注意：只有确实命中广告时才做标点收尾。没命中的行原样返回，
    否则会把正文里因 <br> 断在逗号处的句子误伤。
    """
    original = line
    out = line
    changed = False
    for pat in INLINE_AD_RES:
        new = pat.sub("", out)
        if new != out:
            changed = True
            out = new

    if not changed:
        return original

    out = cleanup_fragments(out)
    if not out:
        return ""
    # 只剩标点（例如广告句被删后留下"！！！"），视为空段
    if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", out):
        return ""
    # 删掉一大半说明这段本来就是广告，整段不要
    if len(original) > 40 and len(out) < len(original) * 0.45:
        return ""
    return out


# ---- 第 3 层：重复水印 ---------------------------------------------------
def drop_repeated_lines(lines: list[str]) -> list[str]:
    """同一行被灌 4 次以上、且不是长段落 -> 判为水印广告，只保留第一次。"""
    counts = Counter(lines)
    seen: set[str] = set()
    out: list[str] = []
    for ln in lines:
        if counts[ln] >= 4 and len(ln) < 100:
            if ln in seen:
                continue
            seen.add(ln)
        out.append(ln)
    return out


MAX_LINE_CHARS = 260   # 单行超过这个长度，基本可判定为"整章没分段"
SEG_TARGET_CHARS = 95  # 重切后的目标段长

SENT_SPLIT_RE = re.compile(r"(?<=[。！？!?…”」』])")


def repack_long_line(line: str) -> list[str]:
    """把挤成一行的长文本按句切开，再按目标长度重组成自然段。"""
    sents = [s for s in SENT_SPLIT_RE.split(line) if s.strip()]
    if len(sents) <= 1:
        return [line]
    out: list[str] = []
    buf = ""
    for s in sents:
        buf += s
        if len(buf) >= SEG_TARGET_CHARS:
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def clean_body(raw: str, title: str = "") -> str:
    """正文清洗主流程。

    顺序很关键：先修未分段的长文（把整章切成自然段），再逐段除广告。
    反过来的话，广告正则要在上千字的长串上跑，既慢又容易越界吞正文。
    """
    lines = normalize_lines(raw)

    # 去掉正文首尾重复的章节标题行
    if title:
        t = re.sub(r"\s+", "", title)
        while lines and re.sub(r"\s+", "", lines[0]) == t:
            lines.pop(0)
        while lines and re.sub(r"\s+", "", lines[-1]) == t:
            lines.pop()

    # 1) 修复未分段长文
    segs: list[str] = []
    for ln in lines:
        if len(ln) > MAX_LINE_CHARS:
            segs.extend(repack_long_line(ln))
        else:
            segs.append(ln)

    # 2) 整行噪声 + 段内嵌广告
    kept: list[str] = []
    for ln in segs:
        if is_noise_line(ln):
            continue
        cleaned = strip_inline_ads(ln)
        if cleaned and not is_noise_line(cleaned):
            kept.append(cleaned)

    # 3) 重复水印
    kept = drop_repeated_lines(kept)

    # 4) 修复被 <br> 从句子中间切断的段落：中文段落不会以逗号收尾
    merged: list[str] = []
    for ln in kept:
        if merged and re.search(r"[，、；;：:]$", merged[-1]) and len(merged[-1]) < 400:
            merged[-1] += ln
        else:
            merged.append(ln)

    return "\n".join(merged).strip()


def indent_paragraphs(body: str) -> str:
    """中文正文段落缩进两格（可选，默认开启）。"""
    lines = []
    for ln in body.split("\n"):
        ln = ln.strip()
        if not ln:
            continue
        lines.append("\u3000\u3000" + ln)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 选择器（支持 tag / #id / .class / tag.class / tag#id）
# ---------------------------------------------------------------------------
SEL_RE = re.compile(r"^(?P<tag>[a-zA-Z][\w-]*)?(?:#(?P<id>[\w-]+))?(?:\.(?P<cls>[\w-]+))?$")


def matches_selector(node: Node, sel: str) -> bool:
    sel = sel.strip()
    if not sel:
        return False
    parts = [p.strip() for p in sel.split(",") if p.strip()]
    for p in parts:
        m = SEL_RE.match(p)
        if not m:
            continue
        tag, sid, scls = m.group("tag"), m.group("id"), m.group("cls")
        if tag and node.tag != tag.lower():
            continue
        if sid and node.id != sid:
            continue
        if scls and scls not in node.cls.split():
            continue
        return True
    return False


def select_first(root: Node, sel: str) -> Node | None:
    if not sel:
        return None
    for n in root.iter():
        if n is not root and matches_selector(n, sel):
            return n
    return None


def select_all(root: Node, sel: str) -> list[Node]:
    return [n for n in root.iter() if n is not root and matches_selector(n, sel)]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
try:
    import requests  # type: ignore
    _SESSION = requests.Session()
    _SESSION.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    HAS_REQUESTS = True
except Exception:
    _SESSION = None
    HAS_REQUESTS = False


class FetchError(Exception):
    pass


META_CHARSET_RE = re.compile(rb"""charset\s*=\s*["']?\s*([\w-]+)""", re.I)


def _try_decode(content: bytes, enc: str) -> str | None:
    try:
        text = content.decode(enc, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return None
    bad = text.count("\ufffd")
    return text if bad / max(len(text), 1) < 0.02 else None


def _decode(content: bytes, header_charset: str | None) -> str:
    """编码探测：header -> <meta charset> 声明 -> charset_normalizer -> 兜底。

    中文小说站大量使用 GBK/GB2312，且服务器常常不发 charset，
    所以优先信任页面内的 meta 声明（解码后校验乱码率）。
    """
    # 收集声明编码；gb2312/gbk 一律升级到 gb18030（超集，兼容「濛」等生僻字）。
    # 坑：站点 header 常写 gb2312 而 meta 写 gbk，若直接信 header，
    # errors="replace" 只会产生极少数替换符（乱码率 < 2% 阈值）从而被误接受。
    candidates: list[str] = []
    if header_charset:
        hc = header_charset.lower().strip()
        if hc in ("gb2312", "gbk"):
            hc = "gb18030"
        candidates.append(hc)

    m = META_CHARSET_RE.search(content[:4096])
    if m:
        declared = m.group(1).decode("ascii", errors="ignore").lower()
        if declared in ("gb2312", "gbk"):
            declared = "gb18030"  # 超集，兼容生僻字
        if declared not in candidates:
            candidates.append(declared)

    # 零替换符的候选优先返回；退化时才接受「少量乱码」的第一个候选。
    fallback: str | None = None
    for enc in candidates:
        got = _try_decode(content, enc)
        if got is None:
            continue
        if "\ufffd" not in got:
            return got
        if fallback is None:
            fallback = got
    if fallback is not None:
        return fallback

    try:
        from charset_normalizer import from_bytes
        best = from_bytes(content).best()
        if best is not None:
            return str(best)
    except Exception:
        pass

    for enc in ("utf-8", "gb18030", "big5", "latin-1"):
        got = _try_decode(content, enc)
        if got is not None:
            return got
    return content.decode("utf-8", errors="replace")


def fetch(url: str, timeout: int = 20, retries: int = 3) -> str:
    last_err = None
    for attempt in range(retries):
        try:
            if HAS_REQUESTS:
                resp = _SESSION.get(url, timeout=timeout, allow_redirects=True)
                resp.raise_for_status()
                raw = resp.content
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return _decode(raw, resp.encoding if resp.encoding != "ISO-8859-1" else None)

            req = Request(url, headers={
                "User-Agent": UA,
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept-Encoding": "gzip, deflate",
            })
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = resp.headers.get("Content-Encoding", "").lower()
                if "gzip" in enc:
                    raw = gzip.decompress(raw)
                elif "deflate" in enc:
                    try:
                        raw = zlib.decompress(raw)
                    except zlib.error:
                        raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                ctype = resp.headers.get_content_charset()
                return _decode(raw, ctype)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt < retries - 1:
                time.sleep(1.2 * (attempt + 1) + random.uniform(0, 0.6))
    raise FetchError(f"{url} -> {last_err}")


# ---------------------------------------------------------------------------
# 章节发现
# ---------------------------------------------------------------------------
CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9}
CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}

CHAPTER_TEXT_RE = re.compile(r"第\s*[0-9０-９零〇一二三四五六七八九十百千万两]{1,10}\s*[章节回卷集篇话]")
NUMERIC_TEXT_RE = re.compile(r"^\s*[0-9０-９]{1,5}\s*[、.．:：)）]")

CHAPTER_CONTAINER_HINTS = (
    "list", "chapter", "catalog", "catelog", "mulu", "dir", "section-list",
    "volume", "book-list", "article-list", "index", "zj", "ml",
)

NAV_EXACT = {
    "首页", "书架", "我的书架", "排行榜", "排行", "书库", "全部小说", "完本小说",
    "完本", "连载", "分类", "登录", "注册", "搜索", "返回", "目录", "章节目录",
    "上一章", "下一章", "上一页", "下一页", "加入书签", "投推荐票", "最新更新",
    "阅读记录", "网站地图", "作者专区", "手机版", "电脑版", "txt下载", "TXT下载",
    "查看更多", "更多", "展开", "收起", "提交", "评论", "书评", "简介", "作者",
}

NAV_CONTAINS = ("上一章", "下一章", "上一页", "下一页", "返回目录", "加入书签",
                "投推荐票", "全部小说", "排行榜", "最新章节列表")


def is_nav_text(text: str) -> bool:
    t = text.strip()
    if t in NAV_EXACT:
        return True
    return any(w in t for w in NAV_CONTAINS)


def url_skeleton(url: str) -> str:
    """把 URL 中的数字统一换成 N，用于识别"同一批"章节链接。

    /b2/1.html 与 /b2/6.html -> /b2/N.html（同族）
    /list、/top、/           -> 各自独立（异族，会被自然排除）
    """
    p = urlparse(url)
    path = re.sub(r"\d+", "N", p.path)
    query = re.sub(r"\d+", "N", p.query)
    return f"{p.netloc}|{path}|{query}"


def collect_links(root: Node, base_url: str) -> list[tuple[str, str, Node]]:
    """返回 [(绝对URL, 锚文本, 父节点)]，过滤空链接与导航词。"""
    out = []
    for a in root.find_all("a"):
        href = a.get("href").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        text = re.sub(r"\s+", " ", node_text(a)).strip()
        if not text or len(text) > 80:
            continue
        if is_nav_text(text):
            continue
        out.append((urljoin(base_url, href), text, a.parent))
    return out


def cn_to_int(s: str) -> int | None:
    """把中文/阿拉伯章节序号转成整数，失败返回 None。"""
    s = s.strip()
    if not s:
        return None
    s = s.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if s.isdigit():
        return int(s)
    total, section, number = 0, 0, 0
    for ch in s:
        if ch in CN_NUM:
            number = CN_NUM[ch]
        elif ch in CN_UNIT:
            unit = CN_UNIT[ch]
            if unit == 10000:
                total += (section + number) * unit
                section = 0
            else:
                section += (number or 1) * unit
            number = 0
        else:
            return None
    return total + section + number


def chapter_index(label: str) -> int | None:
    m = re.search(r"第\s*([0-9０-９零〇一二三四五六七八九十百千万两]{1,10})\s*[章节回卷集篇话]", label)
    if m:
        return cn_to_int(m.group(1))
    m = re.match(r"^\s*([0-9０-９]{1,5})\s*[、.．:：)）]", label)
    if m:
        return int(m.group(1).translate(str.maketrans("０１２３４５６７８９", "0123456789")))
    return None


SPECIAL_HEAD_RE = re.compile(r"^(楔子|序章|序言|引子|前言|番外|后记|尾声|终章|附录)")


def looks_like_chapter(text: str) -> bool:
    return bool(CHAPTER_TEXT_RE.search(text) or NUMERIC_TEXT_RE.match(text)
                or SPECIAL_HEAD_RE.match(text))


def order_chapters_by_number(chapters: list[tuple[str, str]]) -> list[tuple[str, str]] | None:
    """按章节序号去重并排序。

    针对"顶部最新章节预览 + 下方正文目录"的两段式目录：同 URL 会出现两次，
    预览区在倒序、正文区在正序。直接按页面顺序或按首次出现去重都会错乱。
    这里改为按序号归并，同序号保留页面上位置更靠后的一条（正文目录那份）。

    返回 None 表示序号不可靠，调用方应退回其他策略。
    """
    parsed = [(chapter_index(t), i, u, t) for i, (u, t) in enumerate(chapters)]
    nums = [n for n, _, _, _ in parsed if n is not None]
    if len(nums) < max(5, len(chapters) * 0.6):
        return None

    best: dict[int, tuple[int, str, str]] = {}
    for n, i, u, t in parsed:
        if n is None:
            continue
        best[n] = (i, u, t)   # 后出现的覆盖先出现的

    body = [best[k] for k in sorted(best)]
    # 楔子/序章/番外这类无序号章节排在最前，保留原顺序
    head = sorted((i, u, t) for n, i, u, t in parsed
                  if n is None and SPECIAL_HEAD_RE.match(t.strip()))

    return [(u, t) for _, u, t in head] + [(u, t) for _, u, t in body]


def _links_in(node: Node, base_url: str) -> list[tuple[str, str]]:
    out = []
    for a in node.find_all("a"):
        href = a.get("href", "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        text = re.sub(r"\s+", " ", node_text(a)).strip()
        if not text or len(text) > 80 or is_nav_text(text):
            continue
        out.append((urljoin(base_url, href), text))
    return out


def _largest_url_family(pool: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """按 URL 骨架聚类，返回最大的一族（保留原始顺序）。"""
    families: dict[str, list[tuple[str, str]]] = {}
    order: list[str] = []
    for url, text in pool:
        key = url_skeleton(url)
        if key not in families:
            families[key] = []
            order.append(key)
        families[key].append((url, text))
    if not families:
        return []
    return max(families.values(), key=len)


def find_chapters(root: Node, base_url: str) -> list[tuple[str, str]]:
    """从目录页解析章节列表，返回 [(url, 标题)]，按页面顺序、已去重。

    识别优先级：
      A. 常见目录容器（class/id 含 list/chapter/catalog…）内的链接
      B. URL 路径骨架聚类 —— 章节链接通常共享 /book/N/N.html 这类结构，
         导航链接（/list、/top）自然被分到别的簇里
      C. 按父容器分组，取"像章节"链接最多的一组
      D. 同源全量兜底（交给 --probe 人工确认）
    """
    links = collect_links(root, base_url)
    if not links:
        return []

    candidates: list[tuple[str, str]] = []

    # --- A: 目录容器 ---
    best_box, best_score = None, 0
    for node in root.iter():
        if node.tag not in ("div", "ul", "ol", "dl", "table", "section", "article",
                            "tbody", "td", "main", "nav", "body"):
            continue
        ident = (node.id + " " + node.cls).lower()
        if not ident.strip():
            continue
        hint = sum(1 for h in CHAPTER_CONTAINER_HINTS if h in ident)
        if not hint:
            continue
        inner = [a for a in node.find_all("a")]
        if len(inner) < 3:
            continue
        score = len(inner) + hint * 5
        if score > best_score:
            best_box, best_score = node, score

    if best_box is not None:
        box_links = _links_in(best_box, base_url)
        # 容器内也做一次骨架聚类，剔掉容器里混着的"推荐/广告"链接
        fam = _largest_url_family(box_links)
        candidates = fam if len(fam) >= 3 else box_links

    # --- B: URL 骨架聚类 ---
    if len(candidates) < 3:
        fam = _largest_url_family([(u, t) for u, t, _ in links])
        if len(fam) >= 3:
            candidates = fam

    # --- C: 父容器分组 ---
    if len(candidates) < 3:
        groups: dict[int, list[tuple[str, str]]] = {}
        for url, text, parent in links:
            if not looks_like_chapter(text):
                continue
            groups.setdefault(id(parent), []).append((url, text))
        if groups:
            best = max(groups.values(), key=len)
            if len(best) >= 3:
                candidates = best

    # --- D: 同源兜底 ---
    if len(candidates) < 3:
        host = urlparse(base_url).netloc
        pool = [(u, t) for u, t, _ in links
                if not urlparse(u).netloc or urlparse(u).netloc == host]
        if len(pool) >= 5:
            candidates = pool

    # 去重：按 (URL, 标题) 二元组。
    # 不能只按 URL —— 有些站点会把相邻两章的 href 写成同一个（源站 bug），
    # 只按 URL 去重会直接丢掉一章；而"顶部预览 + 正文目录"的同一章，
    # URL 和标题都相同，仍会被正确合并。
    seen: set[tuple[str, str]] = set()
    uniq: list[tuple[str, str]] = []
    for url, text in candidates:
        key = (url.split("#")[0].rstrip("/"), re.sub(r"\s+", "", text))
        if key in seen:
            continue
        seen.add(key)
        uniq.append((url.split("#")[0], text))

    # 优先按章节序号归并（可处理两段式目录 + 倒序目录）
    ordered = order_chapters_by_number(uniq)
    if ordered is not None:
        return repair_duplicate_chapter_urls(ordered)

    # 序号不可靠时，退回"整体倒序"检测
    if len(uniq) >= 8:
        idx = [chapter_index(t) for _, t in uniq[:40]]
        pairs = [(a, b) for a, b in zip(idx, idx[1:]) if a is not None and b is not None]
        if pairs:
            desc = sum(1 for a, b in pairs if a > b)
            asc = sum(1 for a, b in pairs if a < b)
            if desc > asc * 2:
                uniq.reverse()

    return repair_duplicate_chapter_urls(uniq)


def shift_url_number(url: str, delta: int) -> str | None:
    """把 URL 里最后一个数字串平移 delta，用于推测相邻章节的真实地址。"""
    nums = list(re.finditer(r"\d+", url))
    if not nums:
        return None
    last = nums[-1]
    try:
        new_num = str(int(last.group()) + delta)
    except ValueError:
        return None
    return url[:last.start()] + new_num + url[last.end():]


# 推测出的 URL -> 原始 URL，抓取失败时回退用
_URL_FALLBACK: dict[str, str] = {}


def repair_duplicate_chapter_urls(chapters: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """修复"相邻两章指向同一个 URL"的源站错误。

    现象：目录里第 4 章和第 5 章的 href 完全相同，照抓会得到两份一样的正文。
    做法：同一 URL 被两个不同序号引用时，按序号差平移 URL 末尾数字
    （章节页地址通常连续递增）。推测的地址若抓取失败，会自动回退到原 URL。
    """
    seen: dict[str, int] = {}
    out: list[tuple[str, str]] = []
    for url, text in chapters:
        n = chapter_index(text)
        if n is not None and url in seen:
            delta = n - seen[url]
            if 0 < abs(delta) <= 20:
                guess = shift_url_number(url, delta)
                if guess and guess not in seen:
                    _URL_FALLBACK[guess] = url   # 推测失败时回退
                    url = guess
        if n is not None:
            seen[url] = n
        out.append((url, text))
    return out


# ---------------------------------------------------------------------------
# 正文提取
# ---------------------------------------------------------------------------
CONTENT_ID_HINTS = (
    "content", "chaptercontent", "chapter-content", "readcontent", "read-content",
    "booktext", "book_text", "booktxt", "article", "txt", "text", "nr1", "nr",
    "zhangjie", "neirong", "showtxt", "htmlcontent", "acontent", "contents",
)

CANDIDATE_TAGS = {"div", "article", "section", "td", "main", "p", "pre"}

PUNCT_RE = re.compile(r"[，。！？；：“”‘’、…—,.!?;:\"']")


def score_content_node(node: Node) -> float:
    raw = node_text(node)
    plain = re.sub(r"\s+", "", raw)
    n = len(plain)
    if n < 100:
        return -1.0

    link_len = link_text_length(node)
    link_density = link_len / max(n, 1)
    if link_density > 0.4:
        return -1.0

    punct = len(PUNCT_RE.findall(raw))
    punct_ratio = punct / max(n, 1)
    if punct_ratio < 0.02:  # 几乎没标点，多半是菜单/列表
        return -1.0

    blocks = sum(1 for c in node.children if isinstance(c, Node) and c.tag in ("p", "br", "div"))
    blocks += raw.count("\n")

    score = n * (1.0 - link_density * 2.2)
    score *= 0.85 + min(punct_ratio, 0.12) * 3.0
    if node.tag in ("article", "main", "pre"):
        score *= 1.25
    if blocks >= 2:
        score *= 1.1

    ident = (node.id + " " + node.cls).lower()
    if any(h in ident for h in CONTENT_ID_HINTS):
        score *= 1.6
    # 明显是整站外框的容器，降权
    if any(bad in ident for bad in ("nav", "menu", "header", "footer", "comment",
                                    "recommend", "sidebar", "breadcrumb", "footer")):
        score *= 0.35
    return score


def extract_content(root: Node, url: str = "", selector: str = "") -> str:
    """从章节页提取正文文本（未做广告清洗）。"""
    # 1) 手动指定选择器优先
    if selector:
        node = select_first(root, selector)
        if node is not None:
            return node_text(node, skip_links=True)

    # 2) 常见 id/class 直接命中（取文本最长的那个，避免命中标题区）
    hinted: list[tuple[int, Node]] = []
    for node in root.iter():
        if node.tag in SKIP_TAGS or node.tag in ("body", "html"):
            continue
        ident = (node.id + " " + node.cls).lower()
        if not ident.strip():
            continue
        if any(h == node.id.lower() or (h in ident and len(node.id) + len(node.cls) < 40)
               for h in CONTENT_ID_HINTS):
            plain = re.sub(r"\s+", "", node_text(node))
            if len(plain) >= 120:
                hinted.append((len(plain), node))
    if hinted:
        hinted.sort(key=lambda x: x[0], reverse=True)
        return node_text(hinted[0][1], skip_links=True)

    # 3) 打分择优
    scored: list[tuple[float, Node]] = []
    for node in root.iter():
        if node.tag not in CANDIDATE_TAGS:
            continue
        s = score_content_node(node)
        if s > 0:
            scored.append((s, node))

    if not scored:
        # 4) 最后兜底：整个 body
        body = select_first(root, "body") or root
        return node_text(body, skip_links=True)

    scored.sort(key=lambda x: x[0], reverse=True)
    return node_text(scored[0][1], skip_links=True)


def page_title(root: Node) -> str:
    for tag in ("h1", "title"):
        node = select_first(root, tag)
        if node is not None:
            t = re.sub(r"\s+", " ", node_text(node)).strip()
            if t:
                return t
    return ""


BOOK_SUFFIX_RE = re.compile(
    r"(最新章节|最新章節|全文阅读|全文閱讀|无弹窗|無彈窗|免费阅读|免費閱讀|"
    r"章节目录|章節目錄|小说|小說|txt下载|TXT下载|在线阅读|笔趣阁|顶点)+$"
)


def book_name_from(title: str, chapters: list[tuple[str, str]]) -> str:
    """从页面 title 或章节名反推书名。"""
    if title:
        # 常见形式："书名_第1章 xxx_站名" / "书名 - 站名" / "书名最新章节_站名"
        head = re.split(r"[_\-|｜—–]", title)[0].strip()
        head = re.sub(r"[（(].*?[）)]", "", head).strip()
        for _ in range(3):  # 后缀可能叠加，反复剥离
            new = BOOK_SUFFIX_RE.sub("", head).strip()
            if new == head:
                break
            head = new
        if head and len(head) <= 40:
            return head
    # 退而求其次：从章节标题里挖书名（少见），否则用首章名兜底
    return "未命名小说"


# ---------------------------------------------------------------------------
# 抓取主流程
# ---------------------------------------------------------------------------
def safe_filename(name: str, fallback: str = "novel") -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip(" .")
    return (name or fallback)[:80]


NOVEL_DIR_NAME = "抓取的小说"


def novel_out_dir() -> str:
    """成品统一目录：--out-dir > 环境变量 NOVEL_OUT_DIR > 当前目录下的「抓取的小说」。

    小说 TXT 只放这里，脚本、技能包、分章缓存等中间文件一律留在外面。
    """
    return os.environ.get("NOVEL_OUT_DIR") or os.path.join(os.getcwd(), NOVEL_DIR_NAME)


def novel_cache_dir(out_path: str) -> str:
    """分章缓存放到成品目录之外，避免小说文件夹里混入 .parts 之类中间文件。"""
    root = os.environ.get("NOVEL_CACHE_DIR") or os.path.join(os.getcwd(), "_novel_cache")
    return os.path.join(root, safe_filename(os.path.basename(out_path) or "novel"))


# 源站把正文撤下、只留引流提示的占位页（常见于"内容已迁移"型站点）
PLACEHOLDER_RE = re.compile(
    r"(内容已(转移|搬迁|迁移|删除)|已搬迁|已转移至|完整版内容|手动输入|点击阅读完整版|"
    r"无删减|提供无删减|本书已下架|章节已删除|内容正在(审核|处理)|请(前往|移步)|"
    r"试读|更多精彩尽在|一键收藏|内容不完整|首发网|搜索书名继续阅读)"
)


# ---------------------------------------------------------------------------
# 自动找源：只给书名，自己上网找一个能抓的站
# ---------------------------------------------------------------------------
# 查询模板：单条查询召回有限，换着关键词问才能覆盖不同站群
SEARCH_TEMPLATES = (
    "{n} 全文阅读",
    "{n} 最新章节列表",
    "{n} 笔趣阁",
    "{n} 无弹窗 免费阅读",
    "{n} 顶点小说",
    "{n} 小说 在线阅读",
    "{n} 69书吧",
)

# 付费正版站 / 影视资料站 / 网盘分享页：抓不到正文，直接排除
EXCLUDE_HOSTS = (
    "qidian.com", "readnovel.com", "xxsy.net", "hongxiu.com", "jjwxc.net",
    "17k.com", "zongheng.com", "ciweimao.com", "sfacg.com", "yuanchuang",
    "bilibili.com", "viu.com", "iqiyi.com", "youku.com", "mgtv.com",
    "baidu.com", "zhihu.com", "douban.com", "github.com", "gitee.com",
    "anibk.com", "moviewiser.com", "agsfi.cn", "weibo.com",
    # 字典/百科站：书名冷门时必应会退化成"逐字词典检索"，返回一堆这类垃圾
    "zdic.net", "hanyuguoxue.com", "hgcha.com", "chagushici.com",
    "gushici.net", "wiktionary.org", "shidianguji.com", "bdzss.com",
    "moe.edu.tw", "mcmod.cn", "minecraft.wiki", "yuanli.net.cn", "zdict",
)

TOC_LINK_WORDS = ("目录", "目錄", "章节目录", "章節目錄", "全部章节", "全部章節",
                  "返回目录", "查看目录", "章节列表", "章節列表", "最新章节", "最新章節")


def normalize_novel_name(raw: str) -> str:
    """书名规整：去书名号、去多余尾巴，留下真正的书名。"""
    s = re.sub(r"\s+", " ", raw).strip()
    s = s.strip("《》「」【】\"'“” ")
    s = re.sub(r"(小说|小說|全文阅读|全文閱讀|txt|TXT|下载|下載)+$", "", s).strip()
    return s or raw.strip()


def is_excluded_host(host: str) -> bool:
    h = host.lower()
    return any(bad in h for bad in EXCLUDE_HOSTS)


def bing_rss(query: str, timeout: int = 15) -> list[tuple[str, str]]:
    """Bing 的 RSS 输出：纯 XML、结构稳定，比抓 HTML 结果页可靠得多。"""
    url = ("https://cn.bing.com/search?q=" + quote(query) +
           "&format=rss&count=30")
    xml = fetch(url, timeout=timeout, retries=2)
    out: list[tuple[str, str]] = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        m_t = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item, re.S)
        m_l = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", item, re.S)
        if not (m_t and m_l):
            continue
        title = _unescape(m_t.group(1)).strip()
        link = _unescape(m_l.group(1)).strip()
        if link.startswith("http"):
            out.append((link, title))
    return out


def _unescape(s: str) -> str:
    return (s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
             .replace("&quot;", '"').replace("&#39;", "'"))


def query_variants(novel: str) -> list[str]:
    """书名的检索变体：完整名、去尾部标点、冒号后的副标题等。

    网文常见《仙侠：从箭术横推神魔世界！》这种"分类：主标题"结构，
    搜索引擎对带标点的整串常常召不回，拆开反而好使。
    """
    out: list[str] = []

    def add(s: str) -> None:
        s = s.strip(" 　《》「」【】\"'“”！!？?~～、,，。.")
        if len(s) >= 3 and s not in out:
            out.append(s)

    add(novel)
    for sep in ("：", ":", "，", ",", "｜", "|"):
        if sep in novel:
            head, tail = novel.split(sep, 1)
            add(tail)
            add(head)
    add(re.sub(r"[！!？?~～]+$", "", novel))
    return out


def _title_is_relevant(novel: str, variant: str, title: str) -> bool:
    """结果标题必须真的包含书名，才算命中。

    必应在查不到时会拿"逐字词典"结果凑数，不复核就会把字典站当成书源。
    """
    t = _norm_name(title)
    if not t:
        return False
    for n in (_norm_name(novel), _norm_name(variant)):
        if n and n in t:
            return True
        if n and _lcs_ratio(n, t[:len(n) * 2 + 10]) >= 0.9:
            return True
    return False


def search_candidates(novel: str, quiet: bool = False) -> list[tuple[str, str]]:
    """按书名变体 x 查询模板搜书源，返回 [(url, 标题)]，已按域名去重。"""
    seen_host: dict[str, tuple[str, str]] = {}
    variants = query_variants(novel)
    requests_made = requests_ok = 0
    for v in variants:
        for tpl in SEARCH_TEMPLATES[:3]:
            q = tpl.format(n=v)
            requests_made += 1
            try:
                items = bing_rss(q)
                requests_ok += 1
            except Exception:
                continue
            for url, title in items:
                host = urlparse(url).netloc.lower()
                if not host or is_excluded_host(host):
                    continue
                if not _title_is_relevant(novel, v, title):
                    continue
                prev = seen_host.get(host)
                if prev is None or _toc_likeness(url, title) > _toc_likeness(*prev):
                    seen_host[host] = (url, title)
            time.sleep(0.35)
    if requests_ok == 0 and requests_made:
        raise FetchError("搜索请求全部失败（网络不可用或必应被拦），请改用直接传 URL 的方式")
    cands = list(seen_host.values())
    if not quiet:
        print(f"      搜索去重后得到 {len(cands)} 个候选站点", flush=True)
    return cands


def _toc_likeness(url: str, title: str) -> int:
    """判断一条结果像不像"目录页"，用于同站择优。"""
    score = 0
    low = url.lower()
    if low.rstrip("/").endswith(("catalog", "list", "index.html", "index.htm")):
        score += 3
    if any(k in low for k in ("/book/", "/novel/", "/article/", "/info/", "/txt/")):
        score += 2
    if low.endswith("/") or re.search(r"/\d+/?$", low):
        score += 2
    if "目录" in title or "列表" in title or "全文" in title:
        score += 2
    if re.search(r"第[0-9一二三四五六七八九十百千零]+章", title):
        score -= 3          # 单章页，需要再跳目录
    return score


def toc_url_candidates(url: str, root: Node | None = None) -> list[str]:
    """给定一个页面，猜它的目录页地址（页面内链接 + URL 裁剪 + 常见后缀）。"""
    out: list[str] = []
    host = urlparse(url).netloc

    # 1) 页面里明确写着"目录"的链接
    if root is not None:
        for a in root.find_all("a"):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:")):
                continue
            text = re.sub(r"\s+", "", node_text(a))
            if not text or len(text) > 12:
                continue
            if any(w in text for w in TOC_LINK_WORDS):
                u = urljoin(url, href)
                if urlparse(u).netloc == host and u.split("#")[0] != url.split("#")[0]:
                    out.append(u.split("#")[0])

    # 2) URL 逐级上移：/a/b/123.html -> /a/b/
    base = url.split("#")[0].split("?")[0]
    if re.search(r"/[^/]+\.(html?|php|aspx)$", base):
        base = base.rsplit("/", 1)[0] + "/"
        out.append(base)
    trimmed = base.rstrip("/")
    for _ in range(2):
        if "/" not in trimmed:
            break
        trimmed = trimmed.rsplit("/", 1)[0]
        if trimmed.count("/") <= 2:
            break
        out.append(trimmed + "/")

    # 3) 常见目录后缀
    root_dir = base if base.endswith("/") else base + "/"
    for suffix in ("catalog", "list", "index.html", "chapters"):
        out.append(urljoin(root_dir, suffix))

    # 去重保序
    seen: set[str] = set()
    uniq: list[str] = []
    for u in out:
        if u in seen or u == url:
            continue
        seen.add(u)
        uniq.append(u)
    return uniq[:6]


def url_variants(url: str) -> list[str]:
    """入口页地址的常见变体：补斜杠、换协议、去尾斜杠。

    不少站（如 `/392_392665` 这类）缺尾斜杠会直接拒连或 404，补上就正常。
    """
    out = [url]
    base, _, tail = url.partition("#")
    if not re.search(r"\.(html?|php|aspx|jsp)$", base, re.I):
        if not base.endswith("/"):
            out.append(base + "/")
        else:
            out.append(base.rstrip("/"))
    if base.startswith("https://"):
        out.append("http://" + base[len("https://"):])
    elif base.startswith("http://"):
        out.append("https://" + base[len("http://"):])
    seen: set[str] = set()
    uniq: list[str] = []
    for u in out:
        if u in seen or not u:
            continue
        seen.add(u)
        uniq.append(u)
    return uniq


def fetch_entry(url: str, timeout: int = 15) -> tuple[str, str]:
    """读取入口页（目录页/首页），失败时自动试 URL 变体。返回 (html, 实际URL)。"""
    last: Exception | None = None
    for u in url_variants(url):
        try:
            return fetch(u, timeout=timeout, retries=1), u
        except Exception as exc:
            last = exc
    raise last if last else FetchError(f"打不开 {url}")


def extract_author(html: str) -> str:
    m = re.search(r"作\s*者[：:]\s*([^\s<|｜/\\]{2,20})", html[:20000])
    return m.group(1).strip() if m else ""


def _norm_name(s: str) -> str:
    return re.sub(r"[\s《》「」【】（）()：:·,，.。!！?？_\-—|｜/\\\"'“”]", "", s or "")


def _lcs_ratio(a: str, b: str) -> float:
    """最长公共子串占短串的比例，用于大致判断是不是同一本书。"""
    if not a or not b:
        return 0.0
    # 短串长度通常 <= 30，朴素 DP 足够
    m = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    best = 0
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                m[i][j] = m[i - 1][j - 1] + 1
                if m[i][j] > best:
                    best = m[i][j]
    return best / min(len(a), len(b))


def name_match_score(novel: str, *texts: str) -> float:
    """书名匹配度 0~1：完整包含记满分，高度重叠记部分分。"""
    n = _norm_name(novel)
    if not n:
        return 0.0
    best = 0.0
    for t in texts:
        tt = _norm_name(t)
        if not tt:
            continue
        if n in tt:
            return 1.0
        best = max(best, _lcs_ratio(n, tt))
    return best if best >= 0.85 else 0.0


def probe_source(cand: tuple[str, str], novel: str, sample: int = 2) -> dict | None:
    """探测单个候选站：能不能识别目录、章节多少、抽样正文是否是真人写的。"""
    url, search_title = cand
    host = urlparse(url).netloc
    info: dict = {
        "url": url, "host": host, "title": search_title, "chapters": 0,
        "author": "", "name_hit": 0.0, "book_name": "", "sample_lens": [], "placeholder": 0,
        "note": "", "score": 0.0,
    }
    try:
        html, used_url = fetch_entry(url, timeout=15)
    except Exception as exc:
        info["note"] = f"打不开（{type(exc).__name__}）"
        return None
    url = used_url
    info["url"] = url

    root = parse_html(html)
    chapters = find_chapters(root, url)
    used_url = url

    # 落到单章页时，先想办法跳到目录
    if len(chapters) < 3:
        for guess in toc_url_candidates(url, root):
            try:
                h2 = fetch(guess, timeout=12, retries=1)
            except Exception:
                continue
            r2 = parse_html(h2)
            ch2 = find_chapters(r2, guess)
            if len(ch2) >= 3:
                chapters, root, used_url = ch2, r2, guess
                info["url"] = guess
                html = h2
                break

    if len(chapters) < 3:
        info["note"] = "不是目录页/书已下架"
        return None

    info["chapters"] = len(chapters)
    info["author"] = extract_author(html)
    title_ = page_title(root)
    book_guess = book_name_from(title_, chapters)
    # 没给书名（只给了 URL）时不做书名判断，否则一律被当成"异书"
    info["name_hit"] = name_match_score(novel, book_guess, title_, search_title) if novel else 1.0
    info["book_name"] = book_guess

    # 抽样正文：首章 + 中间章，既验可读性也验"是不是只有前面几章"
    idxs = [0]
    if len(chapters) > 4 and sample > 1:
        idxs.append(len(chapters) // 2)
    for i in idxs[:sample]:
        cu, ct = chapters[i]
        try:
            h, cu = fetch_entry(cu, timeout=15)
            r = parse_html(h)
            raw = extract_content(r, cu)
            body = clean_body(raw, ct)
            info["sample_lens"].append(len(body))
            if PLACEHOLDER_RE.search(raw):
                info["placeholder"] += 1
        except Exception:
            info["sample_lens"].append(0)

    # ---- 打分 ----
    real = [b for b in info["sample_lens"] if b >= 300]
    if not real:
        # 抽样章一个字都抽不出来：要么防盗文，要么整站是采集站的空壳，不能选
        info["note"] = "抽样章抽不出正文"
        return None
    score = min(len(chapters), 2000) / 20.0          # 章节数，最多 100
    score += 60.0 * info["name_hit"]                  # 书名对得上才不会抓错书
    score += 40.0 * (len(real) / max(1, len(info["sample_lens"])))
    score -= 45.0 * info["placeholder"]
    if info["name_hit"] <= 0:
        # 书名对不上大概率是续集/同人/异书（例如搜"凡人修仙传"搜到"凡人修仙之仙界篇"），
        # 章节再多也不能选，直接压到同名源之后
        score -= 150.0
    if any(k in host for k in ("biqu", "bqg", "quge", "shu", "novel", "xsw", "xs")):
        score += 5.0
    info["score"] = round(score, 1)
    return info


def rank_sources(cands: list[tuple[str, str]], novel: str, workers: int = 6,
                 max_probe: int = 10, quiet: bool = False) -> list[dict]:
    """并行探测候选站，按评分从高到低返回可用源。"""
    probe_list = cands[:max_probe]
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(probe_list) or 1))) as ex:
        futs = {ex.submit(probe_source, c, novel): c for c in probe_list}
        for fut in as_completed(futs):
            try:
                r = fut.result()
            except Exception:
                r = None
            if r:
                results.append(r)
    results.sort(key=lambda d: (d["name_hit"] >= 0.999, d["score"], d["chapters"]),
                 reverse=True)
    return results


def print_sources(ranked: list[dict], novel: str) -> None:
    if not ranked:
        print("   ⚠️  没有探测到可抓的源", flush=True)
        return
    print(f"\n   书名：{novel}")
    print("   " + "-" * 72)
    print(f"   {'#':<3}{'站点':<26}{'章节':>6}{'书名':>7}{'抽样正文':>10}{'评分':>7}")
    print("   " + "-" * 72)
    for i, s in enumerate(ranked, 1):
        lens = "/".join(f"{b}" for b in s["sample_lens"]) or "-"
        tag = ""
        if s["placeholder"]:
            tag += "  ⚠占位页"
        if s["name_hit"] <= 0:
            tag += "  ×异书"
        print(f"   {i:<3}{s['host'][:25]:<26}{s['chapters']:>6}"
              f"{s['name_hit'] * 100:>6.0f}%{lens:>10}{s['score']:>7}{tag}")
        if s["author"]:
            print(f"      作者：{s['author']}")
    print("   " + "-" * 72, flush=True)


def discover_sources(novel: str, workers: int = 6, quiet: bool = False) -> list[dict]:
    """给书名，联网搜索并探测，返回按评分排序的可用源列表。"""
    name = normalize_novel_name(novel)
    if not quiet:
        print(f"[1/3] 联网搜索书源：{name}", flush=True)
    cands = search_candidates(name, quiet=quiet)
    if not cands:
        raise FetchError(
            f"没搜到「{name}」的可用站点。\n"
            f"   冷门书名搜索引擎往往召回不准，建议换个书名（去掉「！」等标点、只留主标题）再试，"
            f"或直接把目录页 URL 传给我"
        )
    if not quiet:
        print(f"[2/3] 探测 {min(len(cands), 10)} 个候选站…", flush=True)
    ranked = rank_sources(cands, name, workers=workers, quiet=quiet)
    if not quiet:
        print_sources(ranked, name)
    if not ranked:
        raise FetchError(
            f"搜到了 {len(cands)} 个站，但没有一个能识别出章节目录。"
            f"可能都需要登录或用 JS 渲染，建议换书名或直接给目录页 URL"
        )
    return ranked


def fetch_one_chapter(args_tuple) -> tuple[int, str, str]:
    idx, url, title, selector, delay = args_tuple
    if delay:
        time.sleep(delay + random.uniform(0, delay))
    try:
        html, url = fetch_entry(url, timeout=20)
    except Exception:
        # 该 URL 是"纠正相邻章节链接"推测出来的，失败则退回原始地址
        fallback = _URL_FALLBACK.get(url)
        if not fallback:
            raise
        html, url = fetch_entry(fallback, timeout=20)
    root = parse_html(html)
    raw = extract_content(root, url, selector)
    body = clean_body(raw, title)
    if not body or len(body) < 30:
        # 区分"站点撤了正文"和"脚本抽错了"，前者重跑也没用
        if PLACEHOLDER_RE.search(raw):
            raise FetchError("占位页·源站已撤下正文")
        raise FetchError("正文过短/为空")
    return idx, title, body


_TITLE_PUNCT_RE = re.compile(r"[^\u4e00-\u9fff0-9A-Za-z ]+")


def clean_chapter_title(title: str) -> str:
    """章节标题只留中英文数字与空格，供 TXT 阅读器稳定识别。

    多数阅读器把含 ？！，…() 等标点的「第N章 …」行判成正文句子而不注册进
    自动目录：实测 944 章的成品只显示 681 章，缺的全是带问号/感叹号的标题。
    """
    return re.sub(r"\s+", " ", _TITLE_PUNCT_RE.sub(" ", title.strip())).strip()


def grab(url: str, out_path: str, *, start: int = 1, end: int | None = None,
         workers: int = 4, delay: float = 0.2, limit: int | None = None,
         content_selector: str = "", chapter_selector: str = "",
         indent: bool = True, keep_parts: bool = True,
         probe_only: bool = False, with_toc: bool = False,
         chapter_rule: bool = False, keep_title_punct: bool = False,
         book_name: str = "") -> str:
    print(f"[1/4] 正在读取页面：{url}", flush=True)
    html, url = fetch_entry(url)
    root = parse_html(html)
    page_title_ = page_title(root)

    # --- 若用户指定了章节选择器，直接按其取链接 ---
    chapters: list[tuple[str, str]] = []
    if chapter_selector:
        for a in select_all(root, chapter_selector):
            href = a.get("href", "").strip()
            if not href or href.startswith(("#", "javascript:")):
                continue
            t = re.sub(r"\s+", " ", node_text(a)).strip()
            if t:
                chapters.append((urljoin(url, href), t))
    if not chapters:
        chapters = find_chapters(root, url)

    single_mode = len(chapters) < 3

    if probe_only:
        print(f"\n页面标题：{page_title_}")
        print(f"识别模式：{'单章页（正文直接提取）' if single_mode else '目录页'}")
        print(f"章节数量：{len(chapters)}")
        if chapters:
            print("\n前 5 条：")
            for u, t in chapters[:5]:
                print(f"  - {t}\n    {u}")
            if len(chapters) > 5:
                print(f"  ... 共 {len(chapters)} 条")
        if single_mode:
            body = clean_body(extract_content(root, url, content_selector), page_title_)
            preview = body[:400] if body else "（未提取到正文）"
            print(f"\n正文预览（前 400 字）：\n{preview}")
        return ""

    # --- 单章模式 ---
    if single_mode:
        body = clean_body(extract_content(root, url, content_selector), page_title_)
        text = f"{page_title_}\n\n{indent_paragraphs(body) if indent else body}\n"
        os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"✅ 单章已保存：{out_path}（{len(body)} 字）")
        return out_path

    # --- 多章：裁剪区间 ---
    total = len(chapters)
    if end is None:
        end = total
    end = min(end, total)
    if limit:
        end = min(end, start - 1 + limit)
    selected = chapters[start - 1:end]
    if not selected:
        raise SystemExit(f"区间为空：start={start}, end={end}, 总章数={total}")

    book = book_name.strip() or book_name_from(page_title_, chapters)
    print(f"[2/4] 书名：{book} | 共 {total} 章，本次抓取第 {start}–{end} 章（{len(selected)} 章）")

    # --- 缓存目录（断点续传）---
    cache_dir = novel_cache_dir(out_path)
    os.makedirs(cache_dir, exist_ok=True)

    tasks = []
    for i, (cu, ct) in enumerate(selected, start=start):
        cache_file = os.path.join(cache_dir, f"{i:05d}.txt")
        if os.path.exists(cache_file) and os.path.getsize(cache_file) > 120:
            continue
        tasks.append((i, cu, ct, content_selector, delay))

    print(f"[3/4] 待抓取 {len(tasks)} 章（已完成 {len(selected) - len(tasks)} 章，跳过）")

    done = 0
    failed: list[tuple[int, str, str]] = []
    if tasks:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(fetch_one_chapter, t): t for t in tasks}
            for fut in as_completed(futures):
                idx, ctitle, body = futures[fut][0], futures[fut][2], ""
                try:
                    idx, ctitle, body = fut.result()
                    if not body or len(body) < 30:
                        raise FetchError("正文过短/为空")
                    with open(os.path.join(cache_dir, f"{idx:05d}.txt"), "w", encoding="utf-8") as f:
                        f.write(body)
                except Exception as exc:  # noqa: BLE001
                    failed.append((idx, ctitle, str(exc)[:120]))
                done += 1
                pct = done * 100 // len(tasks)
                bar = "█" * (pct // 4) + "░" * (25 - pct // 4)
                print(f"\r      [{bar}] {pct:3d}%  {done}/{len(tasks)}", end="", flush=True)
        print()

    # --- 合并 ---
    print("[4/4] 合并中…")
    parts: list[str] = []
    toc: list[str] = []
    missing: list[int] = []

    header = f"{book}\n"
    parts.append(header)
    parts.append("")

    body_chunks: list[tuple[str, str]] = []
    for i, (cu, ct) in enumerate(selected, start=start):
        cache_file = os.path.join(cache_dir, f"{i:05d}.txt")
        if not os.path.exists(cache_file):
            missing.append(i)
            continue
        with open(cache_file, encoding="utf-8") as f:
            body = f.read().strip()
        if not body:
            missing.append(i)
            continue
        ct_out = ct if keep_title_punct else clean_chapter_title(ct)
        body_chunks.append((ct_out, body))
        toc.append(ct_out)

    # 源站有时把相邻两章指向同一页，抓回来正文一字不差 —— 明确告知，别静默吞掉
    dup_pairs: list[tuple[str, str]] = []
    for (t1, b1), (t2, b2) in zip(body_chunks, body_chunks[1:]):
        if b1 and b1 == b2:
            dup_pairs.append((t1, t2))

    # 默认不内嵌纯文本目录：多数 TXT 阅读器会扫描「第N章」开头的行自动生成书签，
    # 内嵌目录会让同一章号出现两次，点击目录时跳到开头的目录区而不是正文。
    # 需要纯文本目录时显式传 --with-toc，且目录行加缩进避免被误判为章节标题。
    if with_toc and toc:
        parts.append("【目录】（纯文本查看用；阅读器请用默认无目录版）")
        parts.extend("\u3000" + ct for ct in toc)
        parts.append("")
        parts.append("=" * 46)
        parts.append("")

    for ct, body in body_chunks:
        parts.append("")
        parts.append(ct)
        parts.append("")
        parts.append(indent_paragraphs(body) if indent else body)
        parts.append("")
        if chapter_rule:
            parts.append("-" * 20)
            parts.append("")

    text = "\n".join(parts).rstrip() + "\n"
    # 章间统一为两个空行：标题独立成行，阅读器识别最稳，也不留多余空白
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)

    if not keep_parts:
        for fn in os.listdir(cache_dir):
            try:
                os.remove(os.path.join(cache_dir, fn))
            except OSError:
                pass
        try:
            os.rmdir(cache_dir)
        except OSError:
            pass

    chars = len(re.sub(r"\s", "", text))
    print(f"\n✅ 完成：{out_path}")
    print(f"   章节 {len(body_chunks)}/{len(selected)} 章 | 约 {chars:,} 字 | {chars / 10000:.1f} 万字")

    ph = [f for f in failed if "占位页" in f[2]]
    other = [f for f in failed if "占位页" not in f[2]]
    ph_idx = {i for i, _, _ in ph}

    # 只有"确实能补回来"的缺失才提示重跑；源站撤稿的章节重跑也没用
    retryable = [m for m in missing if m not in ph_idx]
    if retryable:
        print(f"   ⚠️  缺失章节：{retryable[:20]}{' …' if len(retryable) > 20 else ''}")
        print("   重跑同一命令即可补齐（已抓章节有缓存）")
    if other:
        print(f"   ⚠️  抓取失败 {len(other)} 章，示例：{other[:3]}")
    if ph:
        names = "、".join(t for _, t, _ in ph[:6])
        print(f"   ℹ️  {len(ph)} 章源站已撤下正文（只剩引流占位页），重跑也补不回：{names}"
              f"{' 等' if len(ph) > 6 else ''}")
    if dup_pairs:
        print(f"   ⚠️  {len(dup_pairs)} 组相邻章节正文完全相同（源站内容错误，重跑也补不回）：")
        for a, b in dup_pairs[:5]:
            print(f"      {a}  ==  {b}")
        if len(dup_pairs) > 5:
            print(f"      … 另有 {len(dup_pairs) - 5} 组")
    return out_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="按章节抓取网页小说并合并为单个 TXT（可直接给书名，自动找源）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  # 只给书名：自动联网找源、自动选站、自动抓全文
  python novel_grab.py "凡人修仙传"
  python novel_grab.py "凡人修仙传" --list-sources     # 只看有哪些源，不抓
  python novel_grab.py "凡人修仙传" --source 2         # 用第 2 个源

  # 给 URL：走原来的确定性流程
  python novel_grab.py https://example.com/book/123/ --probe
  python novel_grab.py https://example.com/book/123/ -o 小说.txt --start 1 --end 100
""",
    )
    ap.add_argument("target", nargs="+",
                    help="书名（自动找源），或一个/多个目录页 URL（多个时自动择优）")
    ap.add_argument("-o", "--output", default="", help="输出 TXT 完整路径（给了就按它写）")
    ap.add_argument("--out-dir", default="",
                    help="成品目录（默认：当前目录下的「抓取的小说」；也可用环境变量 NOVEL_OUT_DIR 固定）")
    ap.add_argument("--probe", action="store_true", help="只探测识别结果，不抓正文")
    ap.add_argument("--start", type=int, default=1, help="起始章节序号（从 1 开始）")
    ap.add_argument("--end", type=int, default=None, help="结束章节序号（含）")
    ap.add_argument("--limit", type=int, default=None, help="最多抓多少章")
    ap.add_argument("--workers", type=int, default=4, help="并发数（默认 4，站点限流就调小）")
    ap.add_argument("--delay", type=float, default=0.2, help="每请求基础延时秒（默认 0.2）")
    ap.add_argument("--content-selector", default="", help="正文容器选择器，如 #content / .read-content")
    ap.add_argument("--chapter-selector", default="", help="目录链接选择器，如 .list a")
    ap.add_argument("--no-indent", action="store_true", help="段落不加两格缩进")
    ap.add_argument("--with-toc", action="store_true",
                    help="在开头内嵌纯文本目录（仅纯文本查看用；阅读器请用默认无目录版）")
    ap.add_argument("--chapter-rule", action="store_true",
                    help="每章末尾保留横线分隔（默认去掉，避免阅读器误判分章）")
    ap.add_argument("--keep-title-punct", action="store_true",
                    help="保留章节标题里的标点（默认清洗成纯文字，否则阅读器会漏识别章节）")
    ap.add_argument("--no-toc", action="store_true",
                    help="兼容旧参数：现已默认不生成目录，可省略")
    ap.add_argument("--clean-parts", action="store_true", help="合并后删除分章缓存")
    ap.add_argument("--list-sources", action="store_true", help="只列出候选源并评估，不抓正文")
    ap.add_argument("--source", type=int, default=1, help="选用第几个源（默认第 1 个）")
    ap.add_argument("--title", default="",
                    help="强制指定写入 TXT 的书名（目录页无标题时很有用）")
    ap.add_argument("--pick", action="store_true",
                    help="传入多个 URL 时先评估再择优（单个 URL 默认直接抓）")
    args = ap.parse_args()

    targets = [t.strip() for t in args.target if t.strip()]
    urls = [t for t in targets if re.match(r"^https?://", t, re.I)]
    names = [t for t in targets if t not in urls]
    novel = normalize_novel_name(names[0]) if names else ""

    # 需要先评估再决定的场景：给了书名 / 给了多个 URL / 要求 pick / 只看源列表
    need_rank = bool(names) or args.list_sources or args.pick or len(urls) > 1

    try:
        if not need_rank:
            # 单 URL：走确定性流程，不做额外探测
            url = urls[0]
            out = args.output
            if not out and not args.probe:
                stem = safe_filename(urlparse(url).path.strip("/").split("/")[-1] or "novel")
                out = os.path.join(args.out_dir or novel_out_dir(), f"{stem}.txt")
            grab(
                url, out,
                start=args.start, end=args.end, workers=args.workers,
                delay=args.delay, limit=args.limit,
                content_selector=args.content_selector,
                chapter_selector=args.chapter_selector,
                indent=not args.no_indent,
                keep_parts=not args.clean_parts,
                probe_only=args.probe,
                with_toc=args.with_toc,
                chapter_rule=args.chapter_rule,
                keep_title_punct=args.keep_title_punct,
                book_name=args.title,
            )
            return

        # --- 候选集合：显式 URL + 搜索召回 ---
        cands: list[tuple[str, str]] = [(u, "") for u in urls]
        if novel:
            try:
                cands += search_candidates(novel)
            except FetchError as exc:
                if not cands:
                    raise
                print(f"      内置搜索不可用（{exc}），只用你给的 {len(cands)} 个链接", flush=True)
        # 按 URL 去重
        dedup: dict[str, tuple[str, str]] = {}
        for u, t in cands:
            dedup.setdefault(u.split("#")[0], (u.split("#")[0], t))
        cands = list(dedup.values())

        if not cands:
            if novel:
                raise FetchError(
                    f"必应没有收录「{novel}」，脚本搜不到源。\n"
                    f"   改用联网搜索找 3–5 个免费小说站链接，再执行：\n"
                    f"     python novel_grab.py \"{novel}\" <URL1> <URL2> --pick\n"
                    f"   （起点、QQ阅读、潇湘、晋江等正版站是付费的，不要选）"
                )
            raise FetchError("没有可用候选：给个书名或至少一个 URL")

        print("[1/3] 评估候选书源", flush=True)
        ranked = rank_sources(cands, novel)
        print_sources(ranked, novel or "（未指定书名）")

        if args.list_sources:
            if ranked:
                print(f"\n   用 --source N 指定源，例如： --source 1")
            return
        if not ranked:
            raise FetchError("所有候选都识别不出章节目录，建议换源或手动指定 --chapter-selector")

        idx = min(max(1, args.source), len(ranked))
        pick = ranked[idx - 1]
        if pick["name_hit"] <= 0 and novel:
            print(f"\n   ⚠️  该源书名与「{novel}」对不上，可能是同人或异书，请先核对："
                  f"{pick['title'][:40]}")
        if pick["placeholder"]:
            print("   ⚠️  抽样章有占位页，这个站可能已部分撤稿")

        print(f"\n[2/3] 选定书源：{pick['host']}（{pick['chapters']} 章，评分 {pick['score']}）")
        print(f"      目录页：{pick['url']}\n", flush=True)

        out = args.output
        if not out:
            stem = novel or pick.get("book_name") or "novel"
            out = os.path.join(args.out_dir or novel_out_dir(), f"{safe_filename(stem)}.txt")
        grab(
            pick["url"], out,
            start=args.start, end=args.end, workers=args.workers,
            delay=args.delay, limit=args.limit,
            content_selector=args.content_selector,
            chapter_selector=args.chapter_selector,
            indent=not args.no_indent,
            keep_parts=not args.clean_parts,
            probe_only=args.probe,
            with_toc=args.with_toc,
            chapter_rule=args.chapter_rule,
            keep_title_punct=args.keep_title_punct,
            book_name=args.title or novel or "",
        )
    except KeyboardInterrupt:
        print("\n已中断。已抓章节保留在缓存目录，重跑可续。")
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        print(f"\n❌ 出错：{exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
