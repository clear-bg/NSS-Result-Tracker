"""アリーナのデータページ(/arena/data、Issue #556)。

NSS-Order-Estimatorの「アリーナデータ」タブを移したもの。OBSには載せない。/arenaから開く。

- 左にレートのランキング、右に選んだプレイヤーの戦績(まとめ・レート推移・直近の履歴・相性・
  チーム別の成績)。シーズン(または全期間)とプレイヤーはURLのクエリで持つ
- 値はどれもDBに保存しておらず、対象のセッションから読むたびに求める(`arena.core`の
  `replay`・`player_details`、Issue #553)
- レートの色分け(境目の値)は元と同じ。元は暗い背景の上で文字の色を変えていたが、このページは
  白い背景のため、文字の色は変えずに色の点を添える
- 自動更新はしない
"""

import math
import sqlite3
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates

from nss_tracker.arena import core
from nss_tracker.arena.core import ArenaInputError
from nss_tracker.database import arena as arena_db

_HISTORY_LIMIT = 10
# レートの色分け(元のRatingToColorConverterと同じ境目)。(この値未満, 色, 呼び名)
_RATING_BANDS = (
    (1200, "#e5484d", "1200未満"),
    (1450, "#f2994a", "1200〜"),
    (1550, "#e0b400", "1450〜"),
    (1700, "#3fb950", "1550〜"),
    (1900, "#3987e5", "1700〜"),
    (math.inf, "#a56ee8", "1900〜"),
)

_CHART_WIDTH = 640
_CHART_HEIGHT = 230
_CHART_LEFT = 46
_CHART_RIGHT = 14
_CHART_TOP = 12
_CHART_BOTTOM = 26


def _rating_color(rating: float) -> str:
    return next(color for limit, color, _ in _RATING_BANDS if rating < limit)


def _percent(numerator: int, denominator: int) -> str:
    return f"{numerator / denominator:.1%}" if denominator else "-"


def _y_step(span: float) -> float:
    """縦軸の目盛りの間隔(目盛りが4〜6本程度になる切りのよい値)。"""
    rough = span / 4
    for step in (10, 20, 50, 100, 200, 500):
        if rough <= step:
            return step
    return 1000


def _build_rate_chart(history: list[core.RatingPoint]) -> Optional[dict]:
    """レート推移の折れ線グラフ(SVGに描く座標)。横軸は何回目の参加か、縦軸はレート。"""
    if not history:
        return None
    ratings = [point.rating for point in history]
    # 初期レートの線を必ず範囲に入れる(上がったのか下がったのかが分かるように)
    low = min(ratings + [core.DEFAULT_RATING])
    high = max(ratings + [core.DEFAULT_RATING])
    step = _y_step(max(high - low, 10))
    axis_min = math.floor(low / step) * step
    axis_max = math.ceil(high / step) * step
    if axis_max == axis_min:
        axis_max += step
    if high > axis_max - step * 0.1:
        axis_max += step
    if low < axis_min + step * 0.1:
        axis_min -= step
    plot_w = _CHART_WIDTH - _CHART_LEFT - _CHART_RIGHT
    plot_h = _CHART_HEIGHT - _CHART_TOP - _CHART_BOTTOM
    count = len(history)
    x_max = max(count, 5)

    def x_of(number: int) -> float:
        return round(_CHART_LEFT + 14 + (plot_w - 28) * (number - 1) / (x_max - 1), 1)

    def y_of(rating: float) -> float:
        return round(_CHART_TOP + plot_h * (1 - (rating - axis_min) / (axis_max - axis_min)), 1)

    x_step = 1 if x_max <= 20 else 5 if x_max <= 50 else 10 if x_max <= 100 else 20
    x_ticks = sorted({1, *range(x_step, x_max + 1, x_step)})
    y_ticks = []
    value = axis_min
    while value <= axis_max + 0.1:
        y_ticks.append({"y": y_of(value), "label": f"{value:.0f}"})
        value += step
    points = [
        {
            "x": x_of(index),
            "y": y_of(point.rating),
            "label": f"{index}回目 {point.held_at:%Y/%m/%d} レート {point.rating:.0f}",
        }
        for index, point in enumerate(history, start=1)
    ]
    return {
        "width": _CHART_WIDTH,
        "height": _CHART_HEIGHT,
        "left": _CHART_LEFT,
        "right": _CHART_WIDTH - _CHART_RIGHT,
        "top": _CHART_TOP,
        "bottom": _CHART_HEIGHT - _CHART_BOTTOM,
        "x_ticks": [{"x": x_of(number), "label": str(number)} for number in x_ticks],
        "y_ticks": y_ticks,
        "base_y": y_of(core.DEFAULT_RATING),
        "polyline": " ".join(f"{point['x']},{point['y']}" for point in points),
        "points": points,
        "last": points[-1],
        "last_label": f"{history[-1].rating:.0f}",
    }


