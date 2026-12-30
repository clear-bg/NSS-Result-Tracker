"""大会「残響」のHP・アイテム入力のページとOBSウィジェット(Issue #522)。

- `/tournaments/zankyo_01/hp/{部屋ID}`: 両チームのHP、次の試合のアイテム等の入力、試合ごとの
  ダメージの内訳とゴールの修正。`/tournaments/zankyo_01/hp`は/adminで選んでいる部屋
  (無ければ最新の部屋)へ移る
- `/overlay/zankyo_01/hp`: OBSのブラウザソース用のHP表示。/adminでこの大会の部屋を選んでいる間
  だけ出す(選んでいなければ何も出さない)。`?debug_bg=1`のときは最新の部屋を出す。
  得点者の名前は配信画面に出さない
- `/overlay/zankyo_01/frame`: 配信画面の枠(1920x1080、Issue #566/#582)。選んでいる部屋の区分で
  練習用(通算の試合数・勝敗・ダメージの累計、practice.py)と本番用(HP・アイテム・5試合の記録)を
  切り替える。OBSではゲーム画面の**上**に重ねる。ゲームの場所(GAME_AREA。OBS側と揃える)は透明で、
  「練習を終わる」を押した後だけ、そこに全試合の表を出す
- 人ごとの内訳(プレイヤーの名前)は練習の部屋のときだけ、枠のJSONに入れる
- ロゴ・アイテムの画像(static/local/)は手元だけに置き、gitで管理しない。無ければ文字か空白になる

試合中もゴールを検知するたびに変わるよう、ページは中身(`.../hp/{部屋ID}/body`)を、ウィジェットは
JSON(`/api/tournaments/zankyo_01/hp`・`/frame`)を短い間隔で読み直す。他のウィジェットのように`<body>`を
丸ごと差し替えると、HPバーが動く演出にならないため、専用のJSで値だけを書き換える。

入力・修正はすべてfetchで送り、JSONで結果を返す。HPは保存せず、読むたびに部屋の試合から
計算し直す(store.py・rules.py)。
"""

import logging
import sqlite3
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from nss_tracker import live_match
from nss_tracker.database import db
from nss_tracker.database import goal_sides as goal_side_db
from nss_tracker.database.goal_sides import GoalChoice, parse_choice
from nss_tracker.timeutil import now_jst
from nss_tracker.tournaments.zankyo_01 import practice, rules, store
from nss_tracker.tournaments.zankyo_01.rules import SIDES
from nss_tracker.tournaments.zankyo_01.store import MatchSettings, SettingsTarget

_logger = logging.getLogger("nss_tracker.tournaments.zankyo_01")

_DIR = Path(__file__).parent
_TEMPLATES = Jinja2Templates(directory=_DIR / "templates")
_STATIC_PATH = "/tournament-static/zankyo_01"

SIDE_LABELS = {"mine": "自チーム", "opponent": "相手"}
OVERLAY_INTERVAL_MS = 500
PAGE_INTERVAL_MS = 1000

# 配信の枠の、ゲーム画面の場所(左, 上, 幅, 高さ)。アリーナの枠(GAME_AREA)と同じ
GAME_AREA = (0, 0, 1632, 918)


def _asset_url(filename: str) -> str:
    return f"{_STATIC_PATH}/{filename}?v={int((_DIR / 'static' / filename).stat().st_mtime)}"


def _local_image_url(filename: str) -> Optional[str]:
    """手元だけに置く画像のURL。無ければNone。"""
    name = f"local/{filename}"
    return _asset_url(name) if (_DIR / "static" / name).is_file() else None


# ---------------------------------------------------------------------------
# 表示内容の組み立て
# ---------------------------------------------------------------------------


def hp_state(conn: sqlite3.Connection, room_id: int, room_team_colors) -> Optional[dict]:
    """今のHP(ウィジェットのJSONとページの上部で使う)。"""
    data = store.load_room(conn, room_id)
    if data is None:
        return None
    return _hp_state(conn, data, store.calc_room(data), room_team_colors)


def frame_state(conn: sqlite3.Connection, room_id: int, room_team_colors) -> Optional[dict]:
    """配信の枠に出す内容(JSON)。本番は得点者の名前を入れない。"""
    data = store.load_room(conn, room_id)
    if data is None:
        return None
    bouts = store.calc_room(data)
    state = _hp_state(conn, data, bouts, room_team_colors)
    if data.kind == practice.KIND:
        return {**state, "kind": data.kind, "practice": practice.summary(data)}
    used = _used_items(bouts[-1] if bouts else None, state["match"] if state["live"] else None)
    return {**state, "kind": data.kind, "rounds": _round_rows(data, bouts[-1] if bouts else None), "used": used}


