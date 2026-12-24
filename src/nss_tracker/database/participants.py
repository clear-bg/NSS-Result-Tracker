"""試合ごとの出場者(Issue #529)のSQLiteへの読み書き。

専用部屋(大会の部屋を含む)でVS画面の名前タグから読んだ8人の名前を記録し、候補の
プレイヤーへ割り当てる(割り当て自体はnss_tracker.participants)。

テーブル:
- match_participants: 試合・陣営(mine/opponent)・スロット(0=手前)ごとに、読んだ名前と
  割り当てたプレイヤー(未確定ならNULL)。`source`は割り当て方(`ocr`=自動、`manual`=手で
  直した(#530)、未確定ならNULL)。名前を読んだ試合は8行すべてを持つ(タグが無い・読めない
  スロットは読んだ名前もNULL)
- match_side_entries: 試合の陣営ごとの大会のエントリー。割り当てた人が属するエントリー
  から自動で決める(2人タッグの大会のため、1つの陣営に複数のエントリーを持てる)
- private_room_side_entries: 大会の部屋の対戦の組み合わせ(自チーム側・相手チーム側の
  エントリー)。部屋の設定画面・部屋のページで選ぶ。相手が変わったら新しい部屋にする

候補の決め方(candidates_for_room):
- 普通の専用部屋: 部屋のメンバー(#528)。両方の陣営で同じ候補を使う。メンバーがいなければ
  プレイヤーDBの全員
- 大会の部屋: 自チーム側は選んだエントリー(選んでいなければ「自分のチーム」)のメンバー、
  相手チーム側は選んだエントリー(選んでいなければ自チーム側以外の全エントリー)のメンバー。
  大会のエントリーに入っていない部屋のメンバーは両方の陣営の候補に足す。大会にエントリーが
  1つも無ければ普通の専用部屋と同じ
- 照らし合わせる名前は、部屋のメンバーでゲーム内の名前があればそれとエイリアス、無ければ
  プレイヤーの名前とエイリアス

**割り当て直し**: 部屋のメンバー・対戦の組み合わせを変えたら、その部屋の試合の**まだ誰か
決まっていない出場者だけ**を割り当て直す(reassign_room)。決まっている出場者(自動で
決めた人を含む)と、手で「未確定」にした出場者(source='manual'でplayer_idがNULL)は
上書きしない。

**得点・アシストの結び付け(Issue #530)**: goalsテーブルに得点者・アシスト者のプレイヤー
(`scorer_player_id`/`assist_player_id`)と結び付け方(`scorer_link_source`/
`assist_link_source`、`ocr`/`manual`)を足す(列の追加はこのモジュールのensure_schemaが行う)。
候補はその試合の出場者のうち割り当て済みの人(陣営ごと、VS画面で読んだ名前も照らし合わせる
名前に足す)。名前を読んでいない試合は、部屋の出場者の候補(candidates_for_room)を使う。
結び付け直し(link_room_goals)は出場者と同じく、まだ結び付いていない名前だけを対象にする。
オウンゴール(scorer_name=「オウンゴール」)の得点者は結び付けない。

**手で直す(Issue #530)**: 部屋のページから、試合ごとに出場者8人と得点・アシストを直す
(update_match_links)ほか、読み取りで決まらなかった名前を読んだ名前ごとにまとめて直す
(resolve_room_name)。直すときに、読んだ名前を選んだ人のOCR由来のエイリアスとして登録できる
(呼び出し元がplayers.add_aliasで行う)。

**出場メンバー(Issue #536)**: 大会の部屋で最初の出場メンバー・交代を記録している場合は、
試合の時点の出場メンバー(database/lineups.py)に候補を絞る(チームごと。出場メンバーを決めて
いないチームは絞らない)。最初の出場メンバーがまだ無ければ、部屋の最初の試合で4人とも決まった
チームの出場者をそれにする。

スキーマの作成はdb.connect()がensure_schema()を呼んで行う。このモジュールはdb.pyを
importしない(循環importを避けるため)。
"""

import logging
import sqlite3
from datetime import datetime
from typing import Optional

from nss_tracker import lineups as lineup_rules
from nss_tracker import participants as participant_rules
from nss_tracker.database import lineups as lineup_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.participants import Assignment, Candidate, Tag
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database.participants")

SIDES = participant_rules.SIDES
SLOTS_PER_SIDE = 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS match_participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    side TEXT NOT NULL CHECK (side IN ('mine', 'opponent')),
    slot INTEGER NOT NULL CHECK (slot BETWEEN 0 AND 3),  -- 0が画面手前(自チーム側は自分自身)
    read_name TEXT,                     -- VS画面の名前タグから読んだ名前(読めなければNULL)
    player_id INTEGER REFERENCES players(id),  -- 割り当てたプレイヤー(未確定ならNULL)
    source TEXT CHECK (source IN ('ocr', 'manual')),  -- 割り当て方(未確定ならNULL)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (match_id, side, slot)
);

