# -*- coding: utf-8 -*-
"""企微智能机器人 · 长连接服务（@我 + 链接 → 模板）。

协议（官方「智能机器人长连接」）：
  · WS 地址      wss://openws.work.weixin.qq.com
  · 订阅         {"cmd":"aibot_subscribe","headers":{"req_id":..},"body":{"bot_id":..,"secret":..}}
  · 收消息       cmd=aibot_msg_callback（明文，无需解密），body.text.content 是文本
  · 回复         {"cmd":"aibot_respond_msg","headers":{"req_id":..},"body":{"msgtype":"stream",
                  "stream":{"id":..,"finish":bool,"content":".."}}}（content 支持 Markdown，≤20480 字节）
  · 心跳         {"cmd":"ping"}，建议 30s
  · 限制         **同一个机器人只能有一条长连接**，新连接会踢掉旧连接 → 本服务必须单实例

用法：
  python src/aibot_server.py           # 常驻（被 keepalive 拉起）
  python src/aibot_server.py --once    # 只连一次验证 botid/secret 是否有效，然后退出
"""
import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Dict, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import config as cfg                       # noqa: E402
from paths import DATA_DIR, LOGS_DIR, ROOT  # noqa: E402
import aibot_link2template as l2t           # noqa: E402

LOCK_FILE = DATA_DIR / ".aibot_running"
LOG_FILE = LOGS_DIR / "aibot.log"
WS_URL_DEFAULT = "wss://openws.work.weixin.qq.com"
MAX_STREAM_BYTES = 20000            # 官方上限 20480，留余量
BACKOFF = [2, 5, 10, 30, 60]

log = logging.getLogger("aibot")


# ── 基础设施 ────────────────────────────────────────────────
def setup_logging(verbose: bool = True):
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%m-%d %H:%M:%S")
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if verbose:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    log.setLevel(logging.INFO)


def _pid_alive(pid: int) -> bool:
    """pid 是否真活着。

    只 OpenProcess 成功还不够（pid 可能被复用、沙箱权限也可能让判断失真），
    再查一次退出码：只有 STILL_ACTIVE(259) 才算活。
    """
    if pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True                          # 拿不到退出码 → 保守当活
            return code.value == 259                 # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def read_lock() -> Optional[Dict]:
    if not LOCK_FILE.exists():
        return None
    try:
        info = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    return info if _pid_alive(int(info.get("pid") or 0)) else None


def claim_lock() -> bool:
    cur = read_lock()
    if cur and int(cur.get("pid") or 0) != os.getpid():
        return False
    LOCK_FILE.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8")
    return True


def release_lock():
    try:
        if LOCK_FILE.exists():
            info = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
            if int(info.get("pid") or 0) == os.getpid():
                LOCK_FILE.unlink()
    except Exception:
        pass


def clip(text: str, limit: int = MAX_STREAM_BYTES) -> str:
    b = (text or "").encode("utf-8")
    if len(b) <= limit:
        return text or ""
    return b[:limit].decode("utf-8", "ignore") + "\n…（内容过长已截断）"


def strip_mention(text: str) -> str:
    """去掉开头的 @机器人（群聊里以 @ 开头）。"""
    return re.sub(r"^\s*(?:@[^\s@]+[ \u2005]*)+", "", text or "").strip()


def _mentioned(text: str) -> bool:
    """这条消息是不是 @ 了机器人。

    企微长连接回调里，群聊 @ 会在正文里带上 `@机器人名`（官方示例 `"@RobotA hello robot"`）；
    有些客户端用 U+2005 四分之一空格分隔，一并认。单聊不走这个判断。
    """
    t = text or ""
    return ("@" in t) or ("\u2005" in t)


