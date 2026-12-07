"""大会の部屋の出場メンバーと交代の入力(Issue #536)。

見た目はArtifactのモックアップ3案(出場メンバーの枠に交代ボタン/試合の一覧の間に「ここで交代」/
名前を押して入れ替える)から、**配信中は名前を押して入れ替える案、後から直すのは選択欄の案**を
ユーザーと選んだ。

- **配信中**: 部屋のページの「出場メンバー」の枠で、抜ける人の名前を押し、控えから入る人を押して
  「記録」。記録した時刻以降にVS画面を確定した試合から効く(試合中に押せば次の試合から)
- **後から直す**: 試合の一覧の交代の行の「直す」で、何試合目からか・抜ける人→入る人を選び直す。
  押し忘れた交代は「＋ 交代を後から追加」で、何試合目からかを選んで入れる
- **最初の出場メンバー**: 大会の新しい部屋の設定画面で、対戦の組み合わせと一緒に選ぶ(部屋の
  ページでも直せる)。選ばなければ、部屋の最初の試合で4人とも決まったチームの出場者を使う
- 選べる人は、そのチームの出場者の候補(database.participants.candidates_for_room)。控えは
  候補のうち今出ていない人
- 試合の行には、読み取った出場者がその試合の時点の出場メンバーと合わなければ印を出す
"""

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse

from nss_tracker import lineups as lineup_rules
from nss_tracker.database import lineups as lineup_db
from nss_tracker.database import participants as participant_db
from nss_tracker.lineups import SIDE_LABELS, LineupInputError
from nss_tracker.timeutil import now_jst

_logger = logging.getLogger("nss_tracker.web")

SLOTS = lineup_rules.MAX_PER_SIDE


def _names(conn: sqlite3.Connection) -> dict[int, str]:
    return {row[0]: row[1] for row in conn.execute("SELECT id, name FROM players")}


def _choice_list(player_ids: list[int], names: dict[int, str], labels: Optional[dict[int, str]] = None) -> list[dict]:
    labels = labels or {}
    return [
        {"id": p, "name": names[p], "label": f"{names[p]}({labels[p]})" if p in labels else names[p]}
        for p in player_ids
        if p in names
    ]


def _player_entry_labels(conn: sqlite3.Connection, tournament_id: int) -> dict[int, str]:
    """プレイヤーごとのエントリーの表示名(選択欄で「名前(エントリー)」と出す)。"""
    labels = participant_db.entry_labels(conn, tournament_id)
    return {
        row[0]: labels.get(row[1], "")
        for row in conn.execute(
            "SELECT player_id, entry_id FROM tournament_entry_members WHERE tournament_id = ?", (tournament_id,)
        )
    }


def _form_sides(choices: dict[str, list[dict]], selected: dict[str, list[int]]) -> list[dict]:
    """最初の出場メンバーの入力欄(_room_lineup_form.html)の中身。"""
    sides = []
    for side in lineup_rules.SIDES:
        chosen = list(selected.get(side, []))
        sides.append(
            {
                "side": side,
                "label": SIDE_LABELS[side],
                "slots": [chosen[i] if i < len(chosen) else None for i in range(SLOTS)],
                "choices": choices[side],
            }
        )
    return sides


# ---------------------------------------------------------------------------
# 部屋の設定画面(大会の新しい部屋)
# ---------------------------------------------------------------------------


def setup_lineup_sides(
    conn: sqlite3.Connection, tournament_id: int, selected: Optional[dict[str, list[int]]] = None
) -> list[dict]:
    """設定画面の最初の出場メンバーの入力欄。選べるのは大会のエントリーの全員(エントリー名つき)。

    selectedがNoneなら、自分のチームのメンバーが4人以下のときだけ自チームに入れておく。
    """
    names = _names(conn)
    labels = _player_entry_labels(conn, tournament_id)
    everyone = [
        row[0]
        for row in conn.execute(
            "SELECT player_id FROM tournament_entry_members WHERE tournament_id = ? ORDER BY entry_id, id", (tournament_id,)
        )
    ]
    choices = _choice_list(everyone, names, labels)
    if selected is None:
        own = [
            row[0]
            for row in conn.execute(
                "SELECT m.player_id FROM tournament_entry_members m JOIN tournament_entries e ON e.id = m.entry_id "
                "WHERE e.tournament_id = ? AND e.is_mine = 1 ORDER BY m.id",
                (tournament_id,),
            )
        ]
        selected = {"mine": own if len(own) <= SLOTS else [], "opponent": []}
    return _form_sides({side: choices for side in lineup_rules.SIDES}, selected)


