"""大会・エントリーのSQLiteへの読み書き(Issue #518)。

テーブル:
- tournaments: 大会。大会ID(`code`、登録後は変えない)・名前・形式(4人チーム/2人タッグ)・
  主催者・メモ
- tournament_days: 本番の日程(1大会に0件以上。複数日に分かれる大会があるため)
- tournament_entries: エントリー(チーム/タッグ)。名前は任意(決まったときに付ける)。
  `is_mine`は自分のチームの印で、1大会に1つまで(部分UNIQUEインデックス)
- tournament_entry_members: エントリーのメンバー(プレイヤーDBのプレイヤー)と、
  この大会での出場スタイル(`play_style`: auto/both/leg)。同じ人は1つの大会で
  1つのエントリーにしか入れない(UNIQUE(tournament_id, player_id))

部屋(専用部屋のまとまり、Issue #506)との紐付けは`private_rooms`の列
(`tournament_id`・`tournament_kind`・`stage_name`)で持つ(db.pyのスキーマ・移行関数)。

入力の検証・出場スタイルの判断・チームの合計はnss_tracker.tournaments.core、
ページはweb/tournament_pages.py。外部キー制約は有効化していないため、削除は
関連する行もこのモジュールで消す。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from nss_tracker import players as player_rules
from nss_tracker.players import PeakRank
from nss_tracker.timeutil import now_jst
from nss_tracker.tournaments import core
from nss_tracker.tournaments.core import TournamentInput, TournamentInputError

logger = logging.getLogger("nss_tracker.database.tournaments")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tournaments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,      -- 大会ID(英小文字・数字・_、登録後は変えない。大会ごとのコードの名前に使う)
    name TEXT NOT NULL,
    entry_format TEXT NOT NULL CHECK (entry_format IN ('team4', 'tag2')),
    host_name TEXT,
    memo TEXT,                      -- ルールなど
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tournament_days (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id),
    starts_at TEXT NOT NULL,        -- 本番の開始日時(ISO8601, JST)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tournament_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id),
    name TEXT,                      -- チーム名・タッグ名。決まるまでNULL
    is_mine INTEGER NOT NULL DEFAULT 0 CHECK (is_mine IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_tournament_entries_mine
    ON tournament_entries(tournament_id) WHERE is_mine = 1;

CREATE TABLE IF NOT EXISTS tournament_entry_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES tournament_entries(id),
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id), -- 同じ大会での重複を防ぐために持つ
    player_id INTEGER NOT NULL REFERENCES players(id),
    play_style TEXT NOT NULL DEFAULT 'auto' CHECK (play_style IN ('auto', 'both', 'leg')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tournament_id, player_id)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """大会のテーブルが無ければ作る(db.connect()から呼ばれる)。"""
    conn.executescript(_SCHEMA)
    conn.commit()


def tables_with_match_id(conn: sqlite3.Connection) -> list[str]:
    """大会固有のテーブル(`tournament_<大会ID>_...`、Issue #522)のうち、match_id列を持つもの。

    試合の削除・試合IDのずらし(記録漏れ試合の追加、Issue #489)で一緒に扱うために使う。
    大会固有のコードをこの層から参照しなくて済むよう、テーブル定義から探す。
    """
    names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'tournament\\_%' ESCAPE '\\' ORDER BY name"
        )
    ]
    return [
        name for name in names if any(column[1] == "match_id" for column in conn.execute(f"PRAGMA table_info({name})"))
    ]


@dataclass(frozen=True)
class Tournament:
    id: int
    code: str
    name: str
    entry_format: str
    host_name: Optional[str]
    memo: Optional[str]
    days: tuple[datetime, ...]

    @property
    def format(self) -> core.EntryFormat:
        return core.FORMATS[self.entry_format]


@dataclass(frozen=True)
class EntryMember:
    id: int
    player_id: int
    name: str
    both_hands: Optional[PeakRank]
    leg_band: Optional[PeakRank]
    play_style: str


@dataclass(frozen=True)
class Entry:
    id: int
    name: Optional[str]
    is_mine: bool
    members: tuple[EntryMember, ...]


def _fetch_days(conn: sqlite3.Connection, tournament_id: int) -> tuple[datetime, ...]:
    return tuple(
        datetime.fromisoformat(row["starts_at"])
        for row in conn.execute(
            "SELECT starts_at FROM tournament_days WHERE tournament_id = ? ORDER BY starts_at", (tournament_id,)
        )
    )


def _row_to_tournament(conn: sqlite3.Connection, row: sqlite3.Row) -> Tournament:
    return Tournament(
        id=row["id"],
        code=row["code"],
        name=row["name"],
        entry_format=row["entry_format"],
        host_name=row["host_name"],
        memo=row["memo"],
        days=_fetch_days(conn, row["id"]),
    )


def fetch_tournaments(conn: sqlite3.Connection) -> list[Tournament]:
    return [_row_to_tournament(conn, row) for row in conn.execute("SELECT * FROM tournaments ORDER BY id")]


def fetch_tournament(conn: sqlite3.Connection, tournament_id: int) -> Optional[Tournament]:
    row = conn.execute("SELECT * FROM tournaments WHERE id = ?", (tournament_id,)).fetchone()
    return _row_to_tournament(conn, row) if row is not None else None


def _replace_days(conn: sqlite3.Connection, tournament_id: int, days: tuple[datetime, ...], now: str) -> None:
    conn.execute("DELETE FROM tournament_days WHERE tournament_id = ?", (tournament_id,))
    conn.executemany(
        "INSERT INTO tournament_days (tournament_id, starts_at, created_at, updated_at) VALUES (?, ?, ?, ?)",
        [(tournament_id, day.isoformat(), now, now) for day in days],
    )


def create_tournament(conn: sqlite3.Connection, code: str, tournament_input: TournamentInput) -> int:
    """大会を登録し、idを返す。大会IDが重なればTournamentInputError。"""
    code = core.validate_code(code)
    if conn.execute("SELECT 1 FROM tournaments WHERE code = ?", (code,)).fetchone() is not None:
        raise TournamentInputError(f"大会ID「{code}」は既に使われています。")
    now = now_jst().isoformat()
    with conn:
        cursor = conn.execute(
            "INSERT INTO tournaments (code, name, entry_format, host_name, memo, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                code,
                tournament_input.name,
                tournament_input.entry_format,
                tournament_input.host_name,
                tournament_input.memo,
                now,
                now,
            ),
        )
        _replace_days(conn, cursor.lastrowid, tournament_input.days, now)
    logger.info("大会を登録しました(tournaments.id=%d): %s (%s)", cursor.lastrowid, tournament_input.name, code)
    return cursor.lastrowid


def _entry_count(conn: sqlite3.Connection, tournament_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM tournament_entries WHERE tournament_id = ?", (tournament_id,)).fetchone()[0]


def update_tournament(conn: sqlite3.Connection, tournament_id: int, tournament_input: TournamentInput) -> None:
    """大会の名前・形式・主催者・メモ・日程を書き換える(大会IDは変えない)。

    形式は、エントリーがある間は変えられない(4人チームと2人タッグで人数の決まりが違うため)。
    """
    current = fetch_tournament(conn, tournament_id)
    if current is None:
        raise ValueError(f"tournaments.id={tournament_id} が見つかりません")
    if tournament_input.entry_format != current.entry_format and _entry_count(conn, tournament_id):
        raise TournamentInputError("エントリーがある間は形式を変えられません。")
    now = now_jst().isoformat()
    with conn:
        conn.execute(
            "UPDATE tournaments SET name = ?, entry_format = ?, host_name = ?, memo = ?, updated_at = ? WHERE id = ?",
            (
                tournament_input.name,
                tournament_input.entry_format,
                tournament_input.host_name,
                tournament_input.memo,
                now,
                tournament_id,
            ),
        )
        _replace_days(conn, tournament_id, tournament_input.days, now)
    logger.info("大会を更新しました(tournaments.id=%d): %s", tournament_id, tournament_input.name)


def count_linked_rooms(conn: sqlite3.Connection, tournament_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM private_rooms WHERE tournament_id = ?", (tournament_id,)).fetchone()[0]


def delete_tournament(conn: sqlite3.Connection, tournament_id: int) -> None:
    """大会を日程・エントリーごと削除する。紐付いた部屋があればTournamentInputError。"""
    current = fetch_tournament(conn, tournament_id)
    if current is None:
        raise ValueError(f"tournaments.id={tournament_id} が見つかりません")
    if count_linked_rooms(conn, tournament_id):
        raise TournamentInputError("この大会に紐付いた部屋があるため削除できません。先に部屋の紐付けを外してください。")
    with conn:
        conn.execute("DELETE FROM tournament_entry_members WHERE tournament_id = ?", (tournament_id,))
        conn.execute("DELETE FROM tournament_entries WHERE tournament_id = ?", (tournament_id,))
        conn.execute("DELETE FROM tournament_days WHERE tournament_id = ?", (tournament_id,))
        conn.execute("DELETE FROM tournaments WHERE id = ?", (tournament_id,))
    logger.info("大会を削除しました(tournaments.id=%d): %s (%s)", tournament_id, current.name, current.code)


def fetch_entries(conn: sqlite3.Connection, tournament_id: int) -> list[Entry]:
    """エントリーをメンバー(プレイヤーDBの名前・最高ランク付き)と一緒に登録順で返す。"""
    members: dict[int, list[EntryMember]] = {}
    rows = conn.execute(
        "SELECT m.id, m.entry_id, m.player_id, m.play_style, p.name, p.both_rank_tier, p.both_rank_value, "
        "p.leg_rank_tier, p.leg_rank_value FROM tournament_entry_members m JOIN players p ON p.id = m.player_id "
        "WHERE m.tournament_id = ? ORDER BY m.id",
        (tournament_id,),
    )
    for row in rows:
        members.setdefault(row["entry_id"], []).append(
            EntryMember(
                id=row["id"],
                player_id=row["player_id"],
                name=row["name"],
                both_hands=player_rules.peak_rank_from_columns(row["both_rank_tier"], row["both_rank_value"]),
                leg_band=player_rules.peak_rank_from_columns(row["leg_rank_tier"], row["leg_rank_value"]),
                play_style=row["play_style"],
            )
        )
    return [
        Entry(id=row["id"], name=row["name"], is_mine=bool(row["is_mine"]), members=tuple(members.get(row["id"], [])))
        for row in conn.execute("SELECT * FROM tournament_entries WHERE tournament_id = ? ORDER BY id", (tournament_id,))
    ]


def _fetch_entry_row(conn: sqlite3.Connection, tournament_id: int, entry_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM tournament_entries WHERE id = ? AND tournament_id = ?", (entry_id, tournament_id)
    ).fetchone()
    if row is None:
        raise ValueError(f"tournament_entries.id={entry_id} (tournaments.id={tournament_id}) が見つかりません")
    return row


def _set_mine(conn: sqlite3.Connection, tournament_id: int, entry_id: int, is_mine: bool) -> None:
    """自分のチームの印を付け外しする。付けるときは同じ大会の他のエントリーから外す。"""
    if is_mine:
        conn.execute(
            "UPDATE tournament_entries SET is_mine = 0 WHERE tournament_id = ? AND id != ?", (tournament_id, entry_id)
        )
    conn.execute("UPDATE tournament_entries SET is_mine = ? WHERE id = ?", (int(is_mine), entry_id))


def create_entry(conn: sqlite3.Connection, tournament_id: int, name: Optional[str], is_mine: bool) -> int:
    if fetch_tournament(conn, tournament_id) is None:
        raise ValueError(f"tournaments.id={tournament_id} が見つかりません")
    now = now_jst().isoformat()
    with conn:
        cursor = conn.execute(
            "INSERT INTO tournament_entries (tournament_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (tournament_id, name, now, now),
        )
        _set_mine(conn, tournament_id, cursor.lastrowid, is_mine)
    logger.info("エントリーを追加しました(tournaments.id=%d, tournament_entries.id=%d): %s", tournament_id, cursor.lastrowid, name)
    return cursor.lastrowid


def update_entry(
    conn: sqlite3.Connection,
    tournament_id: int,
    entry_id: int,
    *,
    name: Optional[str],
    is_mine: bool,
    play_styles: dict[int, str],
    removed_member_ids: set[int],
) -> None:
    """エントリーの名前・自分のチームの印・メンバーの出場スタイルを書き換え、外すメンバーを外す。"""
    _fetch_entry_row(conn, tournament_id, entry_id)
    for style in play_styles.values():
        if style not in core.PLAY_STYLES:
            raise TournamentInputError("出場スタイルが正しくありません。")
    member_ids = {
        row["id"] for row in conn.execute("SELECT id FROM tournament_entry_members WHERE entry_id = ?", (entry_id,))
    }
    now = now_jst().isoformat()
    with conn:
        conn.execute("UPDATE tournament_entries SET name = ?, updated_at = ? WHERE id = ?", (name, now, entry_id))
        _set_mine(conn, tournament_id, entry_id, is_mine)
        for member_id, style in play_styles.items():
            if member_id in member_ids:
                conn.execute(
                    "UPDATE tournament_entry_members SET play_style = ?, updated_at = ? WHERE id = ?",
                    (style, now, member_id),
                )
        for member_id in removed_member_ids & member_ids:
            conn.execute("DELETE FROM tournament_entry_members WHERE id = ?", (member_id,))
    logger.info(
        "エントリーを更新しました(tournament_entries.id=%d): name=%s 自分のチーム=%s 外したメンバー=%d人",
        entry_id,
        name,
        is_mine,
        len(removed_member_ids & member_ids),
    )


def add_entry_member(conn: sqlite3.Connection, tournament_id: int, entry_id: int, display_name: str) -> int:
    """名前またはエイリアスでプレイヤーを探し、エントリーのメンバーに加える。"""
    from nss_tracker.database import players as player_db

    tournament = fetch_tournament(conn, tournament_id)
    if tournament is None:
        raise ValueError(f"tournaments.id={tournament_id} が見つかりません")
    _fetch_entry_row(conn, tournament_id, entry_id)
    if not display_name.strip():
        raise TournamentInputError("加えるプレイヤーの名前を入力してください。")
    player_id = player_db.find_player_id_by_display_name(conn, display_name)
    if player_id is None:
        raise TournamentInputError(f"「{display_name.strip()}」はプレイヤーDBにいません。先にプレイヤーを登録してください。")
    count = conn.execute("SELECT COUNT(*) FROM tournament_entry_members WHERE entry_id = ?", (entry_id,)).fetchone()[0]
    if count >= tournament.format.max_members:
        raise TournamentInputError(f"{tournament.format.label}のメンバーは{tournament.format.max_members}人までです。")
    existing = conn.execute(
        "SELECT e.name FROM tournament_entry_members m JOIN tournament_entries e ON e.id = m.entry_id "
        "WHERE m.tournament_id = ? AND m.player_id = ?",
        (tournament_id, player_id),
    ).fetchone()
    player_name = conn.execute("SELECT name FROM players WHERE id = ?", (player_id,)).fetchone()["name"]
    if existing is not None:
        raise TournamentInputError(
            f"「{player_name}」は既にこの大会のエントリー「{existing['name'] or '（名前未設定）'}」に入っています。"
        )
    now = now_jst().isoformat()
    with conn:
        cursor = conn.execute(
            "INSERT INTO tournament_entry_members (entry_id, tournament_id, player_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (entry_id, tournament_id, player_id, now, now),
        )
    logger.info("エントリー(tournament_entries.id=%d)に%sを加えました", entry_id, player_name)
    return cursor.lastrowid


def delete_entry(conn: sqlite3.Connection, tournament_id: int, entry_id: int) -> None:
    row = _fetch_entry_row(conn, tournament_id, entry_id)
    with conn:
        conn.execute("DELETE FROM tournament_entry_members WHERE entry_id = ?", (entry_id,))
        # Issue #529: 部屋の対戦の組み合わせ・試合の陣営のエントリーからも外す
        conn.execute("DELETE FROM private_room_side_entries WHERE entry_id = ?", (entry_id,))
        conn.execute("DELETE FROM match_side_entries WHERE entry_id = ?", (entry_id,))
        conn.execute("DELETE FROM tournament_entries WHERE id = ?", (entry_id,))
    logger.info("エントリーを削除しました(tournament_entries.id=%d): %s", entry_id, row["name"])


def available_player_names(conn: sqlite3.Connection, tournament_id: int) -> list[str]:
    """この大会のどのエントリーにも入っていないプレイヤーの名前(メンバー追加の候補)。"""
    return [
        row["name"]
        for row in conn.execute(
            "SELECT name FROM players WHERE id NOT IN "
            "(SELECT player_id FROM tournament_entry_members WHERE tournament_id = ?) ORDER BY name_key",
            (tournament_id,),
        )
    ]

