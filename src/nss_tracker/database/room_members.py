"""専用部屋のメンバー(Issue #528)のSQLiteへの読み書き。

部屋の設定画面(/private-rooms/new)と部屋のページのメンバー編集から、部屋ごとの
メンバー(プレイヤーDBのプレイヤー+その部屋でのゲーム内の名前)を保存する。
VS画面・ゴールの名前を参加者に結び付ける(#529/#530)ときの候補になる。

- プレイヤー名はプレイヤーDB(Issue #517)の名前またはエイリアスで照合する。見つからない
  名前は、保存するときにプレイヤーDBへ追加する(最高ランクは空欄のまま)
- ゲーム内の名前はメンバーごとに持ち、エイリアスへは自動では登録しない(毎回登録すると
  別の人と被りうるため)。入力欄で「エイリアスに登録」を選んだものだけ登録する
- 「プレイヤー名と同じ」(`game_name_same`)は、ゲーム内の名前が入力したプレイヤー名と
  同じことを表す。空欄(後で入力する)と区別するため、別の列で持つ

スキーマの作成はdb.connect()がensure_schema()を呼んで行う。このモジュールはdb.pyを
importしない(循環importを避けるため)。
"""

import logging
import sqlite3
from dataclasses import dataclass
from typing import Optional

from nss_tracker import players as player_rules
from nss_tracker.database import players as player_db
from nss_tracker.players import PlayerInput, PlayerInputError
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database.room_members")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS private_room_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    private_room_id INTEGER NOT NULL REFERENCES private_rooms(id),
    position INTEGER NOT NULL,          -- 入力欄の並び順(1から)
    player_id INTEGER NOT NULL REFERENCES players(id),
    game_name TEXT,                     -- その部屋でのゲーム内の名前(未入力ならNULL)
    game_name_same INTEGER NOT NULL DEFAULT 0,  -- 1=プレイヤー名と同じ(game_nameには入力したプレイヤー名が入る)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (private_room_id, player_id)
);