def parse_lineup(form) -> dict[str, list[int]]:
    """送信された最初の出場メンバー(空欄は飛ばす)。同じチームに同じ人が2回あればLineupInputError。"""
    lineup: dict[str, list[int]] = {}
    for side in lineup_rules.SIDES:
        players = [int(value) for value in form.getlist(f"lineup_{side}") if str(value).isdigit()]
        if len(set(players)) != len(players):
            raise LineupInputError(f"{SIDE_LABELS[side]}の出場メンバーに同じ人を2回選んでいます。")
        lineup[side] = players
    return lineup


def selected_from_form(form) -> dict[str, list[int]]:
    """誤りがあったときの再表示用。空欄の位置も保つ。"""
    return {
        side: [int(value) if str(value).isdigit() else None for value in form.getlist(f"lineup_{side}")]
        for side in lineup_rules.SIDES
    }


def check_allowed(lineup: dict[str, list[int]], allowed: dict[str, list[int]], names: dict[int, str]) -> None:
    """チームごとに、選べる人(そのチームの候補)だけが選ばれているか。"""
    for side, players in lineup.items():
        for player_id in players:
            if player_id not in allowed.get(side, []):
                raise LineupInputError(
                    f"「{names.get(player_id, player_id)}」は{SIDE_LABELS[side]}の対戦の組み合わせのエントリーに入っていません。"
                )


def save_setup_lineup(
    conn: sqlite3.Connection, room_id: int, tournament_id: int, lineup: dict[str, list[int]], chosen: dict[str, list[int]]
) -> None:
    """設定画面で選んだ最初の出場メンバーを保存する(誤りはLineupInputError)。"""
    if not any(lineup.values()):
        return
    check_allowed(lineup, participant_db.side_entry_players(conn, tournament_id, chosen), _names(conn))
    lineup_db.set_initial_lineup(conn, room_id, lineup)


def check_setup_lineup(
    conn: sqlite3.Connection, tournament_id: int, lineup: dict[str, list[int]], chosen: dict[str, list[int]]
) -> None:
    """部屋を作る前に、最初の出場メンバーの誤りを確かめる(部屋を作ってから誤りにしないため)。"""
    if not any(lineup.values()):
        return
    names = _names(conn)
    check_allowed(lineup, participant_db.side_entry_players(conn, tournament_id, chosen), names)
    lineup_rules.validate(
        [
            lineup_rules.LineupEvent(index, side, None, None, player_id)
            for index, (side, player_id) in enumerate((s, p) for s in lineup_rules.SIDES for p in lineup.get(s, []))
        ],
        names,
    )


# ---------------------------------------------------------------------------
# 部屋のページ
# ---------------------------------------------------------------------------


def _side_choices(conn: sqlite3.Connection, room_id: int, events: list) -> dict[str, list[int]]:
    """チームごとに選べる人(候補+記録に出てくる人)。"""
    candidates = participant_db.candidates_for_room(conn, room_id)
    choices = {side: [c.player_id for c in candidates[side]] for side in lineup_rules.SIDES}
    for event in events:
        for player_id in (event.out_player_id, event.in_player_id):
            if player_id is not None and player_id not in choices[event.side]:
                choices[event.side].append(player_id)
    return choices


def _match_times(match_rows: list) -> list[datetime]:
    return [datetime.fromisoformat(row["vs_detected_at"] or row["detected_at"]) for row in match_rows]


def _naive(value: datetime) -> datetime:
    return value.replace(tzinfo=None)