# ── 机器人 ──────────────────────────────────────────────────
class AiBot:
    def __init__(self):
        self.bot_id = cfg.get("AIBOT_BOT_ID", "").strip()
        self.secret = cfg.get("AIBOT_SECRET", "").strip()
        self.ws_url = cfg.get("AIBOT_WS_URL", WS_URL_DEFAULT).strip() or WS_URL_DEFAULT
        self.ping_sec = max(10, cfg.get_int("AIBOT_PING_SECONDS", 30))
        self.max_chars = cfg.get_int("AIBOT_MAX_ARTICLE_CHARS", 6000)
        self.default_kind = cfg.get("AIBOT_TEMPLATE", "brief").strip() or "brief"
        self.browser_fallback = cfg.get_int("AIBOT_BROWSER_FALLBACK", 1) == 1
        # 群聊里只在被 @ 时才响应（默认开；置 0 = 群里任何消息都理）
        self.require_mention = cfg.get_int("AIBOT_REQUIRE_MENTION", 1) == 1
        self._seen: Dict[str, float] = {}

    # -- 消息去重（5 分钟窗口）--
    def _dup(self, msgid: str) -> bool:
        now = time.time()
        self._seen = {k: v for k, v in self._seen.items() if now - v < 300}
        if len(self._seen) > 1000:
            self._seen.clear()
        if msgid in self._seen:
            return True
        self._seen[msgid] = now
        return False

    def _dup_repeat(self, who: str, url: str, window: float = 120.0) -> bool:
        """同一个人 + 同一条链接，窗口内只处理一次（企微重投 / 连点两下都会触发重复跑）。"""
        now = time.time()
        key = "R|%s|%s" % (who, url.split("?")[0])
        self._seen = {k: v for k, v in self._seen.items() if now - v < 300}
        last = self._seen.get(key)
        self._seen[key] = now
        return bool(last and (now - last) < window)

    @staticmethod
    async def _send(ws, payload: dict):
        await ws.send(json.dumps(payload, ensure_ascii=False))

    async def _ping_loop(self, ws):
        while True:
            await asyncio.sleep(self.ping_sec)
            try:
                await self._send(ws, {"cmd": "ping", "headers": {"req_id": uuid.uuid4().hex}})
            except Exception as e:
                log.warning("心跳发送失败：%s", e)
                return

    async def _respond(self, ws, req_id: str, stream_id: str, content: str, finish: bool):
        await self._send(ws, {
            "cmd": "aibot_respond_msg",
            "headers": {"req_id": req_id},
            "body": {"msgtype": "stream",
                     "stream": {"id": stream_id, "finish": bool(finish),
                                "content": clip(content)}},
        })

    # -- 单条消息处理 --
    async def handle(self, ws, req_id: str, body: dict):
        msgid = str(body.get("msgid") or "")
        if msgid and self._dup(msgid):
            log.info("重复回调，跳过 msgid=%s", msgid)
            return

        raw = self._raw_text(body)
        who = (body.get("from") or {}).get("userid", "?")
        chattype = body.get("chattype", "?")
        log.info("收到消息 from=%s chattype=%s msgtype=%s 文本=%r",
                 who, chattype, body.get("msgtype"), raw[:100])

        # 群聊里只在被 @ 时才动手（没 @ 的消息一律静默忽略，避免刷屏）
        if chattype == "group" and self.require_mention and not _mentioned(raw):
            log.info("群消息未 @机器人 → 静默忽略（不回复）")
            return

        text = strip_mention(raw)
        sid = msgid or uuid.uuid4().hex
        urls = l2t.extract_urls(text)
        if not urls:
            await self._respond(ws, req_id, sid, l2t.usage_text(), True)
            log.info("无链接 → 回使用说明")
            return

        url = urls[0]
        # 同一个人短时间内重复 @ 同一条链接（企微偶发重投、或手抖点两次）→ 只处理第一次
        if self._dup_repeat(who, url):
            log.info("重复 @ 同一条链接 → 跳过（%s）", url[:80])
            return

        kind = l2t.template_kind(text)      # 有模板关键词 → 只出稿；没有 → 跑一次检测
        if kind:
            log.info("处理链接 %s | 模板=%s", url, kind)
            await self._respond(ws, req_id, sid,
                                f"读稿中…\n{url}", False)
        else:
            log.info("处理链接 %s | 跑一次检测", url)
            await self._respond(ws, req_id, sid,
                                f"检测中…\n{url}", False)
        t0 = time.time()
        try:
            if kind:
                content = await asyncio.to_thread(self._build, text, kind)
            else:
                content = await asyncio.to_thread(self._detect, url)
        except Exception as e:
            log.exception("处理失败")
            content = f"处理这条链接时出错了：{type(e).__name__}: {e}\n可以稍后再试，或直接把正文贴给我。"
        log.info("处理完成 用时%.1fs 输出%d字", time.time() - t0, len(content))
        await self._respond(ws, req_id, sid, content, True)

    @staticmethod
    def _detect(url: str) -> str:
        """对一条链接跑一次完整检测（抓互动+评论→判负面→推群），回复一行摘要。"""
        import on_demand
        r = on_demand.run_url(url, brand="")
        log.info("检测结果：platform=%s pushed=%s msg=%s",
                 r.get("platform"), r.get("pushed"), r.get("msg"))
        return on_demand.summary_line(r)

    def _build(self, text: str, kind: str) -> str:
        urls = l2t.extract_urls(text)
        art = l2t.fetch_article(urls[0], browser_fallback=self.browser_fallback)
        if not art.get("ok"):
            return (f"没读到这篇的内容：{art.get('error', '未知原因')}\n"
                    f"链接：{urls[0]}\n可以把正文复制发我，我照样出模板。")
        out = l2t.build_template(art, kind=kind, max_chars=self.max_chars)
        return f"{l2t.KINDS.get(kind, kind)} · 已读 {art.get('chars', 0)} 字\n\n{out}"

    @staticmethod
    def _raw_text(body: dict) -> str:
        """取原始文本（**不剥 @**，判断有没有被 @ 要用它）。"""
        mt = body.get("msgtype")
        if mt == "text":
            return (body.get("text") or {}).get("content", "") or ""
        if mt == "mixed":
            items = (body.get("mixed") or {}).get("msg_item") or []
            parts = []
            for it in items:
                if isinstance(it, dict) and it.get("msgtype") == "text":
                    parts.append((it.get("text") or {}).get("content", ""))
            return "\n".join(parts)
        if mt == "voice":
            return (body.get("voice") or {}).get("content", "") or ""
        return ""

    # -- 连接生命周期 --
    async def run_once(self) -> bool:
        """连一次验证凭证（用于部署自检）。"""
        from websockets.asyncio.client import connect
        try:
            async with connect(self.ws_url, open_timeout=15) as ws:
                req = uuid.uuid4().hex
                await self._send(ws, {"cmd": "aibot_subscribe",
                                      "headers": {"req_id": req},
                                      "body": {"bot_id": self.bot_id, "secret": self.secret}})
                raw = await asyncio.wait_for(ws.recv(), timeout=15)
                log.info("订阅响应：%s", raw if isinstance(raw, str) else raw[:200])
                js = json.loads(raw) if isinstance(raw, str) else {}
                return int(js.get("errcode") or 0) == 0
        except Exception as e:
            log.error("连接失败：%s: %s", type(e).__name__, e)
            return False

    async def serve_forever(self):
        from websockets.asyncio.client import connect
        attempts = 0
        while True:
            try:
                log.info("连接 %s …", self.ws_url)
                async with connect(self.ws_url, open_timeout=15, ping_interval=None) as ws:
                    req = uuid.uuid4().hex
                    await self._send(ws, {"cmd": "aibot_subscribe",
                                          "headers": {"req_id": req},
                                          "body": {"bot_id": self.bot_id, "secret": self.secret}})
                    raw = await asyncio.wait_for(ws.recv(), timeout=15)
                    js = json.loads(raw) if isinstance(raw, str) else {}
                    if int(js.get("errcode") or 0) != 0:
                        log.error("订阅失败 errcode=%s errmsg=%s", js.get("errcode"), js.get("errmsg"))
                        await asyncio.sleep(BACKOFF[-1])
                        continue
                    log.info("订阅成功，开始收消息")
                    attempts = 0
                    hb = asyncio.create_task(self._ping_loop(ws))
                    try:
                        async for raw in ws:
                            try:
                                await self._dispatch(ws, raw)
                            except Exception as e:
                                log.warning("处理回调异常：%s: %s", type(e).__name__, e)
                    finally:
                        hb.cancel()
            except Exception as e:
                log.warning("连接断开：%s: %s", type(e).__name__, e)
            delay = BACKOFF[min(attempts, len(BACKOFF) - 1)]
            attempts += 1
            log.info("%ss 后重连（第 %d 次）", delay, attempts)
            await asyncio.sleep(delay)

    async def _dispatch(self, ws, raw):
        if not isinstance(raw, str):
            return
        try:
            js = json.loads(raw)
        except Exception:
            log.warning("非 JSON 帧：%r", raw[:120])
            return
        cmd = js.get("cmd")
        if cmd in ("pong", None):
            return
        if cmd == "aibot_event_callback":
            log.info("事件回调：%s", json.dumps(js.get("body"), ensure_ascii=False)[:200])
            return
        if cmd != "aibot_msg_callback":
            log.debug("忽略帧 cmd=%s", cmd)
            return
        req_id = (js.get("headers") or {}).get("req_id", "")
        body = js.get("body") or {}
        asyncio.create_task(self.handle(ws, req_id, body))


