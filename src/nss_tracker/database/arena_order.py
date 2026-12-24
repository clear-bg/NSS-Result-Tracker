"""並び順の観測データの保存(Issue #557)。

- **アリーナのセッションの並び(スロット順)は、ここには保存しない。** セッションそのものが
  並びの記録なので、読むたびに`arena_session_players`から取り出す(`fetch_lineups`)。セッションを
  削除すれば、その並びも推定から外れる(元のNSS-Order-Estimatorは保存時にペアの回数を足し込んで
  いたため、セッションを削除しても推定に残っていた。レート(Issue #553)と同じ考え方で直した)
- アリーナ以外の部屋で見た並びは、手で記録する(`arena_order_observations`)。取り消しは行を消す
- ペアの回数の表(元の`SequencePairs`)は持たない。並びから読むたびに数える(`arena.order.count_pairs`)
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence

from nss_tracker.arena import order
from nss_tracker.database import arena as arena_db
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database")

SOURCE_ARENA = "arena"
SOURCE_MANUAL = "manual"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS arena_order_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 並び(positionが0の人が部屋主)
CREATE TABLE IF NOT EXISTS arena_order_observation_players (
    observation_id INTEGER NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 0),
    player_id INTEGER NOT NULL,
    PRIMARY KEY (observation_id, position),
    UNIQUE (observation_id, player_id)
);

CREATE INDEX IF NOT EXISTS idx_arena_order_observation_players_player
    ON arena_order_observation_players (player_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


@dataclass(frozen=True)
class Lineup:
    """観測した並び1件。"""

    source: str  # SOURCE_ARENA(アリーナのセッション) / SOURCE_MANUAL(手で記録)
    source_id: int  # セッションのID、または観測のID
    observed_at: datetime
    player_ids: tuple[int, ...]  # 先頭が部屋主
    names: tuple[str, ...]


def add_observation(conn: sqlite3.Connection, player_ids: Sequence[int], observed_at: Optional[datetime] = None) -> int:
    """手で見た並びを記録し、idを返す。人数・重複の誤りはOrderInputError。"""
    order.validate_lineup(player_ids)
    now = now_jst()
    with conn:
        cursor = conn.execute(
            "INSERT INTO arena_order_observations (observed_at, created_at) VALUES (?, ?)",
            ((observed_at or now).isoformat(), now.isoformat()),
        )
        conn.executemany(
            "INSERT INTO arena_order_observation_players (observation_id, position, player_id) VALUES (?, ?, ?)",
            [(cursor.lastrowid, position, player_id) for position, player_id in enumerate(player_ids)],
        )
    logger.info("並び順の観測を記録しました: id=%d players=%s", cursor.lastrowid, list(player_ids))
    return cursor.lastrowid


def delete_observation(conn: sqlite3.Connection, observation_id: int) -> bool:
    """手で記録した観測を取り消す。あればTrue。"""
    with conn:
        conn.execute("DELETE FROM arena_order_observation_players WHERE observation_id = ?", (observation_id,))
        cursor = conn.execute("DELETE FROM arena_order_observations WHERE id = ?", (observation_id,))
    if cursor.rowcount:
        logger.info("並び順の観測を取り消しました: id=%d", observation_id)
    return bool(cursor.rowcount)


def fetch_lineups(conn: sqlite3.Connection) -> list[Lineup]:
    """推定に使うすべての並び(アリーナのセッション+手で記録した観測)を新しい順に返す。"""
    lineups = [
        Lineup(
            SOURCE_ARENA,
            session.id,
            session.held_at,
            tuple(player.player_id for player in session.players),
            tuple(player.name for player in session.players),
        )
        for session in arena_db.fetch_sessions(conn)
    ]
    rows = conn.execute(
        "SELECT o.id, o.observed_at, op.player_id, COALESCE(p.name, '?') AS name "
        "FROM arena_order_observations o "
        "JOIN arena_order_observation_players op ON op.observation_id = o.id "
        "LEFT JOIN players p ON p.id = op.player_id "
        "ORDER BY o.id, op.position"
    ).fetchall()
    grouped: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(row["id"], []).append(row)
    for observation_id, members in grouped.items():
        lineups.append(
            Lineup(
                SOURCE_MANUAL,
                observation_id,
                datetime.fromisoformat(members[0]["observed_at"]),
                tuple(row["player_id"] for row in members),
                tuple(row["name"] for row in members),
            )
        )
    return sorted(lineups, key=lambda item: (item.observed_at, item.source, item.source_id), reverse=True)
