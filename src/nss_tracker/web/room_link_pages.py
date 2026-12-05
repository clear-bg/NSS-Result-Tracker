"""専用部屋のページで出場者・得点・アシストの結び付けを手で直す(Issue #530)。

見た目はArtifactのモックアップ3案から案C(読み取りで決まらなかった名前をまとめて直す+
試合ごとにも直せる)をユーザーと選んだ。

- **読み取りで決まらなかった名前**: 部屋の出場者・得点・アシストのうち、まだプレイヤーに
  結び付いていない名前を、読んだ名前(照合キー)ごとにまとめて出す。1行でプレイヤーを
  選ぶと、その部屋のその読み方の出場者・得点・アシストすべてに入る。名前が無ければ枠ごと出さない
- **試合ごとに直す**: 試合の一覧の「直す」で、その試合の出場者8人と得点・アシストを選び直す
  (自動で決まった人が間違っていた場合)。「（未確定）」を選ぶと、自動の割り当て直しの対象から
  外れる(手で決めた扱い)
- どちらも、読んだ名前を選んだ人の**OCR由来のエイリアス**(players.source='ocr')として登録
  できる(既定はチェックなし)。読んだ名前が既に誰かの名前・エイリアスなら出さない。登録できな
  かった場合(他の人と重なる等)も結び付けは保存し、登録できなかった名前を知らせる
- 選べるプレイヤーは部屋の出場者の候補(database.participants.candidates_for_room、両方の陣営を
  合わせたもの)。今入っている人が候補に無ければ、その人も足す
"""

import sqlite3
from typing import Optional

from nss_tracker import participants as participant_rules
from nss_tracker import players as player_rules
from nss_tracker.database import participants as participant_db
from nss_tracker.database import players as player_db

SIDE_LABELS = {"mine": "自チーム", "opponent": "相手"}


def player_choices(conn: sqlite3.Connection, room_id: int) -> list[dict]:
    """選べるプレイヤー(部屋の出場者の候補)を名前つきで返す。"""
    candidates = participant_db.candidates_for_room(conn, room_id)
    player_ids = list(dict.fromkeys(c.player_id for side in candidates.values() for c in side))
    names = {row[0]: row[1] for row in conn.execute("SELECT id, name FROM players")}
    return [{"id": player_id, "name": names[player_id]} for player_id in player_ids if player_id in names]


def _with_current(choices: list[dict], current: Optional[int], names: dict[int, str]) -> list[dict]:
    if current is None or any(choice["id"] == current for choice in choices) or current not in names:
        return choices
    return [*choices, {"id": current, "name": names[current]}]


def _alias_registrable(conn: sqlite3.Connection, read_name: Optional[str]) -> bool:
    """読んだ名前をエイリアスとして登録できる見込みか(既に誰かの名前・エイリアスなら出さない)。"""
    if not read_name or not read_name.strip():
        return False
    return player_db.find_player_id_by_display_name(conn, read_name) is None


def unresolved_rows(conn: sqlite3.Connection, room_id: int) -> list[dict]:
    """「読み取りで決まらなかった名前」の行。"""
    rows = []
    for index, group in enumerate(participant_db.fetch_room_unresolved_names(conn, room_id)):
        places = []
        if group["mine_matches"]:
            places.append(f"出場者 {group['mine_matches']}試合(自チーム)")
        if group["opponent_matches"]:
            places.append(f"出場者 {group['opponent_matches']}試合(相手)")
        if group["goals"]:
            places.append(f"得点 {group['goals']}")
        if group["assists"]:
            places.append(f"アシスト {group['assists']}")
        rows.append(
            {
                "index": index,
                "key": group["key"],
                "name": group["name"],
                "places": " ・ ".join(places),
                "alias_registrable": _alias_registrable(conn, group["name"]),
            }
        )
    return rows