def room_lineup_context(conn: sqlite3.Connection, room, match_rows: list, participant_rows: dict) -> Optional[dict]:
    """部屋のページの出場メンバーの枠・交代の行・試合の行の印。大会の部屋でなければNone。"""
    if room["tournament_id"] is None:
        return None
    room_id = room["id"]
    names = _names(conn)
    events = lineup_db.fetch_events(conn, room_id)
    choices_ids = _side_choices(conn, room_id, events)
    choices = {side: _choice_list(choices_ids[side], names) for side in lineup_rules.SIDES}
    initial = {side: [e.in_player_id for e in events if e.is_initial and e.side == side] for side in lineup_rules.SIDES}
    has_lineup = any(initial.values())
    current = lineup_rules.lineup_at(events, datetime.max) if has_lineup else None
    times = _match_times(match_rows)

    # 交代(同じeffective_atの組)を、試合の一覧のどこに入れるかと一緒にまとめる
    raw_groups: dict[str, list] = {}
    for row in conn.execute(
        "SELECT effective_at, side, out_player_id, in_player_id FROM private_room_lineup_events "
        "WHERE private_room_id = ? AND effective_at IS NOT NULL ORDER BY effective_at, id",
        (room_id,),
    ):
        raw_groups.setdefault(row[0], []).append(row)
    groups = []
    for effective_at, rows in raw_groups.items():
        at = _naive(datetime.fromisoformat(effective_at))
        position = next((index for index, t in enumerate(times) if _naive(t) >= at), len(times))
        pairs = [{"side": r[1], "out": r[2], "in": r[3]} for r in rows]
        form_rows = [*pairs, *({"side": side, "out": None, "in": None} for side in lineup_rules.SIDES)]
        # Issue #547: 勝敗の並びの交代の印。チームごとに色を分けるため、組をチームごとに並べる
        marker_items = [
            {
                "side": side,
                "side_label": SIDE_LABELS[side],
                "text": ", ".join(f"{names.get(p['out'], '?')} → {names.get(p['in'], '?')}" for p in pairs if p["side"] == side),
            }
            for side in lineup_rules.SIDES
            if any(p["side"] == side for p in pairs)
        ]
        groups.append(
            {
                "key": effective_at,
                "marker_items": marker_items,
                # 両チームが同時に交代した印は、どちらの色にもしない
                "marker_side": marker_items[0]["side"] if len(marker_items) == 1 else "both",
                "position": position,
                "from_label": f"{position + 1}試合目から" if position < len(times) else "次の試合から",
                "from_value": str(match_rows[position]["id"]) if position < len(times) else "next",
                "recorded_at": datetime.fromisoformat(effective_at).strftime("%H:%M"),
                "text": " / ".join(
                    f"{SIDE_LABELS[p['side']]}: {names.get(p['out'], '?')} → {names.get(p['in'], '?')}" for p in pairs
                ),
                "rows": [
                    {**row, "index": index, "choices": choices[row["side"]], "side_label": SIDE_LABELS[row["side"]]}
                    for index, row in enumerate(form_rows)
                ],
            }
        )

    mismatches: dict[int, bool] = {}
    if has_lineup:
        for match, at in zip(match_rows, times):
            lineup = lineup_rules.lineup_at(events, at)
            participants = participant_rows.get(match["id"], [])
            if lineup is None or not participants:
                continue
            for side in lineup_rules.SIDES:
                if not lineup[side]:
                    continue
                assigned = {p["player_id"] for p in participants if p["side"] == side and p["player_id"] is not None}
                if assigned != set(lineup[side]):
                    mismatches[match["id"]] = True

    sides = []
    for side in lineup_rules.SIDES:
        playing = current[side] if current is not None else []
        others = set(current["mine"] + current["opponent"]) if current is not None else set()
        sides.append(
            {
                "side": side,
                "label": SIDE_LABELS[side],
                "playing": [{"id": p, "name": names.get(p, "?")} for p in playing],
                "bench": [{"id": p, "name": names.get(p, "?")} for p in choices_ids[side] if p not in others],
            }
        )
    return {
        "has_lineup": has_lineup,
        "next_match_no": len(match_rows) + 1,
        "sides": sides,
        "initial_sides": _form_sides(choices, initial),
        "groups": groups,
        "from_options": [{"value": str(row["id"]), "label": f"{index}試合目から"} for index, row in enumerate(match_rows, start=1)],
        "add_rows": [
            {"index": index, "side": side, "out": None, "in": None, "choices": choices[side], "side_label": SIDE_LABELS[side]}
            for index, side in enumerate(lineup_rules.SIDES)
        ],
        "mismatches": mismatches,
    }


def _pairs_from_form(form) -> list[tuple[str, int, int]]:
    """送信された交代の行(sub_side_i/sub_out_i/sub_in_i)。両方空の行は飛ばす。"""
    pairs = []
    indexes = sorted({key.rsplit("_", 1)[1] for key in form.keys() if key.startswith("sub_side_")}, key=int)
    for index in indexes:
        side = form.get(f"sub_side_{index}")
        out_value = str(form.get(f"sub_out_{index}") or "")
        in_value = str(form.get(f"sub_in_{index}") or "")
        if not out_value and not in_value:
            continue
        if side not in lineup_rules.SIDES:
            raise LineupInputError("チームの値が正しくありません。")
        if not out_value.isdigit() or not in_value.isdigit():
            raise LineupInputError(f"{SIDE_LABELS[side]}の交代は、抜ける人と入る人の両方を選んでください。")
        pairs.append((side, int(out_value), int(in_value)))
    return pairs


def _check_pairs_allowed(conn: sqlite3.Connection, room_id: int, pairs: list[tuple[str, int, int]]) -> None:
    events = lineup_db.fetch_events(conn, room_id)
    allowed = _side_choices(conn, room_id, events)
    names = _names(conn)
    for side, out_id, in_id in pairs:
        for player_id in (out_id, in_id):
            if player_id not in allowed[side]:
                raise LineupInputError(f"「{names.get(player_id, player_id)}」は{SIDE_LABELS[side]}で選べる人ではありません。")


def apply_initial(conn: sqlite3.Connection, room_id: int, form) -> None:
    lineup = parse_lineup(form)
    allowed = _side_choices(conn, room_id, lineup_db.fetch_events(conn, room_id))
    check_allowed(lineup, allowed, _names(conn))
    lineup_db.set_initial_lineup(conn, room_id, lineup)


