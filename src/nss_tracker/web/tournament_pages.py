"""大会一覧(/tournaments)・大会ページ(/tournaments/{id})(Issue #518)。

OBSには載せない、ブラウザで見て入力するページ。見た目はArtifactのモックアップで
ユーザーと決めた(一覧は「これから/終わった」で分ける案、大会ページは縦1列の案)。

- 一覧: 本番の最後の日を過ぎていない大会(日程未定を含む)を「これから」、過ぎた大会を
  「終わった大会」に分ける。これからの大会は本番の最初の日が近い順(未定は最後)、
  終わった大会は新しい順
- 大会ページ: 大会の情報 → 本番・練習それぞれの合計(部屋・試合・勝-分-負・勝率) →
  エントリー(メンバーの最高ランクと、チームの最高ランクの合計) → 本番の部屋 → 練習の部屋。
  部屋の行は専用部屋の個別ページ(/private-rooms/{id})へのリンク
- メンバーの最高ランクは出場スタイル(両手/レッグバンド)側を出し、レッグバンドなら
  足のマークを付ける。プレイヤーDBの判断と違うスタイルをこの大会だけ選んだ人には
  「大会のみ」の印を付ける(tournaments.core参照)
- 自動更新はしない(入力途中のフォームが差し替わらないように)

server.pyが大きくなりすぎないよう、ルートはこのモジュールにまとめ、create_app()が
register_routes()で登録する(player_pages.pyと同じ形)。専用部屋の成績の表示用の
整形はserver.pyの関数を引数で受け取る(循環importを避けるため)。
"""

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from nss_tracker.database import db
from nss_tracker.database import tournaments as tournament_db
from nss_tracker.timeutil import JST, now_jst
from nss_tracker.tournaments import registry as tournament_registry
from nss_tracker.tournaments import core
from nss_tracker.tournaments.core import TournamentInputError

_logger = logging.getLogger("nss_tracker.web")

_WEEKDAYS_JA = "月火水木金土日"
_PLAY_STYLE_LABELS = {core.PLAY_STYLE_BOTH: "両手", core.PLAY_STYLE_LEG: "レッグバンド"}
_STATUS_MESSAGES = {
    "created": "大会を登録しました。",
    "saved": "保存しました。",
    "entry_created": "エントリーを追加しました。",
    "entry_saved": "エントリーを保存しました。",
    "entry_deleted": "エントリーを削除しました。",
    "member_added": "メンバーを加えました。",
    "deleted": "大会を削除しました。",
}


def _format_day(day: datetime, with_time: bool = True) -> str:
    day = day.astimezone(JST)
    text = f"{day:%Y/%m/%d}({_WEEKDAYS_JA[day.weekday()]})"
    return f"{text} {day:%H:%M}" if with_time else text


def _rooms_text(counts: dict) -> str:
    if not counts["total"]:
        return "－"
    return f"{counts['total']}試合 {counts['wdl']}"


def _empty_form() -> dict:
    return {"code": "", "name": "", "entry_format": "team4", "host_name": "", "memo": "", "days": []}


def _tournament_form(tournament: tournament_db.Tournament) -> dict:
    return {
        "code": tournament.code,
        "name": tournament.name,
        "entry_format": tournament.entry_format,
        "host_name": tournament.host_name or "",
        "memo": tournament.memo or "",
        "days": [day.astimezone(JST).strftime("%Y-%m-%dT%H:%M") for day in tournament.days],
    }


def _member_view(member: tournament_db.EntryMember) -> dict:
    auto_style = core.auto_play_style(member.both_hands, member.leg_band)
    style = core.resolve_play_style(member.both_hands, member.leg_band, member.play_style)
    rank = core.displayed_rank(member.both_hands, member.leg_band, member.play_style)
    return {
        "id": member.id,
        "name": member.name,
        "filled": True,
        "rank": str(rank) if rank else None,
        "rank_value": rank,
        "is_leg": style == core.PLAY_STYLE_LEG,
        "overridden": member.play_style != core.PLAY_STYLE_AUTO and member.play_style != auto_style,
        "override_label": f"この大会は{_PLAY_STYLE_LABELS[style]}",
        "play_style": member.play_style,
        "auto_label": f"自動({_PLAY_STYLE_LABELS[auto_style]})",
        "both_label": str(member.both_hands) if member.both_hands else "—",
        "leg_label": str(member.leg_band) if member.leg_band else "—",
    }


