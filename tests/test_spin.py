from pathlib import Path

from app.unraid_spin import live_watch_blocked_by_sleep, parse_spundown, spin_status


SAMPLE = """
["parity"]
name="parity"
spundown="1"
["disk1"]
name="disk1"
spundown="1"
["disk2"]
name="disk2"
spundown="0"
["cache"]
name="cache"
spundown="0"
"""


def test_parse_spundown_and_partial_sleep(tmp_path: Path):
    states = parse_spundown(SAMPLE)
    assert states["disk1"] is True
    assert states["disk2"] is False
    (tmp_path / "disks.ini").write_text(SAMPLE, encoding="utf-8")
    status = spin_status(tmp_path)
    assert status["available"] is True
    assert status["all_asleep"] is False
    assert "disk1" in status["asleep"]
    assert live_watch_blocked_by_sleep({"live_watch_awake_only": True}, tmp_path) is False
    assert live_watch_blocked_by_sleep({"live_watch_awake_only": False}, tmp_path) is False


def test_all_data_disks_asleep_blocks_watch(tmp_path: Path):
    text = """
["parity"]
spundown="0"
["disk1"]
spundown="1"
["cache"]
spundown="1"
"""
    (tmp_path / "disks.ini").write_text(text, encoding="utf-8")
    status = spin_status(tmp_path)
    assert status["all_asleep"] is True
    assert live_watch_blocked_by_sleep({"live_watch_awake_only": True}, tmp_path) is True


def test_missing_status_blocks_only_when_option_on(tmp_path: Path):
    assert spin_status(tmp_path)["available"] is False
    assert live_watch_blocked_by_sleep({"live_watch_awake_only": True}, tmp_path) is True
    assert live_watch_blocked_by_sleep({"live_watch_awake_only": False}, tmp_path) is False
