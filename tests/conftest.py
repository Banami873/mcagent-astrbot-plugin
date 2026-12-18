import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from mcagent.rules import CommandPolicy  # noqa: E402

POLICY_PATH = ROOT / "protocol" / "command-policy.json"
TOKEN = "0123456789abcdef0123456789abcdef"  # 32 chars


def make_raw(**overrides):
    raw = {
        "link": {"host": "127.0.0.1", "port": 18765, "path": "/mcagent", "token": TOKEN},
        "adapters": {"llm": ["llm-1"], "ops": ["ops-1"]},
        "admins": [
            {
                "name": "owner",
                "mc_name": "Steve",
                "identities": [
                    {"adapter_id": "llm-1", "user_id": "llm-openid-owner"},
                    {"adapter_id": "ops-1", "user_id": "ops-openid-owner"},
                ],
            }
        ],
        "bridge": {
            "mapping": [
                {"adapter_id": "ops-1", "user_id": "ops-openid-alex", "mc_name": "Alex"},
            ]
        },
    }
    raw.update(overrides)
    return raw


@pytest.fixture
def policy() -> CommandPolicy:
    return CommandPolicy.load(POLICY_PATH)
