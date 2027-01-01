"""state/vs_rank_shadow.py(テンプレート照合とPaddleOCRの並走、Issue #588)のテスト。"""

import logging

import numpy as np
import pytest

import nss_tracker.state.match_state as match_state_module
import nss_tracker.state.vs_rank_shadow as shadow_module
from nss_tracker.detection.vs_rank import SlotRank
from nss_tracker.detection.vs_rank_template import TemplateSlotReading
from nss_tracker.state.match_state import MatchStateMachine
from nss_tracker.state.vs_rank_shadow import VsRankTemplateShadow

_INF = "∞"
FRAME = np.zeros((1080, 1920, 3), dtype=np.uint8)


def _reading(tier, value):
    return TemplateSlotReading(tier, value, 0.99 if tier else 0.2, 0.95 if value is not None else 0.0, 0.2)


def _reader(*results):
    """呼ばれるたびに、渡した8人分の結果を順に返す読み取り関数。"""
    queue = list(results)

    def read(frame):
        ranks = queue.pop(0) if len(queue) > 1 else queue[0]
        readings = [_reading(*rank) for rank in ranks]
        return readings[:4], readings[4:]

    return read


BASE = [(_INF, 39), ("S", 8), (_INF, 9), (_INF, 34), ("S", 1), (_INF, 41), (_INF, 33), (None, None)]


def _ocr(ranks):
    slot_ranks = [SlotRank(*rank) for rank in ranks]
    return slot_ranks[:4], slot_ranks[4:]


@pytest.fixture
def info_log(caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="nss_tracker.state")
    monkeypatch.setattr(logging.getLogger("nss_tracker"), "propagate", True)
    return caplog


def test_matching_results_log_no_difference_and_save_nothing(tmp_path, info_log):
    shadow = VsRankTemplateShadow(mismatch_dir=tmp_path, reader=_reader(BASE))
    shadow.start(FRAME, 0.0, 3)
    shadow.compare(*_ocr(BASE), 3)
    assert "3試合目 VS画面ランク(テンプレート照合" in info_log.text
    assert "食い違い" not in info_log.text
    assert list(tmp_path.glob("*.png")) == []


def test_difference_is_logged_and_crop_is_saved(tmp_path, info_log):
    ocr = list(BASE)
    ocr[1] = ("S", 9)  # OCRだけ違う値
    ocr[7] = (_INF, 12)  # OCRは読めたが照合は読めなかった
    shadow = VsRankTemplateShadow(mismatch_dir=tmp_path, reader=_reader(BASE))
    shadow.start(FRAME, 0.0, 5)
    shadow.compare(*_ocr(ocr), 5)
    assert "5試合目 VS画面ランクの食い違い(2件)" in info_log.text
    names = sorted(path.name.split("_", 2)[2] for path in tmp_path.glob("*.png"))
    assert names == ["m1_ocr-S9_tpl-S8.png", "o3_ocr-inf12_tpl-none.png"]


def test_crops_are_not_saved_without_directory(info_log):
    ocr = list(BASE)
    ocr[0] = (_INF, 38)
    shadow = VsRankTemplateShadow(reader=_reader(BASE))
    shadow.start(FRAME, 0.0, 1)
    shadow.compare(*_ocr(ocr), 1)
    assert "食い違い(1件)" in info_log.text


def test_old_crops_are_removed_beyond_limit(tmp_path):
    ocr = [(None, None)] * 8
    shadow = VsRankTemplateShadow(mismatch_dir=tmp_path, reader=_reader(BASE), max_crops=5)
    shadow.start(FRAME, 0.0, 1)
    shadow.compare(*_ocr(ocr), 1)  # 7スロットが食い違う
    assert len(list(tmp_path.glob("*.png"))) == 5


def test_compare_for_another_match_is_ignored(tmp_path, info_log):
    shadow = VsRankTemplateShadow(mismatch_dir=tmp_path, reader=_reader(BASE))
    shadow.start(FRAME, 0.0, 2)
    shadow.compare(*_ocr([(None, None)] * 8), 1)
    assert "テンプレート照合" not in info_log.text


def test_recheck_reports_filled_changed_and_lost(monkeypatch, info_log):
    monkeypatch.setattr(shadow_module, "is_vs_screen", lambda frame: True)
    first = list(BASE)
    first[2] = (None, None)  # 最初は読めなかった
    second = list(BASE)  # m2が埋まる
    second[5] = (_INF, 44)  # o1が変わる
    third = list(BASE)
    third[0] = (None, None)  # m0が読めなくなる
    shadow = VsRankTemplateShadow(reader=_reader(first, second, third), recheck_delays_seconds=(2.0, 4.0))
    shadow.start(FRAME, 10.0, 7)
    shadow.observe(FRAME, 11.0)
    assert "読み直し" not in info_log.text
    shadow.observe(FRAME, 12.1)
    shadow.observe(FRAME, 14.0)
    assert "7試合目 VS画面ランクの読み直し(テンプレート照合、2回)" in info_log.text
    assert "埋まった1件(m2[-→∞9])" in info_log.text
    assert "変わった1件(o1[∞41→∞44])" in info_log.text
    assert "読めなくなった1件(m0)" in info_log.text
    # 済んだ後は何もしない
    info_log.clear()
    shadow.observe(FRAME, 30.0)
    assert info_log.text == ""