def preflight() -> bool:
    bot = AiBot()
    missing = [k for k, v in (("AIBOT_BOT_ID", bot.bot_id), ("AIBOT_SECRET", bot.secret)) if not v]
    if missing:
        log.error("缺少配置：%s（写进 config/settings.env）", ", ".join(missing))
        return False
    if cfg.get_int("AIBOT_ENABLED", 1) != 1:
        log.error("AIBOT_ENABLED=0，机器人未启用")
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description="企微智能机器人长连接服务（链接 → 模板）")
    ap.add_argument("--once", action="store_true", help="只验证连接与订阅，不常驻")
    args = ap.parse_args()

    setup_logging()
    if not preflight():
        sys.exit(2)

    bot = AiBot()
    if args.once:
        ok = asyncio.run(bot.run_once())
        log.info("自检结果：%s", "✅ 凭证有效、可订阅" if ok else "❌ 失败，见上方 errcode")
        sys.exit(0 if ok else 1)

    if not claim_lock():
        cur = read_lock() or {}
        log.warning("已有实例在跑（pid=%s），本进程退出。企微同一机器人只允许一条长连接，"
                    "多开会互相踢下线。", cur.get("pid"))
        sys.exit(0)

    log.info("启动 | bot_id=%s… secret=%s…", bot.bot_id[:8], bot.secret[:4])
    try:
        asyncio.run(bot.serve_forever())
    except KeyboardInterrupt:
        log.info("收到 Ctrl+C，退出")
    finally:
        release_lock()


if __name__ == "__main__":
    main()
