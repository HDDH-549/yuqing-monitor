# -*- coding: utf-8 -*-
"""红框评论证据图。

做法（确定性、不用视觉模型）：
  页面内按**去标点/去空白**后的文本匹配定位评论 DOM → scrollIntoView → 截该区域
  → PIL 画红框 → 多条纵向拼成一张图。
定位不到任何靶点 → 兜底截页面首屏。
"""
import io
import logging
import re
import time
from pathlib import Path
from typing import List, Optional

import browser
import config as cfg

log = logging.getLogger(__name__)

_JS_FIND = r"""(frag) => {
  const norm = s => (s || '').replace(/[\s\u3000-\u303f\uff00-\uffef!-\/:-@\[-`{-~]/g, '');
  const t = norm(frag);
  if (!t) return null;
  const els = document.querySelectorAll('div,span,p,li,section,article,td');
  let best = null, bestLen = 1e9;
  for (const e of els) {
    if (e.children.length > 40) continue;
    const raw = e.innerText || '';
    if (raw.length > 400) continue;
    const n = norm(raw);
    if (n.includes(t) && n.length < bestLen) { best = e; bestLen = n.length; }
  }
  if (!best) return null;
  // 向上找更像"一条评论"的容器（带昵称/点赞的块），但不要吞掉整页
  let box = best;
  for (let i = 0; i < 4 && box.parentElement; i++) {
    const p = box.parentElement;
    const pr = p.getBoundingClientRect();
    if (pr.width > 1360 || pr.height > 600) break;
    box = p;
    if ((box.innerText || '').length > 320) break;
  }
  try { box.scrollIntoView({block: 'center'}); } catch (e) {}
  const r = box.getBoundingClientRect();
  return {x: r.x, y: r.y, w: r.width, h: r.height, text: (box.innerText || '').slice(0, 200)};
}"""


def _norm(s: str) -> str:
    return re.sub(r"[\s\u3000-\u303f\uff00-\uffef!-/:-@\[-`{-~]", "", s or "")


def _crop_and_frame(png_bytes: bytes, box: dict, pad: int = 12):
    from PIL import Image, ImageDraw
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    W, H = img.size
    x = max(0, int(box["x"]) - pad)
    y = max(0, int(box["y"]) - pad)
    x2 = min(W, int(box["x"] + box["w"]) + pad)
    y2 = min(H, int(box["y"] + box["h"]) + pad)
    if x2 - x < 60 or y2 - y < 30:
        x2, y2 = min(W, max(x + 460, x2)), min(H, max(y + 130, y2))
    crop = img.crop((x, y, x2, y2))
    d = ImageDraw.Draw(crop)
    for i in range(3):
        d.rectangle([i, i, crop.size[0] - 1 - i, crop.size[1] - 1 - i], outline=(255, 0, 0))
    return crop


def _stack(crops: List, out_path: Path, width: int = 900) -> Optional[Path]:
    from PIL import Image
    if not crops:
        return None
    resized = []
    for c in crops:
        if c.size[0] > width:
            h = int(c.size[1] * width / c.size[0])
            c = c.resize((width, h))
        resized.append(c)
    gap = 10
    total_h = sum(c.size[1] for c in resized) + gap * (len(resized) + 1)
    canvas = Image.new("RGB", (width + gap * 2, total_h), (255, 255, 255))
    y = gap
    for c in resized:
        canvas.paste(c, (gap, y))
        y += c.size[1] + gap
    canvas.save(out_path, quality=88)
    return out_path


# ── 防止「自动播放」把页面滚动/跳到下一条（2026-10-14 用户：碰到视频链接先暂停自动播放）──
#   抖音/小红书/视频号等视频页：一打开就自动播放，播放完/滚动会切到推荐的下一条，
#   导致截图时页面已经不是目标那条（用户实测：推送的抖音跟标题对不上）。
#   这里：① 捕获 play 事件直接暂停（拦住之后所有自动播放）；② 立刻 pause 现有 video/audio。
_PAUSE_JS = r"""() => {
  try {
    if (!window.__evp) {
      window.__evp = true;
      document.addEventListener('play', function(e){ try { e.target.pause(); } catch(_){} }, true);
    }
    document.querySelectorAll('video,audio').forEach(function(v){
      try { v.pause(); v.autoplay = false; v.removeAttribute('autoplay'); v.muted = true; } catch(_){}
    });
  } catch(_){}
}"""


