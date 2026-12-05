"""大会の部屋の出場メンバーと交代(Issue #536、DB/Webに依存しない純粋な処理)。

大会の部屋で、チーム(自チーム/相手チーム)ごとに誰が出ているかを「最初の出場メンバー」と
「交代」(抜ける人→入る人)の記録で持つ。交代はいつから効くか(`effective_at`)を時刻で持ち、
試合のVS画面を確定した時刻(無ければ結果を保存した時刻)がそれ以降の試合から効く。

- 配信中に交代を記録したときは押した時刻にする。試合中に押した場合、その試合のVS画面は
  既に過ぎているため、次の試合からの交代になる
- 後から「N試合目から」と直したときは、N試合目の時刻にする
- 最初の出場メンバーは`effective_at`がNone、抜ける人がNoneの記録として持つ

記録を時刻順に当てはめ直し(replay)、抜ける人がその時点で出ていない・入る人が既に出ている
といった食い違いがあれば誤り(LineupInputError)とする。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

SIDES = ("mine", "opponent")
SIDE_LABELS = {"mine": "自チーム", "opponent": "相手"}
MAX_PER_SIDE = 4


class LineupInputError(ValueError):
    """出場メンバー・交代の入力の誤り。"""


@dataclass(frozen=True)
class LineupEvent:
    """最初の出場メンバー(effective_at・out_player_idがNone)または交代1組。"""

    id: int
    side: str
    effective_at: Optional[datetime]
    out_player_id: Optional[int]
    in_player_id: int

    @property
    def is_initial(self) -> bool:
        return self.effective_at is None


def _sort_key(event: LineupEvent) -> tuple:
    # 最初の出場メンバーが先、交代は時刻順(同じ時刻なら記録した順)
    if event.effective_at is None:
        return (0, datetime.min, event.id)
    return (1, event.effective_at.replace(tzinfo=None), event.id)


def _name(names: dict[int, str], player_id: Optional[int]) -> str:
    if player_id is None:
        return "（なし）"
    return names.get(player_id, f"players.id={player_id}")


def replay(
    events: list[LineupEvent], until: Optional[datetime] = None, names: Optional[dict[int, str]] = None
) -> Optional[dict[str, list[int]]]:
    """記録を順に当てはめ、until時点(省略すると最後)の出場メンバーを返す。

    最初の出場メンバーが無ければNone。食い違いがあればLineupInputError。
    """
    names = names or {}
    ordered = sorted(events, key=_sort_key)
    if not any(event.is_initial for event in ordered):
        if ordered:
            raise LineupInputError("最初の出場メンバーを決めてから交代を記録してください。")
        return None
    lineup: dict[str, list[int]] = {side: [] for side in SIDES}
    for event in ordered:
        if event.is_initial:
            lineup[event.side].append(event.in_player_id)
            continue
        if until is not None and event.effective_at.replace(tzinfo=None) > until.replace(tzinfo=None):
            continue
        current = lineup[event.side]
        if event.out_player_id not in current:
            raise LineupInputError(
                f"{SIDE_LABELS[event.side]}の「{_name(names, event.out_player_id)}」はその時点で出ていないため、"
                "抜ける人にできません。"
            )
        if any(event.in_player_id in players for players in lineup.values()):
            raise LineupInputError(f"「{_name(names, event.in_player_id)}」はその時点で既に出ています。")
        current[current.index(event.out_player_id)] = event.in_player_id
    for side in SIDES:
        if len(lineup[side]) > MAX_PER_SIDE:
            raise LineupInputError(f"{SIDE_LABELS[side]}の出場メンバーは{MAX_PER_SIDE}人までです。")
        if len(set(lineup[side])) != len(lineup[side]):
            raise LineupInputError(f"{SIDE_LABELS[side]}の出場メンバーに同じ人がいます。")
    if set(lineup["mine"]) & set(lineup["opponent"]):
        raise LineupInputError("同じ人を自チームと相手の両方には入れられません。")
    return lineup


def validate(events: list[LineupEvent], names: Optional[dict[int, str]] = None) -> None:
    """記録全体に食い違いが無いか確かめる(誤りがあればLineupInputError)。"""
    replay(events, None, names)


def lineup_at(events: list[LineupEvent], at: datetime) -> Optional[dict[str, list[int]]]:
    """at時点(その時刻の試合)の出場メンバー。最初の出場メンバーが無ければNone。

    保存済みの記録は検証済みの前提だが、食い違いがあってもページを出せるよう、その場合はNone。
    """
    try:
        return replay(events, at)
    except LineupInputError:
        return None


def diff_as_swaps(before: list[int], after: list[int]) -> list[tuple[int, int]]:
    """出場メンバーの違いを(抜ける人, 入る人)の組にする(部屋をつなげたとき用)。

    抜ける人・入る人の数が違う場合、組にできなかった分は捨てる。
    """
    outs = [player for player in before if player not in after]
    ins = [player for player in after if player not in before]
    return list(zip(outs, ins))
