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

**勝利チームの自動入力(Issue #570)**: `arena_room_rounds`に持つのは**手で入れた値だけ**。試合の
記録から決まる値は保存せず、読むたびに求める(`arena/auto_fill.py`)。手で入れた値を優先し、
手で空欄に戻したラウンドは自動の値に戻る。まだDBに無い進行中の試合は`live_match`から読む
(`fetch_live_fill`。最後のラウンドを途中で切り上げると次のVS画面が来るまで記録されないため)。

**自分は誰か(Issue #571)**: 配信画面に自分の勝敗を出すため、参加者のうち誰が自分かを決める
(`fetch_own_player`)。VS画面の自チームのスロット0は常に自分なので、これまでの試合でそこに
一番多く出ている参加者にする。名前を読めていない場合のために/arenaで選ぶこともでき
(`arena_rooms.own_player_id`)、選んだ人は次のアリーナの部屋でも引き継ぐ(自分は毎回同じ人のため)。

`arena_rooms`に行がある部屋がアリーナの部屋。普通の専用部屋を探すSQLは`NOT_ARENA_SQL`で除く。
スキーマの作成はdb.connect()がensure_schema()を呼んで行う。このモジュールはdb.pyを
importしない(循環importを避けるため)。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence

from nss_tracker import live_match
from nss_tracker.arena import auto_fill, core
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
    own_player_id INTEGER REFERENCES players(id),  -- /arenaで選んだ自分(Issue #571)。NULLなら自動
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS arena_room_rounds (
    private_room_id INTEGER NOT NULL REFERENCES arena_rooms(private_room_id),
    round_no INTEGER NOT NULL CHECK (round_no BETWEEN 1 AND 14),
    winning_team INTEGER NOT NULL CHECK (winning_team IN (1, 2)),  -- 手で入れた勝利チーム。1=青、2=オレンジ
    PRIMARY KEY (private_room_id, round_no)
);
"""

# private_roomsをrとして読むSQLで、アリーナの部屋を除く条件
NOT_ARENA_SQL = "r.id NOT IN (SELECT private_room_id FROM arena_rooms)"


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(arena_rooms)")}
    if "own_player_id" not in columns:  # Issue #571より前のDB
        conn.execute("ALTER TABLE arena_rooms ADD COLUMN own_player_id INTEGER REFERENCES players(id)")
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
    manual_winners: tuple[int, ...]  # 1ラウンド目から順の、手で入れた勝利チーム(0=入れていない)
    auto: auto_fill.AutoFill  # 試合の記録から決まる勝利チーム(Issue #570)
    match_count: int  # 部屋の記録対象の試合の数(途中で切り上げた試合を含む)
    last_match_at: Optional[datetime]

    @property
    def winners(self) -> tuple[int, ...]:
        """1ラウンド目から順の勝利チーム(0=空欄)。手で入れた値を優先する。"""
        return tuple(manual or auto for manual, auto in zip(self.manual_winners, self.auto.winners))

    @property
    def filled_rounds(self) -> int:
        return sum(1 for winner in self.winners if winner)

    @property
    def is_finished(self) -> bool:
        """14試合を終えたか。

        保存済み、14ラウンドが埋まった、14ラウンド目の試合が記録された、部屋の試合が14件以上の
        どれか(14ラウンド目を見るのは、途中に記録されなかった試合があっても分かるように、Issue #570)。
        """
        return (
            self.session_id is not None
            or self.filled_rounds == core.TOTAL_ROUNDS
            or self.auto.last_round == core.TOTAL_ROUNDS
            or self.match_count >= core.TOTAL_ROUNDS
        )


_SELECT = """
    SELECT a.*, r.title,
           (SELECT COUNT(*) FROM matches m WHERE m.private_room_id = r.id AND m.excluded = 0) AS match_count,
           (SELECT MAX(m.detected_at) FROM matches m WHERE m.private_room_id = r.id AND m.excluded = 0) AS last_match_at
    FROM arena_rooms a JOIN private_rooms r ON r.id = a.private_room_id
"""


def _slots(conn: sqlite3.Connection, room_id: int) -> dict[int, int]:
    """参加者のプレイヤーID→アリーナの並び順(0始まり)。"""
    members = room_member_db.fetch_room_members(conn, room_id)
    return {member.player_id: slot for slot, member in enumerate(members[: core.SLOT_COUNT])}


def _room_matches(conn: sqlite3.Connection, room_id: int) -> list[auto_fill.RoomMatch]:
    """部屋の記録対象の試合を、勝利チームの判定に使う形で古い順に返す。"""
    slots = _slots(conn, room_id)
    sides: dict[tuple[int, str], set[int]] = {}
    for row in conn.execute(
        "SELECT p.match_id, p.side, p.player_id FROM match_participants p JOIN matches m ON m.id = p.match_id "
        "WHERE m.private_room_id = ? AND m.excluded = 0",
        (room_id,),
    ):
        if row["player_id"] in slots:
            sides.setdefault((row["match_id"], row["side"]), set()).add(slots[row["player_id"]])
    return [
        auto_fill.RoomMatch(
            label=f"{datetime.fromisoformat(row['detected_at']):%H:%M}に記録した試合",
            mine=frozenset(sides.get((row["id"], "mine"), ())),
            opponent=frozenset(sides.get((row["id"], "opponent"), ())),
            winner_side={"win": "mine", "lose": "opponent"}.get(row["result"]),
            interrupted=bool(row["interrupted"]),
            score=(row["score_mine"], row["score_opponent"]) if row["score_mine"] is not None else None,
        )
        for row in conn.execute(
            "SELECT id, result, interrupted, score_mine, score_opponent, detected_at FROM matches "
            "WHERE private_room_id = ? AND excluded = 0 ORDER BY id",
            (room_id,),
        )
    ]


def fetch_live_fill(conn: sqlite3.Connection, room_id: int) -> Optional[auto_fill.LiveFill]:
    """この部屋の進行中の試合が何ラウンド目で、どちらがリードしているか(Issue #570)。無ければNone。"""
    # 保存の途中で「記録済み」と「進行中」に同じ試合が二重に出ないよう、lockを取って読む
    with live_match.lock:
        live = live_match.get()
        if live is None or live.room_id != room_id:
            return None
        matches = _room_matches(conn, room_id)
    slots = _slots(conn, room_id)
    sides: dict[str, set[int]] = {"mine": set(), "opponent": set()}
    for (side, _slot), player_id in live.participants.items():
        if player_id in slots:
            sides[side].add(slots[player_id])
    # ゴールが無いうちはスコアの表示が出ないため0-0。ゴールがあるのに読めていなければ分からない
    score = live.score if live.score is not None else None if live.goals else (0, 0)
    winner_side = None
    if score is not None and score[0] != score[1]:
        winner_side = "mine" if score[0] > score[1] else "opponent"
    return auto_fill.fill_live(
        matches,
        auto_fill.RoomMatch("進行中の試合", frozenset(sides["mine"]), frozenset(sides["opponent"]), winner_side, True, score),
    )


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
        manual_winners=tuple(winners),
        auto=auto_fill.fill_rounds(_room_matches(conn, row["private_room_id"])),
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


def fetch_room_with_live(
    conn: sqlite3.Connection, room_id: int
) -> tuple[Optional[ArenaRoom], Optional[auto_fill.LiveFill]]:
    """部屋と進行中の試合を、同じ時点のものとして返す(試合の保存と入れ替わる途中を見せないため)。"""
    with live_match.lock:
        room = fetch_room(conn, room_id)
        return room, fetch_live_fill(conn, room_id) if room is not None else None


def fetch_latest_room_id(conn: sqlite3.Connection) -> Optional[int]:
    return conn.execute("SELECT MAX(private_room_id) FROM arena_rooms").fetchone()[0]


@dataclass(frozen=True)
class OwnPlayer:
    """参加者のうちの自分(Issue #571)。分からなければslot・player_idはNone。"""

    slot: Optional[int]  # アリーナの並び順(0始まり)
    player_id: Optional[int]
    is_chosen: bool  # この部屋で選んだか(Falseなら自動)


def _guess_own_player_id(conn: sqlite3.Connection, slots: dict[int, int]) -> Optional[int]:
    """前に選んだ人、いなければ自チームのスロット0に一番多く出ている参加者。"""
    for row in conn.execute(
        "SELECT own_player_id FROM arena_rooms WHERE own_player_id IS NOT NULL ORDER BY updated_at DESC"
    ):
        if row[0] in slots:
            return row[0]
    for row in conn.execute(
        "SELECT player_id FROM match_participants WHERE side = 'mine' AND slot = 0 AND player_id IS NOT NULL "
        "GROUP BY player_id ORDER BY COUNT(*) DESC, MAX(match_id) DESC"
    ):
        if row[0] in slots:
            return row[0]
    return None


def fetch_own_player(conn: sqlite3.Connection, room_id: int) -> OwnPlayer:
    slots = _slots(conn, room_id)
    row = conn.execute("SELECT own_player_id FROM arena_rooms WHERE private_room_id = ?", (room_id,)).fetchone()
    chosen = row[0] if row else None
    if chosen in slots:
        return OwnPlayer(slots[chosen], chosen, True)
    guessed = _guess_own_player_id(conn, slots)
    return OwnPlayer(slots.get(guessed), guessed, False)


def set_own_player(conn: sqlite3.Connection, room_id: int, player_id: Optional[int]) -> None:
    """配信画面に勝敗を出す自分を選ぶ(Noneなら自動に戻す)。参加者以外はArenaInputError。"""
    if player_id is not None and player_id not in _slots(conn, room_id):
        raise ArenaInputError("自分は、この部屋の参加者から選んでください")
    with conn:
        conn.execute(
            "UPDATE arena_rooms SET own_player_id = ?, updated_at = ? WHERE private_room_id = ?",
            (player_id, now_jst().isoformat(), room_id),
        )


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
    """途中の内容を保存する。winnersは手で入れた勝利チームだけ(0=入れていない、Issue #570)。

    held_atがNoneなら開催日時は変えない。保存済みの部屋はArenaInputError。
    """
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
    conn: sqlite3.Connection,
    room_id: int,
    season_id: int,
    held_at: datetime,
    winners: Sequence[int],
    memo: str,
    manual_winners: Optional[Sequence[int]] = None,
) -> int:
    """部屋のセッションを保存してarena_sessions.idを返す。参加者は部屋のメンバーの並び順。

    winnersは画面に出ていた14ラウンドの勝利チーム、manual_winnersはそのうち手で入れたもの
    (Noneならすべて手で入れたものとして扱う)。
    """
    save_draft(conn, room_id, winners if manual_winners is None else manual_winners, held_at, memo)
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
