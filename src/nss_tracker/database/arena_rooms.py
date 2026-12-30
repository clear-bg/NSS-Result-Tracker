"""アリーナの部屋(専用部屋のまとまり)と、途中のセッションの読み書き(Issue #569)。

/adminでアリーナを選んで作った専用部屋(private_rooms)に、保存する前のアリーナのセッションを
持たせる。1部屋=1セッション(14ラウンド)で、続けてもう1セット遊ぶときは新しい部屋を作る。

- **途中のセッションは`arena_sessions`には入れない。** `arena_sessions`は「8人・14ラウンドが
  すべて埋まったもの」だけのままにする(レート・戦績・並び順の推定が、途中の内容を
  数えてしまわないように)。ラウンドの勝利チームは`arena_room_rounds`に、埋まった分だけ持つ
- 参加者は部屋のメンバー(`private_room_members`)をそのまま使う。入力欄の並び順がアリーナの
  並び順(1番目が部屋主)になる
- `/arena?room=N`で保存すると`arena_sessions`に1件作り、`arena_rooms.session_id`で結び付ける。
  保存したセッションを削除すると結び付けが外れ、途中の状態に戻る(ラウンドの内容は残している)
- `discarded_at`は「記録しない」にした時刻。途中でやめたセッションを、途中の一覧・/adminの
  「続き」に出し続けないためのもの(部屋・試合の記録は残る)

`arena_rooms`に行がある部屋がアリーナの部屋。普通の専用部屋を探すSQLは`NOT_ARENA_SQL`で除く。
スキーマの作成はdb.connect()がensure_schema()を呼んで行う。このモジュールはdb.pyを
importしない(循環importを避けるため)。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence

from nss_tracker.arena import core
from nss_tracker.arena.core import ArenaInputError
from nss_tracker.database import arena as arena_db
from nss_tracker.database import room_members as room_member_db
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database.arena_rooms")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS arena_rooms (
    private_room_id INTEGER PRIMARY KEY REFERENCES private_rooms(id),
    held_at TEXT NOT NULL,          -- 開催日時(ISO8601, JST)。初期値は部屋を作った時刻
    memo TEXT,
    session_id INTEGER REFERENCES arena_sessions(id),  -- 保存したセッション。NULLなら途中
    discarded_at TEXT,              -- 「記録しない」にした時刻
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS arena_room_rounds (
    private_room_id INTEGER NOT NULL REFERENCES arena_rooms(private_room_id),
    round_no INTEGER NOT NULL CHECK (round_no BETWEEN 1 AND 14),
    winning_team INTEGER NOT NULL CHECK (winning_team IN (1, 2)),  -- 1=青、2=オレンジ
    PRIMARY KEY (private_room_id, round_no)
);
"""

# private_roomsをrとして読むSQLで、アリーナの部屋を除く条件
NOT_ARENA_SQL = "r.id NOT IN (SELECT private_room_id FROM arena_rooms)"


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


@dataclass(frozen=True)
class ArenaRoom:
    room_id: int
    title: Optional[str]
    created_at: datetime
    held_at: datetime
    memo: str
    session_id: Optional[int]
    discarded: bool
    winners: tuple[int, ...]  # 1ラウンド目から順の勝利チーム(0=未入力)
    match_count: int  # 部屋の記録対象の試合の数(途中で切り上げた試合を含む)
    last_match_at: Optional[datetime]

    @property
    def filled_rounds(self) -> int:
        return sum(1 for winner in self.winners if winner)

    @property
    def is_finished(self) -> bool:
        """14試合を終えたか(保存済み、14ラウンドが埋まった、部屋の試合が14件以上のどれか)。"""
        return (
            self.session_id is not None
            or self.filled_rounds == core.TOTAL_ROUNDS
            or self.match_count >= core.TOTAL_ROUNDS
        )


_SELECT = """
    SELECT a.*, r.title,
           (SELECT COUNT(*) FROM matches m WHERE m.private_room_id = r.id AND m.excluded = 0) AS match_count,
           (SELECT MAX(m.detected_at) FROM matches m WHERE m.private_room_id = r.id AND m.excluded = 0) AS last_match_at
    FROM arena_rooms a JOIN private_rooms r ON r.id = a.private_room_id
"""


def _from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> ArenaRoom:
    winners = [0] * core.TOTAL_ROUNDS
    for item in conn.execute(
        "SELECT round_no, winning_team FROM arena_room_rounds WHERE private_room_id = ?", (row["private_room_id"],)
    ):
        winners[item["round_no"] - 1] = item["winning_team"]
    return ArenaRoom(
        room_id=row["private_room_id"],
        title=row["title"],
        created_at=datetime.fromisoformat(row["created_at"]),
        held_at=datetime.fromisoformat(row["held_at"]),
        memo=row["memo"] or "",
        session_id=row["session_id"],
        discarded=row["discarded_at"] is not None,
        winners=tuple(winners),
        match_count=row["match_count"],
        last_match_at=datetime.fromisoformat(row["last_match_at"]) if row["last_match_at"] else None,
    )


