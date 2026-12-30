"""アリーナの配信画面に出す、自分の勝敗と何試合目か(Issue #571)、8人の順位と勝利数(Issue #578)。

DBにもWebにも依存しない純粋な処理。勝利チーム(手で入れた値を優先した14ラウンド分)と、自分の
並び順から求める。**参加者の名前は扱わない**(配信に出さないため。順位と勝利数は名前なしで出す)。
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
class Standing:
    """順位の表の1行。誰の行かは、自分かどうかだけを持つ。"""

    rank: int
    wins: int
    is_own: bool


@dataclass(frozen=True)
class OwnRecord:
    current: Optional[int]  # いまのラウンド番号。14ラウンド終えたらNone
    cells: tuple[str, ...]  # 1ラウンド目から順のWIN/LOSE/CURRENT/UNKNOWN/NEXT
    standings: tuple[Standing, ...]  # 8人の順位と勝利数(上から)。まだ1試合も決まっていなければ空

    @property
    def wins(self) -> int:
        return self.cells.count(WIN)

    @property
    def losses(self) -> int:
        return self.cells.count(LOSE)

    @property
    def rank(self) -> Optional[int]:
        return next((standing.rank for standing in self.standings if standing.is_own), None)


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


def _standings(winners: Sequence[int], own_slot: Optional[int]) -> tuple[Standing, ...]:
    if not any(winners):
        return ()
    wins = core.count_wins(winners)
    rows = [Standing(rank, wins[slot], slot == own_slot) for slot, rank in enumerate(core.rank_by_wins(wins))]
    # 同じ順位の中では自分を上にする
    return tuple(sorted(rows, key=lambda row: (row.rank, not row.is_own)))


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
    # 自分の勝ち数と揃うよう、やり直しているラウンドの前の結果は数えない
    finished = winners if current is None else winners[: current - 1]
    return OwnRecord(current, tuple(cells), _standings(finished, own_slot))
