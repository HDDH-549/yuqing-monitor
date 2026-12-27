# -*- coding: utf-8 -*-
"""路径常量 + sys.path 自举。

EasyClaw 自带的 python 是 `._pth` 隔离模式：**运行脚本所在目录不会自动进 sys.path**。
所以入口脚本必须显式把 `src/` 插进去；本模块负责统一这件事。
"""
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent          # .../yuqing-v2/src
ROOT = SRC.parent                              # .../yuqing-v2
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
LOGS_DIR = ROOT / "logs"
OUT_DIR = ROOT / "out"

SETTINGS_FILE = CONFIG_DIR / "settings.env"
IMPORTANT_MEDIA_FILE = CONFIG_DIR / "important_media.json"
KEY_MEDIA_FILE = CONFIG_DIR / "key_media.txt"

if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

for _d in (DATA_DIR, LOGS_DIR, OUT_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def bootstrap() -> None:
    """入口脚本最早期调用：确保 src 在 sys.path 上。"""
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