def create(conn: sqlite3.Connection, room_id: int) -> None:
    """専用部屋をアリーナの部屋にする(コミットは呼び出し元)。"""
    now = now_jst().isoformat()
    conn.execute(
        "INSERT INTO arena_rooms (private_room_id, held_at, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (room_id, now, now, now),
    )


def fetch_room(conn: sqlite3.Connection, room_id: int) -> Optional[ArenaRoom]:
    """アリーナの部屋を返す。アリーナの部屋でなければNone。"""
    row = conn.execute(f"{_SELECT} WHERE a.private_room_id = ?", (room_id,)).fetchone()
    return _from_row(conn, row) if row else None


def fetch_unfinished_rooms(conn: sqlite3.Connection) -> list[ArenaRoom]:
    """まだ保存していない(「記録しない」にもしていない)部屋を新しい順に返す。"""
    rows = conn.execute(
        f"{_SELECT} WHERE a.session_id IS NULL AND a.discarded_at IS NULL ORDER BY a.private_room_id DESC"
    ).fetchall()
    return [_from_row(conn, row) for row in rows]


def fetch_room_id_of_session(conn: sqlite3.Connection, session_id: int) -> Optional[int]:
    """保存したセッションの元になった部屋。/arenaだけで入力したセッションならNone。"""
    row = conn.execute("SELECT private_room_id FROM arena_rooms WHERE session_id = ?", (session_id,)).fetchone()
    return row[0] if row else None


def check_member_count(count: int) -> None:
    if count != core.SLOT_COUNT:
        raise ArenaInputError(f"アリーナの部屋は、参加者{core.SLOT_COUNT}人を並び順どおりに入力してください(今は{count}人)。")


def _editable_room(conn: sqlite3.Connection, room_id: int) -> ArenaRoom:
    room = fetch_room(conn, room_id)
    if room is None:
        raise ArenaInputError("アリーナの部屋が見つかりません")
    if room.session_id is not None:
        raise ArenaInputError("この部屋のセッションは保存済みです")
    return room


def save_draft(
    conn: sqlite3.Connection, room_id: int, winners: Sequence[int], held_at: Optional[datetime], memo: str
) -> None:
    """途中の内容を保存する。held_atがNoneなら開催日時は変えない。保存済みの部屋はArenaInputError。"""
    _editable_room(conn, room_id)
    if len(winners) != core.TOTAL_ROUNDS or any(winner not in (0, core.BLUE, core.ORANGE) for winner in winners):
        raise ArenaInputError("勝利チームの値が正しくありません")
    with conn:
        conn.execute(
            "UPDATE arena_rooms SET held_at = COALESCE(?, held_at), memo = ?, updated_at = ? WHERE private_room_id = ?",
            (held_at.isoformat() if held_at else None, memo.strip() or None, now_jst().isoformat(), room_id),
        )
        conn.execute("DELETE FROM arena_room_rounds WHERE private_room_id = ?", (room_id,))
        conn.executemany(
            "INSERT INTO arena_room_rounds (private_room_id, round_no, winning_team) VALUES (?, ?, ?)",
            [(room_id, index + 1, winner) for index, winner in enumerate(winners) if winner],
        )


def save_as_session(
    conn: sqlite3.Connection, room_id: int, season_id: int, held_at: datetime, winners: Sequence[int], memo: str
) -> int:
    """部屋のセッションを保存してarena_sessions.idを返す。参加者は部屋のメンバーの並び順。"""
    save_draft(conn, room_id, winners, held_at, memo)
    members = room_member_db.fetch_room_members(conn, room_id)
    check_member_count(len(members))
    session_id = arena_db.save_session(
        conn, season_id, held_at, [member.player_id for member in members], winners, memo
    )
    with conn:
        conn.execute(
            "UPDATE arena_rooms SET session_id = ?, discarded_at = NULL, updated_at = ? WHERE private_room_id = ?",
            (session_id, now_jst().isoformat(), room_id),
        )
    logger.info("アリーナの部屋(private_rooms.id=%d)をセッション(id=%d)として保存しました", room_id, session_id)
    return session_id


def discard(conn: sqlite3.Connection, room_id: int) -> None:
    """途中のセッションを「記録しない」にする。部屋・試合・入力した内容は残す。"""
    _editable_room(conn, room_id)
    now = now_jst().isoformat()
    with conn:
        conn.execute(
            "UPDATE arena_rooms SET discarded_at = ?, updated_at = ? WHERE private_room_id = ?", (now, now, room_id)
        )
    logger.info("アリーナの部屋(private_rooms.id=%d)の途中のセッションを「記録しない」にしました", room_id)