CREATE INDEX IF NOT EXISTS idx_private_room_members_room ON private_room_members(private_room_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """メンバーのテーブルが無ければ作る(db.connect()から呼ばれる)。"""
    conn.executescript(_SCHEMA)
    conn.commit()


@dataclass(frozen=True)
class MemberInput:
    """入力欄の1行(プレイヤー名が空欄の行は含めない)。"""

    player_name: str
    game_name: Optional[str]
    same_as_name: bool
    register_alias: bool


@dataclass(frozen=True)
class RoomMember:
    position: int
    player_id: int
    player_name: str
    game_name: Optional[str]
    same_as_name: bool


def parse_member_rows(
    player_names: list[str], game_names: list[str], same_flags: list[str], register_flags: list[str]
) -> list[MemberInput]:
    """フォームの各行をMemberInputにする。プレイヤー名が空欄の行は飛ばす。

    ゲーム内の名前だけが入っている行はPlayerInputError。
    """
    rows = []
    for index, raw_name in enumerate(player_names):
        game_raw = (game_names[index] if index < len(game_names) else "").strip()
        same = (same_flags[index] if index < len(same_flags) else "0") == "1"
        register = (register_flags[index] if index < len(register_flags) else "0") == "1"
        if not raw_name.strip():
            if game_raw and not same:
                raise PlayerInputError(f"{index + 1}行目: プレイヤー名を入力してください(ゲーム内の名前「{game_raw}」)。")
            continue
        name = player_rules.clean_name(raw_name, f"{index + 1}行目のプレイヤー名")
        if same:
            rows.append(MemberInput(name, name, True, False))
        elif game_raw:
            game_name = player_rules.clean_name(game_raw, f"{index + 1}行目のゲーム内の名前")
            rows.append(MemberInput(name, game_name, False, register))
        else:
            rows.append(MemberInput(name, None, False, False))
    return rows


@dataclass
class _Planned:
    member: MemberInput
    player_id: Optional[int]  # Noneなら新しく追加する
    register_alias: bool


def _plan(conn: sqlite3.Connection, members: list[MemberInput]) -> list[_Planned]:
    """入力を検証し、追加するプレイヤー・登録するエイリアスを決める。誤りがあればPlayerInputError。"""
    planned: list[_Planned] = []
    player_keys: dict[object, str] = {}
    game_keys: dict[str, str] = {}
    new_name_keys = set()
    for member in members:
        player_id = player_db.find_player_id_by_display_name(conn, member.player_name)
        identity: object = player_id if player_id is not None else ("new", player_rules.name_key(member.player_name))
        if identity in player_keys:
            raise PlayerInputError(f"「{member.player_name}」は「{player_keys[identity]}」と同じプレイヤーです(1人1行にしてください)。")
        player_keys[identity] = member.player_name
        if player_id is None:
            new_name_keys.add(player_rules.name_key(member.player_name))
        if member.game_name is not None:
            game_key = player_rules.name_key(member.game_name)
            if game_key in game_keys:
                raise PlayerInputError(
                    f"ゲーム内の名前「{member.game_name}」が「{game_keys[game_key]}」と重なっています(誰のことか決められません)。"
                )
            game_keys[game_key] = member.player_name
        planned.append(_Planned(member, player_id, False))
    for item in planned:
        member = item.member
        if not member.register_alias or member.game_name is None:
            continue
        game_key = player_rules.name_key(member.game_name)
        if game_key == player_rules.name_key(member.player_name):
            continue
        owner = player_db.find_player_id_by_display_name(conn, member.game_name)
        if owner is not None or game_key in new_name_keys:
            # 登録済み(本人)か、別のプレイヤーの名前・エイリアス。どちらも登録しない(画面にも出していない)
            continue
        item.register_alias = True
    return planned


def validate_room_members(conn: sqlite3.Connection, members: list[MemberInput]) -> None:
    """入力を検証するだけで何も書き込まない。誤りがあればPlayerInputError。"""
    _plan(conn, members)


def replace_room_members(conn: sqlite3.Connection, room_id: int, members: list[MemberInput]) -> dict:
    """部屋のメンバーを入力どおりに置き換える。

    プレイヤーDBに無い名前はプレイヤーとして追加し、「エイリアスに登録」を選んだゲーム内の
    名前はエイリアスに登録する。追加した人数などをまとめて返す。誤りがあればPlayerInputErrorで、
    その場合は何も書き込まない(検証をすべて済ませてから書き込む)。
    """
    planned = _plan(conn, members)
    added_players = []
    added_aliases = []
    for item in planned:
        if item.player_id is None:
            item.player_id = player_db.create_player(conn, PlayerInput(item.member.player_name, None, None, None))
            added_players.append(item.member.player_name)
    for item in planned:
        if item.register_alias:
            player_db.add_alias(conn, item.player_id, item.member.game_name)
            added_aliases.append(item.member.game_name)
    now = now_jst().isoformat()
    with conn:
        conn.execute("DELETE FROM private_room_members WHERE private_room_id = ?", (room_id,))
        for position, item in enumerate(planned, start=1):
            conn.execute(
                "INSERT INTO private_room_members (private_room_id, position, player_id, game_name, game_name_same, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (room_id, position, item.player_id, item.member.game_name, 1 if item.member.same_as_name else 0, now, now),
            )
    logger.info(
        "専用部屋(private_rooms.id=%d)のメンバーを保存しました: %d人(プレイヤーDBに追加: %s / エイリアスに登録: %s)",
        room_id,
        len(planned),
        added_players or "なし",
        added_aliases or "なし",
    )
    return {"count": len(planned), "added_players": added_players, "added_aliases": added_aliases}


def fetch_room_members(conn: sqlite3.Connection, room_id: int) -> list[RoomMember]:
    """部屋のメンバーを入力欄の並び順で返す。"""
    rows = conn.execute(
        "SELECT m.position, m.player_id, p.name, m.game_name, m.game_name_same FROM private_room_members m "
        "JOIN players p ON p.id = m.player_id WHERE m.private_room_id = ? ORDER BY m.position",
        (room_id,),
    ).fetchall()
    return [RoomMember(row[0], row[1], row[2], row[3], bool(row[4])) for row in rows]


def copy_room_members(conn: sqlite3.Connection, from_room_id: int, to_room_id: int) -> None:
    """部屋を分けたとき、新しい部屋にも同じメンバーを入れる(コミットは呼び出し元)。"""
    now = now_jst().isoformat()
    conn.execute(
        "INSERT INTO private_room_members (private_room_id, position, player_id, game_name, game_name_same, "
        "created_at, updated_at) SELECT ?, position, player_id, game_name, game_name_same, ?, ? "
        "FROM private_room_members WHERE private_room_id = ?",
        (to_room_id, now, now, from_room_id),
    )


def merge_room_members(conn: sqlite3.Connection, into_room_id: int, from_room_id: int) -> None:
    """部屋をつなげたとき、後の部屋にしかいないメンバーを先の部屋の後ろに足す(コミットは呼び出し元)。

    同じ人は先の部屋の行(ゲーム内の名前)を残す。ゲーム内の名前が先の部屋の誰かと重なる人は
    名前を空欄にする(誰のことか決められなくなるため)。
    """
    existing = conn.execute(
        "SELECT player_id, game_name, position FROM private_room_members WHERE private_room_id = ?", (into_room_id,)
    ).fetchall()
    player_ids = {row[0] for row in existing}
    game_keys = {player_rules.name_key(row[1]) for row in existing if row[1]}
    position = max((row[2] for row in existing), default=0)
    now = now_jst().isoformat()
    for row in conn.execute(
        "SELECT player_id, game_name, game_name_same FROM private_room_members WHERE private_room_id = ? ORDER BY position",
        (from_room_id,),
    ).fetchall():
        if row[0] in player_ids:
            continue
        game_name, same = row[1], row[2]
        if game_name and player_rules.name_key(game_name) in game_keys:
            game_name, same = None, 0
        position += 1
        conn.execute(
            "INSERT INTO private_room_members (private_room_id, position, player_id, game_name, game_name_same, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (into_room_id, position, row[0], game_name, same, now, now),
        )
        player_ids.add(row[0])
        if game_name:
            game_keys.add(player_rules.name_key(game_name))


def name_lookup(conn: sqlite3.Connection) -> list[dict]:
    """入力欄で照合の状態を出すための、全プレイヤーの名前・エイリアスの一覧(照合キーつき)。"""
    lookup = [
        {"key": row[2], "player_id": row[0], "player_name": row[1], "kind": "name"}
        for row in conn.execute("SELECT id, name, name_key FROM players")
    ]
    lookup += [
        {"key": row[2], "player_id": row[0], "player_name": row[1], "kind": "alias"}
        for row in conn.execute(
            "SELECT a.player_id, p.name, a.alias_key FROM player_aliases a JOIN players p ON p.id = a.player_id"
        )
    ]
    return lookup