def _used_items(bout: Optional[rules.BoutCalc], live_number: Optional[int]) -> dict[str, Optional[str]]:
    """陣営ごとの、今の対戦の終わった試合で使ったアイテム。部屋が落ちて復活したものは入らない。"""
    used: dict[str, Optional[str]] = {side: None for side in SIDES}
    if bout is not None:
        for side in SIDES:
            for item, number in bout.items_used[side].items():
                if number != live_number:
                    used[side] = item
    return used


def _hp_state(conn: sqlite3.Connection, data: store.RoomData, bouts: list[rules.BoutCalc], room_team_colors) -> dict:
    bout = bouts[-1] if bouts else None
    current = bout.matches[-1] if bout is not None and data.live else None
    in_match = current is not None and current.number is not None
    # 試合の合間は次の試合の番号と、次の試合用に入れたアイテムを出す(決着後は最後の試合のまま)
    if bout is None:
        number = 1
    elif in_match or bout.winner is not None:
        number = bout.match_count
    else:
        # 新しい対戦にする指定だけがある場合は、空の試合(1試合目)が最後に入っている
        upcoming = data.matches[-1].key == "upcoming"
        number = bout.match_count if upcoming else bout.match_count + 1
    items = data.current.items if bout is None or bout.winner is None or in_match else {}
    mine_color = conn.execute("SELECT mine_color FROM private_rooms WHERE id = ?", (data.room_id,)).fetchone()[0]
    colors = room_team_colors(mine_color, db.fetch_private_room_matches(conn, data.room_id))
    return {
        "room_id": data.room_id,
        "bout": bout.number if bout is not None else 1,
        "match": number,
        "max_matches": rules.MAX_MATCHES,
        "sudden_death": number > rules.MAX_MATCHES,
        "live": data.live,
        "winner": bout.winner if bout is not None else None,
        "win_reason": bout.win_reason if bout is not None else None,
        "sides": {
            side: {
                "name": data.side_names[side] or SIDE_LABELS[side],
                "hp": bout.hp[side] if bout is not None else rules.INITIAL_HP,
                "color": colors[side],
                "item": items.get(side),
                "item_label": rules.ITEMS.get(items.get(side)),
                "reduced": bool(in_match and current.reduced_side == side),
            }
            for side in SIDES
        },
    }


def _round_rows(data: store.RoomData, bout: Optional[rules.BoutCalc]) -> list[dict]:
    """今の対戦の試合ごとの記録(配信の枠に出す、Issue #566)。計算に入れない試合は出さない。"""
    if bout is None:
        return []
    views = {view.key: view for view in data.matches}
    rows = []
    for calc in bout.matches:
        view = views[calc.key]
        if view.key == "upcoming" or calc.number is None:
            continue
        rows.append(
            {
                "number": calc.number,
                "live": view.live,
                "score": practice.match_score(view),
                "sudden_death": calc.sudden_death,
                "items": dict(view.settings.items),
                "hp": dict(calc.hp_after),
            }
        )
    return rows


def _choice_options(data: store.RoomData) -> list[dict]:
    """「誰の得点か」の選択肢。陣営ごとに、プレイヤー・その側のオウンゴール・誰かは不明。"""
    groups = []
    for side in SIDES:
        options = [
            {
                "value": GoalChoice("player", side, player_id).to_value(),
                "label": f"{data.players[player_id].name}({data.players[player_id].rank or 'ランク未登録'})",
            }
            for player_id in data.side_players[side]
            if player_id in data.players
        ]
        options.append({"value": f"own:{side}", "label": f"{SIDE_LABELS[side]}のオウンゴール"})
        options.append({"value": f"unknown:{side}", "label": f"{SIDE_LABELS[side]}の得点(誰か不明)"})
        groups.append({"side": side, "label": SIDE_LABELS[side], "options": options})
    return groups


def _current_choice(goal: store.GoalView, data: store.RoomData, values: set[str]) -> dict:
    """ゴールの選択欄の今の値。選択肢に無い(候補にいない人・決まっていない)場合の表示名も返す。"""
    value = goal.choice.to_value() if goal.choice is not None else ""
    if value in values:
        return {"value": value, "extra_label": None}
    if goal.choice is not None and goal.choice.player_id in data.players:
        return {"value": value, "extra_label": data.players[goal.choice.player_id].name}
    return {"value": "", "extra_label": "（未確定）"}


