# -*- coding: utf-8 -*-
"""企业微信群机器人推送（支持多机器人：星核科技 / 知源 分开报）。

要点（规则书 §7.2、§7.5）：
  · 文字：msgtype=text
  · 图片：msgtype=image + image.base64 + image.md5（**不能用 upload_media**，会报 40004）
  · 图片需 < 2MB，PNG/JPG
  · 限流 3.5s/条（按机器人分别计数）
  · 多机器人路由（2026-09-15 起）——**两条线各一个群，别串**：
      - 星核科技通报 → `WECOM_WEBHOOK_URL`（新群 key=your-webhook-key…）
      - 知源通报     → `ZHIPU_WECOM_WEBHOOK_URL`（旧群 key=your-webhook-key…；未配置则退回星核科技机器人）
      - **微信线·知源 → `WX_ZHIPU_WECOM_WEBHOOK_URL`**（2026-09-19 用户指定，key=your-webhook-key…；
        只在 `set_line("wx")` 的进程里生效，其它 知源 线仍走 ZHIPU_ 那个群；
        未配置则退回 ZHIPU_WECOM_WEBHOOK_URL）
      - 告警         → **按「告警所属线」路由**（2026-09-17 v4.0.29 修）：
          有品牌上下文（run_stream 的 --brand / run_xhs 单品牌）→ **只发该品牌的机器人**，
          避免主线抓取风控告警串到知源/小红书群；无品牌上下文（登录态体检等全局告警）→ 两个都发。
          告警节流也按线各算（否则星核线的告警会把小红书线的告警节流掉）。
"""
import base64
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Dict, List, Optional

import requests

import config as cfg
from paths import DATA_DIR

log = logging.getLogger(__name__)

_last_push_ts: Dict[str, float] = {}
_last_alert_ts: Dict[str, float] = {}
ALERT_THROTTLE = 600  # 告警节流 10 分钟（按线各算）

MAIN_BRAND = "星核科技"
ZHIPU_BRAND = "知源"
HUIXI_BRAND = "启元智驾"

_alert_brand = ""          # 当前运行线的品牌上下文（决定告警发哪个群）
_line = ""                 # 当前运行的**线路**（"wx" = 微信线；空 = 其它线）

# 线路名 → 「该线路下 知源 走哪个配置项」
LINE_ZHIPU_KEY = {"wx": "WX_ZHIPU_WECOM_WEBHOOK_URL"}

# 品牌名 → 该品牌专用机器人配置项（2026-10-29 加「启元智驾」）
#   ⚠ 这些是**客户群**，只收本线通报；系统级告警（all_bots=True）**不进**这里。
BRAND_WEBHOOK_KEY = {HUIXI_BRAND: "HUIXI_WECOM_WEBHOOK_URL"}


def set_brand(brand: str) -> None:
    """设置当前线的品牌上下文：告警只发该品牌的机器人。传空 = 全局告警（两个都发）。"""
    global _alert_brand
    _alert_brand = (brand or "").strip()


def brand() -> str:
    return _alert_brand


def set_line(line: str) -> None:
    """设置当前运行的线路（run_wechat 传 "wx"）。同一线路的 知源 通报可能走不同的群。"""
    global _line
    _line = (line or "").strip().lower()


def line() -> str:
    return _line


def mask(url: str) -> str:
    """日志用：只留 key 前 8 位，避免整条 webhook 落日志。"""
    if not url:
        return "(未配置)"
    key = url.split("key=")[-1] if "key=" in url else url
    return "…" + key[:8]


def webhooks(brand: str = "", all_bots: bool = False) -> List[str]:
    """按品牌解析要发的机器人地址（去重）。线路（`set_line`）可覆盖 知源 的目标群。"""
    main = cfg.get("WECOM_WEBHOOK_URL", "").strip()
    zhipu = cfg.get("ZHIPU_WECOM_WEBHOOK_URL", "").strip() or main
    key = LINE_ZHIPU_KEY.get(_line or "")
    if key:
        zhipu = cfg.get(key, "").strip() or zhipu
    if all_bots:
        cand = [main, zhipu]
    elif brand and ZHIPU_BRAND in brand:
        cand = [zhipu]
    else:
        cand = [main]
    # 品牌专用群（启元智驾等）：有自己配置项就走自己的，没有就退回星核群
    if not all_bots and brand:
        for b, key_name in BRAND_WEBHOOK_KEY.items():
            if b in brand:
                cand = [cfg.get(key_name, "").strip() or main]
                break
    out, seen = [], set()
    for u in cand:
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _throttle(url: str, interval: Optional[float] = None):
    interval = interval if interval is not None else cfg.get_float("PUSH_INTERVAL_SECONDS", 3.5)
    last = _last_push_ts.get(url, 0.0)
    delta = time.time() - last
    if 0 < delta < interval:
        time.sleep(interval - delta)
    _last_push_ts[url] = time.time()


def _post(payload: dict, url: str) -> bool:
    if not url:
        log.warning("未配置企微 webhook（brand 路由为空）")
        return False
    try:
        r = requests.post(url, json=payload, timeout=20)
        js = r.json()
        if js.get("errcode") == 0:
            return True
        log.warning("企微推送失败(%s): %s", mask(url), js)
        return False
    except Exception as e:
        log.warning("企微推送异常(%s): %s", mask(url), e)
        return False


