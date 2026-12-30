"""アリーナの配信画面に出す、自分の勝敗と何試合目か(Issue #571)。

DBにもWebにも依存しない純粋な処理。勝利チーム(手で入れた値を優先した14ラウンド分)と、自分の
並び順から求める。**他の参加者の名前・勝数・順位は扱わない**(配信に出さないため)。
"""

from dataclasses import dataclass
from typing import Optional, Sequence

from nss_tracker.arena import core

WIN = "win"
LOSE = "lose"
CURRENT = "current"  # いま遊んでいる、または次に遊ぶラウンド
UNKNOWN = "unknown"  # 終わったが勝敗が分からない(要確認のラウンド・自分が誰か分からない)
NEXT = "next"  # まだ遊んでいない


@dataclass(frozen=True)
class OwnRecord:
    current: Optional[int]  # いまのラウンド番号。14ラウンド終えたらNone
    cells: tuple[str, ...]  # 1ラウンド目から順のWIN/LOSE/CURRENT/UNKNOWN/NEXT

    @property
    def wins(self) -> int:
        return self.cells.count(WIN)

    @property
    def losses(self) -> int:
        return self.cells.count(LOSE)


def _current_round(
    winners: Sequence[int], manual_winners: Sequence[int], last_round: int, live_round: Optional[int]
) -> Optional[int]:
    if live_round is not None:
        # 途中で切り上げた試合は次のVS画面まで進行中のまま。手で確定したら次のラウンドへ進める
        current = live_round + 1 if manual_winners[live_round - 1] else live_round
    else:
        filled = max((index + 1 for index, winner in enumerate(winners) if winner), default=0)
        current = max(last_round, filled) + 1
    return current if current <= core.TOTAL_ROUNDS else None


def own_record(
    winners: Sequence[int],
    manual_winners: Sequence[int],
    last_round: int,
    live_round: Optional[int],
    own_slot: Optional[int],
) -> OwnRecord:
    """winners・manual_winnersは14ラウンド分の勝利チーム(0=空欄)、last_roundは試合の記録がある最後の
    ラウンド、live_roundは進行中の試合のラウンド、own_slotは自分の並び順(0始まり、分からなければNone)。
    """
    current = _current_round(winners, manual_winners, last_round, live_round)
    cells = []
    for round_no, winner in enumerate(winners, 1):
        if round_no == current:
            cells.append(CURRENT)
        elif current is not None and round_no > current:
            cells.append(NEXT)
        elif not winner or own_slot is None:
            cells.append(UNKNOWN)
        else:
            cells.append(WIN if core.team_of(round_no, own_slot) == winner else LOSE)
    return OwnRecord(current, tuple(cells))
