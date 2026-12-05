"""大会の部屋の出場メンバーと交代(Issue #536)のSQLiteへの読み書き。

当てはめ方・検証はnss_tracker.lineups(DB/Webに依存しない)。このモジュールは
database/participants.pyからも使うため、participants・db.pyをimportしない(循環importを避ける)。

テーブル private_room_lineup_events: 部屋・チーム(mine/opponent)ごとに、
- 最初の出場メンバー: effective_atとout_player_idがNULL、in_player_idが出ている人(1人1行)
- 交代: effective_at(この時刻以降にVS画面を確定した試合から効く)、抜ける人・入る人
同じeffective_atの交代(自チームと相手で同時に替わった等)は、ページでは1つの交代として出す。

試合の時刻はVS画面を確定した時刻(matches.vs_detected_at)、無ければ結果を保存した時刻(detected_at)。
"""

import logging
import sqlite3
from datetime import datetime
from typing import Optional

from nss_tracker import lineups as lineup_rules
from nss_tracker.lineups import LineupEvent, LineupInputError
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database.lineups")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS private_room_lineup_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    private_room_id INTEGER NOT NULL REFERENCES private_rooms(id),
    side TEXT NOT NULL CHECK (side IN ('mine', 'opponent')),
    effective_at TEXT,                  -- この時刻以降の試合から効く(ISO8601, JST)。NULLは最初の出場メンバー
    out_player_id INTEGER REFERENCES players(id),  -- 抜ける人(最初の出場メンバーはNULL)
    in_player_id INTEGER NOT NULL REFERENCES players(id),  -- 入る人(最初の出場メンバーは出ている人)
    created_at TEXT NOT NULL,
    CHECK ((effective_at IS NULL) = (out_player_id IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_lineup_events_room ON private_room_lineup_events(private_room_id);
"""

# 試合の時刻(交代がどの試合から効くかの基準)
MATCH_TIME_SQL = "COALESCE(vs_detected_at, detected_at)"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """出場メンバーのテーブルが無ければ作る(db.connect()から呼ばれる)。"""
    conn.executescript(_SCHEMA)
    conn.commit()


def _event(row) -> LineupEvent:
    return LineupEvent(
        id=row[0],
        side=row[1],
        effective_at=datetime.fromisoformat(row[2]) if row[2] is not None else None,
        out_player_id=row[3],
        in_player_id=row[4],
    )


def fetch_events(conn: sqlite3.Connection, room_id: int) -> list[LineupEvent]:
    rows = conn.execute(
        "SELECT id, side, effective_at, out_player_id, in_player_id FROM private_room_lineup_events "
        "WHERE private_room_id = ? ORDER BY id",
        (room_id,),
    ).fetchall()
    return [_event(row) for row in rows]


def has_initial(conn: sqlite3.Connection, room_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM private_room_lineup_events WHERE private_room_id = ? AND effective_at IS NULL LIMIT 1",
        (room_id,),
    ).fetchone()
    return row is not None


def match_time(conn: sqlite3.Connection, match_id: int) -> Optional[datetime]:
    row = conn.execute(f"SELECT {MATCH_TIME_SQL} FROM matches WHERE id = ?", (match_id,)).fetchone()
    return datetime.fromisoformat(row[0]) if row is not None and row[0] is not None else None


def lineup_for_match(conn: sqlite3.Connection, match_id: int) -> Optional[dict[str, list[int]]]:
    """試合の時点の出場メンバー(大会の部屋で最初の出場メンバーがある場合だけ)。"""
    row = conn.execute(
        f"SELECT m.private_room_id, {MATCH_TIME_SQL} FROM matches m "
        "JOIN private_rooms r ON r.id = m.private_room_id WHERE m.id = ? AND r.tournament_id IS NOT NULL",
        (match_id,),
    ).fetchone()
    if row is None or row[1] is None:
        return None
    return lineup_rules.lineup_at(fetch_events(conn, row[0]), datetime.fromisoformat(row[1]))


def _player_names(conn: sqlite3.Connection) -> dict[int, str]:
    return {row[0]: row[1] for row in conn.execute("SELECT id, name FROM players")}


def _insert(conn: sqlite3.Connection, room_id: int, side: str, effective_at: Optional[str], out_id, in_id, now: str):
    conn.execute(
        "INSERT INTO private_room_lineup_events "
        "(private_room_id, side, effective_at, out_player_id, in_player_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (room_id, side, effective_at, out_id, in_id, now),
    )


def _check(conn: sqlite3.Connection, room_id: int) -> None:
    """書き込んだ後の記録全体を確かめる。誤りならLineupInputError(呼び出し元のwith connが取り消す)。"""
    lineup_rules.validate(fetch_events(conn, room_id), _player_names(conn))


def set_initial_lineup(conn: sqlite3.Connection, room_id: int, lineup: dict[str, list[int]]) -> None:
    """最初の出場メンバーを置き換える(コミットまで行う)。誤りがあれば何も保存しない。"""
    now = now_jst().isoformat()
    with conn:
        conn.execute(
            "DELETE FROM private_room_lineup_events WHERE private_room_id = ? AND effective_at IS NULL", (room_id,)
        )
        for side in lineup_rules.SIDES:
            for player_id in lineup.get(side, []):
                _insert(conn, room_id, side, None, None, player_id, now)
        if any(lineup.get(side) for side in lineup_rules.SIDES):
            _check(conn, room_id)
        else:
            # 最初の出場メンバーを消すなら、交代の記録も意味を持たないため消す
            conn.execute("DELETE FROM private_room_lineup_events WHERE private_room_id = ?", (room_id,))
    names = _player_names(conn)
    logger.info(
        "大会の部屋(private_rooms.id=%d)の最初の出場メンバーを保存しました: 自チーム=%s 相手=%s",
        room_id,
        [names.get(p, p) for p in lineup.get("mine", [])],
        [names.get(p, p) for p in lineup.get("opponent", [])],
    )


def replace_substitution(
    conn: sqlite3.Connection,
    room_id: int,
    old_effective_at: Optional[str],
    new_effective_at: str,
    pairs: list[tuple[str, int, int]],
) -> None:
    """交代(同じeffective_atの組)を置き換える。old_effective_atがNoneなら追加、pairsが空なら取り消し。

    pairsは(チーム, 抜ける人, 入る人)。記録全体に食い違いがあればLineupInputError(何も保存しない)。
    """
    for _, out_id, in_id in pairs:
        if out_id == in_id:
            raise LineupInputError("抜ける人と入る人に同じ人は選べません。")
    now = now_jst().isoformat()
    with conn:
        if old_effective_at is not None:
            deleted = conn.execute(
                "DELETE FROM private_room_lineup_events WHERE private_room_id = ? AND effective_at = ?",
                (room_id, old_effective_at),
            ).rowcount
            if not deleted:
                raise LineupInputError("その交代が見つかりません。ページを読み込み直してください。")
        for side, out_id, in_id in pairs:
            _insert(conn, room_id, side, new_effective_at, out_id, in_id, now)
        _check(conn, room_id)
    names = _player_names(conn)
    logger.info(
        "大会の部屋(private_rooms.id=%d)の交代を保存しました: %s -> %s %s",
        room_id,
        old_effective_at or "(新規)",
        new_effective_at,
        [f"{side}:{names.get(out_id, out_id)}->{names.get(in_id, in_id)}" for side, out_id, in_id in pairs] or "(取り消し)",
    )


def delete_substitution(conn: sqlite3.Connection, room_id: int, effective_at: str) -> None:
    """交代を取り消す。後の交代と食い違う場合はLineupInputError(何も消さない)。"""
    replace_substitution(conn, room_id, effective_at, effective_at, [])


def set_initial_from_match(conn: sqlite3.Connection, room_id: int, match_id: int) -> bool:
    """最初の出場メンバーがまだ無い大会の部屋で、部屋の最初の試合の出場者からそれを決める。

    陣営ごとに4人とも決まっている場合だけ、その陣営を入れる。入れたらTrue(コミットまで行う)。
    """
    room = conn.execute("SELECT tournament_id FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
    if room is None or room[0] is None or has_initial(conn, room_id):
        return False
    first = conn.execute(
        f"SELECT id FROM matches WHERE private_room_id = ? AND excluded = 0 ORDER BY {MATCH_TIME_SQL}, id LIMIT 1",
        (room_id,),
    ).fetchone()
    if first is None or first[0] != match_id:
        return False
    lineup: dict[str, list[int]] = {}
    for side in lineup_rules.SIDES:
        players = [
            row[0]
            for row in conn.execute(
                "SELECT player_id FROM match_participants WHERE match_id = ? AND side = ? ORDER BY slot",
                (match_id, side),
            )
        ]
        if len(players) == 4 and all(player is not None for player in players):
            lineup[side] = players
    if not lineup:
        return False
    try:
        set_initial_lineup(conn, room_id, lineup)
    except LineupInputError as exc:
        logger.warning("最初の試合の出場者から出場メンバーを決められませんでした: %s", exc)
        return False
    logger.info("大会の部屋(private_rooms.id=%d)の最初の出場メンバーを、最初の試合(matches.id=%d)の出場者から決めました", room_id, match_id)
    return True


def split_room_lineup(conn: sqlite3.Connection, room_id: int, new_room_id: int, from_match_id: int) -> None:
    """部屋を分けたとき(コミットは呼び出し元)。新しい部屋の最初の出場メンバーは、分けた試合の時点の
    出場メンバーにし、それより後の交代を新しい部屋へ移す。元の部屋の最後の試合より後に効く交代は
    元の部屋から消す(新しい部屋の最初の出場メンバーに含まれるか、新しい部屋へ移るため)。"""
    events = fetch_events(conn, room_id)
    split_at = match_time(conn, from_match_id)
    if not events or split_at is None:
        return
    lineup = lineup_rules.lineup_at(events, split_at)
    if lineup is None:
        return
    now = now_jst().isoformat()
    for side in lineup_rules.SIDES:
        for player_id in lineup[side]:
            _insert(conn, new_room_id, side, None, None, player_id, now)
    last_old = conn.execute(
        f"SELECT MAX({MATCH_TIME_SQL}) FROM matches WHERE private_room_id = ? AND id < ?", (room_id, from_match_id)
    ).fetchone()[0]
    last_old_at = datetime.fromisoformat(last_old) if last_old is not None else None
    for event in events:
        if event.is_initial:
            continue
        at = event.effective_at.replace(tzinfo=None)
        if at > split_at.replace(tzinfo=None):
            conn.execute("UPDATE private_room_lineup_events SET private_room_id = ? WHERE id = ?", (new_room_id, event.id))
        elif last_old_at is None or at > last_old_at.replace(tzinfo=None):
            conn.execute("DELETE FROM private_room_lineup_events WHERE id = ?", (event.id,))


def merge_room_lineups(conn: sqlite3.Connection, earlier_room_id: int, later_room_id: int, later_first_at: Optional[str]) -> None:
    """部屋をつなげたとき(コミットは呼び出し元)。後の部屋の交代を先の部屋へ移す。

    両方に出場メンバーがあれば、後の部屋の最初の出場メンバーを、先の部屋の最後の出場メンバーからの
    交代(後の部屋の最初の試合から)に置き換える。先の部屋に無ければ、後の部屋のものをそのまま使う。
    """
    later_events = fetch_events(conn, later_room_id)
    if not later_events:
        return
    earlier_events = fetch_events(conn, earlier_room_id)
    if not any(event.is_initial for event in earlier_events) or later_first_at is None:
        conn.execute(
            "UPDATE private_room_lineup_events SET private_room_id = ? WHERE private_room_id = ?",
            (earlier_room_id, later_room_id),
        )
        if any(event.is_initial for event in earlier_events):
            # 試合の無い後の部屋の最初の出場メンバーは要らない
            conn.execute(
                "DELETE FROM private_room_lineup_events WHERE id IN ({})".format(
                    ",".join(str(event.id) for event in later_events if event.is_initial) or "NULL"
                )
            )
        return
    final = lineup_rules.lineup_at(earlier_events, datetime.max) or {side: [] for side in lineup_rules.SIDES}
    later_initial = {side: [e.in_player_id for e in later_events if e.is_initial and e.side == side] for side in lineup_rules.SIDES}
    now = now_jst().isoformat()
    for side in lineup_rules.SIDES:
        for out_id, in_id in lineup_rules.diff_as_swaps(final[side], later_initial[side]):
            _insert(conn, earlier_room_id, side, later_first_at, out_id, in_id, now)
    conn.execute(
        "DELETE FROM private_room_lineup_events WHERE private_room_id = ? AND effective_at IS NULL", (later_room_id,)
    )
    conn.execute(
        "UPDATE private_room_lineup_events SET private_room_id = ? WHERE private_room_id = ?",
        (earlier_room_id, later_room_id),
    )

