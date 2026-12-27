# -*- coding: utf-8 -*-
"""判定与通报文案生成。

  · decide()             —— 按规则书 §5 给出 report / observe / drop
  · classify_negative()  —— LLM（deepseek-chat）逐条判负面，返回下标
  · rejudge_negative_batch() —— 核心平台「云舆=中性」条目本地重判情感（§2.3）
  · build_report_text()  —— 按 §7.1 模板生成通报文字（LLM 生成 内容分析/举措/评论文案，带兜底）
  · build_report_text_zhipu() —— 知源专用 6 字段模板（§7.1.1，2026-09-14 用户提供）
"""
import json
import logging
import re
import time
from typing import Dict, List, Optional

import requests

import config as cfg
import media_lib

log = logging.getLogger(__name__)

REPORT, OBSERVE, DROP = "report", "observe", "drop"

# 当前通报品牌（小红书线会两条品牌共用一套代码，跑的时候切）
BRAND = "星核科技"

# ── 负面判定敏感度（2026-10-29 用户口径）──────────────────────
# 用户要求：**纯中性的不报，稍有负面的就报**。只对「启元智驾 / 星核科技」两条线生效，
# 知源及其它线保持原口径（免得全线误报）。档位由 settings.env 控制，未配置 = strict（行为不变）。
#   strict    = 老口径：只认辱骂/造谣/无依据指控；客观事实、行业内容、股民牢骚都不算
#   sensitive = 新口径：主观贬损、质疑吐槽、散户牢骚、客观利空 一律算；只有纯中性/纯正面放过
STRICT, SENSITIVE = "strict", "sensitive"

# 品牌关键词 → 对应配置键（先匹配到的生效）
_SENS_BRAND_KEYS = (
    ("启元", "HUIXI_NEG_SENSITIVITY"),
    ("星核", "MOORE_NEG_SENSITIVITY"),
)


def sensitivity_of(brand: str = "") -> str:
    """按品牌取判定档位。未配置 / 空品牌 → strict（老口径，保证知源与其它线行为不变）。

    ⚠ 空 brand **不回退**到模块级 `BRAND`：那个变量会被小红书线临时切，
    回退过去会让「没传品牌」的调用方（如 on_demand 不指定 --brand）意外吃到 sensitive。
    """
    b = (brand or "").strip()
    if b:
        for kw, key in _SENS_BRAND_KEYS:
            if kw in b:
                v = (cfg.get(key, "") or "").strip().lower()
                return SENSITIVE if v == SENSITIVE else STRICT
    v = (cfg.get("NEG_SENSITIVITY", "") or "").strip().lower()
    return SENSITIVE if v == SENSITIVE else STRICT


