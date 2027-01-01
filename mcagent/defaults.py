"""配置默认值：词表与阈值放在 config_defaults.json，代码里只读取。"""

from __future__ import annotations

import json
from pathlib import Path

_DEFAULTS_FILE = Path(__file__).with_name("config_defaults.json")


def load_defaults(path: Path = _DEFAULTS_FILE) -> dict:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("config_defaults.json 必须是对象")
    return data


DEFAULTS = load_defaults()