def _send_all(payload: dict, brand: str = "", all_bots: bool = False) -> bool:
    urls = webhooks(brand, all_bots=all_bots)
    if not urls:
        log.warning("没有可用的企微机器人地址")
        return False
    ok = True
    for u in urls:
        _throttle(u)
        ok = _post(payload, u) and ok
    return ok


def send_text(content: str, brand: str = "", all_bots: bool = False) -> bool:
    if not content:
        return False
    return _send_all({"msgtype": "text", "text": {"content": content}}, brand, all_bots)


def send_image(path, brand: str = "", all_bots: bool = False) -> bool:
    p = Path(path)
    if not p.exists():
        log.warning("图片不存在: %s", p)
        return False
    raw = p.read_bytes()
    if len(raw) > 2 * 1024 * 1024:
        log.warning("图片超过 2MB，跳过: %s (%.2f MB)", p, len(raw) / 1048576)
        return False
    payload = {"msgtype": "image", "image": {
        "base64": base64.b64encode(raw).decode("ascii"),
        "md5": hashlib.md5(raw).hexdigest(),
    }}
    return _send_all(payload, brand, all_bots)


def push_report(text: str, image_path=None, brand: str = "") -> bool:
    """一条通报：文字 + 证据图（图可选）。brand 决定发哪个机器人。"""
    ok = send_text(text, brand=brand)
    if image_path:
        ok = send_image(image_path, brand=brand) and (ok if ok is not None else True)
    return ok


def send_alert(text: str, brand_name: str = "", all_bots: Optional[bool] = None) -> bool:
    """风控/登录失效告警。

    路由：未显式给品牌 → 用当前线的品牌上下文（`set_brand`）→ 只发该群的机器人；
    没有品牌上下文（全局告警，如登录态体检）→ 两个机器人都发。
    节流 10 分钟，**按线各算**。
    """
    b = (brand_name or _alert_brand or "").strip()
    if all_bots is None:
        all_bots = not b                     # 有品牌 → 只发本线；无品牌 → 全局
    key = b or "__global__"
    now = time.time()
    if now - _last_alert_ts.get(key, 0.0) < ALERT_THROTTLE:
        return False
    _last_alert_ts[key] = now
    head = f"⚠️ 舆情系统告警（{b}线）" if b else "⚠️ 舆情系统告警"
    return send_text(f"{head}\n{text}", brand=b, all_bots=all_bots)


# ── 风控告警「连续命中才推」（2026-09-20 用户口径）──────────────────────
#   用户：「当第一次触发封控警告，先跳过该次搜索，连续两次触发封控，再推送警告」
#   → 每条线各存一个**连续命中计数**（落盘 data/block_streak.json，跨 cron 轮次）：
#       第 1 次命中  = 只跳过本次搜索（日志 warning，**不推企微**）；
#       连续第 N 次  = 才推告警（N = BLOCK_ALERT_AFTER，默认 2），文案带「连续第 N 次命中」；
#       一轮正常跑完（没命中）→ 该线计数归零。
BLOCK_STREAK_FILE = DATA_DIR / "block_streak.json"


def _load_block_streak() -> Dict[str, int]:
    try:
        d = json.loads(BLOCK_STREAK_FILE.read_text(encoding="utf-8")) or {}
        return {str(k): int(v) for k, v in d.items()}
    except Exception:
        return {}


def _save_block_streak(d: Dict[str, int]) -> None:
    try:
        BLOCK_STREAK_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("风控连续计数写入失败: %s", e)


def block_hit(line_key: str) -> int:
    """记一次风控命中，返回**连续**命中次数（落盘，跨轮次累计）。"""
    k = (line_key or "__global__").strip() or "__global__"
    d = _load_block_streak()
    n = int(d.get(k, 0)) + 1
    d[k] = n
    _save_block_streak(d)
    return n




def clear_block(line_key: str) -> None:
    """本轮**没**命中风控（正常跑完）→ 该线连续计数归零。"""
    k = (line_key or "__global__").strip() or "__global__"
    d = _load_block_streak()
    if d.pop(k, None) is not None:
        _save_block_streak(d)
        log.info("风控连续计数归零（%s）", k)


def alert_blocked(text: str, line_key: str = "global", brand_name: str = "",
                  all_bots: Optional[bool] = None) -> int:
    """风控告警（2026-09-20 起「连续才推」）。

    首次命中：只记数 + 日志「本轮仅跳过」，**不推企微**；
    连续命中 ≥ `BLOCK_ALERT_AFTER`（默认 2）次：才真正发告警。
    返回该线当前连续命中次数。
    """
    n = block_hit(line_key)
    need = cfg.get_int("BLOCK_ALERT_AFTER", 2) or 2
    if n < need:
        log.warning("风控命中第 %s 次（未达连续 %s 次）→ 本轮仅跳过，暂不推告警", n, need)
        return n
    log.warning("风控连续命中 %s 次 → 推送告警", n)
    send_alert(f"{text}\n（连续第 {n} 次命中）", brand_name=brand_name, all_bots=all_bots)
    return n