def _match_rows(data: store.RoomData, bouts: list[rules.BoutCalc]) -> list[dict]:
    """対戦ごと・試合ごとの表示内容(新しい順)。"""
    views = {view.key: view for view in data.matches}
    groups = _choice_options(data)
    values = {option["value"] for group in groups for option in group["options"]}
    result = []
    for bout in bouts:
        matches = []
        for calc in bout.matches:
            view = views[calc.key]
            if view.key == "upcoming":
                continue
            goals = []
            for goal, goal_calc in zip(view.goals, calc.goals):
                scoring_side = goal.input.side
                goals.append(
                    {
                        "ref": goal.ref,
                        "time": goal.time,
                        "read_name": goal.read_name,
                        "choice": _current_choice(goal, data, values),
                        "side": scoring_side,
                        "target_label": SIDE_LABELS.get(goal_calc.target),
                        "damage": goal_calc.damage,
                        "formula": goal_calc.formula if goal_calc.formula != str(goal_calc.damage) else "",
                        "healed": goal_calc.healed,
                        "hp": goal_calc.hp,
                        "problem": goal_calc.problem or goal.warning,
                        "ignored": goal_calc.ignored,
                        "golden": goal.input.points == 2,
                    }
                )
            matches.append(
                {
                    "key": view.key,
                    "match_id": view.target.match_id,
                    "match_no": view.match_no,
                    "live": view.live,
                    "number": calc.number,
                    "sudden_death": calc.sudden_death,
                    "time": view.time,
                    "score": f"{view.score[0]}-{view.score[1]}" if view.score else None,
                    "hp_before": calc.hp_before,
                    "hp_after": calc.hp_after,
                    "clean_sheet": [
                        {"label": SIDE_LABELS[side], "healed": healed} for side, healed in calc.clean_sheet_heal.items()
                    ],
                    "goals": goals,
                    "warnings": _match_warnings(view, calc),
                    "settings": _settings_form(view.settings, view),
                    "summary": _settings_summary(view, calc),
                }
            )
        result.append(
            {
                "number": bout.number,
                "winner_label": SIDE_LABELS.get(bout.winner),
                "win_reason": bout.win_reason,
                "matches": matches[::-1],
            }
        )
    return [bout for bout in result[::-1] if bout["matches"]]


def _match_warnings(view: store.MatchView, calc: rules.MatchCalc) -> list[str]:
    warnings = list(calc.warnings)
    if calc.number is None:
        return warnings
    unknown = [SIDE_LABELS[s] for s in SIDES if view.settings.legs[s] is None and not view.legs_known[s]]
    if unknown:
        warnings.append(f"{'・'.join(unknown)}の出場者が4人そろっていないため、レッグバンドの人数が足りない可能性があります")
    if view.score is not None and all(goal.input.side is not None for goal in view.goals):
        scored = {side: sum(goal.input.points or 1 for goal in view.goals if goal.input.side == side) for side in SIDES}
        if (scored["mine"], scored["opponent"]) != view.score:
            warnings.append(
                f"ゴールの合計({scored['mine']}-{scored['opponent']})が読んだスコア"
                f"({view.score[0]}-{view.score[1]})と合いません"
            )
    return warnings


def _settings_form(settings: MatchSettings, view: Optional[store.MatchView]) -> dict:
    return {
        "items": settings.items,
        "legs": settings.legs,
        "auto_legs": view.auto_legs if view is not None else None,
        "incident": settings.incident,
        "counted": settings.counted,
        "starts_new_bout": settings.starts_new_bout,
    }


def _settings_summary(view: store.MatchView, calc: rules.MatchCalc) -> list[str]:
    parts = [
        f"{SIDE_LABELS[side]}: {rules.ITEMS[view.settings.items[side]]}" for side in SIDES if view.settings.items[side]
    ]
    if calc.reduced_side is not None:
        parts.append(f"{SIDE_LABELS[calc.reduced_side]}の被ダメージ20%減")
    if view.settings.incident:
        parts.append(rules.INCIDENTS[view.settings.incident])
    if not view.settings.counted:
        parts.append("計算に入れない")
    return parts