def _pause_media(page):
    """暂停页面内所有视频/音频并禁止其自动播放（失败忽略）。"""
    if cfg.get_int("EVIDENCE_PAUSE_VIDEO", 1) != 1:
        return
    try:
        page.evaluate(_PAUSE_JS)
    except Exception:
        pass


def _expand_comments(page, limit: int = 6):
    """点掉「展开/展开更多评论/查看更多」——评论懒加载不点开就搜不到（2026-09-17 加）。"""
    try:
        page.evaluate("""(limit) => {
          const els = [...document.querySelectorAll('div,span,button,a')];
          let n = 0;
          for (const e of els) {
            if (n >= limit) break;
            const t = (e.innerText || '').trim();
            if (!t || t.length > 12) continue;
            if (t === '展开' || t === '查看更多评论' || t.startsWith('展开更多') || t === '点击查看' || t === '更多') {
              try { e.click(); n++; } catch (err) {}
            }
          }
          return n;
        }""", limit)
    except Exception as e:
        log.warning("展开评论失败（忽略）: %s", e)


def _locate(page, frag: str):
    """前 40 字 / 后 30 字两次尝试定位。"""
    for probe in (frag[:40], frag[-30:]):
        try:
            box = page.evaluate(_JS_FIND, probe)
        except Exception:
            box = None
        if box:
            return box
    return None


def make_evidence(url: str, comment_texts: List[str], out_path, max_items: int = 4) -> Optional[Path]:
    """生成证据图，返回文件路径；完全失败返回 None。"""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 去重后再截断（同一条评论重复传入 → 会在图里被圈两次，2026-09-15 用户反馈）
    seen_t, uniq_t = set(), []
    for t in (comment_texts or []):
        if not t or len(_norm(t)) < 6:
            continue
        k = _norm(t)
        if k in seen_t:
            continue
        seen_t.add(k)
        uniq_t.append(t)
    texts = uniq_t[:max_items]
    page = browser.page()
    crops = []
    wait_ms = cfg.get_int("EVIDENCE_WAIT_MS", 7000)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(wait_ms)
        _pause_media(page)                      # 先冻结自动播放，避免后续滚动/跳条
        try:
            page.evaluate("() => window.scrollTo(0, 0)")
        except Exception:
            pass
        for _ in range(4):
            page.mouse.wheel(0, 1400)
            page.wait_for_timeout(700)
        _expand_comments(page)
        page.wait_for_timeout(600)
        # 两轮定位：第一轮没找全，多等一会儿 + 再滚下去重试（评论懒加载/进场慢，2026-09-17 修）
        found: dict = {}
        for attempt in range(2):
            for t in texts:
                if t in found:
                    continue
                box = _locate(page, t)
                if box:
                    found[t] = box
            if len(found) >= len(texts) or attempt == 1 or not texts:
                break
            page.wait_for_timeout(3000)
            for _ in range(3):
                page.mouse.wheel(0, 1400)
                page.wait_for_timeout(600)
            _expand_comments(page)
        for t in texts:
            _pause_media(page)              # 截图前再冻一次（滚动/等待期间可能又开始播）
            box = _locate(page, t)          # 重新定位：保证坐标和当前视口一致
            if not box:
                continue
            page.wait_for_timeout(500)
            _pause_media(page)
            shot = page.screenshot(clip={"x": 0, "y": 0,
                                         "width": min(1400, page.viewport_size["width"]),
                                         "height": min(950, page.viewport_size["height"])})
            crops.append(_crop_and_frame(shot, box))
        if not crops:
            # 兜底：首屏（**会退化成「图上看不出哪条是负面」** → 必须留日志）
            log.warning("证据图退化：%s 个靶点一个都没定位到 → 改拍整屏 %s", len(texts), url[:80])
            page.evaluate("() => window.scrollTo(0, 0)")
            page.wait_for_timeout(600)
            _pause_media(page)
            shot = page.screenshot()
            from PIL import Image
            crops.append(Image.open(io.BytesIO(shot)).convert("RGB"))
    except Exception as e:
        log.warning("生成证据图失败 %s: %s", url, e)
        if not crops:
            return None
    return _stack(crops, out_path)
