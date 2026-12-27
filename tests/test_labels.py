from mcagent.labels import status_label, task_label, tool_label


def test_task_label_maps_known_names_and_falls_back():
    assert task_label("terrain.flatten") == "整平"
    assert task_label("woodcut.gather") == "砍树"
    assert task_label("task:mine.collect {\"region\":\"yard\"}") == "采集"
    assert task_label("custom.task") == "custom.task"
    assert task_label("") == "这件事"
    assert task_label(None) == "这件事"


def test_status_label_and_tool_label():
    assert status_label("running") == "进行中"
    assert status_label("paused") == "已暂停"
    assert status_label("blocked") == "条件不满足"
    assert status_label("weird") == "weird"
    assert status_label("") == "未知"
    assert tool_label("pickaxe") == "镐子"
    assert tool_label("AXE") == "斧头"
    assert tool_label("shovel") == "铲子"
    assert tool_label("") == "合适的工具"
    assert tool_label("hammer") == "合适的工具"


def test_place_station_label_and_core_reasons_translated():
    assert task_label("place.station") == "放置工作站"
