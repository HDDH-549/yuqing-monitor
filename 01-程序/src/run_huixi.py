# -*- coding: utf-8 -*-
"""启元智驾线（2026-10-29 新建 · 第三条品牌线）。

用法：
  python run_huixi.py                      # 正常跑（按 config 的 days/scope/limit 推企微）
  python run_huixi.py --dry                # 干跑：只打印分类结果与模板，不推、不记账
  python run_huixi.py --days 3 --limit 20  # 临时覆盖
  python run_huixi.py --force              # 忽略 8–21 点监测时段限制

数据源：云舆「启元智驾」方案（sid=100003，方案分类 100000）。
与星核/知源线的差别（别照着 run_stream.py 想）：
  · **不抓原文、不抓评论、不出证据图**——云舆给的标题/摘要/链接就是全部素材；
  · **只报有负面的**（2026-10-29 用户改口径：「纯中性的不报，稍有负面的就报」）；
    负面判定 = 云舆标注 **或** 标题严重负面词 **或** 本地 LLM（sensitive 档：贬损/质疑/吐槽/利空都算）；
  · 模板只有【类别】+【平台】媒体 + 发布日期 + 标题 + 链接，没有举措/评论文案/互动量；
  · 通报分三类：命中创始人姓名 →【创始人动态】；命中品牌词 →【品牌动态】；其余 →【行业动态】；
  · 监测时段 08:00–21:00（文档口径，非人工时段的数据次日 8 点后补）。
"""
import argparse
import io
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import config as cfg
import evidence
import judge
import lock
import push
import yuqing
from paths import DATA_DIR, LOGS_DIR, OUT_DIR

SEEN_FILE = DATA_DIR / "huixi_seen.json"

CAT_FOUNDER = "创始人动态"
CAT_BRAND = "品牌动态"
CAT_INDUSTRY = "行业动态"
CAT_ORDER = {CAT_FOUNDER: 0, CAT_BRAND: 1, CAT_INDUSTRY: 2}


