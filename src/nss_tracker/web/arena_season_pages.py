"""アリーナのシーズン管理ページ(/arena/seasons、Issue #555)。

NSS-Order-Estimatorの「シーズン管理」タブを移したもの。OBSには載せない。/arenaから開く。

- シーズンの一覧(新しい順)、新しいシーズンの開始、進行中のシーズンの切り替え、名前・期間の編集、削除
- 決まり(期間が重ならないこと、削除できる条件等)は`arena.core`と`database/arena.py`にあり、
  このページは入力を受けて呼ぶだけ
- 編集は「編集」を押した行の下にだけ入力欄を開く(`?edit=N`)。入力の誤りは、入力値を残したまま
  同じページで知らせる
- 自動更新はしない(入力途中のフォームが差し替わらないように)
"""

import logging
import sqlite3
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from nss_tracker.arena.core import ArenaInputError
from nss_tracker.database import arena as arena_db

_logger = logging.getLogger("nss_tracker.web")

_STATUS_MESSAGES = {
    "started": "新しいシーズンを始めました。",
    "activated": "進行中のシーズンを切り替えました。",
    "updated": "シーズンを更新しました。",
    "deleted": "シーズンを削除しました。",
}


def _parse_date(text: str, label: str, required: bool) -> Optional[date]:
    text = text.strip()
    if not text:
        if required:
            raise ArenaInputError(f"{label}を入力してください")
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ArenaInputError(f"{label}の日付が正しくありません") from None


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
) -> None:
    """/arena/seasons以下のルートをappに登録する。"""

    def render(
        request: Request,
        *,
        status: Optional[str] = None,
        error: Optional[str] = None,
        edit_id: Optional[int] = None,
        edit_form: Optional[dict] = None,
        status_code: int = 200,
    ):
        conn = connect(db_path)
        try:
            try:
                arena_db.ensure_first_season(conn)
            except ArenaInputError as exc:
                error = error or str(exc)
            seasons = arena_db.fetch_seasons(conn)
        finally:
            conn.close()
        active = next((season for season in seasons if season.is_active), None)
        rows = []
        for season in seasons:
            editing = season.id == edit_id
            rows.append(
                {
                    "id": season.id,
                    "name": season.name,
                    "start_date": f"{season.start_date:%Y/%m/%d}",
                    "end_date": f"{season.end_date:%Y/%m/%d}" if season.end_date else "-",
                    "session_count": season.session_count,
                    "is_active": season.is_active,
                    "can_delete": arena_db.can_delete_season(season, seasons),
                    "editing": editing,
                    # 入力の誤りで差し戻すときは入力値、そうでなければ今の値
                    "form": (edit_form if editing and edit_form else None)
                    or {
                        "name": season.name,
                        "start_date": season.start_date.isoformat(),
                        "end_date": season.end_date.isoformat() if season.end_date else "",
                    },
                }
            )
        context = {
            "arena_css_version": static_asset_version("arena.css"),
            "active_name": active.name if active else None,
            "seasons": rows,
            "status_message": _STATUS_MESSAGES.get(status or ""),
            "error": error,
        }
        return templates.TemplateResponse(request, "arena_seasons.html", context, status_code=status_code)

    def require_season(conn: sqlite3.Connection, season_id: int) -> arena_db.Season:
        season = arena_db.fetch_season(conn, season_id)
        if season is None:
            raise HTTPException(status_code=404, detail="シーズンが見つかりません")
        return season

    @app.get("/arena/seasons")
    def arena_seasons_page(request: Request, status: Optional[str] = None, edit: Optional[int] = None):
        """シーズンの一覧。"""
        return render(request, status=status, edit_id=edit)

    @app.post("/arena/seasons/new")
    def arena_season_new(request: Request):
        """今のシーズンを終えて、新しいシーズンを始める。"""
        conn = connect(db_path)
        try:
            arena_db.start_new_season(conn)
        finally:
            conn.close()
        return RedirectResponse("/arena/seasons?status=started", status_code=303)

    @app.post("/arena/seasons/{season_id}/activate")
    def arena_season_activate(season_id: int):
        conn = connect(db_path)
        try:
            season = require_season(conn, season_id)
            arena_db.set_active_season(conn, season_id)
        finally:
            conn.close()
        _logger.info("アリーナの進行中のシーズンを切り替えました: %s", season.name)
        return RedirectResponse("/arena/seasons?status=activated", status_code=303)

    @app.post("/arena/seasons/{season_id}/delete")
    def arena_season_delete(request: Request, season_id: int):
        conn = connect(db_path)
        try:
            require_season(conn, season_id)
            try:
                arena_db.delete_season(conn, season_id)
            except ArenaInputError as exc:
                _logger.warning("アリーナのシーズンを削除できませんでした: %s", exc)
                return render(request, error=str(exc), status_code=400)
        finally:
            conn.close()
        return RedirectResponse("/arena/seasons?status=deleted", status_code=303)

    @app.post("/arena/seasons/{season_id}")
    def arena_season_update(
        request: Request,
        season_id: int,
        name: str = Form(""),
        start_date: str = Form(""),
        end_date: str = Form(""),
    ):
        """シーズンの名前・期間を直す。"""
        form = {"name": name, "start_date": start_date, "end_date": end_date}
        conn = connect(db_path)
        try:
            require_season(conn, season_id)
            try:
                start = _parse_date(start_date, "開始日", required=True)
                end = _parse_date(end_date, "終了日", required=False)
                arena_db.update_season(conn, season_id, name, start, end)
            except ArenaInputError as exc:
                _logger.warning("アリーナのシーズンを更新できませんでした: %s", exc)
                return render(request, error=str(exc), edit_id=season_id, edit_form=form, status_code=400)
        finally:
            conn.close()
        _logger.info("アリーナのシーズンを更新しました: id=%d %s(%s〜%s)", season_id, name.strip(), start, end or "")
        return RedirectResponse("/arena/seasons?status=updated", status_code=303)
