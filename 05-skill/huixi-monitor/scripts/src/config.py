# -*- coding: utf-8 -*-
"""settings.env 加载器。

格式：`KEY=VALUE`，`#` 开头为整行注释，` #`（空格+#）之后为行尾注释。
环境变量优先（同名 env 会覆盖文件值），方便 cron 临时调参。
"""
import os
from typing import Dict, List, Optional

from paths import SETTINGS_FILE

_cache: Optional[Dict[str, str]] = None


def _parse_line(line: str):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "=" not in line:
        return None
    k, v = line.split("=", 1)
    k = k.strip()
    v = v.strip()
    # 去掉行尾注释（空格 + #），不影响 value 里紧跟字符的 #
    if " #" in v:
        v = v.split(" #", 1)[0].strip()
    return k, v


def load(force: bool = False) -> Dict[str, str]:
    global _cache
    if _cache is not None and not force:
        return _cache
    data: Dict[str, str] = {}
    if SETTINGS_FILE.exists():
        for line in SETTINGS_FILE.read_text(encoding="utf-8").splitlines():
            kv = _parse_line(line)
            if kv:
                data[kv[0]] = kv[1]
    for k in list(data.keys()):
        if k in os.environ:
            data[k] = os.environ[k]
    _cache = data
    return data


def get(key: str, default: str = "") -> str:
    return load().get(key, default)


def get_int(key: str, default: int = 0) -> int:
    try:
        return int(str(get(key, "")).strip() or default)
    except ValueError:
        return default


def get_float(key: str, default: float = 0.0) -> float:
    try:
        return float(str(get(key, "")).strip() or default)
    except ValueError:
        return default


def get_list(key: str, sep: str = ",") -> List[str]:
    raw = get(key, "")
    return [x.strip() for x in raw.split(sep) if x.strip()]


def get_pair(key: str, default=(4, 9)):
    """读 `MIN,MAX` 形式的区间配置。"""
    parts = get_list(key)
    if len(parts) == 2:
        try:
            return float(parts[0]), float(parts[1])
        except ValueError:
            pass
    return default