def _upcoming_form(data: store.RoomData, bouts: list[rules.BoutCalc]) -> dict:
    """次の試合の入力欄。進行中の試合があるときは、その次の試合の分(slot='next')。"""
    if data.live:
        slot, settings = store.SLOT_NEXT, data.next
    else:
        slot, settings = store.SLOT_CURRENT, data.current
    bout = bouts[-1] if bouts else None
    starts_new = settings.starts_new_bout or bout is None or bout.winner is not None
    if starts_new:
        number, available = 1, {side: set(rules.ITEMS) for side in SIDES}
    else:
        number = bout.match_count + 1
        available = {side: rules.available_items(bout, side) for side in SIDES}
    return {
        "slot": slot,
        "number": number,
        "sudden_death": number > rules.MAX_MATCHES,
        "available": available,
        "settings": _settings_form(settings, None),
    }


def _page_body_context(conn: sqlite3.Connection, room_id: int, room_team_colors) -> Optional[dict]:
    data = store.load_room(conn, room_id)
    if data is None:
        return None
    bouts = store.calc_room(data)
    return {
        "room_id": room_id,
        "state": _hp_state(conn, data, bouts, room_team_colors),
        "bouts": _match_rows(data, bouts),
        "practice": practice.summary(data) if data.kind == practice.KIND else None,
        "choice_groups": _choice_options(data),
        "upcoming": _upcoming_form(data, bouts),
        "items": rules.ITEMS,
        "incidents": rules.INCIDENTS,
        "side_labels": SIDE_LABELS,
        "sides": SIDES,
        "initial_hp": rules.INITIAL_HP,
        "max_matches": rules.MAX_MATCHES,
        "unranked": sorted(
            {
                data.players[p].name
                for view in data.matches
                for side in SIDES
                for p in view.members[side]
                if p in data.players and data.players[p].rank is None
            }
        ),
    }


# ---------------------------------------------------------------------------
# 入力の読み取り
# ---------------------------------------------------------------------------


class InputError(ValueError):
    """入力の誤り。メッセージはそのまま画面に出す。"""


def _parse_settings(form) -> MatchSettings:
    items: dict[str, Optional[str]] = {}
    legs: dict[str, Optional[int]] = {}
    for side in SIDES:
        item = str(form.get(f"item_{side}", ""))
        if item and item not in rules.ITEMS:
            raise InputError("アイテムの選択が正しくありません。")
        items[side] = item or None
        leg = str(form.get(f"leg_{side}", ""))
        if leg and leg not in {str(n) for n in range(store.PLAYERS_PER_SIDE + 1)}:
            raise InputError("レッグバンドの人数が正しくありません。")
        legs[side] = int(leg) if leg else None
    incident = str(form.get("incident", ""))
    if incident and incident not in rules.INCIDENTS:
        raise InputError("出来事の選択が正しくありません。")
    return MatchSettings(
        items=items,
        legs=legs,
        incident=incident or None,
        counted=form.get("not_counted") is None,
        starts_new_bout=form.get("starts_new_bout") is not None,
    )


def _settings_target(conn: sqlite3.Connection, room_id: int, form) -> SettingsTarget:
    """入力の対象の試合。

    入力している間に試合が始まる・終わることがあるため、ページを開いた時点の進行中の試合の番号
    (live_no)と今の番号を比べて、同じ試合を指すように直す。決められなければ弾く。
    """
    match_id = str(form.get("match_id", ""))
    if match_id:
        if not match_id.isdigit() or not _is_room_match(conn, room_id, int(match_id)):
            raise InputError("試合が見つかりません。")
        return SettingsTarget(match_id=int(match_id))
    slot = str(form.get("slot", ""))
    if slot not in (store.SLOT_CURRENT, store.SLOT_NEXT):
        raise InputError("入力の対象が正しくありません。")
    live = live_match.get()
    now_no = live.match_no if live is not None and live.room_id == room_id else None
    text = str(form.get("live_no", ""))
    form_no = int(text) if text.isdigit() else None
    if form_no is None:
        # 試合の合間に開いた「次の試合」の欄。もう始まっていれば、その試合の入力になる
        if slot == store.SLOT_CURRENT:
            return SettingsTarget(room_id=room_id, slot=store.SLOT_CURRENT)
    elif form_no == now_no:
        return SettingsTarget(room_id=room_id, slot=slot)
    elif slot == store.SLOT_NEXT and now_no in (None, form_no + 1):
        # 試合中に開いた「その次の試合」の欄。試合が終わったので、次(または始まった)の試合になる
        return SettingsTarget(room_id=room_id, slot=store.SLOT_CURRENT)
    raise InputError("試合が切り替わったため保存しませんでした。もう一度入力してください。")


