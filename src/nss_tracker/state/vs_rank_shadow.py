"""VS画面ランクのテンプレート照合(`detection/vs_rank_template.py`)を、PaddleOCRと並べて確かめる(Issue #588)。

**記録には一切使わない。** DB・配信ウィジェットに出るVS画面のランクは、これまでどおり
`detection/vs_rank.py`(PaddleOCR)の値のまま。ここでは実配信(OBS Virtual Camera経由の
フレーム)でテンプレート照合がどれだけ合うかを、ログと切り出し画像で確かめるだけ。
置き換えるかどうかは、その結果を見てから決める。

やること(`MatchStateMachine`が呼ぶ):

1. `start()`: VS画面を確定したフレームをテンプレート照合で読む(1回数ms。メインスレッドで
   そのまま読む)
2. `compare()`: PaddleOCRの結果が届いたら比べる。テンプレート照合の結果は毎試合INFOで出し、
   食い違ったスロットがあればその内容も出す。食い違ったスロットは、確定したフレームの
   バッジのまわり(`vs_rank_template.slot_region`)を画像で残す
   (`clips/vs_rank_mismatch/`、gitの管理外。直近`MAX_MISMATCH_CROPS`枚だけ残す)。
   見本の無い数字(見本作りの時点で手元に実物が無かった数字)を含む数は必ずここに残るため、
   正しい値を確かめてから見本に足せる(`scripts/build_vs_rank_templates.py`の`--crops`)
3. `observe()`: 確定の数秒後(`RECHECK_DELAYS_SECONDS`)のフレームも、まだVS画面であれば
   読む。最初の読み取りで読めなかったスロットが埋まったか・値が変わったかを数えてINFOで
   出す(Issue #589で「別のフレームで読み直す」を入れるかどうかの判断材料)

検知・記録を止めないよう、ここで起きた例外はすべてWARNINGにして握りつぶす。
"""

from datetime import datetime
from logging import getLogger
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np

from nss_tracker.detection.matchmaking import is_vs_screen
from nss_tracker.detection.vs_rank import SlotRank
from nss_tracker.detection.vs_rank_template import (
    MINE_SLOTS,
    OPPONENT_SLOTS,
    TemplateSlotReading,
    label_for,
    read_vs_screen_ranks_by_template,
    slot_region,
)
from nss_tracker.detection_config import get_detection_value
from nss_tracker.timeutil import now_jst

logger = getLogger("nss_tracker.state")

DEFAULT_MISMATCH_DIR = Path("clips/vs_rank_mismatch")
# 残しておく切り出し画像の枚数(1枚数KB)
MAX_MISMATCH_CROPS = 400
# VS画面の確定から何秒後のフレームを読み直すか。VS画面の表示は確定から5秒前後続く
RECHECK_DELAYS_SECONDS: tuple[float, ...] = tuple(
    get_detection_value("vs_rank_template", "RECHECK_DELAYS_SECONDS", [2.0, 4.0])
)

SLOT_NAMES = tuple(f"m{i}" for i in range(4)) + tuple(f"o{i}" for i in range(4))
_SLOTS = tuple(tuple(slot) for slot in MINE_SLOTS) + tuple(tuple(slot) for slot in OPPONENT_SLOTS)


def _is_read(rank: SlotRank) -> bool:
    return rank.tier is not None and rank.value is not None


