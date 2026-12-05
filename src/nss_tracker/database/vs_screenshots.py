"""専用部屋・大会のVS画面のスクリーンショットと試合の紐付け(Issue #525)。

`matches.vs_screenshot`にファイル名(`vs_screenshots.py`が保存したもの)を持つ。試合に持たせて
おくため、部屋を分ける・つなげる(Issue #513)ときも試合と一緒に動く。

残す試合:
- 大会本番の部屋: 全試合(入力が追いつかないときに後から確かめるため)
- 普通の専用部屋・大会練習の部屋: 部屋の最初の試合だけ(部屋の一覧のサムネイル用)
"""

import logging
import sqlite3
from typing import Optional

logger = logging.getLogger("nss_tracker.database")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """matchesテーブルにvs_screenshot列が無ければ足す(db.connect()から呼ばれる)。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(matches)").fetchall()}
    if columns and "vs_screenshot" not in columns:
        logger.info("matchesテーブルにvs_screenshot列を追加しています")
        conn.execute("ALTER TABLE matches ADD COLUMN vs_screenshot TEXT")
        conn.commit()


def should_store(conn: sqlite3.Connection, match_id: int) -> bool:
    """保存した試合のVS画面を残すかどうか。専用部屋の部屋に入った試合だけが対象。"""
    row = conn.execute(
        "SELECT m.room_type, m.private_room_id, r.tournament_id, r.tournament_kind "
        "FROM matches m LEFT JOIN private_rooms r ON r.id = m.private_room_id WHERE m.id = ?",
        (match_id,),
    ).fetchone()
    if row is None or row["room_type"] != "private" or row["private_room_id"] is None:
        return False
    if row["tournament_id"] is not None and row["tournament_kind"] == "main":
        return True
    first = conn.execute(
        "SELECT MIN(id) FROM matches WHERE private_room_id = ?", (row["private_room_id"],)
    ).fetchone()[0]
    return first == match_id


def set_screenshot(conn: sqlite3.Connection, match_id: int, name: str) -> None:
    with conn:
        conn.execute("UPDATE matches SET vs_screenshot = ? WHERE id = ?", (name, match_id))


def fetch_screenshot(conn: sqlite3.Connection, match_id: int) -> Optional[str]:
    row = conn.execute("SELECT vs_screenshot FROM matches WHERE id = ?", (match_id,)).fetchone()
    return row[0] if row is not None else None


# 部屋のサムネイル: 部屋の試合のうち、VS画面のある最初の試合のもの(fetch_private_rooms等の副問い合わせ)
ROOM_THUMBNAIL_SQL = (
    "(SELECT t.vs_screenshot FROM matches t WHERE t.private_room_id = r.id "
    "AND t.vs_screenshot IS NOT NULL ORDER BY t.id LIMIT 1)"
)
