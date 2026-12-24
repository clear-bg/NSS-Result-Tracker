"""ゴールがどちらの得点か(Issue #522)のSQLiteへの読み書きと、ゴール1件を手で直す処理。

goalsテーブルに次の列を足す(列の追加はensure_schemaが行う)。
- scoring_side: 点が入った側('mine'/'opponent'、分からなければNULL)。オウンゴールは
  「点が入った側の相手」がしたことになる
- scoring_side_source: 決め方('score'=中央スコアの左右の動き、'manual'=手で直した)
- points: 入った点数(1、ゴールデンボールは2。分からなければNULL)

ゴールを直すときは「誰の得点か」を1つ選ぶ形(GoalChoice)にしてあり、得点者・オウンゴールか・
どちらの得点かがまとめて決まる。検知できなかったゴールの追加と、誤検知のゴールの削除もできる。

このモジュールはdb.pyをimportしない(循環importを避けるため)。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from nss_tracker.database.participants import OWN_GOAL_SCORER_NAME
from nss_tracker.timeutil import now_jst

logger = logging.getLogger("nss_tracker.database.goal_sides")

SIDES = ("mine", "opponent")


def other_side(side: str) -> str:
    return "opponent" if side == "mine" else "mine"


@dataclass(frozen=True)
class GoalChoice:
    """手で選んだ「誰の得点か」。

    kindは'player'(player_idの得点、sideはその人の側)・'own'(sideの側がしたオウンゴール)・
    'unknown'(sideの側の得点だが、誰かは分からない)。
    """

    kind: str
    side: str
    player_id: Optional[int] = None

    @property
    def scoring_side(self) -> str:
        """点が入った側。"""
        return other_side(self.side) if self.kind == "own" else self.side

    def to_value(self) -> str:
        """画面の選択欄の値(parse_choiceで戻す)。"""
        return f"{self.kind}:{self.side}" + (f":{self.player_id}" if self.kind == "player" else "")


def parse_choice(text: str) -> Optional[GoalChoice]:
    """画面の選択欄の値を読む。形が正しくなければNone。"""
    parts = str(text or "").split(":")
    if len(parts) < 2 or parts[1] not in SIDES:
        return None
    if parts[0] == "player" and len(parts) == 3 and parts[2].isdigit():
        return GoalChoice("player", parts[1], int(parts[2]))
    if parts[0] in ("own", "unknown") and len(parts) == 2:
        return GoalChoice(parts[0], parts[1])
    return None


def ensure_schema(conn: sqlite3.Connection) -> None:
    """goalsテーブルに列が無ければ足す(db.connect()から呼ばれる)。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(goals)").fetchall()}
    if columns and "scoring_side" not in columns:
        logger.info("goalsテーブルにどちらの得点かの列を追加しています")
        conn.execute(
            "ALTER TABLE goals ADD COLUMN scoring_side TEXT "
            "CHECK (scoring_side IS NULL OR scoring_side IN ('mine', 'opponent'))"
        )
        conn.execute(
            "ALTER TABLE goals ADD COLUMN scoring_side_source TEXT "
            "CHECK (scoring_side_source IS NULL OR scoring_side_source IN ('score', 'manual'))"
        )
        conn.execute("ALTER TABLE goals ADD COLUMN points INTEGER")
    conn.commit()


def set_detected_side(conn: sqlite3.Connection, goal_id: int, side: Optional[str], points: Optional[int]) -> None:
    """中央スコアの動きから決めた、点が入った側と点数を保存する(コミットまで行う)。"""
    if side is None:
        return
    with conn:
        conn.execute(
            "UPDATE goals SET scoring_side = ?, scoring_side_source = 'score', points = ? WHERE id = ?",
            (side, points, goal_id),
        )


def _player_name(conn: sqlite3.Connection, player_id: Optional[int]) -> str:
    row = conn.execute("SELECT name FROM players WHERE id = ?", (player_id,)).fetchone()
    if row is None:
        raise ValueError(f"players.id={player_id} が見つかりません")
    return row[0]