CREATE INDEX IF NOT EXISTS idx_match_participants_match ON match_participants(match_id);

CREATE TABLE IF NOT EXISTS match_side_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    side TEXT NOT NULL CHECK (side IN ('mine', 'opponent')),
    entry_id INTEGER NOT NULL REFERENCES tournament_entries(id),
    UNIQUE (match_id, side, entry_id)
);

CREATE TABLE IF NOT EXISTS private_room_side_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    private_room_id INTEGER NOT NULL REFERENCES private_rooms(id),
    side TEXT NOT NULL CHECK (side IN ('mine', 'opponent')),
    entry_id INTEGER NOT NULL REFERENCES tournament_entries(id),
    created_at TEXT NOT NULL,
    UNIQUE (private_room_id, side, entry_id)
);
"""


# オウンゴールの得点者名(db.save_goalが書き込む固定文字列)。結び付けず、得点ランキングにも数えない
OWN_GOAL_SCORER_NAME = "オウンゴール"

LINK_ROLES = ("scorer", "assist")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """出場者のテーブルが無ければ作る(db.connect()から呼ばれる)。

    Issue #530: goalsテーブル(db.pyが作る)に得点者・アシスト者の結び付けの列を足す。
    """
    conn.executescript(_SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(goals)").fetchall()}
    if columns and "scorer_player_id" not in columns:
        logger.info("goalsテーブルに得点者・アシスト者の結び付けの列を追加しています")
        for role in LINK_ROLES:
            conn.execute(f"ALTER TABLE goals ADD COLUMN {role}_player_id INTEGER REFERENCES players(id)")
            conn.execute(
                f"ALTER TABLE goals ADD COLUMN {role}_link_source TEXT "
                f"CHECK ({role}_link_source IS NULL OR {role}_link_source IN ('ocr', 'manual'))"
            )
    conn.commit()


# ---------------------------------------------------------------------------
# 大会の部屋の対戦の組み合わせ
# ---------------------------------------------------------------------------


def fetch_room_side_entries(conn: sqlite3.Connection, room_id: int) -> dict[str, list[int]]:
    """部屋で選んだ陣営ごとのエントリー(選んでいなければ空のリスト)。"""
    sides: dict[str, list[int]] = {side: [] for side in SIDES}
    for row in conn.execute(
        "SELECT side, entry_id FROM private_room_side_entries WHERE private_room_id = ? ORDER BY id", (room_id,)
    ):
        sides[row[0]].append(row[1])
    return sides


def replace_room_side_entries(
    conn: sqlite3.Connection, room_id: int, mine_entry_ids: list[int], opponent_entry_ids: list[int]
) -> None:
    """部屋の対戦の組み合わせを置き換える(コミットまで行う)。同じエントリーを両方の陣営には入れられない。"""
    if set(mine_entry_ids) & set(opponent_entry_ids):
        raise ValueError("同じエントリーを自チーム側と相手チーム側の両方には入れられません")
    now = now_jst().isoformat()
    with conn:
        conn.execute("DELETE FROM private_room_side_entries WHERE private_room_id = ?", (room_id,))
        for side, entry_ids in (("mine", mine_entry_ids), ("opponent", opponent_entry_ids)):
            for entry_id in dict.fromkeys(entry_ids):
                conn.execute(
                    "INSERT INTO private_room_side_entries (private_room_id, side, entry_id, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (room_id, side, entry_id, now),
                )
    logger.info(
        "大会の部屋(private_rooms.id=%d)の対戦の組み合わせを保存しました: 自チーム側=%s 相手チーム側=%s",
        room_id,
        mine_entry_ids or "自分のチーム",
        opponent_entry_ids or "指定しない",
    )


def copy_room_side_entries(conn: sqlite3.Connection, from_room_id: int, to_room_id: int) -> None:
    """部屋を分けたとき、新しい部屋にも同じ対戦の組み合わせを入れる(コミットは呼び出し元)。"""
    conn.execute(
        "INSERT INTO private_room_side_entries (private_room_id, side, entry_id, created_at) "
        "SELECT ?, side, entry_id, ? FROM private_room_side_entries WHERE private_room_id = ?",
        (to_room_id, now_jst().isoformat(), from_room_id),
    )


# ---------------------------------------------------------------------------
# 候補
# ---------------------------------------------------------------------------


def _player_names(conn: sqlite3.Connection, player_ids: Optional[set[int]] = None) -> dict[int, list[str]]:
    """プレイヤーごとの[名前, エイリアス...]。player_idsを省略すると全員。"""
    names: dict[int, list[str]] = {}
    for row in conn.execute("SELECT id, name FROM players ORDER BY id"):
        if player_ids is None or row[0] in player_ids:
            names[row[0]] = [row[1]]
    for row in conn.execute("SELECT player_id, alias FROM player_aliases ORDER BY id"):
        if row[0] in names:
            names[row[0]].append(row[1])
    return names


def _candidate(player_id: int, names: dict[int, list[str]], game_names: dict[int, Optional[str]]) -> Candidate:
    player_names = names.get(player_id, [])
    game_name = game_names.get(player_id)
    if game_name:
        # ゲーム内の名前が分かっていれば、プレイヤーの名前(ゲーム内の名前とは限らない)は使わない
        return Candidate(player_id, (game_name, *player_names[1:]))
    return Candidate(player_id, tuple(player_names))


def _entry_members(conn: sqlite3.Connection, tournament_id: int) -> dict[int, list[int]]:
    """エントリーごとのメンバー(player_id)。登録順。"""
    members: dict[int, list[int]] = {
        row[0]: [] for row in conn.execute("SELECT id FROM tournament_entries WHERE tournament_id = ? ORDER BY id", (tournament_id,))
    }
    for row in conn.execute(
        "SELECT entry_id, player_id FROM tournament_entry_members WHERE tournament_id = ? ORDER BY id", (tournament_id,)
    ):
        members.setdefault(row[0], []).append(row[1])
    return members


def resolve_side_entries(
    conn: sqlite3.Connection, tournament_id: int, chosen: dict[str, list[int]]
) -> dict[str, list[int]]:
    """選んだ対戦の組み合わせから、陣営ごとに候補にするエントリーを決める(モジュールdocstring参照)。"""
    entry_members = _entry_members(conn, tournament_id)
    mine_entries = [entry_id for entry_id in chosen.get("mine", []) if entry_id in entry_members]
    if not mine_entries:
        mine_entries = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM tournament_entries WHERE tournament_id = ? AND is_mine = 1", (tournament_id,)
            )
        ]
    opponent_entries = [entry_id for entry_id in chosen.get("opponent", []) if entry_id in entry_members]
    if not opponent_entries:
        opponent_entries = [entry_id for entry_id in entry_members if entry_id not in mine_entries]
    if not mine_entries:
        # 自分のチームが決まっていなければ、自チーム側も全エントリーから探す
        mine_entries = list(entry_members)
    return {"mine": mine_entries, "opponent": opponent_entries}


def side_entry_players(conn: sqlite3.Connection, tournament_id: int, chosen: dict[str, list[int]]) -> dict[str, list[int]]:
    """陣営ごとに、候補にするエントリーのメンバー(player_id、登録順)。"""
    entry_members = _entry_members(conn, tournament_id)
    resolved = resolve_side_entries(conn, tournament_id, chosen)
    return {
        side: list(dict.fromkeys(p for entry_id in entry_ids for p in entry_members.get(entry_id, [])))
        for side, entry_ids in resolved.items()
    }


def candidates_for_room(conn: sqlite3.Connection, room_id: Optional[int]) -> dict[str, list[Candidate]]:
    """部屋の試合の出場者の候補を陣営ごとに返す(モジュールdocstring参照)。"""
    room = (
        conn.execute("SELECT tournament_id FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
        if room_id is not None
        else None
    )
    members = room_member_db.fetch_room_members(conn, room_id) if room_id is not None else []
    game_names = {member.player_id: member.game_name for member in members}
    tournament_id = room[0] if room is not None else None

    if tournament_id is not None:
        entry_members = _entry_members(conn, tournament_id)
        if entry_members:
            resolved = resolve_side_entries(conn, tournament_id, fetch_room_side_entries(conn, room_id))
            mine_entries, opponent_entries = resolved["mine"], resolved["opponent"]
            in_entries = {player_id for player_ids in entry_members.values() for player_id in player_ids}
            extra = [member.player_id for member in members if member.player_id not in in_entries]
            side_players = {
                "mine": [p for entry_id in mine_entries for p in entry_members[entry_id]] + extra,
                "opponent": [p for entry_id in opponent_entries for p in entry_members[entry_id]] + extra,
            }
            names = _player_names(conn, {p for players in side_players.values() for p in players})
            return {
                side: [_candidate(p, names, game_names) for p in dict.fromkeys(players)]
                for side, players in side_players.items()
            }

    if members:
        names = _player_names(conn, {member.player_id for member in members})
        pool = [_candidate(member.player_id, names, game_names) for member in members]
    else:
        names = _player_names(conn)
        pool = [_candidate(player_id, names, game_names) for player_id in names]
    return {side: pool for side in SIDES}


# ---------------------------------------------------------------------------
# 出場者の保存・割り当て
# ---------------------------------------------------------------------------


def save_match_participants(
    conn: sqlite3.Connection,
    match_id: int,
    mine_names: list[Optional[str]],
    opponent_names: list[Optional[str]],
) -> list[Assignment]:
    """VS画面で読んだ名前を記録し、候補へ割り当てる。割り当ての結果を返す。"""
    now = now_jst().isoformat()
    with conn:
        conn.execute("DELETE FROM match_participants WHERE match_id = ?", (match_id,))
        for side, read_names in (("mine", mine_names), ("opponent", opponent_names)):
            for slot in range(SLOTS_PER_SIDE):
                read_name = read_names[slot] if slot < len(read_names) else None
                conn.execute(
                    "INSERT INTO match_participants (match_id, side, slot, read_name, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (match_id, side, slot, read_name, now, now),
                )
    return assign_match(conn, match_id)


def assign_match(conn: sqlite3.Connection, match_id: int) -> list[Assignment]:
    """試合のまだ誰か決まっていない出場者を候補へ割り当てる。割り当ての結果を返す
    (決まっている出場者は含めない)。"""
    rows = conn.execute(
        "SELECT side, slot, read_name, player_id, source FROM match_participants WHERE match_id = ? ORDER BY side, slot",
        (match_id,),
    ).fetchall()
    if not rows:
        return []
    room = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()
    room_id = room[0] if room is not None else None
    candidates = candidates_for_room(conn, room_id)
    # Issue #536: 出場メンバーを記録している大会の部屋は、その試合の時点の出場メンバーに絞る
    lineup = lineup_db.lineup_for_match(conn, match_id)
    if lineup is not None:
        candidates = _narrow_to_lineup(conn, room_id, candidates, lineup)
    taken = {row[3] for row in rows if row[3] is not None}
    candidates = {
        side: [candidate for candidate in side_candidates if candidate.player_id not in taken]
        for side, side_candidates in candidates.items()
    }
    # 手で「未確定」にした出場者(source='manual')は割り当て直さない
    tags = [Tag(row[0], row[1], row[2]) for row in rows if row[3] is None and row[4] is None]
    assignments = participant_rules.assign(tags, candidates)
    now = now_jst().isoformat()
    with conn:
        for assignment in assignments:
            if assignment.player_id is None:
                continue
            conn.execute(
                "UPDATE match_participants SET player_id = ?, source = 'ocr', updated_at = ? "
                "WHERE match_id = ? AND side = ? AND slot = ? AND player_id IS NULL AND source IS NULL",
                (assignment.player_id, now, match_id, assignment.side, assignment.slot),
            )
    refresh_match_side_entries(conn, match_id)
    if room_id is not None and lineup is None:
        lineup_db.set_initial_from_match(conn, room_id, match_id)
    return assignments


def _narrow_to_lineup(
    conn: sqlite3.Connection,
    room_id: Optional[int],
    candidates: dict[str, list[Candidate]],
    lineup: dict[str, list[int]],
) -> dict[str, list[Candidate]]:
    """チームごとに候補を出場メンバーに絞る(出場メンバーを決めていないチームはそのまま)。"""
    members = room_member_db.fetch_room_members(conn, room_id) if room_id is not None else []
    game_names = {member.player_id: member.game_name for member in members}
    names = _player_names(conn, {p for players in lineup.values() for p in players})
    narrowed = {}
    for side, side_candidates in candidates.items():
        players = lineup.get(side) or []
        if not players:
            narrowed[side] = side_candidates
            continue
        by_id = {candidate.player_id: candidate for candidate in side_candidates}
        narrowed[side] = [by_id.get(p) or _candidate(p, names, game_names) for p in players]
    return narrowed


def refresh_match_side_entries(conn: sqlite3.Connection, match_id: int) -> None:
    """割り当てた人が属するエントリーから、試合の陣営ごとのエントリーを決め直す。"""
    row = conn.execute(
        "SELECT r.tournament_id FROM matches m JOIN private_rooms r ON r.id = m.private_room_id WHERE m.id = ?",
        (match_id,),
    ).fetchone()
    with conn:
        conn.execute("DELETE FROM match_side_entries WHERE match_id = ?", (match_id,))
        if row is None or row[0] is None:
            return
        conn.execute(
            "INSERT OR IGNORE INTO match_side_entries (match_id, side, entry_id) "
            "SELECT p.match_id, p.side, e.entry_id FROM match_participants p "
            "JOIN tournament_entry_members e ON e.player_id = p.player_id AND e.tournament_id = ? "
            "WHERE p.match_id = ? ORDER BY p.side, p.slot",
            (row[0], match_id),
        )


def reassign_room(conn: sqlite3.Connection, room_id: int) -> int:
    """部屋の試合のまだ誰か決まっていない出場者を割り当て直し、得点・アシストも結び付け直す
    (Issue #530)。新しく決まった出場者の人数を返す。"""
    match_ids = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT p.match_id FROM match_participants p JOIN matches m ON m.id = p.match_id "
            "WHERE m.private_room_id = ? ORDER BY p.match_id",
            (room_id,),
        )
    ]
    assigned = 0
    for match_id in match_ids:
        assigned += sum(1 for assignment in assign_match(conn, match_id) if assignment.player_id is not None)
    if match_ids:
        logger.info(
            "専用部屋(private_rooms.id=%d)の試合の出場者を割り当て直しました: %d試合、新しく決まった人 %d人",
            room_id,
            len(match_ids),
            assigned,
        )
    link_room_goals(conn, room_id)
    return assigned


