# -*- coding: utf-8 -*-
"""链接 → 模板（企微智能机器人用）。

  · extract_urls(text)   —— 从 @ 消息里抠出 http/https 链接
  · fetch_article(url)    —— 抓正文（requests 优先；正文过短再上无痕 Edge 兜底）
  · build_template(...)   —— 调 LLM 按模板出稿

模板种类（settings.env 的 AIBOT_TEMPLATE 可设默认值，消息里带关键词也能切）：
  brief    舆情简报（默认）：标题/链接/来源/摘要/核心观点/风险研判/处置建议
  response 对外回应口径：事件定性/正式回应/简短回应/内部要点/不建议说法
  comment  评论引导文案：若干条口语化短评（不谩骂、不编事实）
  outline  文章框架：结构大纲 + 每段要点（写稿用）

设计约束：只用 requests + 正则，不引第三方 HTML 解析库；LLM 复用 judge.chat()。
"""
import re
from html import unescape
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

import config as cfg

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0")

KINDS = {
    "brief": "舆情简报",
    "response": "对外回应口径",
    "comment": "评论引导文案",
    "outline": "文章框架",
}

# 消息里出现这些关键词 → 切到对应模板（先匹配到的生效）
KIND_HINTS: List[Tuple[str, Tuple[str, ...]]] = [
    ("response", ("回应", "口径", "声明", "怎么说")),
    ("comment", ("评论文案", "话术", "引导", "水军")),
    ("outline", ("框架", "大纲", "提纲", "写稿", "选题")),
    ("brief", ("模板", "简报", "通报", "汇总", "摘要")),
]

_URL_RE = re.compile(r"https?://[^\s<>\"'）)】\]]+", re.I)

_BLOCK_DROP = re.compile(
    r"<(script|style|noscript|svg|iframe|template|canvas)\b[^>]*>.*?</\1>",
    re.S | re.I)
_ANY_TAG = re.compile(r"<[^>]+>")
_BREAK = re.compile(r"<\s*(br|/p|/div|/h[1-6]|/li|/tr)\s*/?\s*>", re.I)
_WS = re.compile(r"[ \t\u3000]+")


# ── 链接与格式 ──────────────────────────────────────────────
def extract_urls(text: str) -> List[str]:
    """抠链接（去重保序，去掉尾部常见标点）。"""
    out: List[str] = []
    for m in _URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(".,;:!?，。；：！？、")
        if u not in out:
            out.append(u)
    return out


def template_kind(text: str) -> str:
    """消息里有没有指定模板关键词；没有返回 ""（= 走「跑一次检测」）。"""
    low = (text or "").lower()
    for kind, words in KIND_HINTS:
        if any(w in low for w in words):
            return kind
    return ""


def detect_kind(text: str, default: str = "brief") -> str:
    """按消息里的关键词判断想要哪种模板（没关键词用 default）。"""
    k = template_kind(text)
    if k:
        return k
    return default if default in KINDS else "brief"


def _pick_balanced(html: str, opening: str) -> str:
    """取一个 div 容器（按标签配对，避免正则碰到嵌套就断）。"""
    m = re.search(opening, html, re.I)
    if not m:
        return ""
    i = m.end()
    depth = 1
    for mt in re.finditer(r"<(/?)div\b[^>]*>", html[i:], re.I):
        depth += -1 if mt.group(1) else 1
        if depth == 0:
            return html[i:i + mt.start()]
    return html[i:]


def html_to_text(html: str) -> str:
    """挑主体容器 → 去标签 → 归整空白。"""
    candidates = [
        _pick_balanced(html, r'<div[^>]+id="js_content"[^>]*>'),          # 公众号
        _pick_balanced(html, r'<div[^>]+class="[^"]*rich_media_content[^"]*"[^>]*>'),
        _pick_balanced(html, r'<div[^>]+(?:id|class)="[^"]*(?:article|content|post|main)[^"]*"[^>]*>'),
        (re.search(r"<article\b[^>]*>(.*?)</article>", html, re.S | re.I) or [None, ""])[1],
        (re.search(r"<main\b[^>]*>(.*?)</main>", html, re.S | re.I) or [None, ""])[1],
        (re.search(r"<body\b[^>]*>(.*?)</body>", html, re.S | re.I) or [None, ""])[1],
    ]
    best = ""
    for c in candidates:
        t = _to_text(c)
        if len(t) > len(best):
            best = t
        if len(best) > 400:      # 首个够长的容器就够用，别再往下走（body 会带导航噪声）
            break
    return best or _to_text(html)


