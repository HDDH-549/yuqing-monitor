# -*- coding: utf-8 -*-
"""云舆（云舆）客户端：登录 / 签名 / 文章列表 / 评论额度探针。

要点（详见 docs/规则书.md §13）：
  · 登录：GET 根路径取 csrf → POST 到 u1 统一登录（username/password 为 AES-CBC 加密）
  · 签名：POST 用精简签 `md5(secret=..&stime=..)`；GET 带参数必须用完整算法
  · 列表：POST /v5/scheme/info/list，platform/emotion 为服务端筛选
  · simNum 恒 0；评论采集是付费模块（本账号无权限）
"""
import json
import re
import time
import hashlib
import logging
from base64 import b64encode
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad
except ImportError:  # pragma: no cover
    from Cryptodome.Cipher import AES
    from Cryptodome.Util.Padding import pad

import config as cfg
from paths import DATA_DIR

log = logging.getLogger(__name__)

# ── 云舆常量 ────────────────────────────────────────────────
# 云舆客户端签名常量：从 settings.env / 环境变量读取，源码里不再硬编码
AES_KEY = cfg.get("YUQING_AES_KEY", "").encode("utf-8")
AES_IV = cfg.get("YUQING_AES_IV", "").encode("utf-8")
API_SECRET = cfg.get("YUQING_API_SECRET", "")
API_PREFIX = "/v5"
COOKIE_FILE = DATA_DIR / "yuqing_cookies.json"

SENTIMENT_PRIORITY = {"负面": 0, "负": 0, "正面": 1, "正": 1, "中性": 2, "中": 2}

# 域名判断/归一化时要去掉的追踪参数
_TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
                    "spm", "from", "share_token", "share_from", "_t", "timestamp"}


# ── 加密 / 签名 ─────────────────────────────────────────────
def aes_encrypt(plaintext: str) -> str:
    cipher = AES.new(AES_KEY, AES.MODE_CBC, iv=AES_IV)
    ct = cipher.encrypt(pad(plaintext.encode("utf-8"), AES.block_size))
    return b64encode(ct).decode("ascii")


def make_sign(params: Optional[dict] = None):
    """完整签名：排序后的标量 k=v 拼 secret+stime 再 md5（GET 用）。"""
    stime = str(int(time.time()))
    a = dict(params) if params else {}
    a["secret"] = API_SECRET
    a["stime"] = stime
    qs = "&".join(f"{k}={a[k]}" for k in sorted(a.keys())
                  if not isinstance(a[k], (dict, list, tuple)) and a[k] is not None)
    return hashlib.md5(qs.encode()).hexdigest(), stime


def make_simple_sign():
    """精简签名：md5(secret=..&stime=..)（POST 用）。"""
    stime = str(int(time.time()))
    sig = hashlib.md5(f"secret={API_SECRET}&stime={stime}".encode()).hexdigest()
    return sig, stime


# ── URL 归一化（同题去重 / 去锚点）───────────────────────────
def normalize_url(url: str) -> str:
    """去 fragment（云舆把热评拆成 `#comment_id=` 多条）、去追踪参数、统一小写 host。"""
    if not url:
        return ""
    try:
        sp = urlsplit(url.strip())
        q = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True)
             if k.lower() not in _TRACKING_PARAMS]
        path = sp.path.rstrip("/") or sp.path
        return urlunsplit((sp.scheme.lower(), sp.netloc.lower(), path, urlencode(q), ""))
    except Exception:
        return url.strip()


def clean_em_tag(s: str) -> str:
    """清掉云舆标题/摘要里的 <em> 高亮标签。"""
    return re.sub(r"</?em>", "", s or "").strip()


def sentiment_rank(s: str) -> int:
    s = (s or "").strip()
    for key, pr in SENTIMENT_PRIORITY.items():
        if key in s:
            return pr
    return 99