def fetch_room_participants(conn: sqlite3.Connection, room_id: int) -> dict[int, list[sqlite3.Row]]:
    """部屋の試合ごとの出場者(陣営・スロット順、割り当てたプレイヤーの名前つき)。"""
    participants: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT p.match_id, p.side, p.slot, p.read_name, p.player_id, p.source, pl.name AS player_name "
        "FROM match_participants p JOIN matches m ON m.id = p.match_id "
        "LEFT JOIN players pl ON pl.id = p.player_id "
        "WHERE m.private_room_id = ? ORDER BY p.match_id, p.side = 'opponent', p.slot",
        (room_id,),
    ):
        participants.setdefault(row["match_id"], []).append(row)
    return participants


def fetch_room_side_entry_names(conn: sqlite3.Connection, room_id: int) -> dict[int, dict[str, list[str]]]:
    """部屋の試合ごとの陣営のエントリー名(entry_labels)。大会の部屋でなければ空。"""
    result: dict[int, dict[str, list[str]]] = {}
    room = conn.execute("SELECT tournament_id FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    if room is None or room[0] is None:
        return result
    labels = entry_labels(conn, room[0])
    for row in conn.execute(
        "SELECT s.match_id, s.side, s.entry_id FROM match_side_entries s "
        "JOIN matches m ON m.id = s.match_id WHERE m.private_room_id = ? ORDER BY s.match_id, s.id",
        (room_id,),
    ):
        sides = result.setdefault(row[0], {side: [] for side in SIDES})
        sides[row[1]].append(labels.get(row[2], "（名前未設定）"))
    return result


# ---------------------------------------------------------------------------
# 得点・アシストの結び付け(Issue #530)
# ---------------------------------------------------------------------------


def goal_candidates(conn: sqlite3.Connection, match_id: int) -> dict[str, list[Candidate]]:
    """ゴールの結び付けの候補(モジュールdocstring参照)。"""
    room = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()
    room_id = room[0] if room is not None else None
    room_candidates = candidates_for_room(conn, room_id)
    rows = conn.execute(
        "SELECT side, read_name, player_id FROM match_participants WHERE match_id = ? AND player_id IS NOT NULL "
        "ORDER BY side, slot",
        (match_id,),
    ).fetchall()
    if not rows:
        return room_candidates
    return _goal_candidates_from(conn, room_candidates, rows)


def _goal_candidates_from(
    conn: sqlite3.Connection, room_candidates: dict[str, list[Candidate]], rows: list
) -> dict[str, list[Candidate]]:
    """誰か決まっている出場者(陣営・読んだ名前・プレイヤー)をゴールの結び付けの候補にする。"""
    known = {candidate.player_id: candidate for side in room_candidates.values() for candidate in side}
    names = _player_names(conn, {row[2] for row in rows if row[2] not in known})
    result: dict[str, list[Candidate]] = {side: [] for side in SIDES}
    for side, read_name, player_id in rows:
        base = known[player_id].names if player_id in known else tuple(names.get(player_id, []))
        extra = (read_name,) if read_name else ()
        result[side].append(Candidate(player_id, tuple(dict.fromkeys(base + extra))))
    return result


def preview_match(
    conn: sqlite3.Connection,
    room_id: int,
    mine_names: list[Optional[str]],
    opponent_names: list[Optional[str]],
    at: datetime,
) -> tuple[dict[tuple[str, int], Optional[int]], dict[str, list[Candidate]]]:
    """まだ保存していない進行中の試合の、出場者の割り当てとゴールの結び付けの候補(Issue #522)。

    保存時のassign_match()・goal_candidates()と同じ決め方で、DBには何も書き込まない。
    atは試合の時刻(出場メンバーの交代(Issue #536)の判定に使う)。
    """
    candidates = candidates_for_room(conn, room_id)
    lineup = lineup_rules.lineup_at(lineup_db.fetch_events(conn, room_id), at)
    if lineup is not None:
        candidates = _narrow_to_lineup(conn, room_id, candidates, lineup)
    tags = [
        Tag(side, slot, name)
        for side, names in (("mine", mine_names), ("opponent", opponent_names))
        for slot, name in enumerate(names)
    ]
    assignments = participant_rules.assign(tags, candidates)
    read_names = {(tag.side, tag.slot): tag.read_name for tag in tags}
    rows = [(a.side, read_names[(a.side, a.slot)], a.player_id) for a in assignments if a.player_id is not None]
    goal_side_candidates = _goal_candidates_from(conn, candidates, rows) if rows else candidates
    return {(a.side, a.slot): a.player_id for a in assignments}, goal_side_candidates


def link_match_goals(conn: sqlite3.Connection, match_id: int) -> int:
    """試合のゴールのまだ結び付いていない得点者・アシスト者を結び付ける。新しく結び付いた数を返す。

    手で直したもの(link_sourceが'manual')は、プレイヤーが空でも上書きしない。
    """
    goals = conn.execute(
        "SELECT id, scorer_name, assist_name, scorer_player_id, assist_player_id, "
        "scorer_link_source, assist_link_source FROM goals WHERE match_id = ? ORDER BY id",
        (match_id,),
    ).fetchall()
    pending = [
        goal
        for goal in goals
        if (goal[3] is None and goal[5] is None and goal[1] and goal[1] != OWN_GOAL_SCORER_NAME)
        or (goal[4] is None and goal[6] is None and goal[2])
    ]
    if not pending:
        return 0
    candidates = goal_candidates(conn, match_id)
    linked = 0
    now = now_jst().isoformat()
    with conn:
        for goal_id, scorer_name, assist_name, scorer_id, assist_id, scorer_source, assist_source in pending:
            scorer_open = scorer_id is None and scorer_source is None and scorer_name != OWN_GOAL_SCORER_NAME
            if scorer_open:
                scorer_id = participant_rules.link_scorer(scorer_name, candidates)
                if scorer_id is not None:
                    conn.execute(
                        "UPDATE goals SET scorer_player_id = ?, scorer_link_source = 'ocr', updated_at = ? WHERE id = ?",
                        (scorer_id, now, goal_id),
                    )
                    linked += 1
            if assist_id is None and assist_source is None and assist_name:
                new_assist = participant_rules.link_assist(assist_name, candidates, scorer_id)
                if new_assist is not None:
                    conn.execute(
                        "UPDATE goals SET assist_player_id = ?, assist_link_source = 'ocr', updated_at = ? WHERE id = ?",
                        (new_assist, now, goal_id),
                    )
                    linked += 1
    return linked


def link_room_goals(conn: sqlite3.Connection, room_id: int) -> int:
    """部屋の試合のゴールのまだ結び付いていない得点者・アシスト者を結び付け直す。"""
    match_ids = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT g.match_id FROM goals g JOIN matches m ON m.id = g.match_id "
            "WHERE m.private_room_id = ? ORDER BY g.match_id",
            (room_id,),
        )
    ]
    linked = sum(link_match_goals(conn, match_id) for match_id in match_ids)
    if linked:
        logger.info("専用部屋(private_rooms.id=%d)の得点・アシストを結び付け直しました: %d件", room_id, linked)
    return linked