def _session_summary(session: arena_db.ArenaSession) -> str:
    top = sorted(session.players, key=lambda player: (player.rank, player.slot))[:3]
    ranks = "、".join(f"{player.rank}位: {player.name}" for player in top)
    return f"部屋主: {session.host.name} | {ranks}"


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
) -> None:
    """/arena/dataをappに登録する。"""

    @app.get("/arena/data")
    def arena_data_page(request: Request, season: Optional[str] = None, player: Optional[int] = None):
        """レートのランキングと、選んだプレイヤーの戦績。`season`はシーズンのIDか`all`(全期間)。"""
        error = None
        conn = connect(db_path)
        try:
            try:
                active = arena_db.ensure_first_season(conn)
            except ArenaInputError as exc:
                active = None
                error = str(exc)
            seasons = arena_db.fetch_seasons(conn)
            season_ids = {item.id for item in seasons}
            # 既定は進行中のシーズン。無ければ全期間
            if season == "all" or (season is None and active is None):
                season_id = None
            elif season is not None and season.isdigit() and int(season) in season_ids:
                season_id = int(season)
            else:
                season_id = active.id if active else None
            sessions = arena_db.fetch_sessions(conn, season_id)  # 新しい順
        finally:
            conn.close()

        names = {entry.player_id: entry.name for session in sessions for entry in session.players}
        standings = core.replay(session.result() for session in sessions)
        ordered = sorted(standings.values(), key=lambda item: (-item.rating, names[item.player_id].casefold()))
        selected = player if player in standings else None
        season_value = "all" if season_id is None else str(season_id)
        ranking = [
            {
                "rank": index,
                "player_id": standing.player_id,
                "name": names[standing.player_id],
                "rating": f"{standing.rating:.0f}",
                "color": _rating_color(standing.rating),
                "sessions": standing.sessions,
                "selected": standing.player_id == selected,
            }
            for index, standing in enumerate(ordered, start=1)
        ]

        detail = None
        if selected is not None:
            standing = standings[selected]
            details = core.player_details(
                selected,
                (
                    core.SessionLineup([entry.player_id for entry in session.players], session.winners)
                    for session in sessions
                ),
            )
            stats = details.stats
            mine = [
                (session, next(entry for entry in session.players if entry.player_id == selected))
                for session in sessions
                if any(entry.player_id == selected for entry in session.players)
            ]

            def affinities(items: list[core.Affinity]) -> list[dict]:
                return [
                    {
                        "player_id": item.player_id,
                        "name": names[item.player_id],
                        "rounds": item.rounds,
                        "wins": item.wins,
                        "rate": f"{item.win_rate:.0%}",
                    }
                    for item in items
                ]

            detail = {
                "name": names[selected],
                "rank": next(row["rank"] for row in ranking if row["player_id"] == selected),
                "sessions": stats.sessions,
                "firsts": stats.firsts,
                "first_rate": _percent(stats.firsts, stats.sessions),
                "rating": f"{standing.rating:.0f}",
                "rating_color": _rating_color(standing.rating),
                "average_rank": f"{stats.average_rank:.2f}",
                "round_rate": _percent(stats.round_wins, stats.rounds),
                "round_wins": stats.round_wins,
                "rounds": stats.rounds,
                "blue": {
                    "rate": _percent(stats.blue_wins, stats.blue_rounds),
                    "wins": stats.blue_wins,
                    "rounds": stats.blue_rounds,
                },
                "orange": {
                    "rate": _percent(stats.orange_wins, stats.orange_rounds),
                    "wins": stats.orange_wins,
                    "rounds": stats.orange_rounds,
                },
                "chart": _build_rate_chart(standing.history),
                "history": [
                    {
                        "session_id": session.id,
                        "held_at": f"{session.held_at:%Y/%m/%d %H:%M}",
                        "rank": entry.rank,
                        "wins": entry.wins,
                        "summary": _session_summary(session),
                    }
                    for session, entry in mine[:_HISTORY_LIMIT]
                ],
                "history_total": len(mine),
                "partners": affinities(details.best_partners()),
                "rivals": affinities(details.worst_rivals()),
            }

        context = {
            "arena_css_version": static_asset_version("arena.css"),
            "seasons": [{"value": "all", "name": "全期間"}]
            + [{"value": str(item.id), "name": item.name + ("(進行中)" if item.is_active else "")} for item in seasons],
            "season_value": season_value,
            "session_count": len(sessions),
            "ranking": ranking,
            "players": sorted(
                ({"id": row["player_id"], "name": row["name"]} for row in ranking), key=lambda row: row["name"].casefold()
            ),
            "selected": selected,
            "detail": detail,
            "bands": [{"color": color, "label": label} for _, color, label in _RATING_BANDS],
            "min_rounds": core.AFFINITY_MIN_ROUNDS,
            "history_limit": _HISTORY_LIMIT,
            "error": error,
        }
        return templates.TemplateResponse(request, "arena_data.html", context)
