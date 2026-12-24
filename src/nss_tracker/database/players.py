"""プレイヤーDB(Issue #517)のSQLiteへの読み書き。

専用部屋・大会でのみ使う名簿で、手動で入力する(入力の検証・名前の照合キー・
並び順はnss_tracker.players、ページはweb/player_pages.py)。野良の記録とは
結び付けず、プレイヤーごとの得点数・アシスト数も持たない(得点・アシストの集計は
専用部屋・大会の中でだけ行う)。

テーブル:
- players: プレイヤー。名前・両手/レッグバンドの最高ランク(帯+整数、どちらも任意)・メモ。
  Issue #528で、専用部屋の設定画面から最高ランク無しで追加できるよう、どちらか一方を
  必須にする制約を外した(既存DBはテーブルを作り直す、_migrate_players_rank_optional)
- player_aliases: エイリアス(ゲーム内の表示名)。1人に複数付けられる。登録元
  (`source`)が`manual`(手で追加)か`ocr`(誤読した表示名から追加、#521)かを持つ

名前・エイリアスの照合キー(`name_key`/`alias_key`)は、名前とエイリアスをまたいで
全体で重複させない(読み取った表示名が誰のことか一意に決まるようにするため)。
テーブルをまたぐ重複はUNIQUE制約では表せないため、書き込み前にこのモジュールで
確かめる。

スキーマの作成はdb.connect()がensure_schema()を呼んで行う。このモジュールはdb.pyを
importしない(循環importを避けるため)。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from nss_tracker import players as player_rules
from nss_tracker.players import PeakRank, PlayerInput, PlayerInputError
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database.players")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,             -- 表示用の名前(入力どおりの文字)
    name_key TEXT NOT NULL UNIQUE,  -- 照合用(NFKC正規化+大文字/小文字を区別しない、players.name_key)
    both_rank_tier TEXT,            -- 両手の最高ランクの帯('∞'/'S'/'A'/'B'/'C'/'D'/'E')
    both_rank_value INTEGER,        -- 両手の最高ランクの数値
    leg_rank_tier TEXT,             -- レッグバンドの最高ランクの帯
    leg_rank_value INTEGER,         -- レッグバンドの最高ランクの数値
    memo TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- 帯と数値は両方あるか両方NULL
    CHECK ((both_rank_tier IS NULL) = (both_rank_value IS NULL)),
    CHECK ((leg_rank_tier IS NULL) = (leg_rank_value IS NULL))
);

CREATE TABLE IF NOT EXISTS player_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    alias TEXT NOT NULL,            -- ゲーム内の表示名(入力どおりの文字)
    alias_key TEXT NOT NULL UNIQUE, -- 照合用(players.name_keyと同じ作り方)
    source TEXT NOT NULL CHECK (source IN ('manual', 'ocr')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_player_aliases_player_id ON player_aliases(player_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """プレイヤーDBのテーブルが無ければ作る(db.connect()から呼ばれる)。"""
    conn.executescript(_SCHEMA)
    conn.commit()
    _migrate_players_rank_optional(conn)


_OLD_RANK_REQUIRED_CHECK = "CHECK (both_rank_tier IS NOT NULL OR leg_rank_tier IS NOT NULL)"


def _migrate_players_rank_optional(conn: sqlite3.Connection) -> None:
    """最高ランクのどちらか一方を必須にしていた制約を外す(Issue #528)。

    SQLiteはCHECK制約だけを外せないため、同じ列でテーブルを作り直して行を移す(idはそのまま)。
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'players'").fetchone()
    if row is None or _OLD_RANK_REQUIRED_CHECK not in row[0]:
        return
    players_sql = _SCHEMA[_SCHEMA.index("CREATE TABLE IF NOT EXISTS players") : _SCHEMA.index(");") + 2]
    # 新しいテーブルを作ってから古い方を消し、名前を付け替える(古い方の名前を変えると、
    # player_aliasesなど他のテーブルの参照先まで書き換わってしまうため)
    with conn:
        conn.execute(players_sql.replace("CREATE TABLE IF NOT EXISTS players", "CREATE TABLE players_new_528", 1))
        conn.execute(
            "INSERT INTO players_new_528 (id, name, name_key, both_rank_tier, both_rank_value, leg_rank_tier, "
            "leg_rank_value, memo, created_at, updated_at) SELECT id, name, name_key, both_rank_tier, both_rank_value, "
            "leg_rank_tier, leg_rank_value, memo, created_at, updated_at FROM players"
        )
        conn.execute("DROP TABLE players")
        conn.execute("ALTER TABLE players_new_528 RENAME TO players")
    logger.info("プレイヤーDBの最高ランクを任意にしました(playersテーブルを作り直しました)")


@dataclass(frozen=True)
class Alias:
    id: int
    player_id: int
    alias: str
    source: str
    created_at: datetime


@dataclass(frozen=True)
class Player:
    id: int
    name: str
    both_hands: Optional[PeakRank]
    leg_band: Optional[PeakRank]
    memo: Optional[str]
    aliases: tuple[Alias, ...]


def _row_to_alias(row: sqlite3.Row) -> Alias:
    return Alias(
        id=row["id"],
        player_id=row["player_id"],
        alias=row["alias"],
        source=row["source"],
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def fetch_players(conn: sqlite3.Connection) -> list[Player]:
    """全プレイヤーをエイリアス付きで返す(登録順。並べ替えはplayers.sort_players)。"""
    aliases_by_player: dict[int, list[Alias]] = {}
    for row in conn.execute("SELECT * FROM player_aliases ORDER BY id"):
        aliases_by_player.setdefault(row["player_id"], []).append(_row_to_alias(row))
    return [
        _row_to_player(row, aliases_by_player.get(row["id"], []))
        for row in conn.execute("SELECT * FROM players ORDER BY id")
    ]


def fetch_player(conn: sqlite3.Connection, player_id: int) -> Optional[Player]:
    row = conn.execute("SELECT * FROM players WHERE id = ?", (player_id,)).fetchone()
    if row is None:
        return None
    aliases = [
        _row_to_alias(alias_row)
        for alias_row in conn.execute("SELECT * FROM player_aliases WHERE player_id = ? ORDER BY id", (player_id,))
    ]
    return _row_to_player(row, aliases)


def _row_to_player(row: sqlite3.Row, aliases: list[Alias]) -> Player:
    return Player(
        id=row["id"],
        name=row["name"],
        both_hands=player_rules.peak_rank_from_columns(row["both_rank_tier"], row["both_rank_value"]),
        leg_band=player_rules.peak_rank_from_columns(row["leg_rank_tier"], row["leg_rank_value"]),
        memo=row["memo"],
        aliases=tuple(aliases),
    )


def find_player_id_by_display_name(conn: sqlite3.Connection, display_name: str) -> Optional[int]:
    """表示名(名前またはエイリアス)に一致するプレイヤーのidを返す。無ければNone。

    名前・エイリアスの照合キーは全体で重複しないため、一致するのは多くて1人。
    """
    key = player_rules.name_key(display_name)
    if not key:
        return None
    row = conn.execute("SELECT id FROM players WHERE name_key = ?", (key,)).fetchone()
    if row is not None:
        return row["id"]
    row = conn.execute("SELECT player_id FROM player_aliases WHERE alias_key = ?", (key,)).fetchone()
    return row["player_id"] if row is not None else None


def _ensure_key_unused(conn: sqlite3.Connection, key: str, *, ignore_player_name_of: Optional[int] = None) -> None:
    """照合キーが他のプレイヤーの名前・エイリアスに使われていないか確かめる。"""
    row = conn.execute("SELECT id, name FROM players WHERE name_key = ?", (key,)).fetchone()
    if row is not None and row["id"] != ignore_player_name_of:
        raise PlayerInputError(f"「{row['name']}」という名前のプレイヤーが既にいます。")
    row = conn.execute(
        "SELECT player_aliases.alias, players.name FROM player_aliases "
        "JOIN players ON players.id = player_aliases.player_id WHERE player_aliases.alias_key = ?",
        (key,),
    ).fetchone()
    if row is not None:
        raise PlayerInputError(f"「{row['alias']}」は既に「{row['name']}」のエイリアスに登録されています。")


def _rank_columns(player_input: PlayerInput) -> tuple:
    both, leg = player_input.both_hands, player_input.leg_band
    return (
        both.tier if both else None,
        both.value if both else None,
        leg.tier if leg else None,
        leg.value if leg else None,
    )


def create_player(conn: sqlite3.Connection, player_input: PlayerInput) -> int:
    """プレイヤーを追加し、idを返す。名前が既存の名前・エイリアスと重なればPlayerInputError。"""
    key = player_rules.name_key(player_input.name)
    _ensure_key_unused(conn, key)
    now = now_jst().isoformat()
    cursor = conn.execute(
        "INSERT INTO players (name, name_key, both_rank_tier, both_rank_value, leg_rank_tier, leg_rank_value, "
        "memo, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (player_input.name, key, *_rank_columns(player_input), player_input.memo, now, now),
    )
    conn.commit()
    logger.info(
        "プレイヤーを追加しました(players.id=%d): %s 両手=%s レッグバンド=%s",
        cursor.lastrowid,
        player_input.name,
        player_input.both_hands,
        player_input.leg_band,
    )
    return cursor.lastrowid


def update_player(conn: sqlite3.Connection, player_id: int, player_input: PlayerInput) -> None:
    """プレイヤーの名前・最高ランク・メモを書き換える。

    見つからなければValueError(PlayerInputErrorではない)。名前が他のプレイヤーの
    名前・エイリアスと重なればPlayerInputError。
    """
    current = fetch_player(conn, player_id)
    if current is None:
        raise ValueError(f"players.id={player_id} が見つかりません")
    key = player_rules.name_key(player_input.name)
    _ensure_key_unused(conn, key, ignore_player_name_of=player_id)
    conn.execute(
        "UPDATE players SET name = ?, name_key = ?, both_rank_tier = ?, both_rank_value = ?, leg_rank_tier = ?, "
        "leg_rank_value = ?, memo = ?, updated_at = ? WHERE id = ?",
        (player_input.name, key, *_rank_columns(player_input), player_input.memo, now_jst().isoformat(), player_id),
    )
    conn.commit()
    logger.info(
        "プレイヤーを更新しました(players.id=%d): 名前=%s->%s 両手=%s->%s レッグバンド=%s->%s",
        player_id,
        current.name,
        player_input.name,
        current.both_hands,
        player_input.both_hands,
        current.leg_band,
        player_input.leg_band,
    )


def delete_player(conn: sqlite3.Connection, player_id: int) -> None:
    """プレイヤーをエイリアスごと削除する。

    外部キー制約は有効化していないため、エイリアスも明示的に消す。
    大会のエントリーに入っている間は削除できない(PlayerInputError、Issue #518)。専用部屋の
    メンバー(Issue #528)・大会の部屋の出場メンバー(Issue #536)・アリーナのセッション(Issue #553)に
    入っている間も同じ。
    試合の出場者に割り当てられていた場合・得点/アシストに結び付いていた場合は、割り当てを外す
    (Issue #529/#530)。
    """
    current = fetch_player(conn, player_id)
    if current is None:
        raise ValueError(f"players.id={player_id} が見つかりません")
    tournament_names = [
        row["name"]
        for row in conn.execute(
            "SELECT DISTINCT t.name FROM tournament_entry_members m JOIN tournaments t ON t.id = m.tournament_id "
            "WHERE m.player_id = ? ORDER BY t.id",
            (player_id,),
        )
    ]
    if tournament_names:
        raise PlayerInputError(
            f"「{current.name}」は大会のエントリーに入っているため削除できません: {'、'.join(tournament_names)}"
        )
    # Issue #528: 専用部屋のメンバーに入っている間も削除できない
    room_names = [
        row["title"] or f"{row['id']}番の部屋"
        for row in conn.execute(
            "SELECT DISTINCT r.id, r.title FROM private_room_members m JOIN private_rooms r ON r.id = m.private_room_id "
            "WHERE m.player_id = ? ORDER BY r.id",
            (player_id,),
        )
    ]
    if room_names:
        raise PlayerInputError(f"「{current.name}」は専用部屋のメンバーに入っているため削除できません: {'、'.join(room_names)}")
    # Issue #536: 大会の部屋の出場メンバー・交代に入っている間も削除できない(交代の記録が崩れるため)
    lineup_rooms = [
        row["title"] or f"{row['id']}番の部屋"
        for row in conn.execute(
            "SELECT DISTINCT r.id, r.title FROM private_room_lineup_events e "
            "JOIN private_rooms r ON r.id = e.private_room_id "
            "WHERE e.in_player_id = ? OR e.out_player_id = ? ORDER BY r.id",
            (player_id, player_id),
        )
    ]
    if lineup_rooms:
        raise PlayerInputError(
            f"「{current.name}」は大会の部屋の出場メンバーに入っているため削除できません: {'、'.join(lineup_rooms)}"
        )
    # Issue #553: アリーナのセッションに入っている間も削除できない(勝数・レートの計算が崩れるため)
    arena_sessions = conn.execute(
        "SELECT COUNT(*) FROM arena_session_players WHERE player_id = ?", (player_id,)
    ).fetchone()[0]
    if arena_sessions:
        raise PlayerInputError(
            f"「{current.name}」はアリーナのセッション({arena_sessions}件)に入っているため削除できません"
        )
    # Issue #557: 手で記録した並び順の観測に入っている間も削除できない(並びに穴が空くため)
    order_observations = conn.execute(
        "SELECT COUNT(*) FROM arena_order_observation_players WHERE player_id = ?", (player_id,)
    ).fetchone()[0]
    if order_observations:
        raise PlayerInputError(
            f"「{current.name}」は並び順の観測({order_observations}件)に入っているため削除できません"
        )
    # Issue #529: 試合の出場者に割り当てられていた場合は、割り当てだけを外す(読んだ名前は残る)
    conn.execute(
        "UPDATE match_participants SET player_id = NULL, source = NULL WHERE player_id = ?", (player_id,)
    )
    # Issue #530: 得点・アシストの結び付けも同じく外す(読んだ名前は残る)
    conn.execute(
        "UPDATE goals SET scorer_player_id = NULL, scorer_link_source = NULL WHERE scorer_player_id = ?", (player_id,)
    )
    conn.execute(
        "UPDATE goals SET assist_player_id = NULL, assist_link_source = NULL WHERE assist_player_id = ?", (player_id,)
    )
    conn.execute("DELETE FROM player_aliases WHERE player_id = ?", (player_id,))
    conn.execute("DELETE FROM players WHERE id = ?", (player_id,))
    conn.commit()
    logger.info(
        "プレイヤーを削除しました(players.id=%d): %s エイリアス=%s",
        player_id,
        current.name,
        [alias.alias for alias in current.aliases],
    )


def add_alias(
    conn: sqlite3.Connection, player_id: int, alias: str, source: str = player_rules.ALIAS_SOURCE_MANUAL
) -> int:
    """エイリアスを追加し、idを返す。

    既存の名前・エイリアス(自分の名前を含む)と照合キーが重なればPlayerInputError。
    自分の名前は元から照合の対象のため、同じものをエイリアスにする必要は無い。
    """
    if source not in player_rules.ALIAS_SOURCES:
        raise ValueError(f"エイリアスの登録元が正しくありません: {source}")
    player = fetch_player(conn, player_id)
    if player is None:
        raise ValueError(f"players.id={player_id} が見つかりません")
    cleaned = player_rules.clean_name(alias, "エイリアス")
    key = player_rules.name_key(cleaned)
    if key == player_rules.name_key(player.name):
        raise PlayerInputError(f"「{cleaned}」はプレイヤーの名前と同じです(名前は登録しなくても照合されます)。")
    _ensure_key_unused(conn, key)
    now = now_jst().isoformat()
    cursor = conn.execute(
        "INSERT INTO player_aliases (player_id, alias, alias_key, source, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (player_id, cleaned, key, source, now, now),
    )
    conn.commit()
    logger.info("エイリアスを追加しました(%s): %s -> %s", source, cleaned, player.name)
    return cursor.lastrowid


def delete_alias(conn: sqlite3.Connection, player_id: int, alias_id: int) -> None:
    """エイリアスを削除する。指定したプレイヤーのものでなければValueError。"""
    row = conn.execute(
        "SELECT alias, source FROM player_aliases WHERE id = ? AND player_id = ?", (alias_id, player_id)
    ).fetchone()
    if row is None:
        raise ValueError(f"player_aliases.id={alias_id} (players.id={player_id}) が見つかりません")
    conn.execute("DELETE FROM player_aliases WHERE id = ?", (alias_id,))
    conn.commit()
    logger.info("エイリアスを削除しました(%s, players.id=%d): %s", row["source"], player_id, row["alias"])