def _is_room_match(conn: sqlite3.Connection, room_id: int, match_id: int) -> bool:
    row = conn.execute("SELECT private_room_id FROM matches WHERE id = ?", (match_id,)).fetchone()
    return row is not None and row[0] == room_id


def _parse_goal_choice(data: store.RoomData, text: str) -> GoalChoice:
    choice = parse_choice(text)
    if choice is None or (choice.kind == "player" and choice.player_id not in data.side_players[choice.side]):
        raise InputError("誰の得点かを選んでください。")
    return choice


def _edit_goal(conn: sqlite3.Connection, data: store.RoomData, form) -> None:
    """ゴールを直す・消す。refは'g<goals.id>'(保存済み)か'l<通し番号>'(進行中)。"""
    ref = str(form.get("ref", ""))
    known = {goal.ref for view in data.matches for goal in view.goals}
    if ref not in known:
        raise InputError("ゴールが見つかりません。試合が記録された直後の場合は、もう一度操作してください。")
    choice = None if form.get("delete") else _parse_goal_choice(data, str(form.get("choice", "")))
    number = int(ref[1:])
    if ref[0] == "g":
        if choice is None:
            goal_side_db.delete_goal(conn, number)
        else:
            goal_side_db.update_goal(conn, number, choice)
        return
    match_no = next(view.match_no for view in data.matches if any(goal.ref == ref for goal in view.goals))
    if choice is None:
        live_match.delete_goal(match_no, number)
    else:
        live_match.edit_goal(match_no, number, choice)


def _add_goal(conn: sqlite3.Connection, data: store.RoomData, form) -> None:
    choice = _parse_goal_choice(data, str(form.get("choice", "")))
    key = str(form.get("key", ""))
    view = next((view for view in data.matches if view.key == key and view.key != "upcoming"), None)
    if view is None:
        raise InputError("試合が見つかりません。試合が記録された直後の場合は、もう一度操作してください。")
    if view.live:
        live_match.add_goal(view.match_no, choice, now_jst())
    else:
        goal_side_db.add_goal(conn, view.target.match_id, choice)


# ---------------------------------------------------------------------------
# ルートの登録
# ---------------------------------------------------------------------------


