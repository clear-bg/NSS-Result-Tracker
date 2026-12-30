"""大会「残響」の独自テーブルの読み書きと、部屋の試合からHPの計算に渡す値を集める処理(Issue #522)。

テーブル `tournament_zankyo_01_matches`: 画面から読み取れず手で入力する内容を、試合ごとに持つ。
- item_mine/item_opponent: 使ったアイテム
- leg_mine/leg_opponent: レッグバンドの人数(NULLなら出場者から自動で数える)
- incident: 部屋が落ちた・全員落ちて敗退(rules.INCIDENTS)
- counted: 0ならHPの計算に入れない(始まってすぐやり直した試合等)
- starts_new_bout: 1ならこの試合から新しい対戦(HPを100に戻す)

試合はDBに保存されるまでIDが無いため、進行中の試合(検知前なら次の試合)の入力は
`private_room_id`+`slot='current'`、進行中にその次の試合の分を入れておく場合は`slot='next'`の行に
持つ。試合が保存されたらcurrentの行にmatch_idを入れ、nextをcurrentに繰り上げる(on_match_saved)。

出場者・出場スタイル・最高ランクは既存のもの(試合ごとの出場者(#529)・出場メンバー(#536)・
エントリー(#518)・プレイヤーDB(#517))から読むため、それらを直せばHPも計算し直される。

このモジュールはdb.pyをimportしない(db.connect()から呼ばれるため)。
"""

import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from nss_tracker import live_match, private_room
from nss_tracker import lineups as lineup_rules
from nss_tracker.database import lineups as lineup_db
from nss_tracker.database import participants as participant_db
from nss_tracker.database.goal_sides import GoalChoice, other_side
from nss_tracker.database.participants import OWN_GOAL_SCORER_NAME
from nss_tracker.players import PeakRank, peak_rank_from_columns
from nss_tracker.timeutil import now_jst
from nss_tracker.tournaments import core
from nss_tracker.tournaments.zankyo_01 import rules
from nss_tracker.tournaments.zankyo_01.rules import SIDES, GoalInput, MatchInput

logger = logging.getLogger("nss_tracker.tournaments.zankyo_01")

CODE = "zankyo_01"
TABLE = "tournament_zankyo_01_matches"
PLAYERS_PER_SIDE = 4

