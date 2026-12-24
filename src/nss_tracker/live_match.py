"""進行中の試合の内容を、検知ループからWebサーバーへ伝えるインメモリ状態(Issue #522)。

試合・ゴールは試合結果が確定してからDBに保存されるため、試合中の表示(大会のHP等)はDBだけでは
作れない。そこでmain.pyが、専用部屋の試合のVS画面確定・出場者の割り当て・ゴール・スコアを
分かった時点でここへ書き込み、大会のページ・OBSウィジェットが読む。

**試合中に手で直した内容**(得点者の間違い・検知できなかったゴール・誤検知のゴール)もここに
持ち、試合を保存するときにmain.pyがDBのゴールへ反映する(`main._apply_live_corrections`)。
自動で読んだ内容が後から届いても(スコアの読み取り等)、手で直したゴールは上書きしない。

保存の途中でWeb側が読むと「DBに保存済みの試合」と「進行中の試合」に同じ試合が二重に出るため、
保存する側(main.py)と読む側はどちらも`lock`を取る(RLockなので、取ったまま下の関数を呼べる)。

`match_activity.py`等と同じ「DBを経由しない一過性のインメモリ状態」パターン。アプリが落ちた
場合は、その試合自体が記録されないためここの内容も失われてよい。
"""

import threading
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from nss_tracker.database.goal_sides import GoalChoice

lock = threading.RLock()


@dataclass
class LiveGoal:
    """進行中の試合のゴール1件。seqは検知したゴールの通し番号(手で足したゴールは負の番号)。"""

    seq: int
    detected_at: datetime
    scorer_name: Optional[str] = None
    is_own_goal: bool = False
    scorer_player_id: Optional[int] = None
    scoring_side: Optional[str] = None
    points: Optional[int] = None
    # 手で直した内容。Noneなら直していない
    choice: Optional[GoalChoice] = None
    deleted: bool = False

    @property
    def is_added(self) -> bool:
        return self.seq < 0


@dataclass
class LiveMatch:
    match_no: int
    room_id: int
    started_at: datetime
    # (陣営, スロット)→割り当てたプレイヤー(未確定ならNone)。名前を読み終わるまでは空
    participants: dict[tuple[str, int], Optional[int]] = field(default_factory=dict)
    goals: list[LiveGoal] = field(default_factory=list)
    score: Optional[tuple[int, int]] = None


_current: Optional[LiveMatch] = None
_added_seq = 0


def get() -> Optional[LiveMatch]:
    """進行中の試合の写し(無ければNone)。"""
    with lock:
        return deepcopy(_current)


def publish(match: LiveMatch) -> None:
    """main.pyが読み取った内容で置き換える。同じ試合なら、手で直した内容は引き継ぐ。"""
    global _current
    with lock:
        if _current is not None and _current.match_no == match.match_no:
            edited = {goal.seq: goal for goal in _current.goals}
            for goal in match.goals:
                old = edited.get(goal.seq)
                if old is not None:
                    goal.choice, goal.deleted = old.choice, old.deleted
            match.goals.extend(goal for goal in _current.goals if goal.is_added)
            match.goals.sort(key=lambda goal: goal.detected_at)
        _current = match


def clear() -> None:
    global _current
    with lock:
        _current = None


def _find(match_no: int, seq: int) -> LiveGoal:
    if _current is not None and _current.match_no == match_no:
        for goal in _current.goals:
            if goal.seq == seq and not goal.deleted:
                return goal
    raise LookupError("進行中の試合のゴールが見つかりません(試合が記録された後の可能性があります)")


def edit_goal(match_no: int, seq: int, choice: GoalChoice) -> None:
    """進行中の試合のゴールを直す。もう進行中でなければLookupError。"""
    with lock:
        _find(match_no, seq).choice = choice


def delete_goal(match_no: int, seq: int) -> None:
    with lock:
        goal = _find(match_no, seq)
        if goal.is_added:
            _current.goals.remove(goal)
        else:
            goal.deleted = True


def add_goal(match_no: int, choice: GoalChoice, now: datetime) -> None:
    """検知できなかったゴールを進行中の試合の最後に足す。"""
    global _added_seq
    with lock:
        if _current is None or _current.match_no != match_no:
            raise LookupError("その試合はもう進行中ではありません")
        _added_seq -= 1
        _current.goals.append(LiveGoal(seq=_added_seq, detected_at=now, choice=choice))