def setup_log(name: str = "run_huixi"):
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    sh = logging.StreamHandler(io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True))
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(LOGS_DIR / f"{name}.log", encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except Exception as e:      # 日志落盘失败不该让整条线挂掉
        print(f"[warn] 日志文件不可用: {e}")
    return logger


log = setup_log()


# ── 已推送记录（同题/同链接不重推）────────────────────────────
def load_seen() -> dict:
    try:
        d = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and "urls" in d:
            return d
    except Exception:
        pass
    return {"urls": {}, "titles": {}}


def save_seen(d: dict) -> None:
    cutoff = time.time() - 30 * 86400          # 只留 30 天，防文件无限膨胀
    for k in ("urls", "titles"):
        d[k] = {u: ts for u, ts in (d.get(k) or {}).items() if float(ts) >= cutoff}
    try:
        SEEN_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("已推送记录写入失败: %s", e)


# ── 归类 / 标注 ───────────────────────────────────────────────
def _hit(text: str, words) -> bool:
    return any(w and w in text for w in words)


def classify(art: dict) -> str:
    """三分类（2026-10-29 口径，待用户确认）：

      ·【创始人动态】= **标题**命中创始人姓名（真正以人为主题的稿子）；
      ·【品牌动态】  = 标题或摘要命中品牌词（云舆给的摘要就是「命中片段」，
                       公司报道里带一句创始人背景的仍归品牌，不抢创始人这一类）；
      ·【行业动态】  = 都不中。
    """
    title = art.get("title", "") or ""
    text = f"{title} {art.get('summary','') or ''}"
    if _hit(title, cfg.get_list("HUIXI_FOUNDER_KEYWORDS")):
        return CAT_FOUNDER
    if _hit(text, cfg.get_list("HUIXI_BRAND_KEYWORDS")):
        return CAT_BRAND
    return CAT_INDUSTRY


def sentiment_label(art: dict) -> str:
    """文档只允许「中性 / 负面」两种标注；云舆标「正面」的按中性记（另计数）。"""
    return "负面" if "负" in (art.get("sentiment") or "") else "中性"


def local_verdict(art: dict) -> tuple:
    """本地对「标题 + 摘要」做一遍负面判定 → (verdict, 风险点)。

    verdict 三态，**必须区分「判为中性」和「没法判」**：
      · "neg"     —— 判出负面
      · "neu"     —— 判为中性 / 正面
      · "unknown" —— 文本太短或 LLM 调用失败，无法判断

    启元线不抓原文、不抓评论，只能拿云舆给的「标题 + 摘要」判：
      ① 标题命中 SEVERE_WORDS → 直接算负面（不烧 LLM）；
      ② 否则走 LLM **sensitive 档**：主观贬损/唱衰、质疑吐槽、散户牢骚、客观利空 都算，
         只放过纯中性陈述与纯正面（见 judge._SENS_COMMENT_RULES 同源口径）。
    """
    title = art.get("title", "") or ""
    if judge.is_severe(title):
        return "neg", "标题含严重负面表述"
    # 结构性噪声：活动招募 / 报名 / 直播预告 / 招聘 这类标题不是舆情，别让 sensitive 档把它判成负面
    # （2026-10-29 实测误报：「WISE2026「产业对接」技术方招募开启」被判【行业动态】负面）
    if _hit(title, cfg.get_list("HUIXI_NOISE_WORDS")):
        return "neu", ""
    text = f"{title} {re.sub(r'<[^>]+>', '', art.get('summary') or '')}".strip()
    if len(text) < 8:
        return "unknown", ""
    try:
        why = judge.text_subjective_negative_detail(
            {"title": title}, text, None, sensitivity=judge.SENSITIVE,
            brand=cfg.get("HUIXI_BRAND", "启元智驾")) or ""
        return ("neg", why) if why else ("neu", "")
    except Exception as e:
        logging.getLogger("run_huixi").warning("本地负面判定失败（按无法判断处理）: %s", str(e)[:80])
        return "unknown", ""


def local_negative(art: dict) -> str:
    """兼容旧名：只关心「本地是否判出负面」。"""
    v, why = local_verdict(art)
    return why if v == "neg" else ""


def neg_label(art: dict) -> tuple:
    """综合判定 → (label, 风险点, 来源)。**云舆标的负面也要复核**（2026-10-29 用户口径）。

    来源（`src`）：
      · "both"        云舆标负面 **且** 本地复核也判负面 → 负面
      · "sys"         云舆标负面，本地判不出（文本太短/LLM 挂了）→ 仍按负面（不轻易推翻系统）
      · "local"       云舆标中性，**本地判出负面** → 负面（中性池里捞回来的）
      · "sys_reject"  云舆标负面，**本地复核判为中性** → 降级成中性（系统误判，不推）
      · ""            两边都判中性
    """
    sys_neg = sentiment_label(art) == "负面"
    v, why = local_verdict(art)
    if sys_neg:
        if v == "neu":
            return "中性", "", "sys_reject"
        return "负面", (why or "云舆标注为负面"), ("both" if v == "neg" else "sys")
    if v == "neg":
        return "负面", why, "local"
    return "中性", "", ""


def fmt_date(s: str) -> str:
    """云舆 newsPosttime `2026-10-29 10:30:00` → `2026年10月29日`。"""
    m = re.match(r"\s*(\d{4})-(\d{1,2})-(\d{1,2})", s or "")
    if m:
        return f"{m.group(1)}年{int(m.group(2))}月{int(m.group(3))}日"
    return (s or "").strip()


def title_key(title: str) -> str:
    """同题去重用：去掉空白/标点后比较，避免「标点差异」被当成两条。

    另外去掉尾部「 - 富途牛牛」「_新浪科技」这类平台后缀——同一篇稿在不同平台
    常这么带尾巴（2026-10-29 实测：东方财富 / 富途牛牛 同稿标题只差 ` - 富途牛牛`）。
    """
    t = (title or "").strip()
    t = re.sub(r"\s*[-_|｜—]{1,3}\s*[^-_|｜—]{1,14}$", "", t)
    return re.sub(r"[\s\u3000·,，。、!！?？:：;；\"'“”‘’()（）\[\]【】\-—_/|]+", "", t)


def clean_title(title: str, max_len: int = 70) -> str:
    """云舆的部分「标题」其实是标题+正文开头（今日头条常见，用全角空格分隔），截一下。"""
    t = re.sub(r"\s+", " ", (title or "")).strip()
    t = re.split(r"[\u3000]{2,}", t)[0] or t
    return t if len(t) <= max_len else t[:max_len].rstrip() + "…"


def pick_summary(art: dict) -> str:
    """【概述】= 云舆摘要里挑一句最贴题的话（约 60 字内）。

    2026-10-29 用户给的模板样例里【概述】是一句人写的短话，不是整段摘要。
    做法（不烧 LLM）：按句号/分号切句 → **优先挑命中品牌/人名的那个分句**
    → 其次第一句 → 都太长就截断加「…」。
    """
    max_len = cfg.get_int("HUIXI_SUMMARY_MAX", 60) or 60
    raw = re.sub(r"<[^>]+>", "", art.get("summary") or "")
    raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        return ""

    def _cut(s: str) -> str:
        s = s.strip(" ，,、;；")
        if len(s) <= max_len:
            return s
        s = s[:max_len]
        # 截断点正好落在引号/括号里 → 退回到开括号之前，别留半截「大脑…
        for op, cl in (("「", "」"), ("“", "”"), ("（", "）"), ("(", ")"), ("【", "】")):
            if s.count(op) > s.count(cl):
                i = s.rfind(op)
                if i > 8:
                    s = s[:i]
        return s.rstrip("，,、 。") + "…"

    parts = [p.strip() for p in re.split(r"(?<=[。；！？;!?])", raw) if p.strip()]
    kw = cfg.get_list("HUIXI_BRAND_KEYWORDS") + cfg.get_list("HUIXI_FOUNDER_KEYWORDS")
    good = [p for p in parts if 12 <= len(p) <= max_len + 20]
    for p in good:
        if _hit(p, kw):
            return _cut(p)
    return _cut(good[0] if good else raw)


def build_text(art: dict, cat: str, label: str) -> str:
    """需求文档模板（2026-10-29 用户给的样例，逐字对齐）：

        【品牌动态】中性

        标题：雷军、云枢押注的清华系机器人芯片黑马，要去IPO了
        链接：https://mp.weixin.qq.com/s/xxx
        概述：机器人芯片黑马启元科技启动IPO辅导，年内累计融资超25亿元
        发布日期：2026年10月29日
        发布平台：微信
        发布人：独角兽早知道
    """
    plat = (art.get("media_type") or art.get("platform") or "未知平台").strip()
    author = (art.get("author") or "").strip() or "未知"
    lines = [f"【{cat}】{label}", "",
             f"标题：{clean_title(art.get('title', ''))}",
             f"链接：{art.get('url', '').strip()}"]
    summ = pick_summary(art)
    if summ:
        lines.append(f"概述：{summ}")
    lines += [f"发布日期：{fmt_date(art.get('publish_time', ''))}",
              f"发布平台：{plat}",
              f"发布人：{author}"]
    # 中性池里捞回来的负面：可选加一行判定来源（默认关，保持客户给的 6 字段模板不变）
    if label == "负面" and art.get("_neg_src") == "local" and cfg.get_int("HUIXI_SHOW_NEG_SRC", 0) == 1:
        lines.append("判定：云舆标中性，本地复核为负面")
    return "\n".join(lines)


# ── 监测时段 ──────────────────────────────────────────────────
def in_push_hours(now: datetime = None) -> bool:
    raw = (cfg.get("HUIXI_PUSH_HOURS", "") or "").strip()
    if not raw or "-" not in raw:
        return True
    try:
        lo, hi = [int(x.strip()) for x in raw.split("-", 1)]
    except ValueError:
        return True
    h = (now or datetime.now()).hour
    return lo <= h < hi if lo <= hi else (h >= lo or h < hi)


# ── 主流程 ────────────────────────────────────────────────────
def collect(days: int) -> list:
    sid = cfg.get("HUIXI_SCHEME_ID", "").strip()
    brand = cfg.get("HUIXI_BRAND", "启元智驾")
    if not sid:
        log.error("未配置 HUIXI_SCHEME_ID")
        return []
    arts = yuqing.fetch(sid, brand, days_back=days,
                        platforms=["total"], emotions=[],
                        max_pages=cfg.get_int("HUIXI_MAX_PAGES", 12))
    # 只要链接齐全的；按发布时间倒序（云舆默认按入库时间）
    arts = [a for a in arts if a.get("url") and a.get("title")]
    arts.sort(key=lambda a: a.get("publish_time", ""), reverse=True)
    return arts


def dedup(arts: list):
    """① 同链接去重 ② 同题去重（可选）。返回 (去重后列表, 去掉条数)。"""
    out, seen_url, seen_title = [], set(), set()
    by_title = cfg.get_int("HUIXI_DEDUP_TITLE", 1) == 1
    for a in arts:
        u = a["url"]
        if u in seen_url:
            continue
        tk = title_key(a["title"])
        if by_title and tk and tk in seen_title:
            continue
        seen_url.add(u)
        if tk:
            seen_title.add(tk)
        out.append(a)
    return out, len(arts) - len(out)


def wanted(art: dict, cat: str, label: str) -> bool:
    scope = (cfg.get("HUIXI_PUSH_SCOPE", "key") or "key").strip().lower()
    if scope == "all":
        return True
    if scope == "negative":
        return label == "负面"
    return label == "负面" or cat in (CAT_BRAND, CAT_FOUNDER)


def fetch_evidence(art: dict, brand: str) -> tuple:
    """进链接抓正文/评论 → 判负面 → 出红框证据图。

    2026-10-30 用户口径：「都要进对应链接截图，再判断并推送」。
    与旧行为的差别：以前启元线**不开链接、不截图**，只用云舆给的标题/摘要。

    返回 (img_path, extra_text)：
      · img_path —— 证据图路径（打不开就 None，仍会推文字）
      · extra_text —— 评论区判出的负面摘要（没有就空串，不硬凑）
    """
    url = (art.get("url") or "").strip()
    if not url.startswith("http"):
        return None, ""
    comments, neg = [], []
    try:
        from collectors import registry
        res = registry.fetch(url, art.get("media_type") or "", art.get("title") or "")
        if res and res.get("ok"):
            comments = res.get("comments") or []
            if comments:
                _art = {"title": art.get("title", ""), "url": url,
                        "author": art.get("author", ""),
                        "platform": res.get("platform") or art.get("media_type", "")}
                neg = judge.classify_negative(_art, comments, brand=brand) or []
                neg = [i for i in neg if 0 <= i < len(comments)]
        else:
            log.info("  取原文失败（%s）→ 仍尝试直接截图", (res or {}).get("err") or "抓不到")
    except Exception as e:
        log.info("  取原文异常（不影响截图）：%s", str(e)[:70])

    extra = ""
    if neg:
        extra = "评论区负面：\n" + "\n".join(
            f"- {(comments[i].get('content') or '')[:60]}" for i in neg[:3])

    texts = [comments[i].get("content") or "" for i in neg] or [art.get("title") or ""]
    key = abs(hash(url)) % 10**10
    img = None
    try:
        img = evidence.make_evidence(url, texts, OUT_DIR / f"evidence_huixi_{key}.jpg")
        log.info("  证据图：%s", img or "生成失败")
    except Exception as e:
        log.info("  证据图失败：%s", str(e)[:80])
    return img, extra


def run(days: int, limit: int, dry: bool, force: bool) -> dict:
    stats = {"fetched": 0, "deduped": 0, "skipped_seen": 0,
             "sel": 0, "pushed": 0, "failed": 0,
             CAT_FOUNDER: 0, CAT_BRAND: 0, CAT_INDUSTRY: 0, "负面": 0}

    if not force and not in_push_hours():
        log.info("当前不在监测时段（%s）→ 本轮跳过；确需试跑加 --force",
                 cfg.get("HUIXI_PUSH_HOURS", ""))
        return stats

    arts = collect(days)
    stats["fetched"] = len(arts)
    if not arts:
        log.info("云舆无数据 → 结束")
        return stats

    arts, dropped = dedup(arts)
    stats["deduped"] = dropped
    log.info("云舆 %s 条 → 去重后 %s 条（去重 %s）", stats["fetched"], len(arts), dropped)

    seen = load_seen()
    todo = []
    src_cnt = {}                      # 判定来源计数（见 neg_label）
    sys_neg_raw = 0                   # 云舆原始标负面的条数
    for a in arts:
        cat = classify(a)
        label, why, src = neg_label(a)     # 云舆标注 + 本地复核，双向都判（2026-10-29 用户口径）
        a["_neg_why"] = why
        a["_neg_src"] = src
        src_cnt[src] = src_cnt.get(src, 0) + 1
        if sentiment_label(a) == "负面":
            sys_neg_raw += 1
        stats[cat] = stats.get(cat, 0) + 1
        if label == "负面":
            stats["负面"] += 1
        if a["url"] in seen["urls"] or title_key(a["title"]) in seen["titles"]:
            stats["skipped_seen"] += 1
            continue
        if not wanted(a, cat, label):
            continue
        todo.append((a, cat, label))

    # 负面优先，其次创始人 / 品牌 / 行业；同级按发布时间倒序（已排好）
    todo.sort(key=lambda x: (0 if x[2] == "负面" else 1, CAT_ORDER.get(x[1], 9)))
    stats["sel"] = len(todo)
    log.info("分类：创始人 %s / 品牌 %s / 行业 %s | 负面 %s 条"
             "（云舆标负面 %s → 复核同意 %s / 无法判 %s / **判为中性降级 %s**；"
             "云舆标中性但本地判负面 %s）| 命中范围 %s 条 | 已推过跳过 %s",
             stats[CAT_FOUNDER], stats[CAT_BRAND], stats[CAT_INDUSTRY], stats["负面"],
             sys_neg_raw, src_cnt.get("both", 0), src_cnt.get("sys", 0),
             src_cnt.get("sys_reject", 0), src_cnt.get("local", 0),
             len(todo), stats["skipped_seen"])

    if not todo:
        log.info("本轮无新条目 → 不推")
        return stats

    if limit > 0:
        todo = todo[:limit]

    gap = (cfg.get_float("HUIXI_GAP_MIN", 3), cfg.get_float("HUIXI_GAP_MAX", 6))
    brand = cfg.get("HUIXI_BRAND", "启元智驾")

    # 2026-10-30：要进链接截图 → 用 Edge profile，必须先抢锁（与主线/微博/小红书共用同一个浏览器）
    need_browser = (cfg.get_int("HUIXI_EVIDENCE", 1) == 1) and not dry
    if need_browser:
        lock.cleanup_stale()
        lock.wait_ondemand(timeout=cfg.get_float("SCHED_WAIT_ONDEMAND_MIN", 30) * 60, tag="huixi")
        if not lock.claim("huixi"):
            log.info("已有启元线在跑（撞锁）→ 本轮不重复启动")
            return stats
        lock.wait_others_clear("huixi", timeout=180)
    try:
        for i, (a, cat, label) in enumerate(todo, 1):
            text = build_text(a, cat, label)
            img, extra = None, ""
            if need_browser:
                img, extra = fetch_evidence(a, brand)      # 进链接 → 抓评论 → 截图
                if extra:
                    text += "\n" + extra
            if dry:
                print(f"--- [{i}/{len(todo)}] ---\n{text}\n")
                continue
            ok = push.push_report(text, img, brand=brand)   # 有图就带图推
            if ok:
                stats["pushed"] += 1
                seen["urls"][a["url"]] = time.time()
                tk = title_key(a["title"])
                if tk:
                    seen["titles"][tk] = time.time()
                save_seen(seen)          # 每条落盘，中途挂了也不重推
                log.info("已推 [%s/%s] %s | %s | 图=%s", i, len(todo), cat, label,
                         "有" if img else "无")
            else:
                stats["failed"] += 1
                log.warning("推送失败 [%s/%s] %s", i, len(todo), a.get("title", "")[:40])
            if i < len(todo):
                time.sleep(random.uniform(*gap))
    finally:
        if need_browser:
            lock.release("huixi")

    if not dry:
        save_seen(seen)
    log.info("本轮结束：拉 %s / 去重 %s / 范围内 %s / 实推 %s / 失败 %s",
             stats["fetched"], stats["deduped"], stats["sel"], stats["pushed"], stats["failed"])
    return stats


def main():
    ap = argparse.ArgumentParser(description="启元智驾线：云舆 → 企微播报")
    ap.add_argument("--days", type=int, default=None, help="取云舆近 N 天（默认用 HUIXI_FETCH_DAYS）")
    ap.add_argument("--limit", type=int, default=None, help="单轮最多推几条（默认 HUIXI_PUSH_LIMIT）")
    ap.add_argument("--dry", action="store_true", help="干跑：只打印，不推不记账")
    ap.add_argument("--force", action="store_true", help="忽略 8–21 点监测时段")
    args = ap.parse_args()

    days = args.days if args.days is not None else cfg.get_int("HUIXI_FETCH_DAYS", 1)
    limit = args.limit if args.limit is not None else cfg.get_int("HUIXI_PUSH_LIMIT", 10)
    push.set_brand(cfg.get("HUIXI_BRAND", "启元智驾"))
    log.info("=== 启元智驾线开跑 days=%s limit=%s dry=%s ===", days, limit, args.dry)
    run(days, limit, args.dry, args.force)


if __name__ == "__main__":
    main()