# ── 客户端 ──────────────────────────────────────────────────
class YuqingClient:
    def __init__(self, base_url: Optional[str] = None):
        self.base = (base_url or cfg.get("YUQING_BASE_URL", "https://yuqing.example.com")).rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
            "Accept": "application/json, text/plain, */*",
        })
        self._load_cookies()

    # -- cookie 持久化 --
    def _load_cookies(self):
        if COOKIE_FILE.exists():
            try:
                for c in json.loads(COOKIE_FILE.read_text(encoding="utf-8")):
                    self.session.cookies.set(c["name"], c["value"], domain=c.get("domain", ""))
            except Exception as e:
                log.warning("加载云舆 cookie 失败: %s", e)

    def _save_cookies(self):
        COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = [{"name": c.name, "value": c.value, "domain": c.domain}
                for c in self.session.cookies]
        COOKIE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # -- 登录 --
    def login(self, username: str, password: str) -> bool:
        r = self.session.get(f"{self.base}/", allow_redirects=True, timeout=30)
        m = re.search(r'_csrf-front.*?content="([^"]+)"', r.text, re.S)
        if not m:
            log.error("云舆：取不到 csrf-token")
            return False
        payload = {
            "_csrf-front": m.group(1),
            "type": "username",
            "username": aes_encrypt(username),
            "password": aes_encrypt(password),
            "remember": "1",
        }
        self.session.post(r.url, data=payload, allow_redirects=True, timeout=30)
        self._save_cookies()
        return self._check_session()

    def _check_session(self) -> bool:
        sig, stime = make_sign()
        try:
            r = self.session.get(f"{self.base}{API_PREFIX}/monitor/scheme-type/list",
                                 headers={"sign": sig, "stime": stime}, timeout=20)
            return r.status_code == 200 and r.json().get("code") == 10000
        except Exception:
            return False

    def ensure_session(self, username: str = "", password: str = "") -> bool:
        if self._check_session():
            return True
        username = username or cfg.get("YUQING_USERNAME")
        password = password or cfg.get("YUQING_PASSWORD")
        log.info("云舆会话失效，重新登录…")
        return self.login(username, password)

    # -- 通用请求 --
    def get(self, endpoint: str, params: Optional[dict] = None) -> dict:
        sig, stime = make_sign(params or {})
        r = self.session.get(f"{self.base}{API_PREFIX}{endpoint}", params=params or {},
                             headers={"sign": sig, "stime": stime}, timeout=30)
        return self._json(r)

    def post(self, endpoint: str, data: dict) -> dict:
        sig, stime = make_simple_sign()
        r = self.session.post(f"{self.base}{API_PREFIX}{endpoint}", json=data,
                              headers={"sign": sig, "stime": stime,
                                       "Content-Type": "application/json"}, timeout=30)
        return self._json(r)

    @staticmethod
    def _json(r) -> dict:
        try:
            return r.json()
        except Exception:
            return {"code": -1, "msg": f"非 JSON 响应 (HTTP {r.status_code})", "data": []}

    # -- 文章列表 --
    def list_news(self, sid: str, page: int = 1, perpage: int = 100, days_back: int = 7,
                  platforms: Optional[List[str]] = None,
                  emotions: Optional[List[str]] = None) -> dict:
        today = datetime.now().strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")
        payload = {
            "sid": str(sid), "page": page, "perpage": perpage,
            "startDate": f"{start} 00:00:00", "endDate": f"{today} 23:59:59",
            "datyType": 4, "sort": "newsPosttime",
            "emotion": list(emotions or []), "platform": list(platforms or []),
            "matchObject": ["total"], "viewType": 1, "searchMode": 0, "match": 0,
            "newsContentIpLocation": "", "newsType": "", "checkList": None, "uuid": [],
        }
        for attempt in range(3):
            res = self.post("/scheme/info/list", payload)
            if res.get("code") == 10000:
                return res.get("data", {}) or {}
            log.warning("云舆列表 sid=%s page=%s 失败(%s): %s", sid, page, attempt + 1, res.get("msg"))
            time.sleep(3)
        return {"total": 0, "list": []}

    def all_news(self, sid: str, perpage: int = 100, days_back: int = 7, max_pages: int = 20,
                 platforms: Optional[List[str]] = None,
                 emotions: Optional[List[str]] = None) -> List[dict]:
        out, seen = [], set()
        total = 0
        for page in range(1, max_pages + 1):
            data = self.list_news(sid, page=page, perpage=perpage, days_back=days_back,
                                  platforms=platforms, emotions=emotions)
            items = data.get("list") or []
            total = data.get("total", total)
            for a in items:
                key = a.get("newsUuid") or a.get("newsId") or a.get("newsUrl")
                if key and key not in seen:
                    seen.add(key)
                    out.append(a)
            if not items or len(out) >= total:
                break
            time.sleep(1)
        log.info("云舆 sid=%s 拉取 %s 篇 (total=%s)", sid, len(out), total)
        return out

    # -- 评论（付费模块，仅用于探测）--
    def comment_status(self, sid: str, news_id: str) -> dict:
        return self.post("/scheme/info/comment-list", {"sid": str(sid), "newsId": news_id})

    def comment_amount(self, sid: str, uuid: str) -> dict:
        return self.get("/scheme/info/comment-collection-amount", {"sid": str(sid), "uuid": uuid})


