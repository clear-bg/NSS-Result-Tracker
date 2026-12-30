"""部屋の試合の記録から、アリーナのラウンドごとの勝利チームを決める(Issue #570)。

DBにもWebにも依存しない純粋な処理。値は保存せず、読むたびに求める(試合の勝敗・出場者・
メンバーを後から直したときも、手で入れていない所はすべて直る)。

**何ラウンド目か**: VS画面で読めた人のチーム分けと、「1ラウンド目から必ず順番に遊ぶ」(ユーザー
確認済み)ことの両方に一番よく合うように、部屋の試合全体をまとめて当てはめる(`_locate`)。
14ラウンドのチーム分けはすべて違うため、8人とも読めればラウンドは1つに決まる。読めない人が
いるときは順番で決まる。前から1試合ずつ決めると、1試合の読み間違いで後ろが全部ずれるため、
まとめて当てはめる。

- 同じラウンドをやり直した場合は続けて同じラウンドになり、後の試合の結果を使う
- 記録されなかった試合(スコアを読めないまま切り上げた等)の分はラウンドが飛ぶ
- 同じくらい合うラウンドが2つ以上ある試合・読んだ人がチーム分けと食い違う試合は、推測で
  埋めずに知らせる

**勝利チーム**: スロット0(部屋主)のいる側が必ず青。結果画面まで進んだ試合はその勝敗、途中で
切り上げた試合(Issue #493の中断)は最後に読んだスコアでリードしていた側。同点は空欄にする
(アリーナに引き分けは無い)。
"""

from dataclasses import dataclass
from typing import Optional, Sequence

from nss_tracker.arena import core

# 当てはめの重み。読んだ人1人の食い違い > 1ラウンド飛ばす・同じラウンドをやり直す
_CONFLICT_COST = 3
_SKIP_COST = 2
_REDO_COST = 2
_IMPOSSIBLE = 10**9

STATE_RESULT = "result"  # 結果画面の勝敗から
STATE_SCORE = "score"  # 途中で切り上げた試合のスコアから
STATE_CHECK = "check"  # 埋められなかった


@dataclass(frozen=True)
class RoomMatch:
    """部屋の試合1件。スロットは、割り当てが決まっている出場者の並び順(0始まり)。"""

    label: str  # 知らせるときに試合を指す言葉(例: 21:34の試合)
    mine: frozenset[int]
    opponent: frozenset[int]
    winner_side: Optional[str]  # mine/opponent。同点・分からないときはNone
    interrupted: bool = False
    score: Optional[tuple[int, int]] = None  # (自チーム, 相手チーム)


@dataclass(frozen=True)
class RoundFill:
    winner: int = 0  # BLUE/ORANGE。0なら空欄
    state: Optional[str] = None  # STATE_*。まだ遊んでいないラウンドはNone
    note: str = ""


@dataclass(frozen=True)
class AutoFill:
    rounds: tuple[RoundFill, ...]
    notices: tuple[str, ...]  # どのラウンドか決められなかった試合
    last_round: int  # 試合の記録がある最後のラウンド(無ければ0)

    @property
    def winners(self) -> tuple[int, ...]:
        return tuple(fill.winner for fill in self.rounds)


@dataclass(frozen=True)
class LiveFill:
    """進行中の試合の、いまの見込み。"""

    round_no: int
    winner: int  # いまリードしているチーム。同点・分からないときは0
    blue_score: Optional[int]
    orange_score: Optional[int]


def _conflicts(match: RoomMatch, round_no: int, mine_is_blue: bool) -> int:
    """自チームが青(またはオレンジ)だとしたとき、チーム分けの表と食い違う人の数。"""
    blue = set(core.BLUE_SLOTS[round_no])
    mine, opponent = (match.mine, match.opponent) if mine_is_blue else (match.opponent, match.mine)
    return len(mine - blue) + len(opponent & blue)


def _mine_is_blue(match: RoomMatch, round_no: int) -> Optional[bool]:
    """そのラウンドだとしたとき自チームが青か。読めた人が足りず決まらなければNone。"""
    blue, orange = _conflicts(match, round_no, True), _conflicts(match, round_no, False)
    return None if blue == orange else blue < orange


def _step_cost(previous: int, round_no: int) -> int:
    if round_no < previous:
        return _IMPOSSIBLE
    if round_no == previous:
        return _REDO_COST
    return (round_no - previous - 1) * _SKIP_COST