SLOT_CURRENT = "current"
SLOT_NEXT = "next"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER UNIQUE REFERENCES matches(id),     -- 保存済みの試合。まだならNULL
    private_room_id INTEGER REFERENCES private_rooms(id),  -- まだ保存されていない試合の部屋
    slot TEXT CHECK (slot IN ('current', 'next')),
    item_mine TEXT CHECK (item_mine IN ('attack', 'heal')),
    item_opponent TEXT CHECK (item_opponent IN ('attack', 'heal')),
    leg_mine INTEGER CHECK (leg_mine BETWEEN 0 AND 4),
    leg_opponent INTEGER CHECK (leg_opponent BETWEEN 0 AND 4),
    incident TEXT CHECK (incident IN ('drop_host_mine', 'drop_host_opponent', 'forfeit_mine', 'forfeit_opponent')),
    counted INTEGER NOT NULL DEFAULT 1 CHECK (counted IN (0, 1)),
    starts_new_bout INTEGER NOT NULL DEFAULT 0 CHECK (starts_new_bout IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((match_id IS NULL) = (slot IS NOT NULL)),
    CHECK ((slot IS NULL) = (private_room_id IS NULL)),
    UNIQUE (private_room_id, slot)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


@dataclass(frozen=True)
class MatchSettings:
    """試合ごとに手で入力する内容。"""

    items: dict[str, Optional[str]] = field(default_factory=lambda: {side: None for side in SIDES})
    legs: dict[str, Optional[int]] = field(default_factory=lambda: {side: None for side in SIDES})
    incident: Optional[str] = None
    counted: bool = True
    starts_new_bout: bool = False


@dataclass(frozen=True)
class SettingsTarget:
    """入力の対象。保存済みの試合(match_id)か、部屋のまだ保存されていない試合(slot)。"""

    match_id: Optional[int] = None
    room_id: Optional[int] = None
    slot: Optional[str] = None


def _where(target: SettingsTarget) -> tuple[str, tuple]:
    if target.match_id is not None:
        return "match_id = ?", (target.match_id,)
    return "private_room_id = ? AND slot = ?", (target.room_id, target.slot)


def fetch_settings(conn: sqlite3.Connection, target: SettingsTarget) -> MatchSettings:
    where, params = _where(target)
    row = conn.execute(
        "SELECT item_mine, item_opponent, leg_mine, leg_opponent, incident, counted, starts_new_bout "
        f"FROM {TABLE} WHERE {where}",
        params,
    ).fetchone()
    if row is None:
        return MatchSettings()
    return MatchSettings(
        items={"mine": row[0], "opponent": row[1]},
        legs={"mine": row[2], "opponent": row[3]},
        incident=row[4],
        counted=bool(row[5]),
        starts_new_bout=bool(row[6]),
    )


def save_settings(conn: sqlite3.Connection, target: SettingsTarget, settings: MatchSettings) -> None:
    """試合の入力を置き換える(コミットまで行う)。"""
    where, params = _where(target)
    now = now_jst().isoformat()
    values = (
        settings.items["mine"],
        settings.items["opponent"],
        settings.legs["mine"],
        settings.legs["opponent"],
        settings.incident,
        int(settings.counted),
        int(settings.starts_new_bout),
    )
    with conn:
        updated = conn.execute(
            f"UPDATE {TABLE} SET item_mine = ?, item_opponent = ?, leg_mine = ?, leg_opponent = ?, incident = ?, "
            f"counted = ?, starts_new_bout = ?, updated_at = ? WHERE {where}",
            (*values, now, *params),
        ).rowcount
        if not updated:
            conn.execute(
                f"INSERT INTO {TABLE} (item_mine, item_opponent, leg_mine, leg_opponent, incident, counted, "
                "starts_new_bout, match_id, private_room_id, slot, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, target.match_id, target.room_id, target.slot, now, now),
            )
    logger.info("残響: 試合の入力を保存しました: %s %s", target, settings)


def on_match_saved(conn: sqlite3.Connection, match_id: int) -> None:
    """試合が保存されたら、進行中の試合の入力をその試合のものにする(main.pyから呼ばれる)。"""
    row = conn.execute(
        "SELECT m.private_room_id FROM matches m JOIN private_rooms r ON r.id = m.private_room_id "
        "JOIN tournaments t ON t.id = r.tournament_id WHERE m.id = ? AND t.code = ?",
        (match_id, CODE),
    ).fetchone()
    if row is None:
        return
    with conn:
        conn.execute(
            f"UPDATE {TABLE} SET match_id = ?, private_room_id = NULL, slot = NULL "
            "WHERE private_room_id = ? AND slot = 'current'",
            (match_id, row[0]),
        )
        conn.execute(
            f"UPDATE {TABLE} SET slot = 'current' WHERE private_room_id = ? AND slot = 'next'", (row[0],)
        )


# ---------------------------------------------------------------------------
# 部屋の試合を集める
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlayerInfo:
    name: str
    rank: Optional[PeakRank]  # 出場スタイル側の最高ランク
    is_leg: bool


@dataclass
class GoalView:
    ref: str  # 画面から直すときの指定。保存済みは'g<goals.id>'、進行中は'l<通し番号>'
    time: str
    choice: Optional[GoalChoice]  # 今の「誰の得点か」。決まっていなければNone
    read_name: Optional[str]  # 読んだ得点者名(プレイヤーに結び付いていないときに出す)
    input: GoalInput
    warning: Optional[str] = None


@dataclass
class MatchView:
    key: str
    target: SettingsTarget
    live: bool
    match_no: Optional[int]  # 進行中の試合の番号(live_match)
    time: str
    score: Optional[tuple[int, int]]
    result: Optional[str]  # 自チームから見た勝敗(win/lose/draw)。進行中ならNone
    settings: MatchSettings
    members: dict[str, list[int]]
    auto_legs: dict[str, int]
    legs_known: dict[str, bool]  # 4人とも誰か分かっているか
    goals: list[GoalView]
    input: MatchInput


@dataclass
class RoomData:
    room_id: int
    tournament_id: int
    kind: str
    title: Optional[str]
    players: dict[int, PlayerInfo]
    side_players: dict[str, list[int]]  # 得点者の選択肢(陣営ごとの候補)
    entry_players: dict[str, list[int]]  # 対戦の組み合わせのエントリーのメンバー
    side_names: dict[str, Optional[str]]  # エントリーの名前(無ければNone)
    matches: list[MatchView]
    live: bool
    current: MatchSettings  # 進行中(検知前なら次)の試合の入力
    next: MatchSettings  # 進行中のときに、その次の試合の分として入れておいた入力


def find_room(conn: sqlite3.Connection, room_id: int) -> Optional[sqlite3.Row]:
    """この大会の部屋ならその行を返す。"""
    return conn.execute(
        "SELECT r.* FROM private_rooms r JOIN tournaments t ON t.id = r.tournament_id WHERE r.id = ? AND t.code = ?",
        (room_id, CODE),
    ).fetchone()


def selected_room_id(conn: sqlite3.Connection) -> Optional[int]:
    """/adminで選んでいるこの大会の部屋(選んでいない・まだ部屋が無ければNone)。"""
    selection = private_room.get_tournament_selection()
    if selection is None or selection.room_id is None:
        return None
    return selection.room_id if find_room(conn, selection.room_id) is not None else None


def latest_room_id(conn: sqlite3.Connection) -> Optional[int]:
    row = conn.execute(
        "SELECT MAX(r.id) FROM private_rooms r JOIN tournaments t ON t.id = r.tournament_id WHERE t.code = ?", (CODE,)
    ).fetchone()
    return row[0]


def _fetch_players(conn: sqlite3.Connection, tournament_id: int) -> dict[int, PlayerInfo]:
    """プレイヤーごとの、この大会での出場スタイルとその最高ランク。"""
    players = {}
    for row in conn.execute(
        "SELECT p.id, p.name, p.both_rank_tier, p.both_rank_value, p.leg_rank_tier, p.leg_rank_value, m.play_style "
        "FROM players p LEFT JOIN tournament_entry_members m ON m.player_id = p.id AND m.tournament_id = ?",
        (tournament_id,),
    ):
        both, leg = peak_rank_from_columns(row[2], row[3]), peak_rank_from_columns(row[4], row[5])
        style = row[6] or core.PLAY_STYLE_AUTO
        players[row[0]] = PlayerInfo(
            name=row[1],
            rank=core.displayed_rank(both, leg, style),
            is_leg=core.resolve_play_style(both, leg, style) == core.PLAY_STYLE_LEG,
        )
    return players


def _members(
    assigned: dict[str, list[int]], lineup: Optional[dict[str, list[int]]], entries: dict[str, list[int]]
) -> dict[str, list[int]]:
    """陣営ごとの、試合に出た人。

    VS画面から4人とも分かっていればその人たち、足りなければ記録した出場メンバー、それも無ければ
    エントリーがちょうど4人ならその4人。どれも当てはまらなければ分かった人だけ。
    """
    members = {}
    for side in SIDES:
        if len(assigned[side]) >= PLAYERS_PER_SIDE:
            members[side] = assigned[side]
        elif lineup is not None and len(lineup.get(side) or []) == PLAYERS_PER_SIDE:
            members[side] = list(lineup[side])
        elif len(entries[side]) == PLAYERS_PER_SIDE:
            members[side] = entries[side]
        else:
            members[side] = assigned[side]
    return members


def _side_of(player_id: int, members: dict[str, list[int]], side_players: dict[str, list[int]]) -> Optional[str]:
    """プレイヤーがどちらの側か。試合に出た人→陣営の候補の順に見る。両方にいる・どちらにもいなければNone。"""
    for pool in (members, side_players):
        sides = [side for side in SIDES if player_id in pool.get(side, [])]
        if len(sides) == 1:
            return sides[0]
    return None


def _goal_view(
    ref: str,
    time: str,
    *,
    own_goal: bool,
    player_id: Optional[int],
    read_name: Optional[str],
    scoring_side: Optional[str],
    side_is_manual: bool,
    scorer_is_manual: bool,
    points: Optional[int],
    players: dict[int, PlayerInfo],
    members: dict[str, list[int]],
    side_players: dict[str, list[int]],
) -> GoalView:
    """ゴール1件の「誰の・どちらの得点か」を決める。

    どちらの得点かは、手で選んだもの→手で直した得点者の側→中央スコアの動き→得点者の側の順に
    優先する。中央スコアの動きと得点者の側が食い違う場合は知らせる(どちらかの読み間違い)。
    """
    player_side = _side_of(player_id, members, side_players) if player_id is not None else None
    warning = None
    if side_is_manual:
        side = scoring_side
    elif scorer_is_manual and player_side is not None:
        side = player_side
    else:
        side = scoring_side or player_side
        if scoring_side is not None and player_side is not None and scoring_side != player_side:
            warning = "スコアの動きと得点者のチームが合いません"
    if own_goal:
        choice = GoalChoice("own", other_side(side)) if side is not None else None
        rank = None
    elif player_id is not None and side is not None:
        choice = GoalChoice("player", side, player_id)
        rank = players[player_id].rank if player_id in players else None
    else:
        choice = GoalChoice("unknown", side) if side is not None else None
        rank = players[player_id].rank if player_id in players else None
    return GoalView(
        ref=ref,
        time=time,
        choice=choice,
        read_name=None if own_goal or player_id is not None else read_name,
        input=GoalInput(key=ref, side=side, own_goal=own_goal, rank=rank, points=points),
        warning=warning,
    )


def _build_match_view(
    *,
    key: str,
    target: SettingsTarget,
    settings: MatchSettings,
    members: dict[str, list[int]],
    players: dict[int, PlayerInfo],
    goals: list[GoalView],
    live: bool,
    match_no: Optional[int],
    time: str,
    score: Optional[tuple[int, int]],
    result: Optional[str] = None,
) -> MatchView:
    auto_legs = {side: sum(1 for p in members[side] if p in players and players[p].is_leg) for side in SIDES}
    legs = {side: settings.legs[side] if settings.legs[side] is not None else auto_legs[side] for side in SIDES}
    return MatchView(
        key=key,
        target=target,
        live=live,
        match_no=match_no,
        time=time,
        score=score,
        result=result,
        settings=settings,
        members=members,
        auto_legs=auto_legs,
        legs_known={side: len(members[side]) >= PLAYERS_PER_SIDE for side in SIDES},
        goals=goals,
        input=MatchInput(
            key=key,
            goals=tuple(goal.input for goal in goals),
            items=dict(settings.items),
            legs=legs,
            finished=not live,
            counted=settings.counted,
            incident=settings.incident,
            starts_new_bout=settings.starts_new_bout,
        ),
    )


def _saved_match_views(conn: sqlite3.Connection, room_id: int, players, side_players) -> list[MatchView]:
    goals_by_match: dict[int, list[sqlite3.Row]] = {}
    for goal in conn.execute(
        "SELECT g.* FROM goals g JOIN matches m ON m.id = g.match_id WHERE m.private_room_id = ? "
        "ORDER BY g.match_id, g.detected_at, g.id",
        (room_id,),
    ):
        goals_by_match.setdefault(goal["match_id"], []).append(goal)
    participants = participant_db.fetch_room_participants(conn, room_id)
    views = []
    for match in conn.execute(
        "SELECT * FROM matches WHERE private_room_id = ? AND excluded = 0 ORDER BY id", (room_id,)
    ).fetchall():
        assigned: dict[str, list[int]] = {side: [] for side in SIDES}
        for row in participants.get(match["id"], []):
            if row["player_id"] is not None:
                assigned[row["side"]].append(row["player_id"])
        members = _members(assigned, lineup_db.lineup_for_match(conn, match["id"]), side_players)
        goals = [
            _goal_view(
                f"g{goal['id']}",
                goal["detected_at"][11:19],
                own_goal=goal["scorer_name"] == OWN_GOAL_SCORER_NAME,
                player_id=goal["scorer_player_id"],
                read_name=goal["scorer_name"],
                scoring_side=goal["scoring_side"],
                side_is_manual=goal["scoring_side_source"] == "manual",
                scorer_is_manual=goal["scorer_link_source"] == "manual",
                points=goal["points"],
                players=players,
                members=members,
                side_players=side_players,
            )
            for goal in goals_by_match.get(match["id"], [])
        ]
        target = SettingsTarget(match_id=match["id"])
        has_score = match["score_mine"] is not None and match["score_opponent"] is not None
        views.append(
            _build_match_view(
                key=f"m{match['id']}",
                target=target,
                settings=fetch_settings(conn, target),
                members=members,
                players=players,
                goals=goals,
                live=False,
                match_no=None,
                time=(match["vs_detected_at"] or match["detected_at"])[11:16],
                score=(match["score_mine"], match["score_opponent"]) if has_score else None,
                result=match["result"],
            )
        )
    return views


def _live_goal_view(goal: live_match.LiveGoal, players, members, side_players) -> GoalView:
    choice = goal.choice
    if choice is not None:
        own_goal, player_id, side = choice.kind == "own", choice.player_id, choice.scoring_side
    else:
        own_goal, player_id, side = goal.is_own_goal, goal.scorer_player_id, goal.scoring_side
    return _goal_view(
        f"l{goal.seq}",
        goal.detected_at.isoformat()[11:19],
        own_goal=own_goal,
        player_id=player_id,
        read_name=goal.scorer_name,
        scoring_side=side,
        side_is_manual=choice is not None,
        scorer_is_manual=choice is not None,
        points=goal.points,
        players=players,
        members=members,
        side_players=side_players,
    )


def load_room(conn: sqlite3.Connection, room_id: int) -> Optional[RoomData]:
    """部屋の試合(進行中の試合を含む)を集める。この大会の部屋でなければNone。

    進行中の試合が無くても、次の試合から新しい対戦にする指定があれば、空の試合を最後に足す
    (HPを100に戻して出すため)。
    """
    with live_match.lock:
        room = find_room(conn, room_id)
        if room is None:
            return None
        tournament_id = room["tournament_id"]
        players = _fetch_players(conn, tournament_id)
        chosen = participant_db.fetch_room_side_entries(conn, room_id)
        entry_players = participant_db.side_entry_players(conn, tournament_id, chosen)
        views = _saved_match_views(conn, room_id, players, entry_players)
        live = live_match.get()
        if live is not None and live.room_id != room_id:
            live = None
        current_target = SettingsTarget(room_id=room_id, slot=SLOT_CURRENT)
        current = fetch_settings(conn, current_target)
        if live is not None or (current.starts_new_bout and views):
            at = live.started_at if live is not None else now_jst()
            assigned: dict[str, list[int]] = {side: [] for side in SIDES}
            for (side, _slot), player_id in sorted((live.participants if live is not None else {}).items()):
                if player_id is not None:
                    assigned[side].append(player_id)
            lineup = lineup_rules.lineup_at(lineup_db.fetch_events(conn, room_id), at)
            members = _members(assigned, lineup, entry_players)
            live_goals = [goal for goal in live.goals if not goal.deleted] if live is not None else []
            views.append(
                _build_match_view(
                    key="live" if live is not None else "upcoming",
                    target=current_target,
                    settings=current,
                    members=members,
                    players=players,
                    goals=[_live_goal_view(goal, players, members, entry_players) for goal in live_goals],
                    live=True,
                    match_no=live.match_no if live is not None else None,
                    time=live.started_at.strftime("%H:%M") if live is not None else "",
                    score=live.score if live is not None else None,
                )
            )
        side_players = _selectable_players(conn, room_id, views)
        names = _side_names(conn, tournament_id, room_id, chosen)
    return RoomData(
        room_id=room_id,
        tournament_id=tournament_id,
        kind=room["tournament_kind"],
        title=room["title"],
        players=players,
        side_players=side_players,
        entry_players=entry_players,
        side_names=names,
        matches=views,
        live=live is not None,
        current=current,
        next=fetch_settings(conn, SettingsTarget(room_id=room_id, slot=SLOT_NEXT)),
    )


def _selectable_players(conn: sqlite3.Connection, room_id: int, views: list[MatchView]) -> dict[str, list[int]]:
    """得点者の選択肢(陣営ごと)。部屋の出場者の候補に、実際に出た人を足したもの。"""
    candidates = participant_db.candidates_for_room(conn, room_id)
    return {
        side: list(
            dict.fromkeys(
                [p for view in views for p in view.members[side]] + [c.player_id for c in candidates[side]]
            )
        )
        for side in SIDES
    }


def _side_names(
    conn: sqlite3.Connection, tournament_id: int, room_id: int, chosen: dict[str, list[int]]
) -> dict[str, Optional[str]]:
    """陣営ごとのエントリーの名前。相手を指定していない部屋では、最後の試合の出場者のエントリーを使う。"""
    names = {
        row[0]: row[1]
        for row in conn.execute("SELECT id, name FROM tournament_entries WHERE tournament_id = ?", (tournament_id,))
    }
    result: dict[str, Optional[str]] = {}
    for side in SIDES:
        entry_ids = chosen[side]
        if not entry_ids and side == "mine":
            entry_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM tournament_entries WHERE tournament_id = ? AND is_mine = 1", (tournament_id,)
                )
            ]
        if not entry_ids:
            row = conn.execute(
                "SELECT s.match_id FROM match_side_entries s JOIN matches m ON m.id = s.match_id "
                "WHERE m.private_room_id = ? AND s.side = ? ORDER BY s.match_id DESC LIMIT 1",
                (room_id, side),
            ).fetchone()
            if row is not None:
                entry_ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT entry_id FROM match_side_entries WHERE match_id = ? AND side = ?", (row[0], side)
                    )
                ]
        # 複数のエントリーにまたがって読まれた場合は、どのチームか言い切れないため出さない
        result[side] = names.get(entry_ids[0]) if len(entry_ids) == 1 else None
    return result


def calc_room(data: RoomData) -> list[rules.BoutCalc]:
    return rules.calc_bouts([view.input for view in data.matches], rules.RULES)
