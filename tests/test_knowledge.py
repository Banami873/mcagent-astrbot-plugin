import pytest

from mcagent.knowledge import ExternalLookup, KnowledgeService, RecipeSyncError
from mcagent.state import StateStore


def funnel_recipes():
    return [
        {"result": "minecraft:hopper", "count": 1, "ingredients": [
            {"item": "minecraft:iron_ingot", "count": 5},
            {"item": "minecraft:chest", "count": 1},
        ]},
        {"result": "minecraft:chest", "count": 1, "ingredients": [
            {"item": "minecraft:oak_planks", "count": 8},
        ]},
    ]


def make(tmp_path, clock=lambda: 1000.0):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    return KnowledgeService(state, clock=clock), state


def test_local_recipe_missing_and_reverse_without_model(tmp_path):
    kb, st = make(tmp_path)
    kb.sync_snapshot("mc-main", "1", "26.3", funnel_recipes())
    ans = kb.missing_for("mc-main", "minecraft:hopper", batches=3, per_batch=64,
                         inventory={"minecraft:iron_ingot": 100, "minecraft:chest": 10})
    assert ans.required == {"minecraft:hopper": 0} or ans.required["minecraft:iron_ingot"] == 960
    assert ans.required["minecraft:iron_ingot"] == 960
    assert ans.required["minecraft:chest"] == 192
    assert ans.missing == {"minecraft:iron_ingot": 860, "minecraft:chest": 182}
    assert ans.source == "local_snapshot" and ans.version == "1" and ans.mc_version == "26.3"
    # reverse lookup by ingredient
    hits = kb.reverse_lookup("mc-main", "minecraft:iron_ingot")
    assert [h["result"] for h in hits] == ["minecraft:hopper"]
    # alternate id form (without namespace)
    assert kb.lookup("mc-main", "hopper")["result"] == "minecraft:hopper"
    st.close()


def test_sync_failure_keeps_old_snapshot_and_reports_status(tmp_path):
    kb, st = make(tmp_path)
    kb.sync_snapshot("mc-main", "1", "26.3", funnel_recipes())
    with pytest.raises(RecipeSyncError):
        kb.sync_snapshot("mc-main", "2", "26.3", [{"result": "minecraft:hopper", "count": 1}])  # missing ingredients
    current = kb.lookup("mc-main", "hopper")
    assert current["version"] == "1"
    ans = kb.missing_for("mc-main", "hopper", batches=1, per_batch=1,
                         inventory={"minecraft:iron_ingot": 2, "minecraft:chest": 0})
    assert ans.missing == {"minecraft:iron_ingot": 3, "minecraft:chest": 1}
    assert ans.sync_status == "stale"  # last sync failed; old snapshot still served with note
    # successful new sync replaces old result (recipe changed 5 -> 4)
    changed = funnel_recipes()
    changed[0]["ingredients"][0]["count"] = 4
    kb.sync_snapshot("mc-main", "2", "26.3", changed)
    ans2 = kb.missing_for("mc-main", "hopper", batches=1, per_batch=1,
                          inventory={"minecraft:iron_ingot": 2, "minecraft:chest": 0})
    assert ans2.required["minecraft:iron_ingot"] == 4 and ans2.missing["minecraft:iron_ingot"] == 2
    assert ans2.version == "2" and ans2.sync_status == "ok"
    st.close()


def test_external_lookup_cache_privacy_and_offline(tmp_path):
    kb, st = make(tmp_path)
    calls = []

    def fetcher(query):
        calls.append(query)
        return {"answer": "This machine produces iron", "source": "public-wiki", "mc_version": "26.3"}

    ext = ExternalLookup(kb, fetcher, allowed_versions={"26.3"})
    # payload contains only public mod name/version/keywords; no private fields accepted
    r1 = ext.lookup(mod="Create", version="26.3", keywords=["iron farm"])
    assert r1.found and r1.source == "public-wiki" and len(calls) == 1
    assert set(calls[0].keys()) == {"mod", "version", "keywords"}
    # same query cached, no new network call
    r2 = ext.lookup(mod="Create", version="26.3", keywords=["iron farm"])
    assert r2.from_cache and len(calls) == 1
    # offline without cache -> explicit cannot confirm
    def offline(query):
        raise OSError("network down")
    ext2 = ExternalLookup(kb, offline, allowed_versions={"26.3"})
    r3 = ext2.lookup(mod="Create", version="26.3", keywords=["steam engine"])
    assert not r3.found and "无法确认" in r3.answer
    # external supplement disabled -> no requests at all
    calls.clear()
    ext3 = ExternalLookup(kb, fetcher, allowed_versions={"26.3"}, enabled=False)
    r4 = ext3.lookup(mod="Create", version="26.3", keywords=["new topic"])
    assert not r4.found and calls == []
    st.close()


def test_experience_states_and_version_review(tmp_path):
    kb, st = make(tmp_path)
    e1 = kb.submit_experience("刷铁机在白天工作", version="1.0", source="owner", status="verified",
                              evidence="服主确认位置", module="ironfarm", question="刷铁机什么时候工作")
    assert e1.ok and e1.entry["status"] == "verified"
    # duplicate submission does not create another active entry
    e2 = kb.submit_experience("刷铁机在白天工作", version="1.0", source="owner", status="verified",
                              evidence="服主确认位置", module="ironfarm", question="刷铁机什么时候工作")
    assert not e2.created and len(kb.experiences("ironfarm", version="1.0", confirmed_only=True)) == 1
    # an unverified player claim stays pending and cannot override confirmed answer
    p = kb.submit_experience("刷铁机全天工作", version="1.0", source="player", status="pending",
                             module="ironfarm", question="刷铁机什么时候工作")
    assert p.entry["status"] == "pending"
    confirmed = kb.confirmed_answer("ironfarm", "刷铁机什么时候工作", version="1.0")
    assert confirmed and confirmed["answer"] == "刷铁机在白天工作"
    # player cannot self-verify via submit
    p2 = kb.submit_experience("机器可用", version="1.0", source="player", status="verified", module="ironfarm")
    assert p2.entry["status"] == "pending"
    # module upgrade -> old verified experience marked needs_review and no longer confirmed
    count = kb.invalidate_for_version("ironfarm", new_version="2.0")
    assert count == 1
    assert kb.confirmed_answer("ironfarm", "刷铁机什么时候工作", version="2.0") is None
    entries = kb.experiences("ironfarm", version="1.0")
    assert entries and all(e["status"] == "needs_review" for e in entries if e["status"] != "pending")
    st.close()