class VsRankTemplateShadow:
    """1試合分の並走の状態を持つ。`start()`のたびに前の試合の分は捨てる。"""

    def __init__(
        self,
        mismatch_dir: Optional[Path] = None,
        reader: Callable[[np.ndarray], tuple[list[TemplateSlotReading], list[TemplateSlotReading]]] = (
            read_vs_screen_ranks_by_template
        ),
        recheck_delays_seconds: tuple[float, ...] = RECHECK_DELAYS_SECONDS,
        max_crops: int = MAX_MISMATCH_CROPS,
    ) -> None:
        # Noneなら切り出し画像を残さない(テスト・mismatch_dirを渡さない呼び出し)
        self._mismatch_dir = mismatch_dir
        self._reader = reader
        self._recheck_delays = tuple(sorted(recheck_delays_seconds))
        self._max_crops = max_crops
        self._match_no = 0
        self._first: Optional[list[TemplateSlotReading]] = None
        self._crops: list[Optional[np.ndarray]] = []
        self._detected_at: Optional[datetime] = None
        self._recheck_times: list[float] = []
        self._rechecks: list[Optional[list[TemplateSlotReading]]] = []

    def start(self, frame: np.ndarray, now: float, match_no: int) -> None:
        """VS画面を確定したフレームを読む。"""
        self._first = None
        self._recheck_times = []
        self._rechecks = []
        try:
            self._match_no = match_no
            self._first = self._read(frame)
            self._detected_at = now_jst()
            self._crops = [self._crop(frame, slot) for slot in _SLOTS] if self._mismatch_dir is not None else []
            self._recheck_times = [now + delay for delay in self._recheck_delays]
        except Exception:
            logger.warning("VS画面ランクのテンプレート照合(並走)に失敗しました", exc_info=True)
            self._first = None

    def observe(self, frame: np.ndarray, now: float) -> None:
        """毎フレーム呼ぶ。読み直す時刻が来ていれば読み、最後の1回が済んだら結果をログに出す。"""
        if self._first is None or not self._recheck_times or now < self._recheck_times[0]:
            return
        try:
            self._recheck_times.pop(0)
            # もうVS画面でなければ読まない(試合が始まった後の画面を読んでも意味が無い)
            self._rechecks.append(self._read(frame) if is_vs_screen(frame) else None)
            if not self._recheck_times:
                self._log_rechecks()
        except Exception:
            logger.warning("VS画面ランクのテンプレート照合(読み直し)に失敗しました", exc_info=True)
            self._recheck_times = []

    def compare(self, mine_ranks: list[SlotRank], opponent_ranks: list[SlotRank], match_no: int) -> None:
        """PaddleOCRの結果と比べる。"""
        if self._first is None or match_no != self._match_no:
            return
        try:
            ocr = list(mine_ranks) + list(opponent_ranks)
            if len(ocr) != len(SLOT_NAMES):
                return
            logger.info(
                "%d試合目 VS画面ランク(テンプレート照合、記録には使いません): mine=%s opponent=%s",
                match_no,
                self._first[:4],
                self._first[4:],
            )
            differences = [
                (index, ocr_rank, reading)
                for index, (ocr_rank, reading) in enumerate(zip(ocr, self._first))
                if SlotRank(*ocr_rank) != reading.slot_rank
            ]
            if not differences:
                return
            logger.info(
                "%d試合目 VS画面ランクの食い違い(%d件): %s",
                match_no,
                len(differences),
                " ".join(
                    f"{SLOT_NAMES[index]}[OCR={ocr_rank!r} 照合={reading!r}]" for index, ocr_rank, reading in differences
                ),
            )
            self._save_crops(differences)
        except Exception:
            logger.warning("VS画面ランクのテンプレート照合(比較)に失敗しました", exc_info=True)

    def _read(self, frame: np.ndarray) -> list[TemplateSlotReading]:
        mine, opponent = self._reader(frame)
        return list(mine) + list(opponent)

    @staticmethod
    def _crop(frame: np.ndarray, slot: tuple[float, float, float]) -> Optional[np.ndarray]:
        x1, y1, x2, y2 = slot_region(slot)
        if x1 < 0 or y1 < 0 or x2 > frame.shape[1] or y2 > frame.shape[0]:
            return None
        return frame[y1:y2, x1:x2].copy()

    def _log_rechecks(self) -> None:
        assert self._first is not None
        done = [reading for reading in self._rechecks if reading is not None]
        if not done:
            logger.info("%d試合目 VS画面ランクの読み直し(テンプレート照合): VS画面が終わっていたため読んでいません", self._match_no)
            return
        filled = []
        changed = []
        lost = []
        for index, first in enumerate(self._first):
            first_rank = first.slot_rank
            later = [reading[index].slot_rank for reading in done]
            if not _is_read(first_rank):
                values = {rank for rank in later if _is_read(rank)}
                if values:
                    filled.append(f"{SLOT_NAMES[index]}[{first_rank!r}→{'/'.join(repr(rank) for rank in sorted(values, key=repr))}]")
                continue
            different = {rank for rank in later if _is_read(rank) and rank != first_rank}
            if different:
                changed.append(f"{SLOT_NAMES[index]}[{first_rank!r}→{'/'.join(repr(rank) for rank in sorted(different, key=repr))}]")
            elif any(not _is_read(rank) for rank in later):
                lost.append(SLOT_NAMES[index])
        logger.info(
            "%d試合目 VS画面ランクの読み直し(テンプレート照合、%d回): 埋まった%d件%s 変わった%d件%s 読めなくなった%d件%s",
            self._match_no,
            len(done),
            len(filled),
            f"({' '.join(filled)})" if filled else "",
            len(changed),
            f"({' '.join(changed)})" if changed else "",
            len(lost),
            f"({' '.join(lost)})" if lost else "",
        )

    def _save_crops(self, differences: list[tuple[int, SlotRank, TemplateSlotReading]]) -> None:
        if self._mismatch_dir is None or not self._crops or self._detected_at is None:
            return
        self._mismatch_dir.mkdir(parents=True, exist_ok=True)
        stamp = self._detected_at.strftime("%Y%m%d_%H%M%S")
        for index, ocr_rank, reading in differences:
            crop = self._crops[index]
            if crop is None:
                continue
            name = f"{stamp}_{SLOT_NAMES[index]}_ocr-{label_for(SlotRank(*ocr_rank))}_tpl-{label_for(reading.slot_rank)}.png"
            # cv2.imwriteはWindowsで日本語を含むパスに書けないため、バイト列にしてから書く
            encoded, data = cv2.imencode(".png", crop)
            if encoded:
                data.tofile(str(self._mismatch_dir / name))
        files = sorted(self._mismatch_dir.glob("*.png"), key=lambda path: path.stat().st_mtime)
        for path in files[: max(0, len(files) - self._max_crops)]:
            path.unlink(missing_ok=True)
