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
決めた人を含む)は上書きしない。

スキーマの作成はdb.connect()がensure_schema()を呼んで行う。このモジュールはdb.pyを
importしない(循環importを避けるため)。
"""

import logging
import sqlite3
from typing import Optional

from nss_tracker import participants as participant_rules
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


def ensure_schema(conn: sqlite3.Connection) -> None:
    """出場者のテーブルが無ければ作る(db.connect()から呼ばれる)。"""
    conn.executescript(_SCHEMA)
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
            chosen = fetch_room_side_entries(conn, room_id)
            mine_entries = [entry_id for entry_id in chosen["mine"] if entry_id in entry_members]
            if not mine_entries:
                mine_entries = [
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM tournament_entries WHERE tournament_id = ? AND is_mine = 1", (tournament_id,)
                    )
                ]
            opponent_entries = [entry_id for entry_id in chosen["opponent"] if entry_id in entry_members]
            if not opponent_entries:
                opponent_entries = [entry_id for entry_id in entry_members if entry_id not in mine_entries]
            if not mine_entries:
                # 自分のチームが決まっていなければ、自チーム側も全エントリーから探す
                mine_entries = list(entry_members)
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
        "SELECT side, slot, read_name, player_id FROM match_participants WHERE match_id = ? ORDER BY side, slot",
        (match_id,),
    ).fetchall()
    if not rows:
        return []
    room = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()
    candidates = candidates_for_room(conn, room[0] if room is not None else None)
    taken = {row[3] for row in rows if row[3] is not None}
    candidates = {
        side: [candidate for candidate in side_candidates if candidate.player_id not in taken]
        for side, side_candidates in candidates.items()
    }
    tags = [Tag(row[0], row[1], row[2]) for row in rows if row[3] is None]
    assignments = participant_rules.assign(tags, candidates)
    now = now_jst().isoformat()
    with conn:
        for assignment in assignments:
            if assignment.player_id is None:
                continue
            conn.execute(
                "UPDATE match_participants SET player_id = ?, source = 'ocr', updated_at = ? "
                "WHERE match_id = ? AND side = ? AND slot = ? AND player_id IS NULL",
                (assignment.player_id, now, match_id, assignment.side, assignment.slot),
            )
    refresh_match_side_entries(conn, match_id)
    return assignments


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
    """部屋の試合のまだ誰か決まっていない出場者を割り当て直す。新しく決まった人数を返す。"""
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
