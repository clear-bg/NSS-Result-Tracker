"""アリーナ(シーズン・セッション)のSQLiteへの読み書き(Issue #553)。

テーブル:
- arena_seasons: レートを区切る期間。進行中(`is_active=1`)は常に1つまで(部分UNIQUEインデックス)。
  開始日・終了日は日付(終了日がNULLなら終わりが決まっていない)
- arena_sessions: 1回のアリーナ(8人・14ラウンド)。記録先のシーズン・開催日時・メモ
- arena_session_players: セッションの参加者(スロット0〜7 → プレイヤーDBのプレイヤー)
- arena_rounds: ラウンドごとの勝利チーム(1=青、2=オレンジ)

**勝数・順位・レートは保存しない。** いずれもラウンドの結果から決まるため、読むたびに
`nss_tracker.arena.core`で求める(セッションを削除・修正すれば、レートも推移もそのまま直る)。
元のNSS-Order-Estimatorが持っていた論理削除(`is_deleted`)も持たず、削除は行を消す
(このリポジトリの他のテーブルと同じ)。

外部キー制約は有効化していないため、削除は関連する行もこのモジュールで消す。
アリーナのセッションに入っているプレイヤーは、プレイヤーDBから削除できない(`players.delete_player`)。

ここに入るのは8人・14ラウンドが埋まったセッションだけ。アリーナの部屋の途中のセッションは
`arena_rooms.py`(Issue #569)が別のテーブルに持つ。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional, Sequence

from nss_tracker.arena import core
from nss_tracker.arena.core import ArenaInputError, SeasonPeriod, SessionResult, Standing
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database.arena")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS arena_seasons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    start_date TEXT NOT NULL,       -- 開始日(YYYY-MM-DD)
    end_date TEXT,                  -- 終了日(YYYY-MM-DD)。決まっていなければNULL
    is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_arena_seasons_active ON arena_seasons(is_active) WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS arena_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id INTEGER NOT NULL REFERENCES arena_seasons(id),
    held_at TEXT NOT NULL,          -- 開催日時(ISO8601, JST)
    memo TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS arena_session_players (
    session_id INTEGER NOT NULL REFERENCES arena_sessions(id),
    slot INTEGER NOT NULL CHECK (slot BETWEEN 0 AND 7),  -- 0が部屋主
    player_id INTEGER NOT NULL REFERENCES players(id),
    PRIMARY KEY (session_id, slot),
    UNIQUE (session_id, player_id)
);

CREATE INDEX IF NOT EXISTS idx_arena_session_players_player ON arena_session_players(player_id);

CREATE TABLE IF NOT EXISTS arena_rounds (
    session_id INTEGER NOT NULL REFERENCES arena_sessions(id),
    round_no INTEGER NOT NULL CHECK (round_no BETWEEN 1 AND 14),
    winning_team INTEGER NOT NULL CHECK (winning_team IN (1, 2)),  -- 1=青、2=オレンジ
    PRIMARY KEY (session_id, round_no)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


# --- シーズン ---


@dataclass(frozen=True)
class Season:
    id: int
    name: str
    start_date: date
    end_date: Optional[date]
    is_active: bool
    session_count: int


def _season_from_row(row: sqlite3.Row) -> Season:
    return Season(
        id=row["id"],
        name=row["name"],
        start_date=date.fromisoformat(row["start_date"]),
        end_date=date.fromisoformat(row["end_date"]) if row["end_date"] else None,
        is_active=bool(row["is_active"]),
        session_count=row["session_count"],
    )


_SEASON_SELECT = (
    "SELECT s.*, (SELECT COUNT(*) FROM arena_sessions x WHERE x.season_id = s.id) AS session_count FROM arena_seasons s"
)


def fetch_seasons(conn: sqlite3.Connection) -> list[Season]:
    """全シーズンを新しい順(IDの降順)に返す。"""
    return [_season_from_row(row) for row in conn.execute(f"{_SEASON_SELECT} ORDER BY s.id DESC")]


def fetch_season(conn: sqlite3.Connection, season_id: int) -> Optional[Season]:
    row = conn.execute(f"{_SEASON_SELECT} WHERE s.id = ?", (season_id,)).fetchone()
    return _season_from_row(row) if row else None


def fetch_active_season(conn: sqlite3.Connection) -> Optional[Season]:
    row = conn.execute(f"{_SEASON_SELECT} WHERE s.is_active = 1").fetchone()
    return _season_from_row(row) if row else None


def start_new_season(conn: sqlite3.Connection, today: Optional[date] = None) -> Season:
    """新しいシーズン(「Season{通し番号}」)を始めて進行中にする。

    今の進行中のシーズンは終了日を入れて終える(日付の決め方は`core.next_season_dates`)。
    シーズンが1つも無いときは今日から始まる最初のシーズンを作る。
    """
    today = today or now_jst().date()
    now = now_jst().isoformat()
    active = fetch_active_season(conn)
    previous_end, start = core.next_season_dates(active.start_date if active else None, today)
    with conn:
        if active is not None:
            conn.execute(
                "UPDATE arena_seasons SET is_active = 0, end_date = ?, updated_at = ? WHERE id = ?",
                (previous_end.isoformat(), now, active.id),
            )
        count = conn.execute("SELECT COUNT(*) FROM arena_seasons").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO arena_seasons (name, start_date, end_date, is_active, created_at, updated_at) "
            "VALUES (?, ?, NULL, 1, ?, ?)",
            (f"Season{count + 1}", start.isoformat(), now, now),
        )
    season = fetch_season(conn, cursor.lastrowid)
    logger.info("アリーナの新しいシーズンを始めました: %s(%s〜)", season.name, season.start_date)
    return season


def ensure_first_season(conn: sqlite3.Connection, today: Optional[date] = None) -> Season:
    """進行中のシーズンを返す。シーズンが1つも無ければ最初のシーズンを作る。

    シーズンはあるが進行中のものが無い場合は作らず、ArenaInputErrorにする
    (どれを進行中にするかはシーズン管理で選ぶ)。
    """
    active = fetch_active_season(conn)
    if active is not None:
        return active
    if conn.execute("SELECT COUNT(*) FROM arena_seasons").fetchone()[0] == 0:
        return start_new_season(conn, today)
    raise ArenaInputError("進行中のシーズンがありません。シーズン管理で進行中のシーズンを選んでください")


def set_active_season(conn: sqlite3.Connection, season_id: int) -> None:
    """指定したシーズンを進行中にする(他のシーズンは進行中でなくなる。期間は変えない)。"""
    if fetch_season(conn, season_id) is None:
        raise ValueError(f"arena_seasons.id={season_id} が見つかりません")
    now = now_jst().isoformat()
    with conn:
        conn.execute("UPDATE arena_seasons SET is_active = 0, updated_at = ? WHERE is_active = 1", (now,))
        conn.execute("UPDATE arena_seasons SET is_active = 1, updated_at = ? WHERE id = ?", (now, season_id))


def update_season(
    conn: sqlite3.Connection, season_id: int, name: str, start_date: date, end_date: Optional[date]
) -> None:
    """シーズンの名前・期間を直す。他のシーズンと期間が重なる場合はArenaInputError。"""
    if fetch_season(conn, season_id) is None:
        raise ValueError(f"arena_seasons.id={season_id} が見つかりません")
    name = name.strip()
    if not name:
        raise ArenaInputError("シーズンの名前を入力してください")
    core.validate_season_period(
        SeasonPeriod(season_id, start_date, end_date),
        [SeasonPeriod(season.id, season.start_date, season.end_date) for season in fetch_seasons(conn)],
    )
    with conn:
        conn.execute(
            "UPDATE arena_seasons SET name = ?, start_date = ?, end_date = ?, updated_at = ? WHERE id = ?",
            (name, start_date.isoformat(), end_date.isoformat() if end_date else None, now_jst().isoformat(), season_id),
        )


def can_delete_season(season: Season, seasons: Sequence[Season]) -> bool:
    """削除できるのは、最新のシーズンで、進行中でなく、セッションが1件も無いものだけ。

    元の実装は「最新で進行中でない」だけだったが、セッションのあるシーズンを消すと
    そのセッションの記録先が無くなるため、セッションが無いことも条件に足した。
    """
    latest = max(seasons, key=lambda item: item.id, default=None)
    return latest is not None and season.id == latest.id and not season.is_active and season.session_count == 0


def delete_season(conn: sqlite3.Connection, season_id: int) -> None:
    season = fetch_season(conn, season_id)
    if season is None:
        raise ValueError(f"arena_seasons.id={season_id} が見つかりません")
    if not can_delete_season(season, fetch_seasons(conn)):
        raise ArenaInputError(
            f"「{season.name}」は削除できません(削除できるのは、最新で、進行中でなく、セッションの無いシーズンだけです)"
        )
    with conn:
        conn.execute("DELETE FROM arena_seasons WHERE id = ?", (season_id,))
    logger.info("アリーナのシーズンを削除しました: %s", season.name)


# --- セッション ---


@dataclass(frozen=True)
class SessionPlayer:
    slot: int
    player_id: int
    name: str
    wins: int
    rank: int


@dataclass(frozen=True)
class ArenaSession:
    id: int
    season_id: int
    held_at: datetime
    memo: str
    winners: tuple[int, ...]  # 1ラウンド目から順の勝利チーム
    players: tuple[SessionPlayer, ...]  # スロット順

    @property
    def host(self) -> SessionPlayer:
        return self.players[0]

    def result(self) -> SessionResult:
        return SessionResult(self.id, self.held_at, {player.player_id: player.wins for player in self.players})


def _check_session(
    conn: sqlite3.Connection, season_id: int, player_ids: Sequence[Optional[int]], winners: Sequence[int]
) -> None:
    core.validate_session(player_ids, winners)
    if fetch_season(conn, season_id) is None:
        raise ArenaInputError("記録先のシーズンが見つかりません")
    known = {
        row["id"]
        for row in conn.execute(
            f"SELECT id FROM players WHERE id IN ({','.join('?' * len(player_ids))})", tuple(player_ids)
        )
    }
    if len(known) != len(player_ids):
        raise ArenaInputError("プレイヤーDBに無いプレイヤーが含まれています")


def _insert_details(
    conn: sqlite3.Connection, session_id: int, player_ids: Sequence[Optional[int]], winners: Sequence[int]
) -> None:
    conn.executemany(
        "INSERT INTO arena_session_players (session_id, slot, player_id) VALUES (?, ?, ?)",
        [(session_id, slot, player_id) for slot, player_id in enumerate(player_ids)],
    )
    conn.executemany(
        "INSERT INTO arena_rounds (session_id, round_no, winning_team) VALUES (?, ?, ?)",
        [(session_id, index + 1, winner) for index, winner in enumerate(winners)],
    )


def save_session(
    conn: sqlite3.Connection,
    season_id: int,
    held_at: datetime,
    player_ids: Sequence[Optional[int]],
    winners: Sequence[int],
    memo: str = "",
) -> int:
    """セッションを保存してIDを返す。`player_ids`はスロット順の8人、`winners`は14ラウンド分。"""
    _check_session(conn, season_id, player_ids, winners)
    now = now_jst().isoformat()
    with conn:
        cursor = conn.execute(
            "INSERT INTO arena_sessions (season_id, held_at, memo, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (season_id, held_at.isoformat(), memo.strip() or None, now, now),
        )
        session_id = cursor.lastrowid
        _insert_details(conn, session_id, player_ids, winners)
    logger.info("アリーナのセッションを保存しました: id=%d season_id=%d held_at=%s", session_id, season_id, held_at)
    return session_id


def _load_sessions(conn: sqlite3.Connection, where: str, params: tuple) -> list[ArenaSession]:
    rows = conn.execute(f"SELECT * FROM arena_sessions {where}", params).fetchall()
    if not rows:
        return []
    ids = tuple(row["id"] for row in rows)
    marks = ",".join("?" * len(ids))
    winners: dict[int, list[int]] = {session_id: [0] * core.TOTAL_ROUNDS for session_id in ids}
    for row in conn.execute(f"SELECT * FROM arena_rounds WHERE session_id IN ({marks})", ids):
        winners[row["session_id"]][row["round_no"] - 1] = row["winning_team"]
    slots: dict[int, list[tuple[int, int, str]]] = {session_id: [] for session_id in ids}
    for row in conn.execute(
        "SELECT sp.session_id, sp.slot, sp.player_id, p.name FROM arena_session_players sp "
        f"LEFT JOIN players p ON p.id = sp.player_id WHERE sp.session_id IN ({marks}) ORDER BY sp.slot",
        ids,
    ):
        slots[row["session_id"]].append((row["slot"], row["player_id"], row["name"] or "?"))
    sessions = []
    for row in rows:
        wins = core.count_wins(winners[row["id"]])
        by_slot = slots[row["id"]]
        ranks = core.rank_by_wins([wins[slot] for slot, _, _ in by_slot])
        sessions.append(
            ArenaSession(
                id=row["id"],
                season_id=row["season_id"],
                held_at=datetime.fromisoformat(row["held_at"]),
                memo=row["memo"] or "",
                winners=tuple(winners[row["id"]]),
                players=tuple(
                    SessionPlayer(slot, player_id, name, wins[slot], rank)
                    for (slot, player_id, name), rank in zip(by_slot, ranks)
                ),
            )
        )
    return sessions


def fetch_sessions(conn: sqlite3.Connection, season_id: Optional[int] = None) -> list[ArenaSession]:
    """セッションを新しい順(開催日時→ID)に返す。`season_id`がNoneなら全期間。"""
    if season_id is None:
        sessions = _load_sessions(conn, "", ())
    else:
        sessions = _load_sessions(conn, "WHERE season_id = ?", (season_id,))
    return sorted(sessions, key=lambda item: (item.held_at, item.id), reverse=True)


def fetch_session(conn: sqlite3.Connection, session_id: int) -> Optional[ArenaSession]:
    sessions = _load_sessions(conn, "WHERE id = ?", (session_id,))
    return sessions[0] if sessions else None


def update_session_memo(conn: sqlite3.Connection, session_id: int, memo: str) -> None:
    with conn:
        cursor = conn.execute(
            "UPDATE arena_sessions SET memo = ?, updated_at = ? WHERE id = ?",
            (memo.strip() or None, now_jst().isoformat(), session_id),
        )
    if cursor.rowcount == 0:
        raise ValueError(f"arena_sessions.id={session_id} が見つかりません")


def update_session(
    conn: sqlite3.Connection,
    session_id: int,
    season_id: int,
    held_at: datetime,
    player_ids: Sequence[Optional[int]],
    winners: Sequence[int],
) -> None:
    """保存した回の参加者・勝利チーム・開催日時・記録先を直す(Issue #580)。

    アリーナの部屋から保存した回では、参加者は直せない(部屋のメンバーと食い違うため、ユーザーとの
    相談で決定)。部屋に残っている勝利チーム・開催日時も同じ内容に揃える(配信画面の枠は部屋の
    値を出しており、削除すると部屋の途中の状態に戻るため)。
    """
    before = fetch_session(conn, session_id)
    if before is None:
        raise ValueError(f"arena_sessions.id={session_id} が見つかりません")
    _check_session(conn, season_id, player_ids, winners)
    room = conn.execute("SELECT private_room_id FROM arena_rooms WHERE session_id = ?", (session_id,)).fetchone()
    before_ids = [player.player_id for player in before.players]
    if room is not None and list(player_ids) != before_ids:
        raise ArenaInputError("アリーナの部屋から保存した回の名前は直せません")
    now = now_jst().isoformat()
    with conn:
        conn.execute(
            "UPDATE arena_sessions SET season_id = ?, held_at = ?, updated_at = ? WHERE id = ?",
            (season_id, held_at.isoformat(), now, session_id),
        )
        conn.execute("DELETE FROM arena_session_players WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM arena_rounds WHERE session_id = ?", (session_id,))
        _insert_details(conn, session_id, player_ids, winners)
        if room is not None:
            conn.execute(
                "UPDATE arena_rooms SET held_at = ?, updated_at = ? WHERE private_room_id = ?",
                (held_at.isoformat(), now, room[0]),
            )
            conn.execute("DELETE FROM arena_room_rounds WHERE private_room_id = ?", (room[0],))
            conn.executemany(
                "INSERT INTO arena_room_rounds (private_room_id, round_no, winning_team) VALUES (?, ?, ?)",
                [(room[0], index + 1, winner) for index, winner in enumerate(winners)],
            )
    # 後から追えるよう、直す前の内容を残す(delete_sessionと同じ考え方)
    logger.info(
        "アリーナのセッションを直しました: id=%d (直す前: season_id=%d held_at=%s players=%s winners=%s)",
        session_id,
        before.season_id,
        before.held_at,
        before_ids,
        list(before.winners),
    )


def delete_session(conn: sqlite3.Connection, session_id: int) -> None:
    """セッションを参加者・ラウンドごと削除する。レートは読むたびに求めるため、削除はそのまま反映される。"""
    session = fetch_session(conn, session_id)
    if session is None:
        raise ValueError(f"arena_sessions.id={session_id} が見つかりません")
    with conn:
        conn.execute("DELETE FROM arena_rounds WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM arena_session_players WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM arena_sessions WHERE id = ?", (session_id,))
        # Issue #569: アリーナの部屋から保存したセッションなら、部屋を途中の状態に戻す
        conn.execute("UPDATE arena_rooms SET session_id = NULL WHERE session_id = ?", (session_id,))
    # 削除後に内容を追えるよう、消した内容を残す(db.delete_matchと同じ考え方)
    logger.info(
        "アリーナのセッションを削除しました: id=%d season_id=%d held_at=%s players=%s winners=%s",
        session.id,
        session.season_id,
        session.held_at,
        [player.player_id for player in session.players],
        list(session.winners),
    )


# --- レート ---


def fetch_standings(conn: sqlite3.Connection, season_id: Optional[int] = None) -> dict[int, Standing]:
    """プレイヤーごとの成績(レート・セッション数・勝数・推移)。`season_id`がNoneなら全期間。

    保存した値ではなく、対象のセッションを古い順に当てはめ直して求める(`core.replay`)。
    """
    return core.replay(session.result() for session in fetch_sessions(conn, season_id))

