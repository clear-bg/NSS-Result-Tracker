"""detection/vs_rank_template.py(VS画面ランクのテンプレート照合、Issue #588)のテスト。

見本(`vs_rank_templates/`)はgitで管理しているため、見本を貼り合わせた合成フレームでの
テストはfixturesが無い環境でも動く。実物のフレームでのテストはfixturesがあるときだけ動く。
"""

from pathlib import Path

import cv2
import numpy as np
import pytest

from nss_tracker import manual_match
from nss_tracker.detection import vs_rank_template as template
from nss_tracker.detection.vs_rank import SlotRank

SCREENSHOTS_DIR = Path(__file__).parent.parent / "fixtures" / "screenshots"
# CIにはfixtures/screenshotsのフォルダだけがあり画像は無いため、画像の有無で判断する
requires_screenshots = pytest.mark.skipif(
    not any(SCREENSHOTS_DIR.glob("*.png")), reason="fixtures/screenshotsの画像が無い環境"
)

_INF = "∞"
# 拡大なし(数字の高さがちょうどDIGIT_HEIGHT)で読むスロット。合成フレームの中央付近
_SLOT = (120.0, 150.0, float(template.DIGIT_HEIGHT))


def _digit_image(digit: int) -> np.ndarray:
    _tiers, digits = template._load_templates()
    return next(image for value, image in digits if value == digit)


def _synthetic_frame(tier: str | None, text: str, shift: tuple[int, int] = (0, 0)) -> np.ndarray:
    """見本を貼り合わせたグレースケールのフレーム(バッジ1つ分)。"""
    gray = np.full((300, 240), 110.0, dtype=np.float32)
    cx, cy, height = _SLOT
    cx += shift[0]
    cy += shift[1]
    tiers, _digits = template._load_templates()
    if tier is not None:
        icon = tiers[tier]
        icon_h, icon_w = icon.shape
        top = int(round(cy + template.ICON_OFFSET_Y * height - (icon_h - 1) / 2))
        left = int(round(cx - (icon_w - 1) / 2))
        gray[top : top + icon_h, left : left + icon_w] = icon
    # 数字の入る暗いピル
    gray[int(cy) - 11 : int(cy) + 12, int(cx) - 26 : int(cx) + 27] = 25.0
    images = [_digit_image(int(char)) for char in text]
    total = sum(image.shape[1] for image in images) + template.DIGIT_GAP * (len(images) - 1)
    x = int(round(cx - (total - 1) / 2))
    top = int(round(cy - (template.DIGIT_HEIGHT - 1) / 2))
    for image in images:
        gray[top : top + template.DIGIT_HEIGHT, x : x + image.shape[1]] = image
        x += image.shape[1] + template.DIGIT_GAP
    return gray


def test_label_round_trip():
    for rank in (SlotRank(_INF, 39), SlotRank("S", 8), SlotRank("A", 23), SlotRank("S", None), SlotRank(None, None)):
        assert template.parse_label(template.label_for(rank)) == rank
    assert template.label_for(SlotRank(_INF, 0)) == "inf0"
    assert template.label_for(SlotRank(None, None)) == "none"
    assert template.parse_label("B3") is None
    assert template.parse_label("inf3x") is None


def test_value_ranges_match_manual_entry():
    """手動入力(/match-entry)と同じ範囲を使っていること。"""
    assert template.TIER_VALUE_RANGES == manual_match.VS_TIER_VALUE_RANGES


def test_layout_cells_are_centered():
    for widths in template._LAYOUTS:
        cells = template.layout_cells(widths)
        assert [width for _x, width in cells] == list(widths)
        left = cells[0][0]
        right = template.NUMBER_SIZE[0] - (cells[-1][0] + cells[-1][1])
        assert abs(left - right) <= 1
        for (x1, w1), (x2, _w2) in zip(cells, cells[1:]):
            assert x2 - (x1 + w1) == template.DIGIT_GAP


def test_bundled_templates_have_expected_shapes():
    tiers, digits = template._load_templates()
    assert set(tiers) == {_INF, "S", "A"}
    assert digits, "数字の見本が1枚も読み込めていない"
    for digit, image in digits:
        assert image.shape == (template.DIGIT_HEIGHT, template.DIGIT_WIDTHS[digit])


@pytest.mark.parametrize(
    "tier,text",
    [(_INF, "39"), (_INF, "4"), ("S", "8"), ("S", "1"), ("A", "23"), (_INF, "10"), (_INF, "41"), ("A", "0")],
)
def test_reads_synthetic_badge(tier, text):
    if not {int(char) for char in text} <= template.available_digits():
        pytest.skip("この数字の見本がまだ無い")
    reading = template.read_slot(_synthetic_frame(tier, text), _SLOT)
    assert reading.slot_rank == SlotRank(tier, int(text))
    assert reading.is_confident


