# -*- coding: utf-8 -*-
"""知源 / 星核科技 舆情监测 · 本机控制台服务

只监听 127.0.0.1（外网访问不到），纯标准库、无第三方依赖。

启动：
    python tools\panel_server.py            # 默认 http://127.0.0.1:8848
    python tools\panel_server.py --open     # 顺便打开浏览器

前端：panel/index.html
    · 直接双击 index.html（file://）→ 自动进入「示例数据」模式，只看样式
    · 通过本服务打开 → 真实读写配置、看推送与日志、一键试跑

API：
    GET  /api/bootstrap            配置 + 任务状态 + 今日推送 + 日志列表
    POST /api/config               批量改配置 {updates:{KEY:值}}（白名单 + 校验）
    POST /api/cron                 任务开关/频率 {id, enabled} 或 {id, every:"2h"}
    GET  /api/pushes?limit=200     已推送通报
    GET  /api/log?name=&lines=200  日志尾部
    POST /api/run                  触发一轮 {dry:true, limit:1}
    GET  /api/run/status           当前轮次状态 + 实时输出尾部
    GET  /api/sessions             账号登录态体检结果（缓存）+ 是否在检
    POST /api/sessions             触发体检 {deep:false}
    POST /api/llm/test            试一次 AI 接口 {base,model,key}（可空 = 用当前配置）
    GET  /evidence/<file>          证据图
"""
import argparse
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:          # 让服务端能 import sessions/config 等项目模块
    sys.path.insert(0, str(SRC))
PANEL = ROOT / "panel"
ENV_F = ROOT / "config" / "settings.env"
LOGS = ROOT / "logs"
OUT = ROOT / "out"
DB = ROOT / "data" / "store.db"
DATA = ROOT / "data"