def _to_text(chunk: str) -> str:
    s = _BLOCK_DROP.sub(" ", chunk or "")
    s = _BREAK.sub("\n", s)
    s = _ANY_TAG.sub("", s)
    s = unescape(s)
    lines = [_WS.sub(" ", ln).strip() for ln in s.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines).strip()


def _meta(html: str, *names: str) -> str:
    for n in names:
        m = re.search(
            r'<meta[^>]+(?:property|name)\s*=\s*["\']%s["\'][^>]+content\s*=\s*["\'](.*?)["\']'
            % re.escape(n), html, re.I | re.S)
        if m:
            return unescape(m.group(1)).strip()
        m = re.search(
            r'<meta[^>]+content\s*=\s*["\'](.*?)["\'][^>]+(?:property|name)\s*=\s*["\']%s["\']'
            % re.escape(n), html, re.I | re.S)
        if m:
            return unescape(m.group(1)).strip()
    return ""


def _title(html: str) -> str:
    t = _meta(html, "og:title", "twitter:title")
    if t:
        return t
    m = re.search(r"<title\b[^>]*>(.*?)</title>", html, re.S | re.I)
    if m:
        return _WS.sub(" ", unescape(_ANY_TAG.sub("", m.group(1)))).strip()
    m = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.S | re.I)
    return _WS.sub(" ", unescape(_ANY_TAG.sub("", m.group(1)))).strip() if m else ""


# ── 抓正文 ──────────────────────────────────────────────────
def _fetch_html(url: str, timeout: int = 20) -> str:
    r = requests.get(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }, timeout=timeout, allow_redirects=True)
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
        r.encoding = r.apparent_encoding or "utf-8"
    return r.text or ""