def fetch_room_goals(conn: sqlite3.Connection, room_id: int) -> list[sqlite3.Row]:
    """部屋の記録対象の試合のゴール(結び付いたプレイヤーの名前つき)を記録順に返す。"""
    return conn.execute(
        "SELECT g.*, sp.name AS scorer_player_name, ap.name AS assist_player_name "
        "FROM goals g JOIN matches m ON m.id = g.match_id "
        "LEFT JOIN players sp ON sp.id = g.scorer_player_id "
        "LEFT JOIN players ap ON ap.id = g.assist_player_id "
        "WHERE m.private_room_id = ? AND m.excluded = 0 ORDER BY g.id",
        (room_id,),
    ).fetchall()


class LinkInputError(ValueError):
    """手で直した内容に誤りがある(同じ人が1試合に2か所等)。"""


def update_match_links(
    conn: sqlite3.Connection,
    match_id: int,
    participants: dict[tuple[str, int], Optional[int]],
    goals: dict[int, tuple[Optional[int], Optional[int]]],
) -> None:
    """試合の出場者と得点・アシストを手で直す(コミットまで行う)。

    participantsは(陣営, スロット)→プレイヤー(未確定ならNone)、goalsはゴールのid→
    (得点者, アシスト者)。値が今と変わったものだけをsource='manual'で書き込む(変えていない
    自動の割り当てはocrのまま残す)。同じ人を1試合の2か所に入れるとLinkInputError。
    """
    current = {
        (row[0], row[1]): (row[2], row[3])
        for row in conn.execute(
            "SELECT side, slot, player_id, source FROM match_participants WHERE match_id = ?", (match_id,)
        )
    }
    # 送られてこなかった出場者は今の値のまま。直した後の8人で同じ人が重なっていないかを見る
    final = {key: participants.get(key, value[0]) for key, value in current.items()}
    chosen = [player_id for player_id in final.values() if player_id is not None]
    if len(chosen) != len(set(chosen)):
        raise LinkInputError("同じプレイヤーを1つの試合の出場者に2回入れることはできません。")
    goal_rows = {
        row[0]: row
        for row in conn.execute(
            "SELECT id, scorer_player_id, assist_player_id FROM goals WHERE match_id = ?", (match_id,)
        )
    }
    for goal_id, (scorer_id, assist_id) in goals.items():
        if goal_id in goal_rows and scorer_id is not None and scorer_id == assist_id:
            raise LinkInputError("得点者とアシスト者に同じプレイヤーは選べません。")
    now = now_jst().isoformat()
    changed = 0
    with conn:
        for key, player_id in participants.items():
            if key not in current or current[key][0] == player_id:
                continue
            conn.execute(
                "UPDATE match_participants SET player_id = ?, source = 'manual', updated_at = ? "
                "WHERE match_id = ? AND side = ? AND slot = ?",
                (player_id, now, match_id, key[0], key[1]),
            )
            changed += 1
        for goal_id, (scorer_id, assist_id) in goals.items():
            row = goal_rows.get(goal_id)
            if row is None:
                continue
            for role, old, new in (("scorer", row[1], scorer_id), ("assist", row[2], assist_id)):
                if old == new:
                    continue
                conn.execute(
                    f"UPDATE goals SET {role}_player_id = ?, {role}_link_source = 'manual', updated_at = ? "
                    "WHERE id = ?",
                    (new, now, goal_id),
                )
                changed += 1
    refresh_match_side_entries(conn, match_id)
    link_match_goals(conn, match_id)
    logger.info("試合(matches.id=%d)の出場者・得点・アシストを手で直しました: %d か所", match_id, changed)


