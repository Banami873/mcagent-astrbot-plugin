"""专注回合：上下文【专注目标】、NOTE/决定解析、TELL 别名与 DONE。"""

from mcagent.autonomy import (
    ACTION_ABANDON,
    ACTION_DONE,
    ACTION_GO_PLACE,
    ACTION_SAY,
    ACTION_SILENT,
    ACTION_TASK,
    SILENT_TOKEN,
    TRIGGER_IDLE,
    TRIGGER_TASK_FINISHED,
    AutonomyDecision,
    build_turn_context,
    default_note_for,
    parse_decision,
)

NOW = 1000.0
ALLOWED = ["woodcut.gather"]
REGISTERED = ["woodcut.gather"]
PLACES = ["松林站"]


def focus_record(**overrides):
    data = {
        "goal": "在村子里建一个能住的家",
        "status": "active",
        "turns": 3,
        "max_turns": 20,
        "max_minutes": 120,
        "failure_count": 0,
        "notes": [
            {"at": NOW, "turn": 1, "text": "先砍树"},
            {"at": NOW + 60, "turn": 2, "text": "缺木板"},
        ],
    }
    data.update(overrides)
    return data


def test_focus_context_adds_goal_notes_and_failure_reminder_without_limits():
    text = build_turn_context(
        snapshot="【统一接地快照】\n【角色自身】\n- 在线状态：在线",
        players=[{"name": "Alex", "is_bot": False}],
        allowed_tasks=ALLOWED,
        trigger=TRIGGER_IDLE,
        now=NOW,
        focus=focus_record(failure_count=2),
    )
    assert "【专注目标】" in text
    assert "目标：在村子里建一个能住的家" in text
    assert "先砍树" in text and "缺木板" in text
    assert "已经连续失败 2 次，先换个做法或缩小目标" in text
    assert "NOTE" in text and "DONE" in text and "TELL" in text
    assert "剩余" not in text and "Token" not in text and "最多" not in text
    assert "20" not in text and "120" not in text
    assert "普通文字和 NOTE 只会记成笔记" in text

    plain = build_turn_context(snapshot="", players=[], allowed_tasks=[], trigger=TRIGGER_TASK_FINISHED,
                               now=NOW)
    assert "【专注目标】" not in plain


def test_focus_parse_note_then_decision_variants():
    d = parse_decision(
        "NOTE 先砍两棵树\nTASK woodcut.gather {\"count\": 2}",
        allowed_tasks=ALLOWED, registered_tasks=REGISTERED, focus=True,
    )
    assert d.action == ACTION_TASK and d.note == "先砍两棵树"
    assert d.task == "woodcut.gather" and d.params == {"count": 2}

    d = parse_decision("NOTE 到了\nGO 松林站", places=PLACES, focus=True)
    assert d.action == ACTION_GO_PLACE and d.place == "松林站" and d.note == "到了"

    d = parse_decision("NOTE 报告进度\nTELL 木板还差一点", focus=True)
    assert d.action == ACTION_SAY and d.text == "木板还差一点" and d.note == "报告进度"

    d = parse_decision("NOTE 先歇一轮\nSILENT", focus=True)
    assert d.action == ACTION_SILENT and d.note == "先歇一轮"
    assert parse_decision("NOTE 先歇一轮\n" + SILENT_TOKEN, focus=True).action == ACTION_SILENT

    d = parse_decision("NOTE 房子好了\nDONE 房子已经盖好", focus=True)
    assert d.action == ACTION_DONE and d.text == "房子已经盖好" and d.note == "房子好了"


def test_focus_parse_plain_text_is_note_not_speech_and_missing_decision():
    d = parse_decision("我想先在村子边上砍点树", focus=True)
    assert d.action == ACTION_ABANDON and "没有输出决定" in d.reason
    assert d.note == "我想先在村子边上砍点树"

    d = parse_decision("我想先砍点树\nNOTE 第二轮\nTASK woodcut.gather {}", allowed_tasks=ALLOWED,
                       registered_tasks=REGISTERED, focus=True)
    assert d.action == ACTION_TASK
    assert "我想先砍点树" in d.note and "第二轮" in d.note

    d = parse_decision("NOTE 继续\nSAY", focus=True)
    assert d.action == ACTION_ABANDON and d.note == "继续"
    d = parse_decision("NOTE 完成\nDONE", focus=True)
    assert d.action == ACTION_ABANDON and d.note == "完成"

    d = parse_decision("NOTE 试试别的\nTASK farm.harvest {}", allowed_tasks=ALLOWED,
                       registered_tasks=REGISTERED, focus=True)
    assert d.action == ACTION_ABANDON and "白名单" in d.reason and d.note == "试试别的"


def test_focus_parse_without_note_generates_default_note():
    cases = [
        (parse_decision("TASK woodcut.gather {}", allowed_tasks=ALLOWED, registered_tasks=REGISTERED,
                        focus=True), "提交任务 woodcut.gather"),
        (parse_decision("GO 松林站", places=PLACES, focus=True), "前往 松林站"),
        (parse_decision("SAY 我来了", focus=True), "对玩家说：我来了"),
        (parse_decision("DONE 做完了", focus=True), "目标完成：做完了"),
        (parse_decision("SILENT", focus=True), "这轮没有动作"),
    ]
    for decision, expected in cases:
        assert decision.note == ""
        assert default_note_for(decision) == expected


def test_non_focus_parse_keeps_original_behavior():
    assert parse_decision("NOTE x\nTASK woodcut.gather {}", allowed_tasks=ALLOWED,
                          registered_tasks=REGISTERED).action == ACTION_ABANDON
    assert parse_decision("TELL hi").action == ACTION_ABANDON
    assert parse_decision("DONE ok").action == ACTION_ABANDON
    assert parse_decision("SILENT").action == ACTION_ABANDON
    d = parse_decision("SAY hi")
    assert d.action == ACTION_SAY and d.note == ""
    assert default_note_for(AutonomyDecision(action=ACTION_SAY, text="hi")) == "对玩家说：hi"