def _fetch_html_browser(url: str) -> str:
    """无痕 Edge 兜底（不碰项目 profile，避免和采集线抢锁）。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return ""
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(channel="msedge", headless=True)
            try:
                pg = b.new_page(user_agent=UA, locale="zh-CN")
                pg.goto(url, wait_until="domcontentloaded", timeout=35000)
                pg.wait_for_timeout(2500)
                return pg.content() or ""
            finally:
                b.close()
    except Exception:
        return ""


def fetch_article(url: str, browser_fallback: bool = True) -> Dict:
    """抓一篇文章，返回 {ok, url, host, title, author, publish, text, chars, error}。"""
    host = urlparse(url).netloc.lower()
    info: Dict = {"ok": False, "url": url, "host": host, "title": "",
                  "author": "", "publish": "", "text": "", "chars": 0, "error": ""}
    try:
        html = _fetch_html(url)
    except Exception as e:
        info["error"] = f"抓取失败：{type(e).__name__}: {e}"
        return info

    text = html_to_text(html)
    if len(text) < 200 and browser_fallback:
        html2 = _fetch_html_browser(url)
        if html2:
            t2 = html_to_text(html2)
            if len(t2) > len(text):
                html, text = html2, t2

    if not text:
        info["error"] = "页面里没抓到正文（可能需要登录或有反爬）"
        return info

    info.update({
        "ok": True,
        "title": _title(html) or text.splitlines()[0][:60],
        "author": _meta(html, "author", "og:article:author", "og:site_name"),
        "publish": _meta(html, "article:published_time", "og:release_date",
                         "publishdate", "pubdate"),
        "text": text,
        "chars": len(text),
    })
    return info


# ── 模板生成 ────────────────────────────────────────────────
_SPEC = {
    "brief": (
        "输出一份「舆情简报」，严格用下面 7 行小标题，每项一行起、内容不足就写「暂未提及」（不要编）：\n"
        "【标题】原文标题\n"
        "【链接】原文链接\n"
        "【来源】站点或公众号名 + 作者\n"
        "【内容摘要】3-4 句，客观复述，不加评论\n"
        "【核心观点】2-4 条，每条一行以「- 」开头\n"
        "【风险研判】对「知源 / 星核科技」等相关方的潜在影响；没有明显风险就写「暂未见明显风险」\n"
        "【处置建议】2-3 条可执行动作，每条一行以「- 」开头"
    ),
    "response": (
        "基于链接内容写一份「对外回应口径」，用下面 5 个小标题：\n"
        "【事件定性】一句话说清是什么事、严重程度\n"
        "【正式回应】120 字以内，可直接对外发布，语气克制、不狡辩、不甩锅\n"
        "【简短回应】40 字以内，适合社媒评论区\n"
        "【内部口径要点】3-4 条，一线同事对外沟通时注意什么\n"
        "【不建议说法】2-3 条容易引战或被抓把柄的表述，说明原因"
    ),
    "comment": (
        "基于链接内容写「评论区引导文案」：8-12 条，每条一行、以「N. 」编号。\n"
        "要求：口语化、像真人随手打的、30 字以内；只就事论事澄清事实，不谩骂、不贬低对方、不编造数据；"
        "彼此角度要有差异（技术解释 / 用户体验 / 行业客观视角）。"
    ),
    "outline": (
        "基于链接内容给一篇跟进文章的「写作框架」：\n"
        "【建议标题】3 个候选，各一行\n"
        "【核心论点】一句话\n"
        "【结构大纲】4-6 个小节，每节写明「小标题 + 该节要讲的 2-3 个要点」\n"
        "【可引用素材】文中可支撑论点的事实/数据/引语"
    ),
}

_SYS = (
    "你是企业舆情与内容运营助手。只依据给定正文事实作答，"
    "正文没写的一律不要编，不要出现「根据您提供的链接」这类空话。"
    "输出用纯文本 + 全角方括号小标题，不要用 Markdown 的 # 和 **。"
)


def build_template(article: Dict, kind: str = "brief", extra: str = "",
                   max_chars: int = 6000, temperature: float = 0.3) -> str:
    """调 LLM 出稿；失败返回兜底文本（仍然可用）。"""
    body = (article.get("text") or "")[:max_chars]
    spec = _SPEC.get(kind) or _SPEC["brief"]
    user = (
        f"原文链接：{article.get('url','')}\n"
        f"原文标题：{article.get('title','')}\n"
        f"来源：{article.get('host','')} {article.get('author','')}\n"
        f"正文：\n{body}\n\n"
        f"任务：{spec}"
        + (f"\n\n补充要求：{extra}" if extra.strip() else "")
    )
    try:
        from judge import chat as _llm
        out = _llm([{"role": "system", "content": _SYS},
                    {"role": "user", "content": user}],
                   temperature=temperature, max_tokens=1600)
    except Exception:
        out = None
    if out and out.strip():
        return out.strip()
    # 兜底：LLM 挂了也给出可用骨架
    head = (article.get("title") or "").strip()
    digest = "".join(body.split())[:300]
    return (f"【标题】{head}\n【链接】{article.get('url','')}\n"
            f"【来源】{article.get('host','')} {article.get('author','')}".rstrip() +
            f"\n【内容摘要】{digest}\n【提示】模板生成失败（LLM 未返回），以上为原文摘录，请人工补充。")


def link_to_template(text: str, default_kind: str = "brief",
                     max_chars: int = 6000) -> Tuple[bool, str]:
    """消息文本 → (是否有链接, 待回复内容)。"""
    urls = extract_urls(text or "")
    if not urls:
        return False, usage_text()
    kind = detect_kind(text, default_kind)
    art = fetch_article(urls[0])
    if not art.get("ok"):
        return True, f"没读到这篇的内容：{art.get('error','未知原因')}\n链接：{urls[0]}\n可以试试复制正文发我。"
    out = build_template(art, kind=kind, max_chars=max_chars)
    head = f"「{KINDS.get(kind, kind)}」· 共读到 {art.get('chars',0)} 字\n\n"
    return True, head + out


def usage_text() -> str:
    return (
        "用法：@我 并贴一条链接。\n"
        "① 只贴链接 → 立刻对这条**跑一次检测**（抓互动+评论→判负面→推送到对应品牌群）\n"
        "② 加关键词 → 只出稿，不跑检测：\n"
        "   · 「模板」/「简报」→ 舆情简报\n"
        "   · 「回应」/「口径」→ 对外回应口径\n"
        "   · 「评论文案」/「话术」→ 评论引导文案\n"
        "   · 「框架」/「大纲」→ 文章框架\n"
        "支持：小红书 / 微博 / 抖音 / 快手 / 普通网页；微信公众号暂不支持（评论无公开接口）。\n"
        "一次只处理一条链接（多条取第一条）。"
    )