def apply_live(conn: sqlite3.Connection, room_id: int, form) -> None:
    """配信中の交代(押した時刻以降の試合から)。"""
    pairs = _pairs_from_form(form)
    if not pairs:
        raise LineupInputError("交代する人を選んでください。")
    _check_pairs_allowed(conn, room_id, pairs)
    lineup_db.replace_substitution(conn, room_id, None, now_jst().isoformat(), pairs)


def _effective_at(conn: sqlite3.Connection, room_id: int, from_value: str, old_key: Optional[str]) -> str:
    if from_value == "next":
        last = conn.execute(
            f"SELECT MAX({lineup_db.MATCH_TIME_SQL}) FROM matches WHERE private_room_id = ? AND excluded = 0", (room_id,)
        ).fetchone()[0]
        if old_key is not None and (
            last is None or _naive(datetime.fromisoformat(old_key)) > _naive(datetime.fromisoformat(last))
        ):
            return old_key
        return now_jst().isoformat()
    if not from_value.isdigit():
        raise LineupInputError("何試合目からかを選んでください。")
    row = conn.execute(
        f"SELECT {lineup_db.MATCH_TIME_SQL} FROM matches WHERE id = ? AND private_room_id = ?", (int(from_value), room_id)
    ).fetchone()
    if row is None or row[0] is None:
        raise LineupInputError("その試合はこの部屋の試合ではありません。")
    return row[0]


def apply_edit(conn: sqlite3.Connection, room_id: int, form) -> None:
    """後から直す・追加する・取り消す。"""
    old_key = str(form.get("key") or "") or None
    if form.get("delete"):
        if old_key is None:
            raise LineupInputError("取り消す交代が見つかりません。")
        lineup_db.delete_substitution(conn, room_id, old_key)
        return
    pairs = _pairs_from_form(form)
    if not pairs:
        raise LineupInputError("交代する人を選んでください(取り消すときは「この交代を取り消す」)。")
    _check_pairs_allowed(conn, room_id, pairs)
    effective_at = _effective_at(conn, room_id, str(form.get("from") or ""), old_key)
    if effective_at != old_key and conn.execute(
        "SELECT 1 FROM private_room_lineup_events WHERE private_room_id = ? AND effective_at = ?", (room_id, effective_at)
    ).fetchone():
        raise LineupInputError("その試合からの交代は既にあります。その交代の「直す」でまとめて入力してください。")
    lineup_db.replace_substitution(conn, room_id, old_key, effective_at, pairs)


def register_routes(app: FastAPI, db_path: Path, connect: Callable[[Path], sqlite3.Connection]) -> None:
    def _handle(room_id: int, action: Callable, status: str, anchor: str):
        conn = connect(db_path)
        try:
            room = conn.execute("SELECT tournament_id FROM private_rooms WHERE id = ?", (room_id,)).fetchone()
            if room is None or room["tournament_id"] is None:
                raise HTTPException(status_code=404, detail="大会の部屋が見つかりません")
            try:
                action(conn)
            except LineupInputError as exc:
                _logger.warning("大会の部屋(private_rooms.id=%d)の出場メンバー・交代を保存できませんでした: %s", room_id, exc)
                return RedirectResponse(f"/private-rooms/{room_id}?lineup_error={quote(str(exc))}#{anchor}", status_code=303)
            # 出場メンバーが変わると候補が変わるため、まだ誰か決まっていない出場者を割り当て直す
            participant_db.reassign_room(conn, room_id)
        finally:
            conn.close()
        return RedirectResponse(f"/private-rooms/{room_id}?status={status}#{anchor}", status_code=303)

    @app.post("/private-rooms/{room_id}/lineup")
    async def private_room_lineup_update(request: Request, room_id: int):
        """最初の出場メンバーを保存する(Issue #536)。"""
        form = await request.form()
        return _handle(room_id, lambda conn: apply_initial(conn, room_id, form), "lineup_saved", "lineup")

    @app.post("/private-rooms/{room_id}/substitutions")
    async def private_room_substitution_live(request: Request, room_id: int):
        """配信中の交代を記録する(押した時刻以降の試合から、Issue #536)。"""
        form = await request.form()
        return _handle(room_id, lambda conn: apply_live(conn, room_id, form), "substitution_saved", "lineup")

    @app.post("/private-rooms/{room_id}/substitutions/edit")
    async def private_room_substitution_edit(request: Request, room_id: int):
        """交代を後から直す・追加する・取り消す(Issue #536)。"""
        form = await request.form()
        status = "substitution_deleted" if form.get("delete") else "substitution_saved"
        return _handle(room_id, lambda conn: apply_edit(conn, room_id, form), status, "matches")
