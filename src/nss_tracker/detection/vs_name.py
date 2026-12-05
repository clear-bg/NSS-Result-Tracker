"""VS画面の8人の名前タグから名前を読む(Issue #529)。

専用部屋(大会の部屋を含む)の試合ごとの出場者を記録するために使う。野良の試合では
読まない(使い道が無く、知らない人の名前を残すことになるため。呼び出し側の
state/match_state.pyが判断する)。

- 名前タグはVS画面の表示中(7.9〜14.3秒)ずっと同じ位置に止まっているため、
  VS画面確定時に1回読めば足りる(#520の検証)
- ROIは名前の部分だけ(称号の行は含めない)。横位置はランクバッジの有無で約40pxずれる
  ため、バッジあり・なしの両方とタグ右端の小さなアイコンを含む広めの範囲にしてある。
  ランクバッジのある野良では自チーム側の左端にバッジの数字が少し入るが、名前を読むのは
  専用部屋(バッジが出ない)だけなので問題にしない。枠の位置は
  `scripts/generate_ocr_debug_images/vs_name.py`(fixtures/ocr_debug/vs_name/)で確かめる
- 縦位置は人数が欠けても変わらない(4対3では一番奥のタグが無いだけ)
- OCRは得点者名(detection/goal.py)と同じPaddleOCRの設定・同じ読み方(複数行なら最も
  下の行、同じ行の文字列は左から空白でつなげる)。#520の検証では、OCRの結果をそのまま
  使うと112人中72人しか合わないが、部屋のメンバーへ重複なく割り当てると実質全員が合う
  (割り当てはnss_tracker.participants)

スロット0が画面手前(自チーム側は自分自身)、スロット3が最も奥(vs_rank.pyと同じ)。
"""

from typing import Optional

import numpy as np

from nss_tracker.detection.goal import _read_name
from nss_tracker.detection_config import get_detection_value

_DEFAULT_MINE_NAME_ROIS = (
    (90, 846, 475, 892),
    (310, 768, 645, 806),
    (470, 696, 760, 730),
    (650, 632, 920, 666),
)
_DEFAULT_OPPONENT_NAME_ROIS = (
    (1450, 846, 1840, 892),
    (1275, 768, 1575, 806),
    (1155, 696, 1445, 730),
    (990, 632, 1260, 666),
)

MINE_NAME_ROIS: tuple[tuple[int, int, int, int], ...] = tuple(
    tuple(roi) for roi in get_detection_value("vs_name", "MINE_NAME_ROIS", _DEFAULT_MINE_NAME_ROIS)
)
OPPONENT_NAME_ROIS: tuple[tuple[int, int, int, int], ...] = tuple(
    tuple(roi) for roi in get_detection_value("vs_name", "OPPONENT_NAME_ROIS", _DEFAULT_OPPONENT_NAME_ROIS)
)


def read_name_tag(frame: np.ndarray, roi: tuple[int, int, int, int]) -> Optional[str]:
    """名前タグ1つ分を読む。読めなければ(タグが無い場合を含む)None。"""
    result = _read_name(frame, roi)
    if result is None:
        return None
    text = result[0].strip()
    return text or None


def read_vs_screen_names(frame: np.ndarray) -> tuple[list[Optional[str]], list[Optional[str]]]:
    """VS画面の(自チーム4人, 相手チーム4人)の名前を、スロット0(手前)から順に返す。"""
    mine = [read_name_tag(frame, roi) for roi in MINE_NAME_ROIS]
    opponent = [read_name_tag(frame, roi) for roi in OPPONENT_NAME_ROIS]
    return mine, opponent