# 七条线：锁名 / 显示名 / 日志文件 / 面板「试跑」用哪条命令
LINES = [
    ("stream", "主线（其它平台）", "run_stream_stream.log",
     ["--hosts", "others", "--lock", "stream", "--limit", "{limit}", "--gap", "5,10"]),
    ("douyin", "支线·抖音", "run_stream_douyin.log",
     ["--hosts", "douyin", "--lock", "douyin", "--limit", "{limit}", "--gap", "4,9"]),
    ("kuaishou", "支线·快手", "run_stream_kuaishou.log",
     ["--hosts", "kuaishou", "--lock", "kuaishou", "--limit", "{limit}", "--gap", "4,9"]),
    ("weibo", "支线·微博", "run_stream_weibo.log",
     ["--hosts", "weibo", "--lock", "weibo", "--limit", "{limit}", "--gap", "4,9", "--search"]),
    ("xhs", "小红书（知源+星核）", "run_xhs.log",
     ["--brand", "", "--limit", "{limit}", "--gap", "10,20"]),
    # 微信线 2026-09-18 拆成两条（run_wechat.py --kind …）；2026-09-19 起每条线只跑一个品牌
    # （面板这里保持「载体」两个入口：手动试跑会跑两个品牌，正式 cron 是 4 条）
    ("wx_article", "微信公众号（cron：知源/星核各一条）", "run_wechat.log", ["--kind", "article"]),
    ("wx_video", "微信视频号（cron：知源/星核各一条）", "run_wechat.log", ["--kind", "video"]),
]
LINE_BY_KEY = {k: (lab, log, args) for k, lab, log, args in LINES}
# 微信两条线共用一把锁（脚本里写死的 data/.wx_running）
LOCK_BY_KEY = {"wx_article": ".wx_running", "wx_video": ".wx_running"}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not h:
                return False
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _last_meaningful_line(path: Path) -> str:
    """日志最后一行去掉时间戳/级别，给面板显示「最近在干什么」。"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-40:]
    except Exception:
        return ""
    for ln in reversed(lines):
        s = ln.strip()
        if not s:
            continue
        s = re.sub(r"^\d\d:\d\d:\d\d\s+(INFO|WARNING|ERROR|DEBUG)\s*", "", s)
        return s[:80]
    return ""


def lines_status() -> list:
    """每条线：是否正在跑 / 什么时候开始 / 日志多久没动 / 最近在干什么。"""
    now = time.time()
    out = []
    for key, label, logname, _args in LINES:
        p = LOGS / logname
        mtime = p.stat().st_mtime if p.exists() else 0
        flag = DATA / (LOCK_BY_KEY.get(key) or (".%s_running" % key))
        running, pid, since = False, 0, 0.0
        if flag.exists():
            try:
                info = json.loads(flag.read_text(encoding="utf-8"))
                pid = int(info.get("pid") or 0)
                since = float(info.get("ts") or 0)
                running = _pid_alive(pid) and (now - since) < 2 * 3600
            except Exception:
                running = False
        out.append({
            "key": key, "label": label, "running": running, "pid": pid,
            "sinceText": time.strftime("%H:%M:%S", time.localtime(since)) if since else "",
            "lastText": time.strftime("%H:%M:%S", time.localtime(mtime)) if mtime else "",
            "ageSec": int(now - mtime) if mtime else -1,
            "recent": _last_meaningful_line(p),
        })
    return out

CFG_META = {
    "ZHIPU_TARGET_KEYWORD": ("知源关键词", "text", "小红书站内搜索词"),
    "TARGET_KEYWORD": ("星核科技关键词", "text", "云舆线搜索词（主线 + 3 支线）"),
    "XHS_TOP_N": ("每栏最多取前 N 条", "int", "「综合」「最新」各栏最多取几条（只算 24h 窗口内的；调大=覆盖更广、跑得更久）"),
    "XHS_SCROLLS": ("每栏滚动次数", "int", "每滚一次约多拉 20 条；调大=翻页更深（默认 6）"),
    "XHS_SCROLLS_EXTRA": ("补充词滚动次数", "int", "补充关键词只跑「综合」且只滚这么几次（默认 2）"),
    "XHS_COMMENT_SCROLLS": ("评论区滚动次数", "int", "打开笔记后在**评论区**滚几次（2026-10-27 修：原来滚的是帖子卡片）；3 次≈抓到 13/25 条"),
    "SCHED_WAIT_ONDEMAND_MIN": ("定时线等主动线（分钟）", "int", "主动线（群 @ 贴链接）在跑时，到点的定时线最多等多久再照常跑（默认 30）"),
    "ONDEMAND_WAIT_SCHED_SEC": ("主动线等定时线（秒）", "int", "定时线在跑时，主动线最多等多久让出浏览器（默认 180），超时回消息让用户稍后重发"),
    "WX_HOT_STOP_AFTER_OLD": ("最热栏超窗即停（条）", "int", "「最热」连续 N 条超出时间窗就停止点开（默认 2）；「最新」固定 1"),
    "WX_NAV_FX_POS": ("微信「发现」坐标", "text", "格式 x,y；微信左侧「发现」图标（标定：tools\\calib_nav.py --target fx）"),
    "WX_NAV_SS_POS": ("微信「搜一搜」坐标", "text", "格式 x,y；发现面板里的「搜一搜」行（标定：tools\\calib_nav.py --target ss）"),
    "WX_UNMAXIMIZE": ("微信取消最大化", "bool", "1=运行前取消最大化（总纲要求）。⚠ 本机实测取消后搜索框写不进，默认 0 别动"),
    "XHS_KEYWORDS_ZHIPU": ("知源搜索词", "text", "**逗号分隔**（词内可带空格，如「知源 方启明」）；第一个是主词（跑综合+最新）；当前 知源,ZGen,qcode,知源 方启明"),
    "XHS_KEYWORDS_MORE": ("星核科技搜索词", "text", "逗号分隔，第一个是主词；当前 星核科技,星核面试（2026-10-22 用户新增「星核面试」）"),
    "XHS_EXCLUDE_WORDS": ("噪声词（标题命中就丢）", "text", "逗号分隔；宽词会带出无关笔记，默认 星核庄园,星核定律,星核多瓦,星核曼斯克"),
    "XHS_REQUIRE_KW_MATCH": ("相关性闸门", "bool", "1=标题或正文必须命中本品牌搜索词才处理（防宽词误报，默认 1）"),
    "XHS_FETCH_DAYS": ("时间窗（天）", "int", "只处理发布时间在近 N 天内的笔记"),
    "XHS_GAP_MIN": ("条间隔下限（秒）", "float", "防封号，别调太小"),
    "XHS_GAP_MAX": ("条间隔上限（秒）", "float", "防封号，别调太小"),
    "XHS_ROUND_LIMIT": ("单轮实抓上限", "int", "0 = 不限（抓到多少处理多少）"),
    "XHS_JITTER_MINUTES": ("开跑抖动（分钟）", "int", "每轮开跑前随机延迟 0~N 分钟"),
    "COMMENT_FETCH_LIMIT": ("单篇最多抓评论", "int", "小红书/云舆线通用"),
    "FETCH_DAYS_BACK": ("云舆时间窗（天）", "int", "云舆线（主线 + 3 支线）；也是微博站内搜索的时间窗"),
    "WEIBO_SEARCH_KEYWORDS": ("微博搜索词", "csv", "逗号分隔；第一个是主词（搜综合+最新各 4 页）；其余为补充词（只搜综合、每词 1 页）。当前 星核科技（主词）+ 星核面试（补充词，2026-10-22 用户新增）"),
    "WEIBO_SEARCH_PAGES": ("微博主词翻页数", "int", "综合+最新两栏各翻几页（每页 ~10 条）；4 页≈覆盖全量"),
    "WEIBO_SEARCH_PAGES_EXTRA": ("微博补充词翻页数", "int", "补充词每个词搜几页（只搜综合）；当前无补充词，此项不起作用"),
    "WEIBO_SEARCH_LIMIT": ("微博搜索单轮上限", "int", "单轮最多处理多少条搜索结果（防封号）"),
    "FETCH_SENTIMENTS": ("只抓这些情感", "csv", "默认只抓「负面」"),
    "REPORT_SENTIMENTS": ("通报情感范围", "csv", "默认「负面」"),
    "FETCH_WHEN_INLIST": ("名单内中性稿也抓", "bool", "0=关；1=开"),
    "FETCH_OTHERS_IF_SEVERE": ("其它平台仅「太离谱」才抓", "bool", "0=关；1=开"),
    "OTHERS_RELAX_BRAND_NEG": ("其它平台放宽闸门（品牌词）", "bool", "1=开：非核心平台上标题/摘要**命中品牌词即抓**（2026-10-14 去掉「+负面词」要求；评论区有新负评或正文主观负面才推）"),
    "EVIDENCE_PAUSE_VIDEO": ("证据图·截图前暂停视频自动播放", "bool", "1=开（默认）：视频帖截红框图前先暂停/禁用页面自动播放，防止视频跳到下一条导致截错（2026-10-14 用户：碰到视频链接先暂停自动播放）"),
    "OTHERS_BRAND_KEYWORDS": ("其它平台·品牌词", "csv", "逗号分隔；默认 星核科技,星核,沈国栋,starcube,林晓,星核面试"),
    "ZHIPU_RELEVANCE_KEYWORDS": ("知源·品牌词（相关性闸门）", "csv", "逗号分隔；知源小红书线：抓完正文后必须命中其一才处理（默认 知源,ZGen,方启明,知源AI,00000,qcode）"),
    "XHS_EXCLUDE_ZHIPU": ("知源·噪声词", "csv", "逗号分隔；知源搜索标题命中即丢（可留空）"),
    "XHS_EXCLUDE_MORE": ("星核科技·噪声词", "csv", "逗号分隔；星核小红书搜索标题命中即丢（默认 星核庄园,星核定律,星核多瓦,星核曼斯克）"),
    "OTHERS_NEG_WORDS": ("其它平台·负面词（已停用）", "csv", "2026-10-14 起不再用于闸门（放行只看品牌词）；仅作保留"),
    "FINANCE_BLOCK_HOSTS": ("财经·直接过滤的域名", "csv", "2026-09-23 用户：「只有东方财富 雪球 股吧三个平台直接过滤不管，其它财经平台正常看」——默认 eastmoney.com,xueqiu.com"),
    "FINANCE_BLOCK_PLATFORMS": ("财经·直接过滤的平台名", "csv", "默认 东方财富,东方财富网,雪球,股吧（「淘股吧」名字带「股吧」，代码里显式豁免）"),
    "BRAND_RELEVANCE": ("相关性闸门（帖文必须讲本品牌）", "bool", "1=开：抓完原文后正文未命中品牌词的帖不入判定、不推（用户 2026-09-17：「那条其实是知源的」）"),
    "BRAND_RELEVANCE_KEYWORDS": ("相关性·品牌词", "csv", "逗号分隔；默认 星核科技,沈国栋,starcube,林晓,000000,星核面试"),
    "LOCAL_EMOTION_REJUDGE": ("核心平台中性条目本地重判", "bool", "云舆把核心平台大量内容标成中性，开启后自己再判一遍（1=开）"),    "POST_MAX_AGE_DAYS": ("帖子最老多少天（不推）", "int", "用平台自己的发布时间；云舆的 posttime 是入库时间不可信"),
    "COMMENT_MAX_AGE_DAYS": ("评论最老多少天（不推）", "int", "只推近 N 天发布的评论"),
    "LOCAL_REJUDGE_LIMIT": ("重判单轮送审上限", "int", "防 LLM 调用过多"),
    "LOCAL_REJUDGE_MAX_PAGES": ("重判中性池翻页上限", "int", "每页 100 条；调大=覆盖更多中性稿"),
    "LOCAL_REJUDGE_DAYS": ("重判结论缓存天数", "int", "过期自动重判"),
    "LOCAL_REJUDGE_OTHERS": ("主线也吃中性池（其它平台重判）", "bool", "2026-09-23 用户：「希望能吞的数据量能大一些，比如把中性的也看一下」——1=开：主线把网页/APP/论坛的中性条目也拉回来本地重判，判为负面就直接进候选"),
    "XHS_TEXT_RISK_REPORT": ("知源「正文风险」单独通报", "bool", "1=正文有主观风险但评论没负面时单独推一条（§7.1.3）；**2026-09-23 18:00 用户：「小红书已经做的很好了」→ 小红书保持不动（1）**"),
    "ZHIPU_REPLY_MULT": ("知源评论文案倍数", "int", "条数 = 负面数 × 本值 + 加法项（用户模板要求 1×FM+5 → 1）"),
    "ZHIPU_REPLY_ADD": ("知源评论文案加法项", "int", "条数 = 负面数 × 倍数 + 本值（2026-09-29 用户：x=FM总量+5）"),
    "SKIP_MERE_GRUMBLE": ("单纯股民牢骚不通报", "bool", "1=开（默认）；0=关。**只对 strict 档生效**，sensitive 档不剔牢骚"),
    "MOORE_NEG_SENSITIVITY": ("星核科技·负面判定敏感度", "text", "sensitive（默认）=纯中性的不报、稍有负面的就报；strict=老口径（只认辱骂/造谣，客观利空与牢骚不算）。留空=strict"),
    "HUIXI_NEG_SENSITIVITY": ("启元智驾·负面判定敏感度", "text", "sensitive（默认）=稍有负面就报；strict=老口径。留空=strict"),
    "NEG_SENSITIVITY": ("负面判定敏感度（兜底）", "text", "brand 不含星核/启元时用；留空=strict。**本行不要写行内注释**，会被当成值读进去"),
    "SEVERE_WORDS": ("严重负面词", "csv", "命中即视为严重负面"),
    "ZHIPU_ACTION_LINE": ("知源【安排举措】固定句", "text", "通报模板里的固定句式"),
    "ZHIPU_WECOM_WEBHOOK_URL": ("知源群机器人 Webhook", "text", "留空 = 退回星核科技机器人（小红书线等其他知源线用这个）"),
    "WX_ZHIPU_WECOM_WEBHOOK_URL": ("微信线·知源 专用群 Webhook", "text", "2026-09-19 用户指定；只给微信（公众号/视频号）的知源通报用，留空 = 和知源群合并"),
    "WX_TEXT_RISK_REPORT": ("微信·知源「正文风险」单独通报", "bool", "1=微信线评论没判出负面、但正文主观负面时，单独推一条【正文风险】+正文红框证据图（§7.1.3）；仅知源生效。**2026-09-23 17:59/18:00 用户：「知源微信和小红书还是以抓评论为主」「微信的度还没把握好」→ 微信已关（0）**，公众号只报评论负面；视频号见 WX_VIDEO_TEXT_RISK"),
    "WX_VIDEO_TEXT_RISK": ("微信·视频号是否判正文", "bool", "0=视频号只抓评论、不判正文（默认，2026-09-23 15:43 用户：「视频号不用抓正文，抓评论就行」）；1=视频号也把卡片文案当正文判（§7.1.3）。公众号文章不受本开关影响"),
    "WX_TEXT_RISK_REPORT_MORE": ("微信·星核公众号「正文风险」单独通报", "bool", "1=星核科技的公众号文章评论没判出负面、但正文主观负面时，单独推一条【正文风险】（2026-09-24 用户：「严格按总纲表」→ ⑥公众号 =「正文+评论」）；**仅公众号文章**，视频号只看评论（四个微信线都不看视频号正文）"),
    "WX_READ_LINKS": ("微信·取帖子地址（填【链接】）", "bool", "1=取真实地址：公众号点右上「更多」→「复制链接」，视频号悬停下方「分享」→「复制链接」（2026-09-22 用户）；取不到时退回「微信搜一搜「词」」文案"),
    "WX_VIDEO_TAB": ("微信视频·从「搜一搜→视频」子栏取卡", "bool", "1=开（2026-09-23 用户：知源视频号有漏报，视频从这里找）；子栏一屏 20+ 张 vs 综合页 5~8 张；进子栏会先按 ESC 关掉视频号面板"),
    "WX_VIDEO_TAB_SCROLLS": ("微信视频子栏向下载入次数", "int", "子栏取卡时向下滚几次（2026-09-23 恢复使用）"),
    "WX_VIDEO_TAB_TOP_N": ("微信视频子栏最多取前 N 张", "int", "2026-09-23 恢复使用"),
    "WX_VIDEO_TAB_SORTS": ("微信视频子栏·排序筛选（最新/最热）", "text", "逗号分隔，默认 最新,最热 —— 2026-09-24 用户：「打开视频栏后，下一栏有个最热与最新两个选项，从这里面找」；两个排序各取一轮、同条卡只收一次"),
    "WX_ARTICLE_TAB": ("微信公众号·从「搜一搜→文章」子栏取卡", "bool", "1=开（2026-09-30 用户：「公众号……'文章'栏下面有最新和最热，照旧看前 15 张卡」）"),
    "WX_ARTICLE_TAB_SCROLLS": ("微信文章子栏向下载入次数", "int", "子栏取卡时向下滚几次"),
    "WX_ARTICLE_TAB_SORTS": ("微信文章子栏·排序筛选（最新/最热）", "text", "逗号分隔，默认 最新:10,最热:6；支持「名称:篇数」逐项设读几篇（如 最新:10,最热:6），不写篇数则用 READ_MAX"),
    "WX_ARTICLE_TAB_READ_MAX": ("微信文章子栏·每个排序最多读几篇（默认回退）", "int", "排序里没写「:篇数」时用这个；要读时间/留言必须点开文章"),
    "WECOM_WEBHOOK_URL": ("星核科技群机器人 Webhook", "text", "星核科技线（2026-09-15 起独立群）"),
    "PUSH_INTERVAL_SECONDS": ("推送限流（秒/条）", "float", "企微 3.5s 起步"),
    "BLOCK_COOLDOWN_SECONDS": ("命中验证后退避（秒）", "int", "风控退避"),
    "BLOCK_CIRCUIT_BREAKER": ("连续命中几次熔断", "int", "本轮放弃"),
    "BLOCK_ALERT_AFTER": ("连续命中几次才推告警", "int", "风控告警节流：第 1 次只跳过不推，连续达 N 次才推（默认 2）"),
    "OBSERVE_RECHECK_HOURS": ("待观察队列复查间隔（h）", "int", ""),
    "OBSERVE_LIFETIME_HOURS": ("待观察队列寿命（h）", "int", ""),
    # AI 接口：判定负面评论时调的就是它（不填就用配置文件里的值）
    "LLM_BASE_URL": ("AI 接口地址", "text", "OpenAI 兼容基址，如 https://api.deepseek.com 或 https://api.openai.com/v1"),
    "LLM_MODEL": ("AI 模型名", "text", "如 deepseek-chat / gpt-4o-mini / qwen-plus"),
    "LLM_API_KEY": ("AI 接口密钥（API Key）", "secret", "留空 = 不修改；换服务商就填新的"),
    "LLM_TIMEOUT": ("AI 超时（秒）", "int", "单次调用最长等待，慢的模型调大点"),
}
SECRET_KEYS = {"WECOM_SIGN_SECRET", "LLM_API_KEY", "YUQING_PASSWORD"}
ALLOW_EMPTY_KEYS = {"XHS_EXCLUDE_ZHIPU", "XHS_EXCLUDE_MORE"}   # 噪声词可以留空（留空=用默认/不回退）
MASKED_HINT = "已配置"


def read_env() -> dict:
    d = {}
    if not ENV_F.exists():
        return d
    for line in ENV_F.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        d[k.strip()] = v.split("#", 1)[0].strip()
    return d


def write_env(updates: dict) -> list:
    text = ENV_F.read_text(encoding="utf-8")
    lines = text.splitlines()
    done = []
    for k, v in updates.items():
        if k not in CFG_META:
            continue
        pat = re.compile(r"^\s*" + re.escape(k) + r"\s*=")
        found = False
        for i, line in enumerate(lines):
            if pat.match(line):
                tail = ""
                if "#" in line:
                    tail = "   " + line[line.index("#"):]
                lines[i] = "%s=%s%s" % (k, str(v), tail)
                found = True
                break
        if not found:
            lines.append("%s=%s" % (k, v))
        done.append(k)
    ENV_F.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return done


def validate(key: str, raw) -> tuple:
    label, typ, _ = CFG_META[key]
    s = str(raw).strip()
    if typ == "bool":
        if s in ("1", "0", "true", "false", "True", "False", "开", "关"):
            return True, "1" if s in ("1", "true", "True", "开") else "0"
        return False, "%s 只能是 开/关" % label
    if typ == "int":
        if not re.fullmatch(r"-?\d+", s):
            return False, "%s 必须是整数" % label
        n = int(s)
        if not (-1 <= n <= 100000):
            return False, "%s 数值超范围" % label
        return True, str(n)
    if typ == "float":
        try:
            f = float(s)
        except ValueError:
            return False, "%s 必须是数字" % label
        if f < 0 or f > 100000:
            return False, "%s 数值超范围" % label
        return True, ("%g" % f)
    if typ == "csv":
        parts = [p.strip() for p in re.split(r"[,\n，、]", s) if p.strip()]
        if not parts:
            if key in ALLOW_EMPTY_KEYS:
                return True, ""
            return False, "%s 不能为空" % label
        return True, ",".join(parts)
    if key.endswith("WEBHOOK_URL") and s:
        if not s.startswith("https://qyapi.weixin.qq.com/"):
            return False, "Webhook 必须是企业微信机器人地址（https://qyapi.weixin.qq.com/...）"
    if "\n" in s:
        return False, "%s 不能包含换行" % label
    return True, s


def _workbuddy_cli():
    """找到 workbuddy CLI。双击 bat 启动时 PATH 里往往没有它，所以多找几个地方。"""
    import shutil
    from pathlib import Path as _P
    cands = []
    env = (os.environ.get("EASYCLAW_CLI") or "").strip()
    if env:
        cands.append(env)
    w = shutil.which("workbuddy")
    if w:
        cands.append(w)
    # 常见安装位置兜底：D:\workbuddy\versions\<ver>\workbuddy.exe（取版本号最大的）
    for base in ("D:\\workbuddy\\versions", "C:\\workbuddy\\versions"):
        b = _P(base)
        if b.is_dir():
            for d in sorted(b.iterdir(), reverse=True):
                exe = d / "workbuddy.exe"
                if exe.exists():
                    cands.append(str(exe))
                    break
    for c in cands:
        try:
            if c and _P(c).exists():
                return c
        except Exception:
            continue
    return None


def _cron_text(expr: str) -> str:
    """把 cron 表达式翻成人话（只认我们实际在用的那几种）。"""
    f = (expr or "").split()
    if len(f) != 5:
        return expr or "—"
    m, h, dom, mon, dow = f
    if m == "*" and h == "*":
        return "每分钟"
    if m.startswith("*/") and h == "*":
        return "每 %s 分钟" % m[2:]
    if m.isdigit() and h == "*":
        return "每小时 %02d 分" % int(m)
    if "," in m and h == "*":
        return "每小时 " + "/".join(str(int(x)) for x in m.split(",")) + " 分"
    # 形如「35 1-23/2」「10 */2」：每 N 小时的第 M 分（奇数/偶数小时）
    if m.isdigit() and "/" in h:
        base, step = h.split("/", 1)
        b = base.split("-")[0] if "-" in base else base
        start = 0 if b == "*" else (int(b) if b.isdigit() else None)
        if start is not None:
            if start == 0 and step == "2":
                tag = "偶数小时"
            elif start == 1 and step == "2":
                tag = "奇数小时"
            else:
                tag = "从 %d 点起每 %s 小时" % (start, step)
            return "每 %s 小时的第 %02d 分（%s）" % (step, int(m), tag)
        return expr
    if h.isdigit() and m.isdigit():
        return "每天 %02d:%02d" % (int(h), int(m))
    return expr


def cron_jobs() -> list:
    try:
        cli = _workbuddy_cli()
        if not cli:
            return [{"error": "没找到 workbuddy 命令（本机才需要；服务器部署请用系统 crontab，见 deploy/DEPLOY.md）"}]
        p = subprocess.run([cli, "cron", "list", "--all", "--json"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=90)
        raw = p.stdout or ""
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0 or j < 0 or p.returncode != 0:
            return [{"error": "没读到 workbuddy 任务列表：本机需 workbuddy CLI；服务器部署请用系统 crontab（见 deploy/DEPLOY.md）"}]
        data = json.loads(raw[i:j + 1])
        out = []
        for job in data.get("jobs", []):
            sch = job.get("schedule") or {}
            every = sch.get("everyMs")
            kind = sch.get("kind") or ("every" if every else "")
            expr = sch.get("expr") or ""
            hourly, minute = False, None
            if kind == "cron" and expr:
                txt = _cron_text(expr)            # 如「每小时 45 分」
                f = expr.split()
                if len(f) == 5 and f[1] == "*" and f[0].isdigit():
                    hourly, minute = True, int(f[0])
            elif every and every < 3600000:
                txt = "每 %d 分钟" % (every // 60000)
            elif every:
                txt = "每 %g 小时" % (every / 3600000.0)
            else:
                txt = "—"
            name = job.get("name") or ""
            line = ""
            for kw, key in (("主线", "stream"), ("抖音", "douyin"), ("快手", "kuaishou"),
                            ("微博", "weibo"), ("小红书", "xhs"),
                            ("微信公众号", "wx_article"), ("微信视频号", "wx_video")):
                if kw in name:
                    line = key
                    break
            out.append({
                "id": job.get("id"), "name": name,
                "enabled": bool(job.get("enabled")), "every": every, "everyText": txt,
                "fixed": kind == "cron",          # 固定时刻任务（整点/XX 分）
                "hourly": hourly, "minute": minute, "line": line,
                "expr": expr,
                "cronText": _cron_text(expr) if expr else "",
                "nextRunAtMs": (job.get("state") or {}).get("nextRunAtMs"),
                "description": job.get("description", ""),
            })
        return out
    except Exception as e:
        return [{"error": str(e)[:200]}]


def cron_set(job_id: str, enabled=None, every=None, minute=None, cron=None) -> tuple:
    """改任务：启/停、改间隔（every）、改「每小时第几分」（minute）、或直接给 cron 表达式。"""
    cli = _workbuddy_cli()
    if not cli:
        return False, "没找到 workbuddy 命令，无法改定时任务（服务器请用 crontab -e）"
    cmd = [cli, "cron", "edit", job_id, "--agent", "main"]
    if enabled is True:
        cmd.append("--enable")
    elif enabled is False:
        cmd.append("--disable")
    expr = (cron or "").strip()
    if minute is not None:
        try:
            m = int(minute)
        except Exception:
            return False, "分钟必须是 0~59 的整数"
        if not (0 <= m <= 59):
            return False, "分钟必须在 0~59 之间"
        expr = "%d * * * *" % m
    if expr:
        cmd += ["--cron", expr, "--tz", "Asia/Shanghai", "--exact"]
    elif every:
        cmd += ["--every", str(every)]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180)
    ok = p.returncode == 0
    return ok, (p.stdout or p.stderr or "")[-600:]


def pushes(limit=200) -> list:
    if not DB.exists():
        return []
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT url, ts, title, platform, brand FROM pushed "
                           "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    except Exception:
        rows = []
    out = []
    for r in rows:
        m = re.search(r"/explore/([0-9a-fA-F]+)", r["url"] or "")
        ev = ("evidence_xhs_%s.jpg" % m.group(1)) if m else ""
        out.append({"url": r["url"], "ts": r["ts"], "title": r["title"],
                    "platform": r["platform"], "brand": r["brand"],
                    "evidence": ev if (ev and (OUT / ev).exists()) else "",
                    "timeText": time.strftime("%m-%d %H:%M", time.localtime(r["ts"] or 0))})
    return out


def stats() -> dict:
    if not DB.exists():
        return {}
    con = sqlite3.connect(str(DB))
    today = time.strftime("%Y-%m-%d")
    q = lambda sql, a=(): con.execute(sql, a).fetchone()[0]
    try:
        pushed_today = q("SELECT COUNT(*) FROM pushed WHERE date(ts,'unixepoch','localtime')=?", (today,))
        zhipu = q("SELECT COUNT(*) FROM pushed WHERE brand=? AND date(ts,'unixepoch','localtime')=?",
                   ("知源", today))
        moore = q("SELECT COUNT(*) FROM pushed WHERE brand=? AND date(ts,'unixepoch','localtime')=?",
                  ("星核科技", today))
        return {
            "total": q("SELECT COUNT(*) FROM pushed"),
            "today": pushed_today,                      # 今日总推送
            "zhipuToday": zhipu,                        # 今日知源
            "mooreToday": moore,                        # 今日星核科技
            "otherToday": max(0, pushed_today - zhipu - moore),
            "seenToday": q("SELECT COUNT(*) FROM seen WHERE date(ts,'unixepoch','localtime')=?", (today,)),
            "seen": q("SELECT COUNT(*) FROM seen"),
            "obs": q("SELECT COUNT(*) FROM observation WHERE status='pending'"),
            "obsToday": q("SELECT COUNT(*) FROM observation WHERE status='pending' "
                          "AND date(added_ts,'unixepoch','localtime')=?", (today,)),
        }
    except Exception:
        return {}


LOG_FILES = ("run_xhs.log", "run_stream.log", "run_stream_stream.log", "run_stream_douyin.log",
             "run_stream_kuaishou.log", "run_stream_weibo.log", "run_wechat.log")


def tail(name: str, lines: int = 200) -> str:
    p = LOGS / os.path.basename(name or "")
    if not p.exists():
        return "(无此日志：%s)" % name
    data = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(data[-lines:])


RUN = {"proc": None, "started": 0, "mode": "", "logfile": None}


def start_run(dry: bool, limit: int = 0, line: str = "stream") -> dict:
    if RUN["proc"] and RUN["proc"].poll() is None:
        return {"ok": False, "msg": "已经有一轮在跑，等它结束再说"}
    key = line if line in LINE_BY_KEY else "stream"
    label, _logname, args = LINE_BY_KEY[key]
    LOGS.mkdir(parents=True, exist_ok=True)
    name = "panel_run_%s.log" % time.strftime("%H%M%S")
    if key == "xhs":
        script = SRC / "run_xhs.py"
        argv = [a for a in args if a != ""]            # --brand "" → 两个品牌都跑
    elif key.startswith("wx_"):
        script = SRC / "run_wechat.py"                 # 微信线：--kind article / video
        argv = list(args)
    else:
        script = SRC / "run_stream.py"
        argv = args
    cmd = [sys.executable, str(script)] + [str(a).format(limit=limit) for a in argv]
    if dry:
        cmd.append("--dry")
    f = open(LOGS / name, "w", encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    RUN["proc"] = subprocess.Popen(cmd, cwd=str(ROOT), stdout=f, stderr=subprocess.STDOUT, env=env)
    RUN.update({"started": time.time(), "mode": "dry" if dry else "real",
                "logfile": name, "line": key, "lineLabel": label, "cmd": " ".join(cmd[1:])})
    return {"ok": True, "msg": "已启动（%s · %s）" % (label, RUN["mode"]), "log": name, "line": key}


def run_status() -> dict:
    p = RUN["proc"]
    running = bool(p and p.poll() is None)
    return {"running": running, "mode": RUN["mode"], "logfile": RUN["logfile"],
            "line": RUN.get("line", ""), "lineLabel": RUN.get("lineLabel", ""),
            "elapsed": int(time.time() - RUN["started"]) if RUN["started"] else 0,
            "tail": tail(RUN["logfile"], 60) if RUN["logfile"] else ""}


# ── 账号登录态体检 ────────────────────────────────────────────
SES = {"proc": None, "started": 0, "deep": False, "logfile": None}


def sess_status() -> dict:
    p = SES["proc"]
    running = bool(p and p.poll() is None)
    out = {"running": running, "deep": SES["deep"],
           "elapsed": int(time.time() - SES["started"]) if (SES["started"] and running) else 0,
           "tail": tail(SES["logfile"], 40) if SES["logfile"] else ""}
    if not running:
        try:
            import sessions as _s
            out["result"] = _s.cached()
        except Exception as e:
            out["result"] = {"ok": False, "items": [], "summary": {}, "error": str(e)[:200]}
    return out


def start_sessions_check(deep: bool) -> dict:
    if SES["proc"] and SES["proc"].poll() is None:
        return {"ok": False, "msg": "上一次体检还在跑，等一下"}
    if deep and RUN["proc"] and RUN["proc"].poll() is None:
        return {"ok": False, "msg": "正在跑采集，深度体检会和它抢浏览器，等这轮结束再试"}
    LOGS.mkdir(parents=True, exist_ok=True)
    name = "sessions_check_%s.log" % time.strftime("%H%M%S")
    cmd = [sys.executable, str(ROOT / "tools" / "check_sessions.py"), "--json"]
    if deep:
        cmd.append("--deep")
    f = open(LOGS / name, "w", encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    SES["proc"] = subprocess.Popen(cmd, cwd=str(ROOT), stdout=f, stderr=subprocess.STDOUT, env=env)
    SES.update({"started": time.time(), "deep": bool(deep), "logfile": name})
    return {"ok": True, "msg": "已开始%s体检" % ("深度" if deep else "快速"), "log": name}


def llm_test(ov: dict) -> dict:
    """拿“当前配置”或表单里填的值，真发一次最小请求，看能不能通。

    用 urllib（标准库）实现，控制台服务仍然零第三方依赖。
    入参（可选覆盖）：{base, model, key, timeout}
    """
    import urllib.error
    import urllib.request

    env = read_env()
    base = (ov.get("base") or env.get("LLM_BASE_URL") or "https://api.deepseek.com").strip().rstrip("/")
    model = (ov.get("model") or env.get("LLM_MODEL") or "deepseek-chat").strip()
    key = (ov.get("key") or env.get("LLM_API_KEY") or "").strip()
    try:
        timeout = int(ov.get("timeout") or env.get("LLM_TIMEOUT") or 90)
    except Exception:
        timeout = 90
    if not base.startswith("http"):
        return {"ok": False, "error": "接口地址要以 http(s):// 开头，当前：%s" % base}
    if not key:
        return {"ok": False, "error": "没有填 AI 接口密钥（API Key）"}

    url = base + "/chat/completions"
    body = {"model": model, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "只回复两个字：正常"}]}
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=max(5, min(timeout, 60))) as r:
            js = json.loads(r.read().decode("utf-8", "replace"))
        ms = int((time.time() - t0) * 1000)
        reply = (((js.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        return {"ok": True, "ms": ms, "model": js.get("model") or model,
                "reply": reply[:120], "usage": js.get("usage") or {},
                "msg": "连上了（%d ms）" % ms}
    except urllib.error.HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        hint = ""
        if e.code in (401, 403):
            hint = "（密钥不对或没权限）"
        elif e.code == 404:
            hint = "（URL 不对：OpenAI 兼容地址通常是 https://xxx/v1）"
        elif e.code == 429:
            hint = "（限流/欠费）"
        return {"ok": False, "ms": ms, "error": "HTTP %s %s %s" % (e.code, hint, detail)}
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return {"ok": False, "ms": ms, "error": "%s: %s" % (type(e).__name__, str(e)[:240])}


MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".svg": "image/svg+xml", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    server_version = "yuqing-panel/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        if path.startswith("/api/"):
            return self._api_get(path, qs)
        if path.startswith("/evidence/"):
            f = (OUT / os.path.basename(unquote(path[len("/evidence/"):]))).resolve()
            if f.exists() and str(f).startswith(str(OUT)):
                return self._send(200, f.read_bytes(), MIME.get(f.suffix.lower(), "application/octet-stream"))
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        rel = "index.html" if path in ("/", "") else unquote(path.lstrip("/"))
        f = (PANEL / rel).resolve()
        if f.exists() and f.is_file() and str(f).startswith(str(PANEL)):
            return self._send(200, f.read_bytes(), MIME.get(f.suffix.lower(), "application/octet-stream"))
        self._send(404, "<h1>404</h1>".encode("utf-8"), "text/html; charset=utf-8")

    def _api_get(self, path, qs):
        if path == "/api/bootstrap":
            env = read_env()
            cfg = {}
            for k, (label, typ, hint) in CFG_META.items():
                cfg[k] = {"value": env.get(k, ""), "label": label, "type": typ, "hint": hint}
            for k in SECRET_KEYS:
                if env.get(k):
                    lab, _, hint = CFG_META.get(k, (k, "secret", ""))
                    cfg[k] = {"value": MASKED_HINT, "label": lab, "type": "secret",
                              "hint": (hint + "；已配置，面板不回显明文") if hint else "已配置（不回显明文）"}
            return self._json({
                "ok": True, "config": cfg,
                "envExtra": {"ZHIPU_SCHEME_ID": env.get("ZHIPU_SCHEME_ID", ""),
                             "XHS_PROFILE_DIR": env.get("XHS_PROFILE_DIR", ""),
                             "LLM_MODEL": env.get("LLM_MODEL", "")},
                "cron": cron_jobs(), "pushes": pushes(120), "stats": stats(),
                "lines": lines_status(),
                "logFiles": [x for x in LOG_FILES if (LOGS / x).exists()],
                "run": run_status(), "root": str(ROOT),
            })
        if path == "/api/pushes":
            return self._json({"ok": True, "items": pushes(int(qs.get("limit", ["200"])[0]))})
        if path == "/api/log":
            name = os.path.basename((qs.get("name") or ["run_xhs.log"])[0])
            return self._json({"ok": True, "name": name,
                               "tail": tail(name, int(qs.get("lines", ["200"])[0]))})
        if path == "/api/run/status":
            return self._json({"ok": True, **run_status()})
        if path == "/api/sessions":
            return self._json({"ok": True, **sess_status()})
        return self._json({"ok": False, "msg": "unknown api"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        data = self._body()
        if u.path == "/api/sessions":
            r = start_sessions_check(bool(data.get("deep")))
            return self._json({"ok": r["ok"], "msg": r["msg"], **sess_status()})
        if u.path == "/api/llm/test":
            return self._json(llm_test(data or {}))
        if u.path == "/api/config":
            applied, errors = {}, []
            for k, v in (data.get("updates") or {}).items():
                if k not in CFG_META:
                    errors.append("不允许改 %s" % k)
                    continue
                # 密钥字段：留空 = 不改（避免把已配置的密钥清掉）
                if CFG_META[k][1] == "secret" and not str(v).strip():
                    continue
                ok, val = validate(k, v)
                if ok:
                    applied[k] = val
                else:
                    errors.append(val)
            if applied:
                write_env(applied)
                try:
                    from importlib import invalidate_caches
                    invalidate_caches()
                except Exception:
                    pass
            return self._json({"ok": not errors, "applied": applied, "errors": errors,
                               "msg": ("已保存 %d 项" % len(applied)) if applied else "没有改动"})
        if u.path == "/api/cron":
            jid = data.get("id")
            if not jid:
                return self._json({"ok": False, "msg": "缺少任务 id"}, 400)
            ok, out = cron_set(jid, data.get("enabled"), data.get("every"),
                               data.get("minute"), data.get("cron"))
            return self._json({"ok": ok, "msg": "已更新" if ok else out[-300:], "jobs": cron_jobs()})
        if u.path == "/api/run":
            return self._json(start_run(bool(data.get("dry", True)), int(data.get("limit", 0) or 0),
                                       str(data.get("line") or "stream")))
        return self._json({"ok": False, "msg": "unknown api"}, 404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8848)
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址（默认只本机；0.0.0.0 对外暴露前请务必加认证）")
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()
    # 端口占用预检：Windows 下 SO_REUSEADDR 允许两个进程同绑一个端口，
    # 会导致“改了代码但不生效 / 页面数据很奇怪”这种诡异现象，所以直接拦住。
    tgt = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    with socket.socket() as sk:
        sk.settimeout(1.0)
        busy = sk.connect_ex((tgt, args.port)) == 0
    if busy:
        print("⚠ 端口 %d 已经有控制台在跑了（可能你双击了两次 启动控制台.bat）。" % args.port)
        print("  直接用已打开的那个页面；想跑新的一份请换端口： python tools\\panel_server.py --port 8849")
        return
    if args.host not in ("127.0.0.1", "localhost"):
        print("⚠ 监听 %s：控制台没有登录认证，请用防火墙/nginx Basic Auth 保护，别直接对公网开放" % args.host)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = "http://127.0.0.1:%d/" % args.port
    print("知源舆情控制台已启动：%s" % url)
    print("（只监听本机 127.0.0.1；Ctrl+C 停止）")
    if args.open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