# ── LLM ────────────────────────────────────────────────────
def chat(messages: List[Dict], temperature: float = 0.2, max_tokens: int = 1200,
         json_mode: bool = False) -> Optional[str]:
    key = cfg.get("LLM_API_KEY", "").strip()
    if not key:
        log.warning("未配置 LLM_API_KEY")
        return None
    url = (cfg.get("LLM_BASE_URL", "https://api.deepseek.com") or "").rstrip("/") + "/chat/completions"
    body = {
        "model": cfg.get("LLM_MODEL", "deepseek-chat"),
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    try:
        r = requests.post(url, json=body, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=cfg.get_int("LLM_TIMEOUT", 90))
        js = r.json()
        return (js.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    except Exception as e:
        log.warning("LLM 调用失败: %s", e)
        return None


def _json_of(text: Optional[str]) -> Optional[dict]:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# ── 规则判定 ────────────────────────────────────────────────
def severe_words() -> List[str]:
    return cfg.get_list("SEVERE_WORDS")


def is_severe(text: str) -> bool:
    t = text or ""
    return any(w and w in t for w in severe_words())


def decide(article: Dict, res: Dict, neg_count: int = 0) -> str:
    """判定该条要不要通报。

    **2026-10-27 用户口径（取消数据门槛）**：「之前有规则是达到多少阅读量或者点赞数这些通报门槛，
    现在这些全部平台去掉数据门槛，只要是判定为负面就报」。
    所以这里**不再看互动量多少**：
      · 有负面评论（neg_count > 0）→ REPORT（讨论数据多少？不看）
      · 评论区为空/无负面，但云舆标了负面或本地重判为负面 → 也 REPORT（正文风险那条分支会再判一次）
      · 只有「完全没负面迹象」的才走 OBSERVE / DROP
    ⚠ 以前这里第一句是 `if comments or total_inter > 0: return REPORT`，
      意思是「有评论/有互动才进通报流程」，低互动+0评论的负面条目会被压成 OBSERVE（待观察）→ 不推。
      这正是用户说的「数据门槛」，现已删除。
    """
    inter = res.get("interaction") or {}
    comments = res.get("comments") or []
    total_inter = sum(v for v in inter.values() if isinstance(v, (int, float)))
    if neg_count > 0:                                   # ① 评论判出负面 → 直接报
        return REPORT
    if is_severe(article.get("title", "")):             # ② 标题命中严重负面词 → 报
        return REPORT
    neg_signal = bool(article.get("_local_neg")) or "负" in (article.get("sentiment") or "")
    if neg_signal:                                      # ③ 云舆/本地判负面（哪怕 0 互动 0 评论）→ 报
        return REPORT
    if comments or total_inter > 0:                     # ④ 有数据但没有负面迹象 → 待观察即可
        return OBSERVE
    tier = media_lib.tier_of(article.get("author", ""))
    if tier in media_lib.OBSERVE_TIERS:
        return OBSERVE
    return DROP


 # ── 评论级判负面 ────────────────────────────────────────────
# 2026-09-14 用户口径：
#   单纯股民牢骚（只怨股价跌/套牢/亏损…，不针对公司、不带脏话）→ **不算负面、不通报**；
#   带脏话/辱骂/人身攻击，或质疑造假骗局/维权举报/具体恶意指控 → **算负面**。
PROFANITY_WORDS = (
    "妈的", "他妈", "卧槽", "我操", "傻逼", "傻b", "煞笔", "笨蛋", "智障", "脑残",
    "弱智", "去死", "滚蛋", "狗屎", "屎", "废物", "垃圾", "骗子", "骗钱", "不要脸",
    "无耻", "黑心", "混蛋", "王八", "狗东西", "nmsl", "sb", "fuck",
)
# 纯股价牢骚高发词（仅在“短评 + 无脏话”时用于兜底）
GRUMBLE_RE = re.compile(
    r"(跌|绿|亏|套牢|被套|解套|割肉|补仓|站岗|被埋|血亏|心态崩|心态炸|凉凉|难受|心累|回本|"
    r"抄底|加仓|跌停|腰斩|缩水|解禁|减持|跑路|下车|买在山顶|从.+跌到|天天跌|又跌|再跌)"
)


# 实指控/质疑类词：命中则不按“单纯牢骚”处理（交 LLM 判）
ACCUSATION_WORDS = (
    "财务", "造假", "骗", "圈钱", "内幕", "猫腻", "违规", "违法", "坐牢", "退市",
    "管理层", "老板", "高管", "董事长", "跑路", "套现", "维权", "举报", "起诉", "投诉",
    "黑幕", "利益输送", "关系户", "吃干饭", "不作为", "故意", "造假",
)


def is_mere_grumble(text: str) -> bool:
    """单纯股民牢骚（不带脏话、无实质指控）→ True（不算需通报的负面）。"""
    t = (text or "").strip()
    if not t:
        return False
    low = t.lower()
    if any(w in low for w in PROFANITY_WORDS):
        return False                      # 带脏话 → 不算“单纯牢骚”
    if any(w in t for w in ACCUSATION_WORDS):
        return False                      # 有具体指控/质疑 → 不算“单纯牢骚”
    if is_severe(t):
        return False                      # 命中严重词 → 算负面
    if len(t) > 24:
        return False                      # 长评往往有具体指控，交给 LLM 判
    return bool(GRUMBLE_RE.search(t))


_SENS_COMMENT_RULES = (
    "判定口径：**稍有负面就报** —— 只要带负面倾向就标出来，不必到辱骂程度；只有纯中性的才放过。\n"
    "【算负面】（命中任一即可）\n"
    "① **主观贬损 / 唱衰 / 劝退**：不行了、落后、没戏、劝退、不如某家、撑不住、要完、凉了、别再吹；\n"
    "② **质疑 / 不满 / 吐槽**（针对本公司或产品的）：定价太贵、体验差、客服敷衍、用料缩水、画饼、吹牛、"
    "名不副实、降价背刺、售后拉胯；\n"
    "③ **散户情绪牢骚**（针对本公司/本股的）：套牢、割肉、心态崩、血亏、接盘、站岗、买在山顶、被埋；\n"
    "④ **客观利空**（只要出现就报，不需要带评价）：股价或市值大跌、腰斩、破发、大幅回撤、"
    "**净亏损 / 亏损扩大 / 营收下滑**、裁员、解禁减持、退市风险；\n"
    "⑤ 曲解事实、造谣、无依据的恶意指控、维权举报、辱骂人身攻击、阴阳怪气带节奏。\n"
    "【不算负面】（只放过这几类）\n"
    "· **纯中性陈述**：发布新品、公布参数、签约合作、获奖、人事任职、融资到账（**不带评价**）；\n"
    "  ⚠ 但财报里的「亏损 / 营收下滑 / 股价回撤」属于上面第 ④ 类，**算负面**，别当纯陈述放过；\n"
    "· 纯正面夸奖；\n"
    "· **与本公司无关**的行业 / 别家 / 大盘内容（即使语气悲观）。\n"
)


def classify_negative(article: Dict, comments: List[Dict], limit: int = 50,
                      brand: str = "", sensitivity: str = "") -> List[int]:
    """返回 comments 里被判为负面的下标（0 基）。失败则返回空。

    **两套口径**（2026-10-29）：
      · `strict`（默认，知源等线）：2026-09-17 用户口径「行业内容不是辱骂就不用报，
        股价跌了这是事实不是曲解和辱骂」→ 只认针对本品牌的辱骂/人身攻击、曲解事实/造谣、
        无依据的恶意指控、维权举报；股价涨跌/解禁/融资/财报、行业同行、单纯股民牢骚都不算。
      · `sensitive`（启元智驾 / 星核科技）：2026-10-29 用户口径「纯中性的不报，稍有负面的就报」
        → 主观贬损、质疑吐槽、散户牢骚、客观利空**都算**，只放过纯中性陈述与纯正面。

    档位默认按 brand 自动取（见 `sensitivity_of`），也可显式传入覆盖。"""
    items = comments[:limit]
    if not items:
        return []
    sens = (sensitivity or sensitivity_of(brand)).strip().lower()
    who = brand or cfg.get("TARGET_KEYWORD", "")
    lines = [f"{i+1}. {c.get('user','')}: {c.get('content','')[:160]}"
             for i, c in enumerate(items)]

    if sens == SENSITIVE:
        rules = _SENS_COMMENT_RULES
    else:
        rules = (
            "请判断**哪些评论是必须通报的负面**（只认针对本品牌的）。\n"
            "【算负面】① 脏话辱骂、人身攻击、恶意讽贬本公司/其产品/管理层；"
            "② 曲解事实、造谣、无依据的恶意指控（造假/骗局/圈钱/财务问题/内幕/跑路）；维权、举报、起诉。\n"
            "【不算负面】（宁可放过，不要误报）\n"
            "· **客观事实陈述**：股价/市值涨跌（哪怕写「大跌」「腰斩」「跌停」）、解禁、融资/配售、财报数字；\n"
            "· **行业/同行内容**：讲其他公司（如宇树/沐曦/英伟达/燧原）、行业趋势、大盘行情 —— 即使语气负面也不算；\n"
            "· **单纯股民牢骚**：只抱怨股价跌/套牢/亏损/割肉/心态崩，不针对本公司、不带脏话、无具体指控；\n"
            "· 中性闲聊、无关、正面、纯情绪发泄。\n"
        )
    prompt = (
        f"你是舆情分析师，服务品牌「{who}」。下面是某条内容（标题：{article.get('title','')[:60]}）的评论区。\n"
        + rules
        + "只输出 JSON：{\"negative\": [序号, ...]}（序号用上面列表的 1 基数字，无则空数组）。\n\n"
        + "\n".join(lines)
    )
    out = _json_of(chat([{"role": "user", "content": prompt}], json_mode=True))
    if not out:
        # LLM 空返回 ≠ 没有负面：重试一次再判（2026-10-28 修，实测同一条评论首次返回空、重试判出 3 条负面）
        log.warning("负面判定 LLM 空返回，重试一次")
        out = _json_of(chat([{"role": "user", "content": prompt}], json_mode=True))
    if not out:
        log.warning("负面判定重试仍空返回 → 本轮按无负面处理")
        return []
    idx = out.get("negative") or out.get("指数") or []
    res = []
    for n in idx:
        try:
            i = int(n) - 1
        except Exception:
            continue
        if 0 <= i < len(items):
            res.append(i)
    # 兜底：strict 档才剔「单纯牢骚」；sensitive 档牢骚本身就算负面（2026-10-29）
    if sens != SENSITIVE and cfg.get_int("SKIP_MERE_GRUMBLE", 1):
        res = [i for i in res if not is_mere_grumble(items[i].get("content", ""))]
    return sorted(set(res))


# ── 核心平台「中性」条目本地情感重判（2026-09-16 用户口径 B，§2.3）──────
# 背景：云舆把核心平台（微博/抖音/快手）上大量「股价大跌 / 市值腰斩」类内容标成**中性**，
# 只看它的标签会漏抓（用户 2026-09-16 09:32 选口径 B：核心平台自己重判情感）。
def rejudge_negative_batch(articles: List[Dict], brand: str = "",
                          limit: int = 30) -> Optional[List[int]]:
    """对云舆标为**中性**的核心平台条目自己重判一遍情感。

    返回被判为负面的下标（0 基，元素唯一、升序）；
    **调用失败返回 None**（调用方不要写缓存，下轮重试）。
    口径与 §6.1 一致：客观事实陈述（股价涨跌数字/融资额度/财报）与「单纯股民牢骚」都不算负面。
    """
    items = articles[:limit]
    if not items:
        return []
    lines = []
    for i, a in enumerate(items):
        t = short_title(a.get("title", ""), 70)
        s = re.sub(r"\s+", " ", a.get("summary") or "").strip()[:120]
        lines.append(f"{i+1}. 【{a.get('author','')}】{t}" + (f"｜摘要：{s}" if s else ""))
    prompt = (
        f"你是舆情分析师，服务「{brand or cfg.get('TARGET_KEYWORD','')}」品牌公关团队。\n"
        "云舆系统把这批内容标为「中性」。请你自己复核：**哪几条实质上对本公司/产品构成负面**。\n"
        "【算负面】针对**本公司/本品牌**的：① 脏话辱骂、人身攻击、恶意讽贬；"
        "② 曲解事实、造谣、无依据的恶意指控（造假/骗局/圈钱/财务问题/内幕/跑路）；维权、举报、起诉。\n"
        "【不算负面】\n"
        "· 客观事实陈述：股价/行情涨跌（哪怕写「大跌」「腰斩」「跌停」）、解禁、融资/配售金额、财报数字；\n"
        "· 行业/同行内容：讲其他公司（宇树/沐曦/英伟达/燧原…）、行业趋势、大盘行情 —— 即使语气负面也不算；\n"
        "· 单纯股民牢骚：只抱怨股价跌/套牢/亏损/割肉，不带脏话、不针对公司、无具体指控；\n"
        "· 中性资讯、正面报道、无关内容。\n"
        "只输出 JSON：{\"negative\": [序号, ...]}（序号用上面列表的 1 基数字；无则空数组）。\n\n"
        + "\n".join(lines)
    )
    out = _json_of(chat([{"role": "user", "content": prompt}], json_mode=True, max_tokens=800))
    if out is None:
        return None
    res = []
    for n in (out.get("negative") or []):
        try:
            i = int(n) - 1
        except Exception:
            continue
        if 0 <= i < len(items):
            res.append(i)
    return sorted(set(res))


# ── 通报文案 ────────────────────────────────────────────────
def _fmt_interaction(inter: Dict) -> str:
    if not inter:
        return "未取到"
    order = ["点赞", "评论", "转发", "收藏", "播放", "阅读", "赞同"]
    parts = [f"{k}{v}" for k, v in sorted(inter.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99)]
    return " ".join(parts)


def short_title(t: str, n: int = 60) -> str:
    t = (t or "").strip().replace("\n", " ")
    return t if len(t) <= n else t[:n] + "…"


def link_of(article: Dict, fallback: str = "") -> str:
    """【链接】行的取值：真实地址优先；取不到时用 fallback（为空则原样空着）。

    2026-09-28：以前取不到就留空白（微信推送里那一条【链接】是空的，用户报「有好几次
    推送没有地址」）→ 现在允许调用方传兜底文案（如「微信搜一搜「词」（未取到独立链接）」）。
    """
    return ((article.get("raw_url") or article.get("url") or "").strip()) or (fallback or "")


def build_report_text(article: Dict, res: Dict, comments: List[Dict], neg_idx: Optional[List[int]] = None,
                      brand: str = None, body_risk_reason: str = "",
                      link_fallback: str = "") -> str:
    """星核（通用）模板。

    `body_risk_reason` 非空 = **正文风险**通报（2026-09-24 用户：「不管正文还是评论，有负面就报」）：
    评论区没有负面评论，但正文本身主观负面 → 多一行【正文风险】、【评论区敏感】填「无」、
    举措固定「持续观察」，不再跑 LLM（省时省钱，也避免它把客观内容写歪）。
    """
    neg_idx = neg_idx or []
    inter = res.get("interaction") or {}
    neg = [comments[i] for i in neg_idx if 0 <= i < len(comments)]
    neg_brief = "；".join((c.get("content") or "")[:20] for c in neg[:8]) or "无"

    if body_risk_reason:
        content = (article.get("summary") or article.get("title") or "")[:100]
        analysis = "正文风险：" + body_risk_reason.strip()
        reply_line = ""
        return (
            f"【标题】{short_title(article.get('title',''))}\n"
            f"【链接】{link_of(article, link_fallback)}\n"
            f"【文章内容】{content}\n"
            f"【评论区敏感】无\n"
            f"【发布渠道】{res.get('platform') or article.get('platform','')}\n"
            f"【发布作者】{article.get('author','')}\n"
            f"【互动总量】{_fmt_interaction(inter)}\n"
            f"【内容分析】{analysis}\n"
            f"【正文风险】{body_risk_reason}（评论区暂未见负面评论）\n"
            f"【举措】持续观察{reply_line}"
        )

    llm_out = build_with_llm(article, res, neg, brand=brand)
    content = llm_out.get("文章内容") or (article.get("summary") or article.get("title") or "")[:100]
    analysis = llm_out.get("内容分析") or "评论区出现负面，需关注"
    action = llm_out.get("举措") or "ts"
    # 2026-09-29 用户「全部FM+5」——星核线也不再固定 5 条，按公式截断
    want = reply_count(len(neg))
    replies = [str(x).strip() for x in (llm_out.get("评论文案") or []) if str(x).strip()][:want]
    if action in ("持续观察", "暂不理会") or not replies:
        reply_line = ""
    else:
        reply_line = "\n【评论文案】" + " / ".join(replies)
    return (
        f"【标题】{short_title(article.get('title',''))}\n"
        f"【链接】{link_of(article, link_fallback)}\n"
        f"【文章内容】{content}\n"
        f"【评论区敏感】{neg_brief}\n"
        f"【发布渠道】{res.get('platform') or article.get('platform','')}\n"
        f"【发布作者】{article.get('author','')}\n"
        f"【互动总量】{_fmt_interaction(inter)}\n"
        f"【内容分析】{analysis}\n"
        f"【举措】{action}"
        f"{reply_line}"
    )


# ── 知源专用通报模板（规则书 §7.1.1）─────────────────────────
# 用户提供的原样：
#   0914评论舆情-2
#   【标题】【链接】【发布作者】【评论总量】【FM总量】【安排举措】
ZHIPU_ACTION_DEFAULT = "搜索首屏位置靠前，目前fm评论较少，自助安排{reply_count}条评论+ts负评"
# 文案条数 = 负面评论条数 × 倍数（2026-09-15 用户要求：识别出 3 条负面 → 出 6 条文案）
ZHIPU_REPLY_MULT = 2
ZHIPU_REPLY_ADD = 5           # 条数 = 负面数 × MULT + ADD（2026-09-29 用户：「之前是负评数+1现在改成负评数+5」）
ZHIPU_REPLY_MIN = 2          # 至少 2 条
ZHIPU_REPLY_MAX = 12         # 上限，防通报过长
# 其中必须有 2~3 条「短评」：<=15 字、轻松 / 一句话反驳（适配评论区碎片化互动）
ZHIPU_SHORT_MIN, ZHIPU_SHORT_MAX, ZHIPU_SHORT_CHARS = 2, 3, 15
# 用户点名要废掉的模板话术（AI 感重、同质化）
ZHIPU_BANNED = ["让子弹飞一会", "让子弹飞一会儿", "看长期", "长期主义", "时间会证明",
                "静待花开", "理性看待", "相信公司", "交给时间", "拭目以待"]

# ── 「活人感」闸门（2026-09-29 用户：「推荐的评论文案还是活人感不足」）──────
# 硬闸门：文案里出现这些「AI 腔 / 通稿腔」就直接丢弃重生成（保留口语，不误杀）。
AI_TONE_HARD = [
    "首先", "其次", "再次", "综上", "总而言之", "总的来说", "总而言之",
    "归根结底", "一句话总结", "客观地说", "客观地讲", "客观来说", "客观来讲",
    "值得关注", "值得期待", "不吹不黑", "不得不说", "平心而论", "众所周知",
    "作为一个", "我个人认为", "作为一名",
]
# 只在 prompt 里劝退的公关腔（不硬杀，避免误杀正常口语）。
AI_TONE_SOFT = ["相信", "期待", "支持", "加油", "希望", "建议", "共同见证",
                "大家一起", "关注一下"]


def _reply_ai_tone(text: str) -> bool:
    """文案是否「AI 腔/通稿腔」（→ True 表示不能用）。"""
    t = (text or "").strip()
    if not t:
        return True
    return any(w in t for w in AI_TONE_HARD)

# ── 文案「自伤」闸门（2026-09-17 用户反馈：安排出去的文案本身像负评）──────
# 用户原话：「12:50 报的知源小红书那条有问题，安排的两条评论不是负评吗」
# 反例（实测 LLM 真写出来的）：
#   「省是真省，慢也是真慢，这俩不冲突哈哈」  ← 等于我方自己承认产品慢
#   「速度这块确实得催催」                    ← 认同负面
# 口径：文案**不许复述/认同/放大**评论区提到的负面点，也不许自嘲式附和。
# 做法：① 从负面评论里抽出「负面属性词」做本单禁用词，写进 prompt；
#       ② 生成后再按禁用词 + 句式正则过滤，命中即丢弃并重生成；
#       ③ 仍不够就用兜底短句补（兜底句不含负面词）。
NEG_ATTR_WORDS = [
    "慢", "卡顿", "卡", "贵", "崩", "垃圾", "烂", "差", "拉胯", "菜",
    "缩水", "阉割", "便秘", "退步", "降智", "智障", "弱智", "废物",
    "骗", "割韭菜", "坑", "后悔", "凉了", "跑路", "造假", "虚标",
]
# 无论本单负面里有没有，文案里一律不许出现的基础负面词（防「快慢看任务」这类擦边）
SELFNEG_BASE_WORDS = [
    "慢", "卡顿", "卡", "贵", "崩", "垃圾", "烂", "差", "拉胯", "菜",
    "缩水", "阉割", "便秘", "降智", "骗", "割韭菜",
]
SELFNEG_PATTERNS = [
    r"(确实|的确|真的|就是|是有点|有点|属实)(很|太|挺|比较)?(慢|卡|贵|差|拉胯|烂|菜|不行|不稳|难用)",
    r"(真|太|就是|属实|的确)(慢|卡|贵|差|拉胯|烂|菜|不行)",
    r"(确实|的确|真的|属实)(得|要|需要)?(多等|等上|要等)",
    r"慢\s*(也是|是|归|确实)?\s*真?\s*慢",
    r"(速度|性能|体验|质量|效果)\s*(这块|方面|上)?\s*(确实|的确|真的?|属实)?\s*(慢|差|不行|拉胯|一般)",
    r"(不如|没有|比不上|干不过|逊于)[^，。！？,.!?]{0,8}(好用|好使|好|强|快|稳)",
    r"(偷偷|悄悄|暗中)?(砍|缩水|阉割|降级)(了|成|到|一半|一刀)",
    r"(承认|说白了|讲真|老实说|不吹不黑)[^，。！？]{0,6}(慢|卡|贵|差|不行|拉胯)",
]


def _selfneg_banned_words(neg: List[Dict]) -> List[str]:
    """本单禁用词 = 基础负面词 ∪ 从本单负面评论里抽出的负面属性词。"""
    blob = " ".join((c.get("content") or "") for c in neg or [])
    out = list(SELFNEG_BASE_WORDS)
    for w in NEG_ATTR_WORDS:
        if w in blob and w not in out:
            out.append(w)
    return out


def _reply_self_neg(text: str, banned: List[str]) -> bool:
    """文案是否「自伤」（复述/认同负面）→ True 表示不能用。"""
    t = (text or "").strip()
    if not t:
        return True
    for w in banned or []:
        if w and w in t:
            return True
    for p in SELFNEG_PATTERNS:
        if re.search(p, t):
            return True
    return False


# 模型偶尔会把 prompt 里的标注一起抄出来（实测：「2~6字那条：我这边还行」「短评：先观望一下」）
_REPLY_LABEL_RE = re.compile(
    r"^(?:短评|短句|极短句|长评|普通评论|第\s*\d+\s*条|\d+\s*[~\-～]?\s*\d*\s*字[^：:，,。！？]{0,8})\s*[：:，,、\-\s]+")
_REPLY_LABEL_LEFT = re.compile(r"\d+\s*[~\-～]?\s*\d*\s*字")


def _clean_reply(s: str) -> str:
    """去掉模型抄进来的「短评：」「2~6字那条：」这类标注，以及多余引号。"""
    t = (s or "").strip().strip('"“”\'‘’')
    for _ in range(3):
        t2 = _REPLY_LABEL_RE.sub("", t).strip().strip('"“”\'‘’')
        if t2 == t:
            break
        t = t2
    return t


def _reply_label_leak(t: str) -> bool:
    """还残留标注（如「2~6字」）→ True 表示不能用。"""
    return bool(_REPLY_LABEL_LEFT.search(t or ""))


def _norm_reply(s: str) -> str:
    return re.sub(r"[\s\u3000-\u303f\uff00-\uffef!-/:-@\[-`{-~]", "", s or "")


def _reply_dup(a: str, b: str, thr: float = 0.6) -> bool:
    """两条文案是不是「同一个句式/换了几个字」（防套模板、防雷同）。"""
    import difflib
    x, y = _norm_reply(a), _norm_reply(b)
    if not x or not y:
        return True
    if x in y or y in x:
        return True
    return difflib.SequenceMatcher(None, x, y).ratio() >= thr
# LLM 失败/被滤完时的兜底短句（不编造事实；刻意做短、口语、像真人随手打的）
ZHIPU_REPLY_FALLBACK = [
    "先观望一下",
    "等等看再说",
    "我这边用着还行",
    "各人用法不一样",
    "路过看看",
    "这是咋了",
    "先别急",
    "等实测吧",
    "评论区好热闹",
    "这波属实有点上头",
    "别急着下结论",
    "先看下一版再说",
]


def reply_count(neg_count: int) -> int:
    """自助评论文案条数（**所有线通用**）：负面数 × ZHIPU_REPLY_MULT + ZHIPU_REPLY_ADD，夹在 MIN~MAX 间。

    2026-09-23：用户模板（知源模板.txt）写「自助安排 x（x=FM总量+N）条评论」→ 1 倍 + N。
    2026-09-29：用户「之前是负评数+1现在改成负评数+5」→ ADD 由 1 改 5；
    同日用户「全部FM+5」→ **星核线（通用模板）也用这条公式**（原来固定 5 条）。
    """
    mult = cfg.get_int("ZHIPU_REPLY_MULT", ZHIPU_REPLY_MULT)
    add = cfg.get_int("ZHIPU_REPLY_ADD", ZHIPU_REPLY_ADD)
    return max(ZHIPU_REPLY_MIN, min(ZHIPU_REPLY_MAX, int(neg_count) * int(mult) + int(add)))


zhipu_reply_count = reply_count      # 兼容旧名（知源模板历史调用名）


def zhipu_replies(article: Dict, res: Dict, neg: List[Dict]) -> List[str]:
    """知源通报用自助评论文案（2026-09-15 重做；2026-09-29 用户提「活人感」）：

    · 条数 = 负面评论条数 × MULT + ADD（当前 1 倍 + 5；夹在 2~12）
    · 其中必须有 2~3 条 **<=15 字短评**（一句话反驳 / 轻松插科打诨）
    · **活人感优先**：每条像不同的人随口打的、贴着本帖具体争议点、长短不均
    · 禁套话（ZHIPU_BANNED）+ AI/公关腔（AI_TONE_HARD）；严禁自伤（复述/认同负面）
    """
    n = zhipu_reply_count(len(neg))
    n_short = min(ZHIPU_SHORT_MAX, max(ZHIPU_SHORT_MIN, n // 3))
    neg_txt = "\n".join(f"- {c.get('user','')}: {c.get('content','')[:120]}" for c in neg[:12]) or "（无）"
    banned = _selfneg_banned_words(neg)          # 本单禁用词（负面属性词）
    ban_txt = "、".join(banned) or "（本条负面里没有明显属性词）"
    prompt = (
        "你是资深公关舆情分析师，服务「知源」品牌公关团队。下面是某条小红书笔记的信息与负面评论。\n"
        f"请写 {n} 条**真实网友口吻**的评论区自助引导文案（不是官方通稿）。硬性要求：\n"
        f"1）**必须恰好 {n} 条**；其中 **{n_short} 条是短评（每条 <= {ZHIPU_SHORT_CHARS} 字）**，"
        "风格「一句话反驳 / 轻松插科打诨」，适配评论区碎片化互动；其余为正常长度的口语化回复；\n"
        "2）**活人感（最重要，写不到位就得重写）**：\n"
        "   · 把每条当成**不同的网友**随手敲的：允许口语碎词和语气词（啊/吧/呢/哈哈/哎），"
        "允许极短句（几个字也行），允许标点随意，可以带一点情绪；\n"
        "   · 每条都要**咬住本条帖子自己的具体争议点或具体使用场景**（能提到具体版本/功能/用法最好），"
        "越具体越像真人；**不许**放之四海皆准的空话；\n"
        "   · **禁止公关腔 / AI 腔**，一律不许出现：" + "、".join(AI_TONE_HARD + AI_TONE_SOFT) + "；\n"
        "   · 不要排比、不要每条同一个句式或同一个开头两个字；\n"
        "3）**禁用**这类空心话术：" + "、".join(ZHIPU_BANNED) + "；\n"
        "4）不与负面评论直接对线、不争吵、不扣帽子、不嘲讽网友；\n"
        "5）不编造具体数字、业绩、官方消息（模糊感受可以说，如「我用着还行」）；\n"
        "6）长短**明显**不一：最短 2~6 字，最长 20~30 字。\n"
        "7）**严禁自伤（最重要）**：文案里**不许出现、也不许认同或复述**这些负面属性词：" + ban_txt + "；\n"
        "   不许用「确实/的确/真的/是有点」去承认缺点，也不许自嘲式附和。\n"
        "   反例（写了就会被废掉）：「省是真省，慢也是真慢」「速度这块确实得催催」「确实不如上一版好用」。\n"
        "   正确做法：摆客观事实、换使用场景、给中性建议（如等版本更新、看具体场景），不替对方确认缺点。\n\n"
        f"标题：{article.get('title','')}\n"
        f"摘要：{(article.get('summary') or '')[:200]}\n"
        f"平台：{res.get('platform') or article.get('platform','')}\n"
        f"负面评论：\n{neg_txt}\n\n"
        "只输出 JSON：{\"评论文案\": [" + ", ".join(["..."] * n) + "]}\n"
        "注意：数组里**只放句子本身**，不要写「短评：」「第1条：」这类标注，也不要写引号。"
    )
    reps: List[str] = []
    reps_bad: List[str] = []
    for attempt in range(3):
        if attempt == 0:
            p = prompt
        else:
            p = prompt + ("\n\n注意：上一版有问题。禁止这样写：" + " / ".join(reps_bad[:3]) if reps_bad else "")
            if reps:
                p += "\n已定稿的句子不要再写（不要雷同、不要同一个句式开头）：" + " / ".join(reps[:6])
            p += "\n请重新给一整套 %d 条，句子之间句式、开头、语气都要不同。" % n
        out = _json_of(chat([{"role": "user", "content": p}], json_mode=True)) or {}
        cand = [_clean_reply(str(x)) for x in (out.get("评论文案") or []) if str(x).strip()]
        cand = [x for x in cand if x and not any(b in x for b in ZHIPU_BANNED)]   # 兜掉模板话术
        for x in cand:
            if _reply_label_leak(x) or _reply_ai_tone(x):       # 抄到标注 / AI 公关腔 → 丢弃
                if x not in reps_bad:
                    reps_bad.append(x)
                continue
            if _reply_self_neg(x, banned):                     # 自伤 → 丢弃
                if x not in reps_bad:
                    reps_bad.append(x)
                continue
            if any(_reply_dup(x, k) for k in reps):            # 雷同 → 丢弃
                continue
            reps.append(x)
        if reps_bad:
            log.warning("文案被弃(AI腔/自伤/雷同): %s", " | ".join(reps_bad[:3]))
        if len(reps) >= n:
            break
    reps = reps[:n]
    for fb in ZHIPU_REPLY_FALLBACK:            # 不够时补兜底（不重复、不 AI 腔）
        if len(reps) >= n:
            break
        if fb in reps or _reply_ai_tone(fb) or any(_reply_dup(fb, k) for k in reps):
            continue
        reps.append(fb)
    return reps[:n]


# ── 正文「主观负面」闸门（2026-09-15 用户要求，§7.1.3）────────────
def text_subjective_negative_detail(article: Dict, desc: str,
                                    comments: Optional[List[Dict]] = None,
                                    sensitivity: str = "",
                                    brand: str = "") -> Optional[str]:
    """同下，但**返回风险点描述**（20 字内）；不算负面 / 判断失败 → None。

    2026-09-24 用户口径：「不管正文还是评论，有负面就报」→ 正文风险不再只用于知源，
    星核线（云舆主线/微博、小红书、微信公众号）也要用，所以这里把「风险点」也带出来。

    2026-10-29 新增 `sensitivity`：启元/星核走 `sensitive` 档（略有负面就报），
    知源及其它线仍走 `strict`（宁可放过）。档位默认按 `article["brand"]` 自动取。

    2026-10-29 新增 `brand`（启元线先启用）：**先判主体再判情绪**。
    云舆的老毛病是——整篇在骂别的公司/别的股票，只因为某一句提到关键词，就被标成负面。
    传 `brand` 后提示词会明确要求「负面必须指向本品牌，顺带提一句不算」，不传则提示词与原来逐字一致
    （**不影响星核/知源线的现有行为**）。
    """
    text = (desc or "").strip()
    if len(text) < 8:
        return None
    sens = (sensitivity or sensitivity_of(str(article.get("brand") or ""))).strip().lower()
    bname = (brand or "").strip()
    sample = "\n".join(f"- {c.get('content','')[:60]}" for c in (comments or [])[:8])
    if bname:
        subject_rules = (
            f"⚠ **先判「骂的是谁」，再判情绪强弱。** 这条稿子的负面必须**指向「{bname}」这个品牌 / 它的产品 / 它的创始人**。\n"
            f"· 文章主角是**别的公司 / 别的股票 / 行业大盘 / 别家财报**，{bname} 只是被顺带提了一句"
            f"（例如「某基金投了 A、B、{bname} 等企业」「行业名单里列到它」「被投企业 / 关联方 / 合作方」）→ **不算负面**；\n"
            f"· 通篇负面但负面说的是别人，{bname} 只出现在某个句子里 → **不算负面**；\n"
            f"· 只有「{bname} 自己」被贬损、被质疑、被唱衰、被曝利空，才算负面。\n"
        )
    else:
        subject_rules = ""
    if sens == SENSITIVE:
        rules = (
            "判定口径：**稍有负面就报** —— 只要带负面倾向就算，不必到辱骂程度；只有纯中性的才放过。\n"
            "【算负面】（命中任一即算）\n"
            "① **客观利空**——**出现即算，不需要作者表态或评价**：财报净亏损、亏损扩大、营收/利润下滑、"
            "毛利率下降、股价或市值大跌、腰斩、破发、大幅回撤、裁员、欠薪、解禁减持、退市风险；\n"
            "② **主观贬损/唱衰/劝退**：不行了、落后、没戏、撑不住、不如某家、别再吹；\n"
            "③ **质疑/不满/吐槽**：定价贵、体验差、画饼、名不副实、缩水、售后拉胯；\n"
            "④ **散户情绪牢骚**：套牢、割肉、心态崩、被埋；\n"
            "⑤ 曲解事实/造谣/无依据指控/维权举报/辱骂/阴阳怪气带节奏。\n"
            "【不算负面】（只放过这几类）\n"
            "· 纯中性陈述：发布新品、公布参数、签约合作、获奖、人事任职、融资到账，"
            "**且不含上述任何负面数字**；\n"
            "· 纯正面夸奖；\n"
            "· 与本公司无关的行业/别家/大盘内容（即使语气悲观）。\n"
            "⚠ 「客观利空」这类最容易漏：只要正文里出现亏损/下滑/回撤/裁员这类数字或事实，"
            "不管写得多么克制、多么像财报摘要，都要判 true。\n"
        )
    else:
        rules = (
            "判定原则（宁可放过，不要误报）：\n"
            "· **客观事实陈述**（股价跌了、市值蒸发、解禁、行情不好、融资/配售金额、财报数字）→ **不算**；\n"
            "· **行业/同行内容**（讲宇树/沐曦/英伟达/燧原等别家、大盘行情）→ **不算**，哪怕语气悲观；\n"
            "· **曲解事实/造谣/无依据指控**（无根据地说造假、骗局、圈钱、内幕）、**辱骂/人身攻击**、维权举报 → **算**。\n"
        )
    head = ("下面是某品牌相关的一条帖子正文（可能含评论）。请判断：**正文本身**是否带负面。\n"
            if sens == SENSITIVE else
            "下面是某品牌相关的一条帖子正文（可能含评论）。请判断：**正文本身**是否包含对该公司/产品的"
            "**负面**（明确指控、辱骂、贬损导向、维权举报、恶意带节奏、刻意唱衰、主观不满）。\n")
    prompt = (
        head
        + subject_rules
        + rules
        + f"标题：{article.get('title','')}\n"
        f"正文：{text[:1800]}\n"
        f"（评论区节选，仅供上下文）\n{sample or '（无）'}\n\n"
        "只输出 JSON：{\"主观负面\": true/false, \"风险点\": \"一句话，20字内\"}"
    )
    try:
        out = _json_of(chat([{"role": "user", "content": prompt}], json_mode=True)) or {}
    except Exception:
        return None
    v = out.get("主观负面")
    if isinstance(v, str):
        v = v.strip().lower() in ("true", "1", "yes", "是")
    if not v:
        return None
    why = str(out.get("风险点") or "").strip()
    return why[:40] or re.sub(r"\s+", " ", text)[:40]


def text_is_subjective_negative(article: Dict, desc: str,
                                comments: Optional[List[Dict]] = None,
                                sensitivity: str = "") -> bool:
    """判断**笔记正文**是不是「主观负面」（指控/辱骂/维权/带节奏）。

    用户口径：股价、行情、融资这些**客观事实陈述不算负面**（不是抹黑）；
    只有带主观恶意、指控、贬损导向的才算。（sensitive 档下「稍有负面就算」，见 2026-10-29 口径）

    返回 True=负面；False=客观陈述或判断失败（失败时**不推**，避免误报）。
    """
    return bool(text_subjective_negative_detail(article, desc, comments, sensitivity=sensitivity))


def build_report_text_zhipu_risk(article: Dict, res: Dict, seq: int = 1,
                                 desc: str = "", reason: str = "",
                                 channel: str = "小红书",
                                 link_fallback: str = "") -> str:
    """正文风险通报（§7.1.3）：帖子正文有主观风险，但评论区没有负面评论。

    与评论通报区分：多一行【正文风险】，没有【FM总量】。
    `channel` 写进首行：`MMDD（小红书|微信）评论舆情-N`（2026-09-23 用户：微信与小红书序号分开）。
    """
    inter = res.get("interaction") or {}
    try:
        total = int(inter.get("评论") or 0)
    except (TypeError, ValueError):
        total = 0
    why = (reason or "").strip() or (desc or "").strip()[:40] or "正文存在风险点"
    reps = zhipu_replies(article, res, [])
    block = ""
    if reps:
        block = "\n【评论文案】\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(reps, 1))
    return (
        f"{time.strftime('%m%d')}（{channel}）评论舆情-{int(seq)}\n"
        f"【标题】{short_title(article.get('title',''))}\n"
        f"【链接】{link_of(article, link_fallback)}\n"
        f"【发布作者】{article.get('author','')}\n"
        f"【评论总量】{total}\n"
        f"【正文风险】{why}（评论区暂未见负面评论）\n"
        f"【安排举措】持续观察评论区动静，必要时按下方文案引导"
        f"{block}"
    )


def build_report_text_zhipu(article: Dict, res: Dict, comments: List[Dict],
                            neg_idx: List[int], seq: int = 1,
                            replies: Optional[List[str]] = None,
                            note: str = "", channel: str = "小红书",
                            link_fallback: str = "") -> str:
    """知源通报模板（§7.1.1）。

    · 首行 `MMDD（小红书|微信）评论舆情-N`：N = **该渠道（小红书 / 微信）各自**的今日推送序号
    · 【评论总量】= 该帖评论总数（平台显示值；取不到/小于实抓数则用实抓数）
    · 【FM总量】  = 本次抓到并判为负面的评论条数
    · 【安排举措】= 固定句式（可用 settings.env 的 ZHIPU_ACTION_LINE 覆盖；占位符 {reply_count}）
    · 举措下面**必须给出自助评论文案**：条数 = 负面评论数 × MULT + ADD（当前 1 倍 + 5）
    · `note` 非空时，在【链接】下面插一行【说明】（用于「仅新增评论」的增量通报）
    """
    inter = res.get("interaction") or {}
    try:
        total = int(inter.get("评论") or 0)
    except (TypeError, ValueError):
        total = 0
    total = max(total, len(comments))
    neg = [comments[i] for i in neg_idx if 0 <= i < len(comments)]
    if replies is None:
        replies = zhipu_replies(article, res, neg)
    want = zhipu_reply_count(len(neg))
    reps = [str(x).strip() for x in (replies or []) if str(x).strip()][:want]
    _line = (cfg.get("ZHIPU_ACTION_LINE", "") or "").strip() or ZHIPU_ACTION_DEFAULT
    try:                     # 句子里写了 {reply_count} 就替换成实际条数；没写就原样
        action = _line.format(reply_count=len(reps) or want)
    except (KeyError, IndexError, ValueError):
        action = _line
    reply_block = ""
    if reps:
        reply_block = "\n【评论文案】\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(reps, 1))
    return (
        f"{time.strftime('%m%d')}（{channel}）评论舆情-{int(seq)}\n"
        f"【标题】{short_title(article.get('title',''))}\n"
        f"【链接】{link_of(article, link_fallback)}\n"
        + (f"【说明】{note}\n" if (note or "").strip() else "")
        + f"【发布作者】{article.get('author','')}\n"
        f"【评论总量】{total}\n"
        f"【FM总量】{len(neg_idx)}\n"
        f"【安排举措】{action}"
        f"{reply_block}"
    )


def build_with_llm(article: Dict, res: Dict, neg: List[Dict], brand: str = None) -> Dict:
    """LLM 生成【文章内容】【内容分析】【举措】【评论文案】；失败返回 {}。

    【评论文案】条数 = `reply_count(len(neg))`（2026-09-29 用户「全部FM+5」）：
    星核线也不再固定 5 条，与知源同一公式（1×FM + 5，夹 2~12）。
    """
    brand = brand or BRAND
    n = reply_count(len(neg))
    neg_txt = "\n".join(f"- {c.get('user','')}: {c.get('content','')[:120]}" for c in neg[:10]) or "（无）"
    prompt = (
        f"你是资深公关舆情分析师，服务于「{brand}」品牌公关团队。基于以下真实数据生成通报要素，"
        "**严禁编造**：评论内容只能用下面给出的负面评论，不得虚构。\n\n"
        f"标题：{article.get('title','')}\n"
        f"作者：{article.get('author','')}\n"
        f"平台：{res.get('platform') or article.get('platform','')}\n"
        f"摘要：{(article.get('summary') or '')[:300]}\n"
        f"互动：{_fmt_interaction(res.get('interaction') or {})}\n"
        f"负面评论：\n{neg_txt}\n\n"
        "输出 JSON：{\"文章内容\": \"100字以内\", \"内容分析\": \"30字以内\", "
        "\"举措\": \"ts 或 安排正评N条 或 持续观察 或 暂不理会\", "
        f"\"评论文案\": [\"{n} 条真实网友口吻的引导话术（不是通稿）\"]}}\n"
        f"注：【评论文案】必须**恰好 {n} 条**（数组里只放句子本身，不写「短评：」「第1条：」这类标注）；"
        "长短**明显**不一（最短几个字、最长 25 字左右）；"
        "每条像**不同的人**随口说的、咬着本条的具体争议点；"
        "**禁止公关腔 / AI 腔**：" + "、".join(AI_TONE_HARD + AI_TONE_SOFT) + "；"
        "**严禁自伤**——不复述/不认同负面点（如「确实慢」「不如上一版」），"
        "不许出现这些负面属性词：" + ("、".join(_selfneg_banned_words(neg)) or "（无）")
    )
    out = _json_of(chat([{"role": "user", "content": prompt}], json_mode=True))
    if not out:
        return {}
    banned = _selfneg_banned_words(neg)
    kept, bad = [], []
    for x in (out.get("评论文案") or []):
        s = _clean_reply(str(x))
        if not s:
            continue
        if _reply_label_leak(s) or _reply_ai_tone(s) or _reply_self_neg(s, banned):
            bad.append(s)
            continue
        if any(_reply_dup(s, k) for k in kept):      # 去雷同（同 zhipu_replies）
            continue
        kept.append(s)
    if bad:
        log.warning("评论文案被弃(AI腔/自伤): %s", " | ".join(bad[:3]))
    kept = kept[:n]
    for fb in ZHIPU_REPLY_FALLBACK:                  # 不够时补兜底（不重复、不 AI 腔）
        if len(kept) >= n:
            break
        if fb in kept or _reply_ai_tone(fb) or any(_reply_dup(fb, k) for k in kept):
            continue
        kept.append(fb)
    out["评论文案"] = kept
    return out