def fetch_room_unresolved_names(conn: sqlite3.Connection, room_id: int) -> list[dict]:
    """部屋の読み取りで決まらなかった名前を、読んだ名前(照合キー)ごとにまとめる。

    出場者(陣営ごとの試合数)・得点・アシストの件数を数える。オウンゴール・記録対象外の試合は除く。
    並びは最初に出てきた順。
    """
    groups: dict[str, dict] = {}

    def _group(name: str) -> Optional[dict]:
        key = participant_rules.match_key(name)
        if not key:
            return None
        if key not in groups:
            groups[key] = {
                "key": key,
                "name": name,
                "matches": {side: set() for side in SIDES},
                "goals": 0,
                "assists": 0,
            }
        return groups[key]

    for row in conn.execute(
        "SELECT p.match_id, p.side, p.read_name FROM match_participants p JOIN matches m ON m.id = p.match_id "
        "WHERE m.private_room_id = ? AND m.excluded = 0 AND p.player_id IS NULL AND p.read_name IS NOT NULL "
        "ORDER BY p.match_id, p.side = 'opponent', p.slot",
        (room_id,),
    ):
        group = _group(row[2])
        if group is not None:
            group["matches"][row[1]].add(row[0])
    for row in conn.execute(
        "SELECT g.scorer_name, g.scorer_player_id, g.assist_name, g.assist_player_id FROM goals g "
        "JOIN matches m ON m.id = g.match_id WHERE m.private_room_id = ? AND m.excluded = 0 ORDER BY g.id",
        (room_id,),
    ):
        if row[0] and row[1] is None and row[0] != OWN_GOAL_SCORER_NAME:
            group = _group(row[0])
            if group is not None:
                group["goals"] += 1
        if row[2] and row[3] is None:
            group = _group(row[2])
            if group is not None:
                group["assists"] += 1
    return [
        {
            "key": group["key"],
            "name": group["name"],
            "mine_matches": len(group["matches"]["mine"]),
            "opponent_matches": len(group["matches"]["opponent"]),
            "goals": group["goals"],
            "assists": group["assists"],
        }
        for group in groups.values()
    ]