def register_routes(app: FastAPI, context) -> None:
    db_path, connect = context.db_path, context.connect
    app.mount(_STATIC_PATH, StaticFiles(directory=_DIR / "static"), name="static-zankyo-01")

    def handle(room_id: int, action) -> JSONResponse:
        """入力・修正を行い、結果をJSONで返す。

        進行中の試合が途中で保存されて対象がずれないよう、読み取りから書き込みまでlockを取る。
        """
        conn = connect(db_path)
        try:
            with live_match.lock:
                data = store.load_room(conn, room_id)
                if data is None:
                    raise HTTPException(status_code=404, detail="残響の部屋が見つかりません")
                action(conn, data)
        except (ValueError, LookupError) as exc:
            _logger.warning("残響: 入力を受け付けませんでした: room_id=%d %s", room_id, exc)
            return JSONResponse({"error": str(exc)}, status_code=400)
        finally:
            conn.close()
        return JSONResponse({"ok": True})

    @app.get("/tournaments/zankyo_01/hp")
    def zankyo_current_room(request: Request):
        conn = connect(db_path)
        try:
            room_id = store.selected_room_id(conn) or store.latest_room_id(conn)
        finally:
            conn.close()
        if room_id is None:
            return _TEMPLATES.TemplateResponse(
                request,
                "zankyo_no_room.html",
                {
                    "base_css": f"/static/private_rooms.css?v={context.static_asset_version('private_rooms.css')}",
                    "page_css": _asset_url("zankyo_room.css"),
                    "open_questions": rules.OPEN_QUESTIONS,
                    "questions_open": True,  # 部屋が無い間は他に見るものが無いため、最初から開いておく
                },
            )
        return RedirectResponse(url=f"/tournaments/zankyo_01/hp/{room_id}", status_code=303)

    def render(request: Request, room_id: int, template: str, extra: Optional[dict] = None):
        conn = connect(db_path)
        try:
            body = _page_body_context(conn, room_id, context.room_team_colors)
            if body is None:
                raise HTTPException(status_code=404, detail="残響の部屋が見つかりません")
            room = store.find_room(conn, room_id)
        finally:
            conn.close()
        live = live_match.get()
        body["live_no"] = live.match_no if live is not None and live.room_id == room_id else ""
        return _TEMPLATES.TemplateResponse(request, template, {**body, "room_title": room["title"], **(extra or {})})

    @app.get("/tournaments/zankyo_01/hp/{room_id}")
    def zankyo_room(request: Request, room_id: int):
        return render(
            request,
            room_id,
            "zankyo_room.html",
            {
                "base_css": f"/static/private_rooms.css?v={context.static_asset_version('private_rooms.css')}",
                "page_css": _asset_url("zankyo_room.css"),
                "page_js": _asset_url("zankyo_room.js"),
                "interval_ms": PAGE_INTERVAL_MS,
                "open_questions": rules.OPEN_QUESTIONS,
            },
        )

    @app.get("/tournaments/zankyo_01/hp/{room_id}/body")
    def zankyo_room_body(request: Request, room_id: int):
        return render(request, room_id, "_zankyo_body.html")

    @app.post("/tournaments/zankyo_01/hp/{room_id}/settings")
    async def zankyo_save_settings(request: Request, room_id: int):
        form = await request.form()
        return handle(
            room_id,
            lambda conn, data: store.save_settings(conn, _settings_target(conn, room_id, form), _parse_settings(form)),
        )

    @app.post("/tournaments/zankyo_01/hp/{room_id}/goal")
    async def zankyo_edit_goal(request: Request, room_id: int):
        form = await request.form()
        return handle(room_id, lambda conn, data: _edit_goal(conn, data, form))

    @app.post("/tournaments/zankyo_01/hp/{room_id}/goal/add")
    async def zankyo_add_goal(request: Request, room_id: int):
        form = await request.form()
        return handle(room_id, lambda conn, data: _add_goal(conn, data, form))

    @app.post("/tournaments/zankyo_01/hp/{room_id}/practice")
    async def zankyo_end_practice(request: Request, room_id: int):
        ended = (await request.form()).get("ended") == "1"
        return handle(room_id, lambda conn, data: practice.set_ended(data, ended))

    # --- OBSウィジェット -------------------------------------------------------

    def overlay_state(latest: Optional[int], build) -> dict:
        """選んでいる部屋(latestなら、選んでいなければ最新の部屋)の内容。出す部屋が無ければNone。"""
        conn = connect(db_path)
        try:
            room_id = store.selected_room_id(conn)
            if room_id is None and latest:
                room_id = store.latest_room_id(conn)
            return {"state": build(conn, room_id, context.room_team_colors) if room_id is not None else None}
        finally:
            conn.close()

    @app.get("/api/tournaments/zankyo_01/hp")
    def zankyo_hp_api(latest: Optional[int] = None):
        return overlay_state(latest, hp_state)

    @app.get("/overlay/zankyo_01/hp")
    def zankyo_hp_overlay(request: Request):
        debug_style = context.overlay_debug_bg_style(request)
        return _TEMPLATES.TemplateResponse(
            request,
            "overlay_zankyo_hp.html",
            {
                "debug_bg_style": debug_style,
                "api_url": "/api/tournaments/zankyo_01/hp" + ("?latest=1" if debug_style else ""),
                "interval_ms": OVERLAY_INTERVAL_MS,
                "overlay_css": _asset_url("overlay_zankyo_hp.css"),
                "overlay_js": _asset_url("overlay_zankyo_hp.js"),
            },
        )

    @app.get("/api/tournaments/zankyo_01/frame")
    def zankyo_frame_api(latest: Optional[int] = None):
        return overlay_state(latest, frame_state)

    @app.get("/overlay/zankyo_01/frame")
    def zankyo_frame(request: Request):
        debug = bool(context.overlay_debug_bg_style(request))
        return _TEMPLATES.TemplateResponse(
            request,
            "overlay_zankyo_frame.html",
            {
                "debug": debug,
                "game": dict(zip(("left", "top", "width", "height"), GAME_AREA)),
                "logo_url": _local_image_url("logo.jpg"),
                "config": {
                    "url": "/api/tournaments/zankyo_01/frame" + ("?latest=1" if debug else ""),
                    "intervalMs": OVERLAY_INTERVAL_MS,
                    "initialHp": rules.INITIAL_HP,
                    "maxMatches": rules.MAX_MATCHES,
                    "items": {
                        item: {"label": label, "image": _local_image_url(f"{item}.jpg")}
                        for item, label in rules.ITEMS.items()
                    },
                },
                "frame_css": _asset_url("overlay_zankyo_frame.css"),
                "frame_js": _asset_url("overlay_zankyo_frame.js"),
            },
        )