def _entry_view(entry: tournament_db.Entry, entry_format: core.EntryFormat) -> dict:
    members = [_member_view(member) for member in entry.members]
    total = core.team_rank_total((m["rank_value"] for m in members), entry_format.players_per_match)
    cells = list(members)
    while len(cells) < entry_format.max_members:
        # 試合に出る人数に足りない枠は「未定」、控え(5人目)の空き枠は空欄
        cells.append({"filled": False, "name": "未定" if len(cells) < entry_format.min_members else ""})
    if total.total is None:
        total_text = "－"
    else:
        total_text = str(total.total)
    return {
        "id": entry.id,
        "name": entry.name,
        "is_mine": entry.is_mine,
        "members": members,
        "cells": cells,
        "count_label": (
            f"メンバー{len(members)}/{entry_format.min_members}" if len(members) < entry_format.min_members else None
        ),
        "total_text": total_text,
        "total_unknown": total.unknown,
        "can_add_member": len(members) < entry_format.max_members,
    }


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
    room_summary: Callable[[sqlite3.Row], dict],
    counts_text: Callable[[dict], dict],
) -> None:
    """/tournaments以下のルートをappに登録する(player_pages.register_routesと同じ理由で直接登録する)。"""

    def css_versions() -> dict:
        return {
            "private_rooms_css_version": static_asset_version("private_rooms.css"),
            "tournaments_css_version": static_asset_version("tournaments.css"),
            "tournaments_js_version": static_asset_version("tournaments.js"),
        }

    def room_totals(rooms: list[dict]) -> dict:
        counts = {key: sum(room[key] for room in rooms) for key in ("total", "win", "draw", "lose")}
        return {**counts_text(counts), "rooms": len(rooms)}

    def fetch_rooms(conn: sqlite3.Connection, tournament_id: int, kind: str) -> list[dict]:
        return [room_summary(row) for row in db.fetch_private_rooms(conn, tournament_id, kind)]

    # --- 一覧 ---------------------------------------------------------------

    def render_list(request: Request, *, error: Optional[str] = None, form: Optional[dict] = None, status=None):
        today = now_jst().date()
        conn = connect(db_path)
        try:
            tournaments = tournament_db.fetch_tournaments(conn)
            upcoming, finished = [], []
            for tournament in tournaments:
                entries = tournament_db.fetch_entries(conn, tournament.id)
                practice = room_totals(fetch_rooms(conn, tournament.id, core.ROOM_KIND_PRACTICE))
                main = room_totals(fetch_rooms(conn, tournament.id, core.ROOM_KIND_MAIN))
                sub = [tournament.format.label, f"{len(entries)}エントリー" if entries else "エントリー未登録"]
                row = {
                    "id": tournament.id,
                    "name": tournament.name,
                    "sub": " ・ ".join(sub),
                    "mine_missing": not any(entry.is_mine for entry in entries),
                    "practice": _rooms_text(practice),
                    "main": _rooms_text(main),
                }
                days = tournament.days
                if core.is_finished(days, today):
                    row["date"] = _format_day(days[0], with_time=False)
                    row["sort_key"] = max(days)
                    finished.append(row)
                else:
                    if days:
                        row["date"] = _format_day(days[0]) + (f" ほか{len(days) - 1}日" if len(days) > 1 else "")
                    else:
                        row["date"] = None
                    row["countdown"] = core.countdown_text(days, today)
                    row["sort_key"] = (0, days[0]) if days else (1, tournament.id)
                    upcoming.append(row)
        finally:
            conn.close()
        upcoming.sort(key=lambda row: row["sort_key"])
        finished.sort(key=lambda row: row["sort_key"], reverse=True)
        context = {
            "upcoming": upcoming,
            "finished": finished,
            "formats": core.FORMATS,
            "error": error,
            "form": form or _empty_form(),
            "form_open": form is not None,
            "status_message": _STATUS_MESSAGES.get(status or ""),
            **css_versions(),
        }
        return templates.TemplateResponse(request, "tournaments.html", context, status_code=400 if error else 200)

    @app.get("/tournaments")
    def tournaments_page(request: Request, status: Optional[str] = None):
        """大会一覧。"""
        return render_list(request, status=status)

    @app.post("/tournaments")
    async def tournament_create(request: Request):
        """大会を登録する。入力の誤りは入力値を残したまま一覧のページで知らせる。"""
        form = await request.form()
        values = {
            "code": str(form.get("code", "")),
            "name": str(form.get("name", "")),
            "entry_format": str(form.get("entry_format", "")),
            "host_name": str(form.get("host_name", "")),
            "memo": str(form.get("memo", "")),
            "days": [str(day) for day in form.getlist("day") if str(day).strip()],
        }
        conn = connect(db_path)
        try:
            tournament_input = core.parse_tournament_input(
                name=values["name"],
                entry_format=values["entry_format"],
                host_name=values["host_name"],
                memo=values["memo"],
                days=values["days"],
            )
            tournament_id = tournament_db.create_tournament(conn, values["code"], tournament_input)
        except TournamentInputError as error:
            _logger.warning("大会を登録できませんでした: %s", error)
            return render_list(request, error=str(error), form=values)
        finally:
            conn.close()
        return RedirectResponse(f"/tournaments/{tournament_id}?status=created", status_code=303)

    # --- 大会ページ -----------------------------------------------------------

    def render_detail(
        request: Request,
        tournament_id: int,
        *,
        status: Optional[str] = None,
        error: Optional[str] = None,
        open_entry: Optional[int] = None,
        form: Optional[dict] = None,
    ):
        conn = connect(db_path)
        try:
            tournament = tournament_db.fetch_tournament(conn, tournament_id)
            if tournament is None:
                raise HTTPException(status_code=404, detail="大会が見つかりません")
            entries = tournament_db.fetch_entries(conn, tournament_id)
            main_rooms = fetch_rooms(conn, tournament_id, core.ROOM_KIND_MAIN)
            practice_rooms = fetch_rooms(conn, tournament_id, core.ROOM_KIND_PRACTICE)
            linked_room_count = tournament_db.count_linked_rooms(conn, tournament_id)
            available_names = tournament_db.available_player_names(conn, tournament_id)
        finally:
            conn.close()
        entry_views = [_entry_view(entry, tournament.format) for entry in entries]
        context = {
            "tournament": {
                "id": tournament.id,
                "code": tournament.code,
                "name": tournament.name,
                "format_label": tournament.format.label,
                "host_name": tournament.host_name,
                "memo": tournament.memo,
                "days": [_format_day(day) for day in tournament.days],
                "max_members": tournament.format.max_members,
                "players_per_match": tournament.format.players_per_match,
            },
            "entries": entry_views,
            "mine_missing": not any(entry.is_mine for entry in entries),
            "main_rooms": main_rooms,
            "practice_rooms": practice_rooms,
            "main_totals": room_totals(main_rooms),
            "practice_totals": room_totals(practice_rooms),
            "formats": core.FORMATS,
            "format_locked": bool(entries),
            "can_delete": linked_room_count == 0,
            "available_names": available_names,
            "status_message": _STATUS_MESSAGES.get(status or ""),
            "error": error,
            "open_entry": open_entry,
            "form": form or _tournament_form(tournament),
            "form_open": form is not None,
            "play_style_labels": _PLAY_STYLE_LABELS,
            **css_versions(),
        }
        return templates.TemplateResponse(request, "tournament.html", context, status_code=400 if form else 200)

    def detail_url(tournament_id: int, **params) -> str:
        query = {key: value for key, value in params.items() if value is not None}
        return f"/tournaments/{tournament_id}" + (f"?{urlencode(query)}" if query else "")

    @app.get("/tournaments/{tournament_id}")
    def tournament_page(
        request: Request,
        tournament_id: int,
        status: Optional[str] = None,
        error: Optional[str] = None,
        entry: Optional[int] = None,
    ):
        """大会ページ。"""
        return render_detail(request, tournament_id, status=status, error=error, open_entry=entry)

    @app.post("/tournaments/{tournament_id}")
    async def tournament_update(request: Request, tournament_id: int):
        """大会の名前・形式・主催者・メモ・日程を保存する(大会IDは変えない)。"""
        form = await request.form()
        values = {
            "name": str(form.get("name", "")),
            "entry_format": str(form.get("entry_format", "")),
            "host_name": str(form.get("host_name", "")),
            "memo": str(form.get("memo", "")),
            "days": [str(day) for day in form.getlist("day") if str(day).strip()],
        }
        conn = connect(db_path)
        try:
            current = tournament_db.fetch_tournament(conn, tournament_id)
            if current is None:
                raise HTTPException(status_code=404, detail="大会が見つかりません")
            values["code"] = current.code
            tournament_input = core.parse_tournament_input(
                name=values["name"],
                entry_format=values["entry_format"],
                host_name=values["host_name"],
                memo=values["memo"],
                days=values["days"],
            )
            tournament_db.update_tournament(conn, tournament_id, tournament_input)
        except TournamentInputError as error:
            _logger.warning("大会(tournaments.id=%d)を保存できませんでした: %s", tournament_id, error)
            return render_detail(request, tournament_id, error=str(error), form=values)
        finally:
            conn.close()
        return RedirectResponse(detail_url(tournament_id, status="saved"), status_code=303)

    @app.post("/tournaments/{tournament_id}/delete")
    def tournament_delete(tournament_id: int):
        """大会を削除する(紐付いた部屋が無いときだけ。ページ側で確認ダイアログを挟む)。"""
        conn = connect(db_path)
        try:
            tournament_db.delete_tournament(conn, tournament_id)
        except TournamentInputError as error:
            return RedirectResponse(detail_url(tournament_id, error=str(error)), status_code=303)
        except ValueError:
            raise HTTPException(status_code=404, detail="大会が見つかりません")
        finally:
            conn.close()
        return RedirectResponse("/tournaments?status=deleted", status_code=303)

    # --- エントリー -------------------------------------------------------------

    @app.post("/tournaments/{tournament_id}/entries")
    def entry_create(tournament_id: int, name: str = Form(""), is_mine: Optional[str] = Form(None)):
        """エントリーを追加する(メンバーは追加した後でその行から加える)。"""
        conn = connect(db_path)
        try:
            entry_id = tournament_db.create_entry(conn, tournament_id, core.clean_entry_name(name), is_mine is not None)
        except TournamentInputError as error:
            return RedirectResponse(detail_url(tournament_id, error=str(error)), status_code=303)
        except ValueError:
            raise HTTPException(status_code=404, detail="大会が見つかりません")
        finally:
            conn.close()
        return RedirectResponse(detail_url(tournament_id, entry=entry_id, status="entry_created"), status_code=303)

    @app.post("/tournaments/{tournament_id}/entries/{entry_id}")
    async def entry_update(request: Request, tournament_id: int, entry_id: int):
        """エントリーの名前・自分のチームの印・メンバーの出場スタイルを保存し、外すメンバーを外す。

        出場スタイルは`style_<メンバーのid>`、外すメンバーは`remove`(複数)で受け取る。
        """
        form = await request.form()
        play_styles = {}
        for key, value in form.items():
            if key.startswith("style_") and key[len("style_") :].isdigit():
                play_styles[int(key[len("style_") :])] = str(value)
        removed = {int(value) for value in form.getlist("remove") if str(value).isdigit()}
        conn = connect(db_path)
        try:
            tournament_db.update_entry(
                conn,
                tournament_id,
                entry_id,
                name=core.clean_entry_name(str(form.get("name", ""))),
                is_mine=form.get("is_mine") is not None,
                play_styles=play_styles,
                removed_member_ids=removed,
            )
        except TournamentInputError as error:
            return RedirectResponse(detail_url(tournament_id, entry=entry_id, error=str(error)), status_code=303)
        except ValueError:
            raise HTTPException(status_code=404, detail="エントリーが見つかりません")
        finally:
            conn.close()
        return RedirectResponse(detail_url(tournament_id, entry=entry_id, status="entry_saved"), status_code=303)

    @app.post("/tournaments/{tournament_id}/entries/{entry_id}/members")
    def entry_member_add(tournament_id: int, entry_id: int, player_name: str = Form("")):
        """名前またはエイリアスでプレイヤーを探し、メンバーに加える。"""
        conn = connect(db_path)
        try:
            tournament_db.add_entry_member(conn, tournament_id, entry_id, player_name)
        except TournamentInputError as error:
            _logger.warning("エントリー(tournament_entries.id=%d)にメンバーを加えられませんでした: %s", entry_id, error)
            return RedirectResponse(detail_url(tournament_id, entry=entry_id, error=str(error)), status_code=303)
        except ValueError:
            raise HTTPException(status_code=404, detail="エントリーが見つかりません")
        finally:
            conn.close()
        return RedirectResponse(detail_url(tournament_id, entry=entry_id, status="member_added"), status_code=303)

    @app.post("/tournaments/{tournament_id}/entries/{entry_id}/delete")
    def entry_delete(tournament_id: int, entry_id: int):
        """エントリーをメンバーごと削除する(ページ側で確認ダイアログを挟む)。"""
        conn = connect(db_path)
        try:
            tournament_db.delete_entry(conn, tournament_id, entry_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="エントリーが見つかりません")
        finally:
            conn.close()
        return RedirectResponse(detail_url(tournament_id, status="entry_deleted"), status_code=303)


def tournament_choices(conn: sqlite3.Connection) -> list[dict]:
    """専用部屋の個別ページの「大会」の選択肢(新しく登録した大会が上)。"""
    return [{"id": t.id, "name": t.name} for t in reversed(tournament_db.fetch_tournaments(conn))]


def room_link_label(conn: sqlite3.Connection, row: sqlite3.Row) -> Optional[dict]:
    """専用部屋が大会の部屋なら、見出しの印と戻り先に使う情報を返す。普通の専用部屋ならNone。"""
    if row["tournament_id"] is None:
        return None
    tournament = tournament_db.fetch_tournament(conn, row["tournament_id"])
    if tournament is None:
        return None
    parts = [tournament.name, core.ROOM_KINDS.get(row["tournament_kind"], "")]
    if row["stage_name"]:
        parts.append(row["stage_name"])
    return {
        "id": tournament.id,
        "name": tournament.name,
        "label": " ・ ".join(part for part in parts if part),
        # Issue #522: 大会固有のページ(無い大会はNone)
        "special_page": tournament_registry.room_page(tournament.code, row["id"]),
    }