def resolve_room_name(conn: sqlite3.Connection, room_id: int, key: str, player_id: int) -> int:
    """部屋の読み取りで決まらなかった名前(照合キー)を、まとめてプレイヤーに結び付ける(コミットまで行う)。

    同じ試合で既にその人が別の出場者に入っている場合、その試合の出場者には入れない。
    直したか所の数を返す。
    """
    now = now_jst().isoformat()
    changed = 0
    touched_matches: set[int] = set()
    with conn:
        rows = conn.execute(
            "SELECT p.id, p.match_id, p.read_name FROM match_participants p JOIN matches m ON m.id = p.match_id "
            "WHERE m.private_room_id = ? AND m.excluded = 0 AND p.player_id IS NULL AND p.read_name IS NOT NULL "
            "ORDER BY p.match_id, p.side = 'opponent', p.slot",
            (room_id,),
        ).fetchall()
        for row_id, match_id, read_name in rows:
            if participant_rules.match_key(read_name) != key:
                continue
            taken = conn.execute(
                "SELECT 1 FROM match_participants WHERE match_id = ? AND player_id = ?", (match_id, player_id)
            ).fetchone()
            if taken is not None:
                logger.warning(
                    "読んだ名前「%s」をプレイヤー(players.id=%d)に結び付けませんでした: 試合(matches.id=%d)に既にいます",
                    read_name,
                    player_id,
                    match_id,
                )
                continue
            conn.execute(
                "UPDATE match_participants SET player_id = ?, source = 'manual', updated_at = ? WHERE id = ?",
                (player_id, now, row_id),
            )
            touched_matches.add(match_id)
            changed += 1
        goals = conn.execute(
            "SELECT g.id, g.match_id, g.scorer_name, g.scorer_player_id, g.assist_name, g.assist_player_id "
            "FROM goals g JOIN matches m ON m.id = g.match_id WHERE m.private_room_id = ? AND m.excluded = 0",
            (room_id,),
        ).fetchall()
        for goal_id, match_id, scorer_name, scorer_id, assist_name, assist_id in goals:
            if (
                scorer_name
                and scorer_id is None
                and scorer_name != OWN_GOAL_SCORER_NAME
                and participant_rules.match_key(scorer_name) == key
                and assist_id != player_id
            ):
                conn.execute(
                    "UPDATE goals SET scorer_player_id = ?, scorer_link_source = 'manual', updated_at = ? WHERE id = ?",
                    (player_id, now, goal_id),
                )
                touched_matches.add(match_id)
                changed += 1
            if (
                assist_name
                and assist_id is None
                and participant_rules.match_key(assist_name) == key
                and scorer_id != player_id
            ):
                conn.execute(
                    "UPDATE goals SET assist_player_id = ?, assist_link_source = 'manual', updated_at = ? WHERE id = ?",
                    (player_id, now, goal_id),
                )
                touched_matches.add(match_id)
                changed += 1
    for match_id in sorted(touched_matches):
        refresh_match_side_entries(conn, match_id)
    logger.info(
        "専用部屋(private_rooms.id=%d)の読み取りで決まらなかった名前をプレイヤー(players.id=%d)に結び付けました: %d か所",
        room_id,
        player_id,
        changed,
    )
    return changed


def fetch_match_goals(conn: sqlite3.Connection, match_id: int) -> list[sqlite3.Row]:
    """試合のゴール(結び付けつき)を記録順に返す。"""
    return conn.execute("SELECT * FROM goals WHERE match_id = ? ORDER BY id", (match_id,)).fetchall()


def delete_for_match(conn: sqlite3.Connection, match_id: int) -> None:
    """試合を削除するときに出場者も消す(コミットは呼び出し元)。"""
    conn.execute("DELETE FROM match_participants WHERE match_id = ?", (match_id,))
    conn.execute("DELETE FROM match_side_entries WHERE match_id = ?", (match_id,))


def entry_labels(conn: sqlite3.Connection, tournament_id: int) -> dict[int, str]:
    """大会のエントリーの表示名。名前が無ければメンバーの名前を並べる。"""
    labels: dict[int, str] = {}
    for entry in tournament_db.fetch_entries(conn, tournament_id):
        if entry.name:
            labels[entry.id] = entry.name
        elif entry.members:
            labels[entry.id] = "・".join(member.name for member in entry.members)
        else:
            labels[entry.id] = "（名前未設定）"
    return labels
