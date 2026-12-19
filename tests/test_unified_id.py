import importlib

from mcagent.unified_id import UnifiedIdApi, load_unified_api


class FakeModule:
    def __init__(self, loaded=True, broken=False):
        self.loaded = loaded
        self.broken = broken

    def is_loaded(self):
        return self.loaded

    def to_uid(self, platform_id, session_id, raw_id, extra_ids=(), nickname=""):
        if self.broken:
            raise RuntimeError("boom")
        return ("Xiaohei", "小黑", "alias") if raw_id == "3851885636" else (None, "", None)

    def to_raw(self, uid, platform_id=None, session_id=None):
        if self.broken:
            raise RuntimeError("boom")
        return "openid-x" if uid == "Xiaohei" else None


def test_wrapper_maps_public_api_results():
    api = UnifiedIdApi(FakeModule())
    assert api.is_loaded() is True
    assert api.to_uid("ops-1", "3851885636", "3851885636") == "Xiaohei"
    assert api.to_uid("ops-1", "unknown", "unknown") is None
    assert api.to_raw("Xiaohei", platform_id="ops-1") == "openid-x"
    assert api.to_raw("Nobody", platform_id="ops-1") is None


def test_wrapper_fails_closed_when_plugin_raises():
    api = UnifiedIdApi(FakeModule(broken=True))
    assert api.to_uid("ops-1", "s", "3851885636") is None
    assert api.to_raw("Xiaohei", platform_id="ops-1") is None


def test_load_returns_none_when_no_plugin(monkeypatch):
    def fail(name):
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", fail)
    assert load_unified_api() is None


def test_load_wraps_loaded_plugin(monkeypatch):
    module = FakeModule()
    monkeypatch.setattr(importlib, "import_module", lambda name: module)
    api = load_unified_api()
    assert isinstance(api, UnifiedIdApi)
    assert api.to_uid("ops-1", "3851885636", "3851885636") == "Xiaohei"