def update_goal(conn: sqlite3.Connection, goal_id: int, choice: GoalChoice) -> None:
    """ゴールを「誰の得点か」の選択で直す(コミットまで行う)。

    読んだ得点者名は残す(オウンゴールだったものを人の得点に直すときと、得点者名が無いとき
    だけ、選んだ人の名前を入れる)。オウンゴールに直した場合は得点者名をその固定文字列にする。
    """
    row = conn.execute("SELECT scorer_name, assist_player_id FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if row is None:
        raise ValueError(f"goals.id={goal_id} が見つかりません")
    scorer_name, assist_player_id = row[0], row[1]
    now = now_jst().isoformat()
    if choice.kind == "own":
        # オウンゴールにアシストは付かない
        values = (OWN_GOAL_SCORER_NAME, None, None, None, None, None)
    else:
        if scorer_name == OWN_GOAL_SCORER_NAME:
            scorer_name = None
        if choice.kind == "player":
            player_name = _player_name(conn, choice.player_id)
            scorer_name = scorer_name or player_name
        assist = conn.execute(
            "SELECT assist_name, assist_player_id, assist_link_source FROM goals WHERE id = ?", (goal_id,)
        ).fetchone()
        if choice.player_id is not None and assist_player_id == choice.player_id:
            # 得点者とアシスト者が同じ人にはならない
            assist = (assist[0], None, None)
        values = (scorer_name, choice.player_id, "manual", *assist)
    with conn:
        conn.execute(
            "UPDATE goals SET scorer_name = ?, scorer_player_id = ?, scorer_link_source = ?, assist_name = ?, "
            "assist_player_id = ?, assist_link_source = ?, scoring_side = ?, scoring_side_source = 'manual', "
            "updated_at = ? WHERE id = ?",
            (*values, choice.scoring_side, now, goal_id),
        )
    logger.info("ゴール(goals.id=%d)を手で直しました: %s", goal_id, choice.to_value())


def add_goal(conn: sqlite3.Connection, match_id: int, choice: GoalChoice, detected_at: Optional[datetime] = None) -> int:
    """検知できなかったゴールを足す(コミットまで行う)。detected_atを省略すると、その試合の最後に入れる。"""
    match = conn.execute("SELECT detected_at FROM matches WHERE id = ?", (match_id,)).fetchone()
    if match is None:
        raise ValueError(f"matches.id={match_id} が見つかりません")
    if choice.kind == "own":
        scorer_name, link_source = OWN_GOAL_SCORER_NAME, None
    elif choice.kind == "player":
        scorer_name, link_source = _player_name(conn, choice.player_id), "manual"
    else:
        scorer_name, link_source = None, "manual"
    now = now_jst().isoformat()
    with conn:
        cursor = conn.execute(
            "INSERT INTO goals (match_id, detected_at, scorer_name, scorer_player_id, scorer_link_source, "
            "scoring_side, scoring_side_source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'manual', ?, ?)",
            (
                match_id,
                detected_at.isoformat() if detected_at is not None else match[0],
                scorer_name,
                choice.player_id,
                link_source,
                choice.scoring_side,
                now,
                now,
            ),
        )
    logger.info("ゴールを手で足しました: match_id=%d goal_id=%d %s", match_id, cursor.lastrowid, choice.to_value())
    return cursor.lastrowid


def delete_goal(conn: sqlite3.Connection, goal_id: int) -> None:
    """誤って検知したゴールを消す(コミットまで行う)。消す前の内容はログに残す。"""
    row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if row is None:
        raise ValueError(f"goals.id={goal_id} が見つかりません")
    logger.info("ゴール(goals.id=%d)を削除します(削除前の内容: %s)", goal_id, dict(row))
    with conn:
        conn.execute("DELETE FROM goals WHERE id = ?", (goal_id,))