def match_fix_forms(conn: sqlite3.Connection, room_id: int, match_ids: list[int]) -> dict[int, dict]:
    """試合ごとの「直す」の入力欄の中身(出場者8人と得点・アシスト)。"""
    choices = player_choices(conn, room_id)
    names = {row[0]: row[1] for row in conn.execute("SELECT id, name FROM players")}
    participants = participant_db.fetch_room_participants(conn, room_id)
    goals_by_match: dict[int, list[sqlite3.Row]] = {}
    for goal in participant_db.fetch_room_goals(conn, room_id):
        goals_by_match.setdefault(goal["match_id"], []).append(goal)
    forms = {}
    for match_id in match_ids:
        sides: dict[str, list[dict]] = {side: [] for side in participant_rules.SIDES}
        for row in participants.get(match_id, []):
            sides[row["side"]].append(
                {
                    "side": row["side"],
                    "slot": row["slot"],
                    "read_name": row["read_name"],
                    "player_id": row["player_id"],
                    "choices": _with_current(choices, row["player_id"], names),
                    "alias_registrable": _alias_registrable(conn, row["read_name"]),
                }
            )
        goals = []
        for goal in goals_by_match.get(match_id, []):
            own_goal = goal["scorer_name"] == participant_db.OWN_GOAL_SCORER_NAME
            goals.append(
                {
                    "id": goal["id"],
                    "time": goal["detected_at"][11:19],
                    "own_goal": own_goal,
                    "scorer_name": goal["scorer_name"],
                    "assist_name": goal["assist_name"],
                    "scorer_id": goal["scorer_player_id"],
                    "assist_id": goal["assist_player_id"],
                    "scorer_choices": _with_current(choices, goal["scorer_player_id"], names),
                    "assist_choices": _with_current(choices, goal["assist_player_id"], names),
                    "scorer_alias_registrable": not own_goal and _alias_registrable(conn, goal["scorer_name"]),
                    "assist_alias_registrable": _alias_registrable(conn, goal["assist_name"]),
                }
            )
        has_participants = any(sides.values())
        if has_participants or goals:
            forms[match_id] = {
                "sides": [(side, SIDE_LABELS[side], sides[side]) for side in participant_rules.SIDES]
                if has_participants
                else [],
                "goals": goals,
            }
    return forms


def _player_id(value) -> Optional[int]:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def _register_aliases(conn: sqlite3.Connection, pairs: list[tuple[int, str]]) -> list[str]:
    """読んだ名前をOCR由来のエイリアスとして登録する。登録できなかった名前(理由つき)を返す。"""
    failures = []
    for player_id, alias in dict.fromkeys(pairs):
        try:
            player_db.add_alias(conn, player_id, alias, source=player_rules.ALIAS_SOURCE_OCR)
        except (player_rules.PlayerInputError, ValueError) as exc:
            failures.append(f"「{alias}」({exc})")
    return failures


def apply_unresolved(conn: sqlite3.Connection, room_id: int, form) -> tuple[int, list[str]]:
    """「読み取りで決まらなかった名前」の送信を保存する。(結び付けたか所の数, 登録できなかったエイリアス)。"""
    rows = {str(row["index"]): row for row in unresolved_rows(conn, room_id)}
    changed = 0
    aliases: list[tuple[int, str]] = []
    for index, row in rows.items():
        # 送信後に一覧が変わっていても取り違えないよう、照合キーも一緒に送って確かめる
        if form.get(f"key_{index}") != row["key"]:
            continue
        player_id = _player_id(form.get(f"player_{index}"))
        if player_id is None:
            continue
        changed += participant_db.resolve_room_name(conn, room_id, row["key"], player_id)
        if form.get(f"alias_{index}") and row["alias_registrable"]:
            aliases.append((player_id, row["name"]))
    failures = _register_aliases(conn, aliases)
    participant_db.reassign_room(conn, room_id)
    return changed, failures


def apply_match_fix(conn: sqlite3.Connection, room_id: int, match_id: int, form) -> list[str]:
    """試合ごとの「直す」の送信を保存する。登録できなかったエイリアスを返す。

    同じ人を2か所に入れた等の誤りはparticipant_db.LinkInputError(何も保存しない)。
    """
    fix = match_fix_forms(conn, room_id, [match_id]).get(match_id)
    if fix is None:
        return []
    participants: dict[tuple[str, int], Optional[int]] = {}
    aliases: list[tuple[int, str]] = []
    for _, _, rows in fix["sides"]:
        for row in rows:
            field = f"p_{row['side']}_{row['slot']}"
            if field not in form:
                continue
            player_id = _player_id(form.get(field))
            participants[(row["side"], row["slot"])] = player_id
            if player_id is not None and form.get(f"alias_{field}") and row["alias_registrable"]:
                aliases.append((player_id, row["read_name"]))
    goals: dict[int, tuple[Optional[int], Optional[int]]] = {}
    for goal in fix["goals"]:
        scorer_field, assist_field = f"g_{goal['id']}_scorer", f"g_{goal['id']}_assist"
        scorer_id = goal["scorer_id"] if goal["own_goal"] else _player_id(form.get(scorer_field))
        assist_id = _player_id(form.get(assist_field)) if assist_field in form else goal["assist_id"]
        goals[goal["id"]] = (scorer_id, assist_id)
        if scorer_id is not None and form.get(f"alias_{scorer_field}") and goal["scorer_alias_registrable"]:
            aliases.append((scorer_id, goal["scorer_name"]))
        if assist_id is not None and form.get(f"alias_{assist_field}") and goal["assist_alias_registrable"]:
            aliases.append((assist_id, goal["assist_name"]))
    participant_db.update_match_links(conn, match_id, participants, goals)
    failures = _register_aliases(conn, aliases)
    participant_db.reassign_room(conn, room_id)
    return failures