@pytest.mark.parametrize("shift", [(-3, 0), (3, 0), (0, -3), (0, 3), (2, -2)])
def test_reads_synthetic_badge_when_position_is_off(shift):
    """フレームごとに位置が少しずれても読めること(実測で1px弱ずれる)。"""
    reading = template.read_slot(_synthetic_frame(_INF, "34", shift), _SLOT)
    assert reading.slot_rank == SlotRank(_INF, 34)


def test_one_digit_is_not_read_as_part_of_two_digits():
    """「4」が「41」「34」等の一部として読まれないこと。"""
    assert template.read_slot(_synthetic_frame(_INF, "4"), _SLOT).value == 4
    assert template.read_slot(_synthetic_frame(_INF, "3"), _SLOT).value == 3


def test_value_outside_tier_range_is_not_returned():
    """S帯は0〜9。2桁に見えたら読めなかったことにする。"""
    reading = template.read_slot(_synthetic_frame("S", "23"), _SLOT)
    assert reading.tier == "S"
    assert reading.value is None
    assert reading.slot_rank == SlotRank("S", None)


def test_no_badge_returns_none():
    blank = np.full((300, 240), 110.0, dtype=np.float32)
    reading = template.read_slot(blank, _SLOT)
    assert reading.slot_rank == SlotRank(None, None)
    noise = np.random.default_rng(0).integers(0, 255, size=(300, 240)).astype(np.float32)
    assert template.read_slot(noise, _SLOT).slot_rank == SlotRank(None, None)


def test_pill_without_icon_returns_none():
    """記号が無ければ、数字らしいものがあってもバッジとみなさない。"""
    reading = template.read_slot(_synthetic_frame(None, "39"), _SLOT)
    assert reading.slot_rank == SlotRank(None, None)


def test_infinity_without_value_is_treated_as_no_badge():
    """vs_rank.pyと同じく、∞は数値まで読めて初めて∞とみなす。"""
    reading = template.TemplateSlotReading(_INF, None, 0.99, 0.5, 0.0)
    assert reading.slot_rank == SlotRank(None, None)
    assert not reading.is_confident


def test_read_vs_screen_ranks_by_template_on_blank_frame():
    mine, opponent = template.read_vs_screen_ranks_by_template(np.zeros((1080, 1920, 3), dtype=np.uint8))
    assert [reading.slot_rank for reading in mine + opponent] == [SlotRank(None, None)] * 8


# 82番は人が確認した値(tests/test_vs_rank.pyと同じ)。86番は画像を拡大して読んだ値で、
# PaddleOCR(vs_rank.py)の読み取りとも一致している。
# どちらも見本作りに使ったフレームのため、ここで確かめているのは「見本と読み取りの処理が
# 食い違っていないこと」で、初めて見るフレームでの精度ではない
_EXPECTED = {
    "82_matching_with_rank_4v3_hdr_off.png": [
        SlotRank(_INF, 39), SlotRank("S", 8), SlotRank(_INF, 9), SlotRank(_INF, 34),
        SlotRank("S", 1), SlotRank(_INF, 41), SlotRank(_INF, 33), SlotRank(None, None),
    ],
    "86_matching_with_rank_4v4_hdr_off.png": [
        SlotRank(_INF, 40), SlotRank(_INF, 30), SlotRank("A", 23), SlotRank("A", 24),
        SlotRank(_INF, 4), SlotRank(_INF, 5), SlotRank(_INF, 2), SlotRank(_INF, 28),
    ],
}  # fmt: skip


def _read_image(path: Path) -> np.ndarray:
    return cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)


@requires_screenshots
@pytest.mark.parametrize("filename", sorted(_EXPECTED))
def test_reads_vs_screen_screenshots(filename):
    if not (SCREENSHOTS_DIR / filename).exists():
        pytest.skip(f"{filename}が無い環境")
    mine, opponent = template.read_vs_screen_ranks_by_template(_read_image(SCREENSHOTS_DIR / filename))
    assert [reading.slot_rank for reading in mine + opponent] == _EXPECTED[filename]


@requires_screenshots
def test_screens_without_badges_read_nothing():
    """ランクバッジの無い画面(ランク無しのVS画面・試合中・結果画面等)では何も読まないこと。"""
    checked = 0
    for path in sorted(SCREENSHOTS_DIR.glob("*.png")):
        if "with_rank" in path.name:
            continue
        frame = _read_image(path)
        if frame is None or frame.shape[:2] != (1080, 1920):
            continue
        mine, opponent = template.read_vs_screen_ranks_by_template(frame)
        assert [reading.slot_rank for reading in mine + opponent] == [SlotRank(None, None)] * 8, path.name
        checked += 1
    assert checked > 0