def test_recheck_is_skipped_after_vs_screen_ends(monkeypatch, info_log):
    monkeypatch.setattr(shadow_module, "is_vs_screen", lambda frame: False)
    calls = []

    def read(frame):
        calls.append(1)
        readings = [_reading(*rank) for rank in BASE]
        return readings[:4], readings[4:]

    shadow = VsRankTemplateShadow(reader=read, recheck_delays_seconds=(2.0,))
    shadow.start(FRAME, 0.0, 1)
    shadow.observe(FRAME, 2.5)
    assert len(calls) == 1
    assert "VS画面が終わっていたため読んでいません" in info_log.text


def test_reader_failure_does_not_raise(info_log):
    def broken(frame):
        raise RuntimeError("boom")

    shadow = VsRankTemplateShadow(reader=broken)
    shadow.start(FRAME, 0.0, 1)
    shadow.observe(FRAME, 10.0)
    shadow.compare(*_ocr(BASE), 1)
    assert "テンプレート照合(並走)に失敗しました" in info_log.text


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def test_state_machine_runs_shadow_without_changing_recorded_ranks(monkeypatch, tmp_path, info_log):
    """並走しても、記録に使うVS画面のランクはPaddleOCRの値のままであること。"""
    ocr_mine, ocr_opponent = _ocr(BASE)
    monkeypatch.setattr(match_state_module, "is_vs_screen", lambda frame: True)
    monkeypatch.setattr(shadow_module, "is_vs_screen", lambda frame: True)
    monkeypatch.setattr(match_state_module, "read_vs_screen_ranks", lambda frame: (ocr_mine, ocr_opponent))
    monkeypatch.setattr(match_state_module, "read_team_colors", lambda frame: (None, None))
    monkeypatch.setattr(match_state_module, "is_match_end_screen", lambda frame: False)
    monkeypatch.setattr(match_state_module, "is_goal_event", lambda frame: False)
    monkeypatch.setattr(match_state_module, "classify_banner", lambda frame: None)
    monkeypatch.setattr(match_state_module, "is_full_blackout", lambda frame: False)

    template_result = list(BASE)
    template_result[3] = (_INF, 35)  # 照合だけ違う値を読んだ
    shadow = VsRankTemplateShadow(
        mismatch_dir=tmp_path, reader=_reader(template_result), recheck_delays_seconds=(2.0, 4.0)
    )
    machine = MatchStateMachine(now_fn=_Clock(), vs_screen_confirm_seconds=2, vs_rank_shadow=shadow)

    event = None
    for _ in range(12):
        machine.process_frame(FRAME)
        event = machine.pop_vs_screen_event() or event

    assert event is not None
    assert event.mine_ranks == ocr_mine
    assert event.opponent_ranks == ocr_opponent
    assert "VS画面ランクの食い違い(1件): m3[OCR=∞34 照合=∞35" in info_log.text
    assert "VS画面ランクの読み直し(テンプレート照合、2回): 埋まった0件 変わった0件 読めなくなった0件" in info_log.text
    assert [path.name.split("_", 2)[2] for path in tmp_path.glob("*.png")] == ["m3_ocr-inf34_tpl-inf35.png"]


def test_state_machine_without_shadow_logs_nothing_about_templates(monkeypatch, info_log):
    monkeypatch.setattr(match_state_module, "is_vs_screen", lambda frame: True)
    monkeypatch.setattr(match_state_module, "read_vs_screen_ranks", lambda frame: _ocr(BASE))
    monkeypatch.setattr(match_state_module, "read_team_colors", lambda frame: (None, None))
    monkeypatch.setattr(match_state_module, "is_match_end_screen", lambda frame: False)
    monkeypatch.setattr(match_state_module, "is_goal_event", lambda frame: False)
    monkeypatch.setattr(match_state_module, "classify_banner", lambda frame: None)
    machine = MatchStateMachine(now_fn=_Clock(), vs_screen_confirm_seconds=2)
    for _ in range(6):
        machine.process_frame(FRAME)
    assert "VS画面ランク: mine=" in info_log.text
    assert "テンプレート照合" not in info_log.text