def _locate(matches: Sequence[RoomMatch]) -> list[Optional[int]]:
    """試合ごとのラウンド番号。同じくらい合うラウンドが2つ以上あればNone。"""
    if not matches:
        return []
    rounds = range(1, core.TOTAL_ROUNDS + 1)
    own = [
        {r: _CONFLICT_COST * min(_conflicts(match, r, True), _conflicts(match, r, False)) for r in rounds}
        for match in matches
    ]
    # forward[i][r]: 最初からi番目の試合までをラウンドrで終える最小の合計。backward[i][r]: その後ろの分
    forward = [{r: _step_cost(0, r) + own[0][r] for r in rounds}]
    for cost in own[1:]:
        last = forward[-1]
        forward.append({r: min(last[p] + _step_cost(p, r) for p in rounds) + cost[r] for r in rounds})
    backward = [{r: 0 for r in rounds}]
    for cost in reversed(own[1:]):
        following = backward[0]
        backward.insert(0, {r: min(_step_cost(r, n) + cost[n] + following[n] for n in rounds) for r in rounds})
    located: list[Optional[int]] = []
    for ahead, behind in zip(forward, backward):
        totals = {r: ahead[r] + behind[r] for r in rounds}
        best = min(totals.values())
        candidates = [r for r in rounds if totals[r] == best]
        located.append(candidates[0] if len(candidates) == 1 else None)
    return located


def _blue_first(score: tuple[int, int], mine_is_blue: bool) -> tuple[int, int]:
    return score if mine_is_blue else (score[1], score[0])


def _winner(side: Optional[str], mine_is_blue: bool) -> int:
    if side is None:
        return 0
    return core.BLUE if (side == "mine") == mine_is_blue else core.ORANGE


def _fill(match: RoomMatch, round_no: int) -> RoundFill:
    mine_is_blue = _mine_is_blue(match, round_no)
    if min(_conflicts(match, round_no, True), _conflicts(match, round_no, False)) > 0:
        return RoundFill(
            state=STATE_CHECK, note="出場者がチーム分けの表と合いません(部屋のページで出場者を直すと埋まります)"
        )
    if mine_is_blue is None:
        return RoundFill(state=STATE_CHECK, note="名前を読めず、どちらが青チームか分かりません")
    winner = _winner(match.winner_side, mine_is_blue)
    score = "{}-{}".format(*_blue_first(match.score, mine_is_blue)) if match.score is not None else None
    if not winner:
        return RoundFill(state=STATE_CHECK, note=f"同点{f'({score})' if score else ''}のため、勝利チームを決められません")
    if match.interrupted:
        return RoundFill(winner, STATE_SCORE, f"途中で切り上げた試合のスコア(青{score}オレンジ)から判断しました")
    return RoundFill(winner, STATE_RESULT)


def fill_rounds(matches: Sequence[RoomMatch]) -> AutoFill:
    """部屋の試合(記録順)から、14ラウンドの勝利チームを決める。"""
    rounds = [RoundFill()] * core.TOTAL_ROUNDS
    notices = []
    located = _locate(matches)
    for match, round_no in zip(matches, located):
        if round_no is None:
            notices.append(f"{match.label}: 何ラウンド目か決められませんでした")
        else:
            rounds[round_no - 1] = _fill(match, round_no)  # やり直した場合は後の試合で置き換わる
    last_round = max((round_no for round_no in located if round_no is not None), default=0)
    for index in range(last_round):
        if rounds[index].state is None:
            rounds[index] = RoundFill(state=STATE_CHECK, note="試合の記録がありません")
    return AutoFill(tuple(rounds), tuple(notices), last_round)


def fill_live(matches: Sequence[RoomMatch], live: RoomMatch) -> Optional[LiveFill]:
    """進行中の試合が何ラウンド目で、いまどちらがリードしているか。決められなければNone。"""
    round_no = _locate([*matches, live])[-1]
    if round_no is None:
        return None
    mine_is_blue = _mine_is_blue(live, round_no)
    if mine_is_blue is None or min(_conflicts(live, round_no, True), _conflicts(live, round_no, False)) > 0:
        return LiveFill(round_no, 0, None, None)
    blue, orange = _blue_first(live.score, mine_is_blue) if live.score is not None else (None, None)
    return LiveFill(round_no, _winner(live.winner_side, mine_is_blue), blue, orange)
