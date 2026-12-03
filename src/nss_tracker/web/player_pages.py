"""プレイヤー管理ページ(/players、Issue #517)。

専用部屋・大会で使う名簿(プレイヤーDB)を手で入力・編集するページ。OBSには載せない。
見た目はArtifactのモックアップ3案から「コンパクトな表+行を開いて編集」の案を
ユーザーと選んだ。

- 一覧は名前・両手/レッグバンドの最高ランク・エイリアスの件数だけを出し、行を
  クリックするとその場で編集欄(名前・最高ランク・メモ・エイリアス)が開く
  (`<details>`を使うためJS無しで開閉できる)
- メモは表示崩れを避けるため一覧には本文を出さず、メモがある人の名前の横に
  アイコンだけを出す
- 見出しで並べ替えられる。最高ランクはランクの順(∞1がS9より上)で、未入力は常に最後
  (players.sort_players)。並び順・開いている行はURLのクエリで持ち、保存後の
  リダイレクトでも保つ
- OCRの誤読から追加したエイリアス(#521で入る)は点線の枠と「OCR」の印で区別し、
  その場で消せる

server.pyが大きくなりすぎないよう、ルートはこのモジュールにまとめ、create_app()が
register_routes()で登録する。
"""

import logging
import sqlite3
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from nss_tracker import players as player_rules
from nss_tracker.database import players as player_db
from nss_tracker.players import PlayerInputError

_logger = logging.getLogger("nss_tracker.web")

_DEFAULT_SORT = "both"
_DEFAULT_DESCENDING = {"name": False, "both": True, "leg": True}
_SORT_LABELS = {"name": "名前", "both": "両手", "leg": "レッグバンド"}
_STATUS_MESSAGES = {
    "created": "プレイヤーを追加しました。",
    "saved": "保存しました。",
    "deleted": "プレイヤーを削除しました。",
    "alias_added": "エイリアスを追加しました。",
    "alias_deleted": "エイリアスを削除しました。",
}


def _normalize_sort(sort: Optional[str], direction: Optional[str]) -> tuple[str, bool]:
    column = sort if sort in player_rules.SORT_COLUMNS else _DEFAULT_SORT
    if direction in ("asc", "desc"):
        return column, direction == "desc"
    return column, _DEFAULT_DESCENDING[column]


def _players_url(sort: str, descending: bool, **params) -> str:
    query = {"sort": sort, "dir": "desc" if descending else "asc"}
    query.update({key: value for key, value in params.items() if value is not None})
    return "/players?" + urlencode(query)


def _rank_form_values(rank) -> tuple[str, str]:
    return (rank.tier, str(rank.value)) if rank is not None else ("", "")


