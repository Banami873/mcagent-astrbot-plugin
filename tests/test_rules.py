import pytest

from mcagent.rules import CommandFormatError, CommandPolicy, normalize_command


def tier(policy: CommandPolicy, raw: str):
    return policy.classify(raw)


def test_normalize_basics():
    assert normalize_command("  /op   Steve ") == "op Steve"
    assert normalize_command("give @s bread 16") == "give @s bread 16"
    assert normalize_command('say "hello   world"') == 'say "hello   world"'
    with pytest.raises(CommandFormatError):
        normalize_command("   ")
    with pytest.raises(CommandFormatError):
        normalize_command("op Steve\nstop")
    with pytest.raises(CommandFormatError):
        normalize_command('say "unclosed')
    with pytest.raises(CommandFormatError):
        normalize_command("x" * 300)


def test_t0_readonly(policy):
    c = tier(policy, "list")
    assert c.tier == "T0" and c.allowed and not c.needs_ai
    assert tier(policy, "time query").tier == "T0"
    assert tier(policy, "whitelist list").tier == "T0"


def test_t1_allowlisted_and_constraints(policy):
    c = tier(policy, "weather clear")
    assert c.tier == "T1" and not c.needs_ai
    c = tier(policy, "weather rain 600")
    assert c.tier == "T1" and c.needs_ai
    bad = tier(policy, "weather rain 601")
    assert bad.denied and bad.tier is None
    bad = tier(policy, "weather rain abc")
    assert bad.denied

    g = tier(policy, "give @s bread 16")
    assert g.tier == "T1" and g.needs_ai
    assert tier(policy, "give @s bread").tier == "T1"
    # target must be @s
    assert tier(policy, "give @a bread 16").denied
    assert tier(policy, "give Steve bread 16").denied
    # count limits
    assert tier(policy, "give @s bread 64").tier == "T1"
    assert tier(policy, "give @s bread 65").denied
    assert tier(policy, "give @s bread 0").denied
    # NBT / components / selector syntax
    assert tier(policy, 'give @s diamond_sword{"enchantments":{}}').denied
    assert tier(policy, "give @s bread[foo] 1").denied
    # extra args
    assert tier(policy, "give @s bread 1 extra").denied


def test_t2_approval_tier(policy):
    for cmd in [
        "op Steve",
        "/op Steve",
        "OP Steve",
        "minecraft:op Steve",
        "deop Steve",
        "kick Steve",
        "ban Steve",
        "whitelist add Steve",
        "gamemode creative Steve",
        "tp Steve 0 100 0",
        "difficulty hard",
        "gamerule keepInventory true",
    ]:
        c = tier(policy, cmd)
        assert c.tier == "T2", (cmd, c)


def test_t3_hard_denied(policy):
    for cmd in [
        "stop",
        "ban-ip 1.2.3.4",
        "reload",
        "datapack list",
        "function foo:bar",
        "schedule function foo:bar 1s",
        "tick freeze",
        "forceload add 0 0",
        "publish 25565",
        "transfer host 25565",
        "execute as @a run op",
        "tellraw @a hello",
        "title @a title hello",
        "setblock 0 0 0 stone",
        "fill 0 0 0 1 1 1 stone",
        "clone 0 0 0 1 1 1 2 2 2",
        "summon cow 0 0 0",
        "item replace entity @s weapon.mainhand with diamond_sword",
        "loot give @s loot minecraft:chests/simple_dungeon",
        "data modify entity @s Health set value 1",
        "worldborder set 100",
        "save-all",
        "spawnpoint @s 0 0 0",
        "whitelist off",
    ]:
        c = tier(policy, cmd)
        assert c.tier == "T3" and c.allowed is False, (cmd, c)


def test_click_event_denied_even_when_not_whitelisted(policy):
    c = tier(policy, 'say {"clickEvent":{"action":"run_command","value":"/op Steve"}}')
    assert c.denied
    c = tier(policy, "tellraw @a {clickEvent:run_command}")
    assert c.denied or c.tier == "T3"


def test_unknown_commands_default_deny(policy):
    for cmd in ["heal Steve", "fly Steve", "time set 1000", "weather rain 600 extra", "whitelist remove_all"]:
        c = tier(policy, cmd)
        assert c.tier is None and c.denied, (cmd, c)
