"""大会「残響」の練習の部屋の集計(Issue #582)。

練習は5試合で区切らず、時間内にできるだけ多く試合をする。そのため配信画面には対戦のHPではなく、
部屋を通した試合数・勝敗・ダメージの累計を出す(rules.goal_damages。対戦の決着後のゴールも数える)。

- 人ごとの内訳は名前で出す。練習の配信はチームの中でしか共有しないため(ユーザーとの相談で決定)。
  本番の部屋では使わないこと
- 「HPの計算に入れない」試合は、始まってすぐやり直した試合等なので数えない

「練習を終わる」を押したかどうかはインメモリで持つ。押した時点の最後の試合を覚え、進行中の試合が
あるか、最後の試合が変わっていれば、終わっていないものとして扱う(次の試合を始めたら自動で戻る)。
"""

from typing import Optional

from nss_tracker.tournaments.zankyo_01 import rules, store
from nss_tracker.tournaments.zankyo_01.rules import SIDES, other_side

KIND = "practice"
MAX_PLAYER_ROWS = 5  # 配信画面に出せる人数(1チーム)。超えたら、少ない人を「ほか」にまとめる

_ended: Optional[tuple[int, str]] = None  # (部屋, 押した時点の最後の試合)


def _matches(data: store.RoomData) -> list[store.MatchView]:
    return [view for view in data.matches if view.key != "upcoming" and view.settings.counted]


def is_ended(data: store.RoomData) -> bool:
    global _ended
    if _ended is None or _ended[0] != data.room_id:
        return False
    if data.live or not data.matches or data.matches[-1].key != _ended[1]:
        _ended = None
        return False
    return True


def set_ended(data: store.RoomData, ended: bool) -> None:
    """練習を終える・練習に戻る。終えられなければValueError(メッセージはそのまま画面に出す)。"""
    global _ended
    if not ended:
        _ended = None
        return
    if data.kind != KIND:
        raise ValueError("練習の部屋ではありません。")
    if data.live:
        raise ValueError("試合中は練習を終えられません。試合が終わってから押してください。")
    if not _matches(data):
        raise ValueError("まだ試合がありません。")
    _ended = (data.room_id, data.matches[-1].key)


def match_score(view: store.MatchView) -> Optional[list[int]]:
    """試合のスコア。読めていなければ、記録したゴールから数える(どちらの得点か分からなければNone)。"""
    if view.score is not None:
        return list(view.score)
    if any(goal.input.side is None for goal in view.goals):
        return None
    return [sum(goal.input.points or 1 for goal in view.goals if goal.input.side == side) for side in SIDES]


def _player_rows(data: store.RoomData, views: list[store.MatchView], side: str, damages: dict[int, int]) -> list[dict]:
    """その側の人ごとの、与えたダメージ。まだ得点していない人も0で出す。"""
    entry = data.entry_players[side]
    # 相手を指定していない部屋では全エントリーが候補になるため、試合に出た人だけにする
    ids = dict.fromkeys(entry if len(entry) <= MAX_PLAYER_ROWS else [])
    for view in views:
        ids.update(dict.fromkeys(view.members[side]))
    ids.update(dict.fromkeys(damages))
    rows = [{"name": data.players[p].name, "damage": damages.get(p, 0)} for p in ids if p in data.players]
    if len(rows) > MAX_PLAYER_ROWS:
        ranked = sorted(rows, key=lambda row: -row["damage"])
        kept = ranked[: MAX_PLAYER_ROWS - 1]
        rest = sum(row["damage"] for row in ranked[MAX_PLAYER_ROWS - 1 :])
        rows = [row for row in rows if any(row is k for k in kept)] + [{"name": "ほか", "damage": rest}]
    return rows


def summary(data: store.RoomData) -> dict:
    """配信画面に出す、練習の部屋の集計。damageの側は、ダメージを与えた側。"""
    views = _matches(data)
    by_player: dict[str, dict[int, int]] = {side: {} for side in SIDES}
    own_goals = {side: 0 for side in SIDES}  # 相手のオウンゴールで与えた分
    matches = []
    for number, view in enumerate(views, start=1):
        dealt = {side: 0 for side in SIDES}
        for goal, (target, damage) in zip(view.goals, rules.goal_damages(view.input)):
            if target is None:
                continue
            side = other_side(target)
            dealt[side] += damage
            if goal.input.own_goal:
                own_goals[side] += damage
            elif goal.choice is not None and goal.choice.player_id is not None:
                players = by_player[side]
                players[goal.choice.player_id] = players.get(goal.choice.player_id, 0) + damage
        matches.append(
            {
                "number": number,
                "live": view.live,
                "result": view.result,
                "score": match_score(view),
                "damage": [dealt[side] for side in SIDES],
            }
        )
    results = [match["result"] for match in matches]
    return {
        "ended": is_ended(data),
        # 試合の合間は、次の試合の番号
        "current": len(matches) if matches and matches[-1]["live"] else len(matches) + 1,
        "matches": matches,
        "record": {result: results.count(result) for result in ("win", "lose", "draw")},
        "damage": {
            side: {
                "total": sum(match["damage"][index] for match in matches),
                "players": _player_rows(data, views, side, by_player[side]),
                "own_goal": own_goals[side],
            }
            for index, side in enumerate(SIDES)
        },
    }