def _player_view(player: player_db.Player, form_values: Optional[dict] = None) -> dict:
    both_tier, both_value = _rank_form_values(player.both_hands)
    leg_tier, leg_value = _rank_form_values(player.leg_band)
    values = {
        "name": player.name,
        "both_tier": both_tier,
        "both_value": both_value,
        "leg_tier": leg_tier,
        "leg_value": leg_value,
        "memo": player.memo or "",
    }
    if form_values is not None:
        values.update(form_values)
    ocr_count = sum(1 for alias in player.aliases if alias.source == player_rules.ALIAS_SOURCE_OCR)
    return {
        "id": player.id,
        "name": player.name,
        "both_label": str(player.both_hands) if player.both_hands else None,
        "leg_label": str(player.leg_band) if player.leg_band else None,
        "has_memo": bool(player.memo),
        "alias_count": len(player.aliases),
        "ocr_count": ocr_count,
        "aliases": [
            {
                "id": alias.id,
                "alias": alias.alias,
                "is_ocr": alias.source == player_rules.ALIAS_SOURCE_OCR,
                "added_at": f"{alias.created_at:%m/%d}",
            }
            for alias in player.aliases
        ],
        "form": values,
    }


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
) -> None:
    """/players以下のルートをappに登録する。

    APIRouterをinclude_routerすると、このFastAPIのバージョンではapp.routesに個々のパスが
    並ばず、/adminのリンク先の存在チェック(server._admin_page_link_groups)で見つからない
    ため、appに直接登録する。
    """

    def render(
        request: Request,
        *,
        sort: Optional[str],
        direction: Optional[str],
        open_id: Optional[int] = None,
        status: Optional[str] = None,
        error: Optional[str] = None,
        error_player_id: Optional[int] = None,
        form_values: Optional[dict] = None,
        add_form_values: Optional[dict] = None,
        status_code: int = 200,
    ):
        column, descending = _normalize_sort(sort, direction)
        conn = connect(db_path)
        try:
            players = player_db.fetch_players(conn)
        finally:
            conn.close()
        rows = [
            _player_view(player, form_values if player.id == error_player_id else None)
            for player in player_rules.sort_players(players, column, descending)
        ]
        headers = []
        for key in player_rules.SORT_COLUMNS:
            active = key == column
            next_descending = (not descending) if active else _DEFAULT_DESCENDING[key]
            headers.append(
                {
                    "label": _SORT_LABELS[key],
                    "url": _players_url(key, next_descending),
                    "active": active,
                    "indicator": ("▼" if descending else "▲") if active else "↕",
                    "aria_sort": ("descending" if descending else "ascending") if active else "none",
                }
            )
        context = {
            "players": rows,
            "total": len(rows),
            "headers": headers,
            "sort": column,
            "dir": "desc" if descending else "asc",
            "open_id": open_id,
            "tiers": player_rules.PEAK_RANK_TIERS,
            "status_message": _STATUS_MESSAGES.get(status or ""),
            "error": error,
            "error_player_id": error_player_id,
            "add_form_open": add_form_values is not None,
            "add_form": add_form_values
            or {"name": "", "both_tier": "", "both_value": "", "leg_tier": "", "leg_value": "", "memo": ""},
            "players_css_version": static_asset_version("players.css"),
        }
        return templates.TemplateResponse(request, "players.html", context, status_code=status_code)

    @app.get("/players")
    def players_page(
        request: Request,
        sort: Optional[str] = None,
        dir: Optional[str] = None,
        open: Optional[int] = None,
        status: Optional[str] = None,
    ):
        """プレイヤーの一覧。自動更新はしない(入力途中のフォームが差し替わらないように)。"""
        return render(request, sort=sort, direction=dir, open_id=open, status=status)

    def _form_values(name, both_tier, both_value, leg_tier, leg_value, memo) -> dict:
        return {
            "name": name,
            "both_tier": both_tier,
            "both_value": both_value,
            "leg_tier": leg_tier,
            "leg_value": leg_value,
            "memo": memo,
        }

    @app.post("/players")
    def player_create(
        request: Request,
        name: str = Form(""),
        both_tier: str = Form(""),
        both_value: str = Form(""),
        leg_tier: str = Form(""),
        leg_value: str = Form(""),
        memo: str = Form(""),
        sort: str = Form(""),
        dir: str = Form(""),
    ):
        """プレイヤーを追加する。入力の誤りは入力値を残したまま同じページで知らせる。"""
        column, descending = _normalize_sort(sort, dir)
        conn = connect(db_path)
        try:
            player_input = player_rules.parse_player_input(
                name=name, both_tier=both_tier, both_value=both_value, leg_tier=leg_tier, leg_value=leg_value, memo=memo
            )
            player_id = player_db.create_player(conn, player_input)
        except PlayerInputError as error:
            _logger.warning("プレイヤーを追加できませんでした: %s", error)
            return render(
                request,
                sort=column,
                direction="desc" if descending else "asc",
                error=str(error),
                add_form_values=_form_values(name, both_tier, both_value, leg_tier, leg_value, memo),
                status_code=400,
            )
        finally:
            conn.close()
        return RedirectResponse(_players_url(column, descending, open=player_id, status="created"), status_code=303)

    @app.post("/players/{player_id}")
    def player_update(
        request: Request,
        player_id: int,
        name: str = Form(""),
        both_tier: str = Form(""),
        both_value: str = Form(""),
        leg_tier: str = Form(""),
        leg_value: str = Form(""),
        memo: str = Form(""),
        sort: str = Form(""),
        dir: str = Form(""),
    ):
        """プレイヤーの名前・最高ランク・メモを保存する。"""
        column, descending = _normalize_sort(sort, dir)
        conn = connect(db_path)
        try:
            if player_db.fetch_player(conn, player_id) is None:
                raise HTTPException(status_code=404, detail="プレイヤーが見つかりません")
            player_input = player_rules.parse_player_input(
                name=name, both_tier=both_tier, both_value=both_value, leg_tier=leg_tier, leg_value=leg_value, memo=memo
            )
            player_db.update_player(conn, player_id, player_input)
        except PlayerInputError as error:
            _logger.warning("プレイヤー(players.id=%d)を保存できませんでした: %s", player_id, error)
            return render(
                request,
                sort=column,
                direction="desc" if descending else "asc",
                open_id=player_id,
                error=str(error),
                error_player_id=player_id,
                form_values=_form_values(name, both_tier, both_value, leg_tier, leg_value, memo),
                status_code=400,
            )
        finally:
            conn.close()
        return RedirectResponse(_players_url(column, descending, open=player_id, status="saved"), status_code=303)

    @app.post("/players/{player_id}/delete")
    def player_delete(request: Request, player_id: int, sort: str = Form(""), dir: str = Form("")):
        """プレイヤーをエイリアスごと削除する(ページ側で確認ダイアログを挟む)。

        大会のエントリーに入っている人は削除できない(Issue #518)。
        """
        column, descending = _normalize_sort(sort, dir)
        conn = connect(db_path)
        try:
            player_db.delete_player(conn, player_id)
        except PlayerInputError as error:
            _logger.warning("プレイヤーを削除できませんでした(players.id=%d): %s", player_id, error)
            return render(
                request,
                sort=column,
                direction="desc" if descending else "asc",
                open_id=player_id,
                error=str(error),
                status_code=400,
            )
        except ValueError:
            raise HTTPException(status_code=404, detail="プレイヤーが見つかりません")
        finally:
            conn.close()
        return RedirectResponse(_players_url(column, descending, status="deleted"), status_code=303)

    @app.post("/players/{player_id}/aliases")
    def alias_add(
        request: Request, player_id: int, alias: str = Form(""), sort: str = Form(""), dir: str = Form("")
    ):
        """エイリアスを手で追加する。"""
        column, descending = _normalize_sort(sort, dir)
        conn = connect(db_path)
        try:
            if player_db.fetch_player(conn, player_id) is None:
                raise HTTPException(status_code=404, detail="プレイヤーが見つかりません")
            player_db.add_alias(conn, player_id, alias)
        except PlayerInputError as error:
            _logger.warning("エイリアスを追加できませんでした(players.id=%d): %s", player_id, error)
            return render(
                request,
                sort=column,
                direction="desc" if descending else "asc",
                open_id=player_id,
                error=str(error),
                error_player_id=player_id,
                form_values={"alias": alias},
                status_code=400,
            )
        finally:
            conn.close()
        return RedirectResponse(_players_url(column, descending, open=player_id, status="alias_added"), status_code=303)

    @app.post("/players/{player_id}/aliases/{alias_id}/delete")
    def alias_delete(player_id: int, alias_id: int, sort: str = Form(""), dir: str = Form("")):
        """エイリアスを削除する。"""
        column, descending = _normalize_sort(sort, dir)
        conn = connect(db_path)
        try:
            player_db.delete_alias(conn, player_id, alias_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="エイリアスが見つかりません")
        finally:
            conn.close()
        return RedirectResponse(
            _players_url(column, descending, open=player_id, status="alias_deleted"), status_code=303
        )