# ── 对外：把云舆原始 item 映射成内部 article ────────────────
def to_article(item: dict, scheme: str = "") -> Dict:
    url = normalize_url(str(item.get("newsUrl") or item.get("url") or ""))
    return {
        "title": clean_em_tag(item.get("newsTitle") or ""),
        "url": url,
        "raw_url": str(item.get("newsUrl") or ""),
        "author": str(item.get("mediaName") or "").strip(),
        "media_type": str(item.get("platformName") or "").strip(),
        "platform": str(item.get("platform") or "").strip(),
        "summary": clean_em_tag(item.get("newsDigest") or ""),
        "sentiment": str(item.get("newsEmotion") or "").strip(),
        "publish_time": str(item.get("newsPosttime") or "").strip(),
        "scheme": scheme or str(item.get("schemeName") or ""),
        "uuid": item.get("newsUuid") or "",
        "news_id": item.get("newsId") or "",
        "sim_num": int(item.get("simNum") or 0),
        "_raw": item,
    }


_client: Optional[YuqingClient] = None


def client() -> YuqingClient:
    global _client
    if _client is None:
        _client = YuqingClient()
    return _client


def fetch(scheme_id: str, scheme_name: str = "", days_back: int = 7,
          platforms: Optional[List[str]] = None, emotions: Optional[List[str]] = None,
          max_pages: int = 5) -> List[Dict]:
    """拉取并映射成内部 article 列表，按 负面>正面>中性 排序。

    emotions 传 ["负面"] 时走云舆**服务端**情感筛选（我们只关心负面 → 量小、快）。
    """
    c = client()
    if not c.ensure_session():
        log.error("云舆登录失败，跳过本轮")
        return []
    if platforms is None:
        platforms = cfg.get_list("YUQING_PLATFORM_FILTER")
    raw = c.all_news(scheme_id, perpage=100, days_back=days_back, max_pages=max_pages,
                     platforms=platforms, emotions=emotions)
    arts = [to_article(it, scheme_name) for it in raw]
    arts = [a for a in arts if a["url"]]
    arts.sort(key=lambda a: sentiment_rank(a["sentiment"]))
    neg = sum(1 for a in arts if "负" in a["sentiment"])
    pos = sum(1 for a in arts if "正" in a["sentiment"])
    log.info("云舆 %s: %s 篇 | 负面=%s 正面=%s 中性=%s",
             scheme_name or scheme_id, len(arts), neg, pos, len(arts) - neg - pos)
    return arts
