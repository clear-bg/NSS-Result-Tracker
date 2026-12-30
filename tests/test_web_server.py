import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
import pytest
from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nss_tracker import match_activity, match_transition, private_room, shutdown_request, startup_gate, virtual_camera_status
from nss_tracker.config import get_room_type
from nss_tracker.database import db
from nss_tracker.detection.vs_rank import SlotRank
from nss_tracker.tournaments import registry as tournament_registry
from nss_tracker.web import server as server_module
from nss_tracker.state.match_state import MatchResult
from nss_tracker.timeutil import JST, now_jst
from nss_tracker.web.runner import start_web_server_thread
from nss_tracker.web.server import (
    _BOX_PLOT_TITLE,
    _OVERLAY_REFRESH_INTERVAL_MS,
    _OVERLAY_WIDGET_LABELS,
    _RANK_GRAPH_LEFT_PADDING,
    _RANK_GRAPH_MARGIN_LEFT,
    _RANK_GRAPH_ENTRANCE_LINE_DRAW_MS,
    _RANK_GRAPH_MARGIN_RIGHT,
    _RANK_GRAPH_REFRESH_INTERVAL_MS,
    _RANK_GRAPH_TITLE,
    _RANK_GRAPH_VIEWBOX_HEIGHT,
    _RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGE,
    _RANK_GRAPH_VIEWBOX_WIDTH,
    _DEFAULT_TEAM_COLOR,
    _TEAM_COLOR_BLUE,
    _TEAM_COLOR_PINK,
    _VS_RANK_COMPARISON_REFRESH_INTERVAL_MS,
    _aggregate_goal_stats,
    _build_match_log_badges,
    _compute_box_stats,
    _fetch_goal_stats,
    _fetch_rank_graph_summary,
    _fetch_winrate,
    _format_vs_rank_value,
    _fetch_match_log,
    _normalize_team_color,
    _overlay_widget_links,
    _parse_hex_color,
    _percentile,
    _rank_delta_axis_max,
    _rank_graph_x_axis_max,
    _rank_graph_x_tick_step,
    _rank_graph_x_tick_values,
    _rank_graph_y_bounds,
    _rank_graph_y_tick_step,
    _render_rank_delta_box_plot_svg,
    _render_rank_graph_svg,
    _summarize_vs_slot_ranks,
    create_app,
)


@pytest.fixture(autouse=True)
def _reset_startup_gate(monkeypatch):
    """Issue #379: startup_gateはモジュールレベルの状態(threading.Eventはset()が
    不可逆)のため、/adminへの成功POSTがテスト間で状態を漏らさないよう、
    このファイルの全テストの前後で未確認状態にリセットする。
    """
    monkeypatch.setattr(startup_gate, "_obs_scene_switching_confirmed", False)
    monkeypatch.setattr(startup_gate, "_confirmed_event", threading.Event())


@pytest.fixture(autouse=True)
def _default_room_type(monkeypatch):
    """Issue #379: room_typeは起動のたびに未選択(None)にリセットされるため、
    room_type自体を検証対象にしていないテスト(db.save_match_resultがランクを
    賭けない試合でget_room_type()を呼ぶ箇所)がNOT NULL制約で失敗しないよう、
    既定で'random'を設定しておく。room_typeの挙動自体を検証するテストは
    個別にmonkeypatchで上書きする。
    """
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")


def _save_match_result(conn, match: MatchResult, session_id=None) -> int:
    """Issue #306: db.save_match_result()はrank_after/league_changedを書かなく
    なった(手動入力専用、rank_after_ocrへ移動)ため、このモジュールの既存テストが
    前提としていた「MatchResultに渡した値がそのままrank_after/league_changedに
    入る」という挙動をテスト側で再現するヘルパー。save_manual_rank_after()は
    帯番号比較でleague_changedを再計算してしまうため使わず、match側の値を
    そのままUPDATEする(意図的に不整合な値を使うテストの意図を変えないため)。
    """
    match_id = db.save_match_result(conn, match, session_id=session_id)
    if match.rank_after is not None:
        conn.execute(
            "UPDATE matches SET rank_after = ?, league_changed = ? WHERE id = ?",
            (match.rank_after, match.league_changed, match_id),
        )
        conn.commit()
    return match_id


def _extract_select_block(html: str, select_id: str) -> str:
    """指定id(<select id="...">)の要素をタグごと抜き出す(他のselectとの取り違えを避けるため)。"""
    match = re.search(rf'<select id="{select_id}".*?</select>', html, re.DOTALL)
    assert match is not None, f"select#{select_id} が見つかりません"
    return match.group(0)


def _extract_rank_entry_clips(html: str) -> list[dict]:
    """Issue #307: /rank-entryの左側(試合情報・入力フォーム)は動画選択と連動して
    JS側で描画するようになったため、レンダリング結果のHTML文字列ではなく、
    ページに埋め込まれたJSONデータ(サーバー側の実際の出力)を検証する。
    """
    match = re.search(
        r'<script id="rank-entry-clips-data" type="application/json">(.*?)</script>', html, re.DOTALL
    )
    assert match is not None, "rank-entry-clips-dataが見つかりません"
    return json.loads(match.group(1))


def test_health_endpoint(tmp_path: Path):
    app = create_app(tmp_path / "test.db")
    client = TestClient(app)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_matches_count_reflects_db_contents(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for result in ["win", "win", "lose", "draw"]:
        _save_match_result(
            conn,
            MatchResult(result=result, rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/matches/count")

    assert response.status_code == 200
    assert response.json() == {"total": 4, "win": 2, "lose": 1, "draw": 1}


def test_matches_count_with_no_matches(tmp_path: Path):
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/matches/count")

    assert response.json() == {"total": 0, "win": 0, "lose": 0, "draw": 0}


def test_index_page_shows_match_counts(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for result in ["win", "win", "lose"]:
        _save_match_result(
            conn,
            MatchResult(result=result, rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "3" in response.text
    assert "win: 2" in response.text
    assert "lose: 1" in response.text
    assert "draw: 0" in response.text


def test_fetch_winrate_with_no_sessions_returns_empty_session_counts(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
    )
    conn.close()

    result = _fetch_winrate(db_path)

    assert result == {
        "session": {"total": 0, "win": 0, "lose": 0, "draw": 0},
        "cumulative": {"total": 1, "win": 1, "lose": 0, "draw": 0},
    }


def test_fetch_winrate_splits_session_and_cumulative_counts(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    first_session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="lose", rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        session_id=first_session_id,
    )
    second_session_id = db.create_session(conn)
    for result in ["win", "win"]:
        _save_match_result(
            conn,
            MatchResult(result=result, rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
            session_id=second_session_id,
        )
    conn.close()

    result = _fetch_winrate(db_path)

    assert result == {
        "session": {"total": 2, "win": 2, "lose": 0, "draw": 0},
        "cumulative": {"total": 3, "win": 2, "lose": 1, "draw": 0},
    }


def test_fetch_winrate_excludes_private_room_matches_from_cumulative_only(tmp_path: Path, monkeypatch):
    """Issue #358: 専用部屋(room_type='private')の試合は累計勝率から除外するが、
    配信セッション単位の集計にはそのまま含めることを確認する(ランクを賭けない
    試合のみroom_typeが現在設定の影響を受けるため、rank_before/rank_afterともNoneで保存する)。
    """
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    _save_match_result(
        conn,
        MatchResult(result="lose", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    conn.close()

    result = _fetch_winrate(db_path)

    assert result["session"] == {"total": 2, "win": 1, "lose": 1, "draw": 0}
    assert result["cumulative"] == {"total": 1, "win": 1, "lose": 0, "draw": 0}


def test_matches_count_excludes_private_room_matches(tmp_path: Path, monkeypatch):
    """Issue #358: /api/matches/count(累計)もroom_type='private'の試合を除外する。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/matches/count")

    assert response.json() == {"total": 0, "win": 0, "lose": 0, "draw": 0}


def test_rank_history_returns_recent_matches_oldest_first(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for i, league_changed in enumerate([None, "up", None]):
        _save_match_result(
            conn,
            MatchResult(
                result="win",
                rank_before=i,
                rank_after=i + 1,
                league_changed=league_changed,
                detected_at=now_jst(),
            ),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-history")

    assert response.status_code == 200
    # Issue #464: is_current_sessionも一緒に返る。このテストではセッションを
    # 作っていないため(fetch_current_session_idがNone)全てFalseになる
    assert response.json() == {
        "matches": [
            {"match_number": 1, "rank_after": 1.0, "league_changed": None, "is_current_session": False},
            {"match_number": 2, "rank_after": 2.0, "league_changed": "up", "is_current_session": False},
            {"match_number": 3, "rank_after": 3.0, "league_changed": None, "is_current_session": False},
        ]
    }


def test_rank_history_marks_matches_of_the_current_session(tmp_path: Path, monkeypatch):
    """Issue #464: 今回の配信セッションの試合だけis_current_sessionがTrueになる。

    判定の基準は統計タイルの「配信開始時」と同じfetch_current_session_id()で、
    グラフ上の境界と統計タイルの数値が必ず一致するようにしている。
    """
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    previous_session = db.create_session(conn)
    for i in range(2):
        _save_match_result(
            conn,
            MatchResult(result="win", rank_before=i, rank_after=i + 1, league_changed=None, detected_at=now_jst()),
            session_id=previous_session,
        )
    current_session = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=2, rank_after=3, league_changed=None, detected_at=now_jst()),
        session_id=current_session,
    )
    conn.close()

    matches = TestClient(create_app(db_path)).get("/api/rank-history").json()["matches"]

    assert [m["is_current_session"] for m in matches] == [False, False, True]


def test_rank_history_marks_nothing_when_current_session_has_no_confirmed_match(tmp_path: Path, monkeypatch):
    """配信開始直後(今回のセッションでまだランクが確定していない)は全点False。"""
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    previous_session = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=1, rank_after=2, league_changed=None, detected_at=now_jst()),
        session_id=previous_session,
    )
    db.create_session(conn)  # 今回の配信。まだ試合は無い
    conn.close()

    matches = TestClient(create_app(db_path)).get("/api/rank-history").json()["matches"]

    assert [m["is_current_session"] for m in matches] == [False]


def test_rank_history_skips_matches_without_rank_after(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    _save_match_result(
        conn,
        MatchResult(result="draw", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-history")

    assert response.json() == {"matches": []}


def test_rank_graph_y_bounds_extends_beyond_actual_min_max():
    # ユーザーの例: 実データが30.3〜32.6なら下限30・上限33
    assert _rank_graph_y_bounds(30.3, 32.6) == (30, 33)


def test_rank_graph_y_bounds_widens_when_min_max_land_exactly_on_integers():
    # 実データがちょうど整数の場合、そのまま軸の下限/上限にすると端に接してしまうため
    # さらに1つ広げる
    assert _rank_graph_y_bounds(30.0, 33.0) == (29, 34)


def test_rank_graph_y_bounds_single_flat_value():
    assert _rank_graph_y_bounds(42, 42) == (41, 43)


def test_rank_graph_y_tick_step_stays_one_for_narrow_range():
    """通常運用の狭い範囲(数〜十数)では、これまで通り間隔1のまま変わらないことを確認する。"""
    assert _rank_graph_y_tick_step(2) == 1
    assert _rank_graph_y_tick_step(15) == 1


def test_rank_graph_y_tick_step_widens_for_outlier_range():
    """Issue #123: OCR誤読等の外れ値で軸の範囲が広がっても、きりの良い間隔に広がることを確認する。"""
    assert _rank_graph_y_tick_step(411) == 50
    assert _rank_graph_y_tick_step(0) == 1


def test_render_rank_graph_svg_height_is_always_fixed():
    """Issue #336: Issue #281で導入したaxis_rangeに応じた220px〜350pxの可変ロジックを
    撤廃し、グラフ本体の縦幅は常に_RANK_GRAPH_VIEWBOX_HEIGHT(350px)固定になったことを
    確認する(狭い範囲・外れ値で範囲が広い場合のいずれも同じ高さになる)。
    """
    narrow_history = _continuous_history([10, 11, 12])
    wide_history = _continuous_history([2, 411])

    def _extract_height(svg: str) -> int:
        match = re.search(r'viewBox="0 0 \d+ (\d+)"', svg)
        assert match is not None
        return int(match.group(1))

    assert _extract_height(_render_rank_graph_svg(narrow_history)) == _RANK_GRAPH_VIEWBOX_HEIGHT
    assert _extract_height(_render_rank_graph_svg(wide_history)) == _RANK_GRAPH_VIEWBOX_HEIGHT


def test_rank_history_returns_all_matches_when_limit_env_is_all(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for i in range(35):
        _save_match_result(
            conn,
            MatchResult(result="win", rank_before=i, rank_after=i + 1, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-history")

    assert len(response.json()["matches"]) == 35


def test_rank_history_respects_limit_env_value(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "3")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for i in range(5):
        _save_match_result(
            conn,
            MatchResult(result="win", rank_before=i, rank_after=i + 1, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-history")

    matches = response.json()["matches"]
    assert [m["rank_after"] for m in matches] == [3.0, 4.0, 5.0]


def test_rank_history_counts_only_confirmed_ranked_matches(tmp_path: Path, monkeypatch):
    """Issue #436: 直近N試合と通算の試合番号は、ランクが確定した試合だけで数える。
    ランクを賭けない試合・確定待ちの試合は、件数にも番号にも入らない。
    """
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "2")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)

    def confirmed(rank_before: float, rank_after: float) -> None:
        _save_match_result(
            conn,
            MatchResult(
                result="win", rank_before=rank_before, rank_after=rank_after, league_changed=None, detected_at=now_jst()
            ),
        )

    def unranked() -> None:
        _save_match_result(
            conn,
            MatchResult(result="win", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
        )

    confirmed(40.0, 40.1)
    unranked()
    confirmed(40.1, 40.2)
    unranked()
    unranked()
    confirmed(40.2, 40.3)
    # 確定待ち(rank_afterが未入力)の最新の試合
    db.save_match_result(
        conn, MatchResult(result="win", rank_before=40.3, rank_after=None, league_changed=None, detected_at=now_jst())
    )
    conn.close()

    client = TestClient(create_app(db_path))

    matches = client.get("/api/rank-history").json()["matches"]

    assert [(m["match_number"], m["rank_after"]) for m in matches] == [(2, 40.2), (3, 40.3)]


def _continuous_history(
    values: list[float],
    league_changed: list = None,
    first_match_number: int = 1,
    session_from: Optional[int] = None,
) -> list[dict]:
    """_render_rank_graph_svgに渡す単純なhistoryのテストデータ。

    `session_from`(Issue #464)はこの添字以降を「今回の配信セッションの試合」とする。
    省略時は全点がFalseで、目印の出ない従来どおりの描画になる。
    """
    league_changed_values = league_changed if league_changed is not None else [None] * len(values)
    return [
        {
            "match_number": first_match_number + i,
            "rank_after": value,
            "league_changed": league_changed_values[i],
            "is_current_session": session_from is not None and i >= session_from,
        }
        for i, value in enumerate(values)
    ]


def test_render_rank_graph_svg_with_no_data_shows_empty_message():
    svg = _render_rank_graph_svg([])

    assert "データがありません" in svg
    assert "<polyline" not in svg


def test_render_rank_graph_svg_always_shows_title():
    history = _continuous_history([10, 20, 15])

    assert f'class="rank-graph-title">{_RANK_GRAPH_TITLE}<' in _render_rank_graph_svg(history)
    assert f'class="rank-graph-title">{_RANK_GRAPH_TITLE}<' in _render_rank_graph_svg([])


def test_render_rank_graph_svg_always_shows_panel_behind_other_elements():
    """Issue #113: 配信画面での視認性対策の半透明パネルは、他の要素より先(=一番背面)に描画する。"""
    history = _continuous_history([10, 20, 15])

    svg = _render_rank_graph_svg(history)

    assert 'class="rank-graph-panel"' in svg
    assert svg.index('class="rank-graph-panel"') < svg.index('class="rank-graph-title"')
    assert 'class="rank-graph-panel"' in _render_rank_graph_svg([])


def test_render_rank_graph_svg_with_single_point_does_not_divide_by_zero():
    svg = _render_rank_graph_svg(_continuous_history([10]))

    assert svg.count("<circle") == 1


def test_render_rank_graph_svg_embeds_epoch_as_data_attribute():
    """Issue #361: overlay-refresh.jsのsignalモードが比較する対象。svg要素自体に
    id・data-animate-on-change="signal"・data-epochを持たせる(データ有無・
    件数に関わらず常に埋め込む、通常表示の見た目には影響しない)。
    """
    history = _continuous_history([10, 20, 15])

    svg_with_data = _render_rank_graph_svg(history, epoch=7)
    svg_without_data = _render_rank_graph_svg([], epoch=7)

    for svg in (svg_with_data, svg_without_data):
        assert 'id="rank-graph-svg"' in svg
        assert 'data-animate-on-change="signal"' in svg
        assert 'data-epoch="7"' in svg


def test_render_rank_graph_svg_epoch_defaults_to_zero():
    svg = _render_rank_graph_svg(_continuous_history([10, 20]))

    assert 'data-epoch="0"' in svg


def test_render_rank_graph_svg_polyline_has_normalized_path_length():
    """Issue #361: 実際の座標・長さに関わらずstroke-dasharray/dashoffsetの基準を
    1000に正規化するため、polyline要素にpathLength="1000"を付与する。
    """
    svg = _render_rank_graph_svg(_continuous_history([10, 20, 15]))

    assert 'pathLength="1000"' in svg


def test_render_rank_graph_svg_points_have_staggered_entrance_delay():
    """Issue #361: 登場アニメーション時、折れ線が実際にその点を通過するタイミングに
    合わせて各点をポップさせるため、最初の点は遅延0ms・最後の点は線の描画所要時間
    (_RANK_GRAPH_ENTRANCE_LINE_DRAW_MS)ちょうどになるよう、間の点は均等分散させる。
    """
    history = _continuous_history([10, 20, 15, 25, 12])

    svg = _render_rank_graph_svg(history)

    assert 'style="animation-delay:0ms"' in svg
    assert f'style="animation-delay:{_RANK_GRAPH_ENTRANCE_LINE_DRAW_MS}ms"' in svg


def test_render_rank_graph_svg_single_point_entrance_delay_is_zero():
    svg = _render_rank_graph_svg(_continuous_history([10]))

    assert 'style="animation-delay:0ms"' in svg


def test_render_rank_graph_svg_with_flat_values_does_not_divide_by_zero():
    history = _continuous_history([5, 5, 5])

    svg = _render_rank_graph_svg(history)

    assert svg.count("<circle") == 3


# --- Issue #464: 今回の配信セッションの試合だけ色を変える ---


def _polylines(svg: str) -> list[str]:
    return re.findall(r"<polyline[^>]*>", svg)


def test_render_rank_graph_svg_without_current_session_keeps_single_line():
    """今回の配信でまだランクが確定した試合が無ければ、従来どおり折れ線は1本のまま。"""
    svg = _render_rank_graph_svg(_continuous_history([10, 11, 12, 13]))

    assert len(_polylines(svg)) == 1
    assert "rank-graph-line-session" not in svg
    assert "rank-graph-point-session" not in svg
    # 分けない場合はインラインのanimation-duration自体を付けない(従来と同じ出力)
    assert "animation-duration" not in svg


def test_render_rank_graph_svg_splits_line_at_the_session_boundary():
    """今回の配信ぶんだけ別クラスの折れ線にする。境界をまたぐ線分も今回側に含める。"""
    svg = _render_rank_graph_svg(_continuous_history([10, 11, 12, 13, 14], session_from=3))

    lines = _polylines(svg)
    assert len(lines) == 2
    assert 'class="rank-graph-line"' in lines[0]
    assert 'class="rank-graph-line rank-graph-line-session"' in lines[1]
    # 過去側は先頭〜境界の点(添字0〜2)、今回側は境界の点を含めて3点(添字2〜4)
    assert len(re.search(r'points="([^"]+)"', lines[0]).group(1).split()) == 3
    assert len(re.search(r'points="([^"]+)"', lines[1]).group(1).split()) == 3


def test_render_rank_graph_svg_marks_only_current_session_points():
    """点の色分けは今回の配信の試合だけ。境界の直前の点は従来の色のまま。"""
    svg = _render_rank_graph_svg(_continuous_history([10, 11, 12, 13, 14], session_from=3))

    assert svg.count("rank-graph-point-session") == 2


def test_render_rank_graph_svg_session_split_preserves_total_draw_duration():
    """Issue #361の登場アニメーション(左から順に描く)を2本に分けても保つため、
    各区間の長さの割合でanimation-duration/delayを割り振る。
    """
    svg = _render_rank_graph_svg(_continuous_history([10, 11, 12, 13, 14], session_from=3))

    lines = _polylines(svg)
    head_ms = int(re.search(r"animation-duration:(\d+)ms", lines[0]).group(1))
    tail_ms = int(re.search(r"animation-duration:(\d+)ms", lines[1]).group(1))
    tail_delay = int(re.search(r"animation-delay:(\d+)ms", lines[1]).group(1))

    assert head_ms + tail_ms == _RANK_GRAPH_ENTRANCE_LINE_DRAW_MS
    # 過去側を描き終えてから今回側の描画が始まる
    assert tail_delay == head_ms


def test_render_rank_graph_svg_when_every_point_is_in_the_current_session():
    """表示範囲がすべて今回の配信の場合は、分割せず1本を今回側の色で描く。"""
    svg = _render_rank_graph_svg(_continuous_history([10, 11, 12], session_from=0))

    lines = _polylines(svg)
    assert len(lines) == 1
    assert "rank-graph-line-session" in lines[0]
    assert svg.count("rank-graph-point-session") == 3


def test_render_rank_graph_svg_single_point_in_session_does_not_divide_by_zero():
    svg = _render_rank_graph_svg(_continuous_history([10], session_from=0))

    assert len(_polylines(svg)) == 1
    assert svg.count("rank-graph-point-session") == 1


def test_render_rank_graph_svg_points_are_always_white_regardless_of_league_changed():
    """ユーザーとの相談で、昇格/降格による点の色分けはしない(全て白)方針にした。"""
    history = _continuous_history([1, 2, 1], league_changed=[None, "up", "down"])

    svg = _render_rank_graph_svg(history)

    assert svg.count('class="rank-graph-point"') == 3
    assert "rank-graph-point-up" not in svg
    assert "rank-graph-point-down" not in svg


def test_render_rank_graph_svg_draws_frame_and_axis_ticks():
    # 7試合(5の倍数ではない)にして、横軸が次の倍数(10)まで拡張されることを
    # 確認できるようにする(Issue #331、5試合ちょうどだと拡張されなくなったため)
    history = _continuous_history([10, 20, 15, 25, 12, 18, 22])

    svg = _render_rank_graph_svg(history)

    assert 'class="rank-graph-frame"' in svg
    # 縦軸: 最小値10・最大値25を含む整数の目盛りラベルが表示されること
    assert ">10<" in svg
    assert ">25<" in svg
    # 横軸: 1試合目と、7試合を上回るまで拡張した10試合目分の目盛りが
    # 表示されること(_rank_graph_x_axis_max(7, 5) == 10)
    assert ">1<" in svg
    assert ">5<" in svg
    assert ">10<" in svg


def test_render_rank_graph_svg_outlier_value_does_not_flood_y_axis_ticks():
    """Issue #123: OCR誤読等で1件だけ極端な外れ値が混ざり縦軸の範囲が広がっても、
    目盛りラベルの本数が一定数以下に収まることを確認する(修正前は412本の目盛りが
    密集して描画が崩れていた)。
    """
    history = _continuous_history([40, 41, 40, 2, 41, 40, 411, 40])

    svg = _render_rank_graph_svg(history)

    assert svg.count('class="rank-graph-tick-label"') <= 25


def test_render_rank_graph_svg_draws_vertical_gridlines_at_x_ticks():
    """横軸の目盛り位置(1, 5, 10試合目)にも縦軸と同様の薄いグリッド線を引く。"""
    history = _continuous_history([10, 20, 15, 25, 12, 18, 22])

    svg = _render_rank_graph_svg(history)

    # 縦軸のグリッド線(横向き)+横軸のグリッド線(縦向き、1試合目・5試合目・拡張後の10試合目分)
    assert svg.count('class="rank-graph-gridline"') >= 3 + 3


def test_render_rank_graph_svg_adds_half_step_minor_gridlines_when_step_is_one():
    """Issue #146: 目盛り間隔が1(通常運用)かつ、Issue #336の
    _RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGEより範囲が広いとき、整数目盛りの間に
    0.5刻みの補助グリッド線を追加する。ラベル・目盛り線自体は増やさない。
    """
    history = _continuous_history([10, 12])

    svg = _render_rank_graph_svg(history)

    axis_min, axis_max = _rank_graph_y_bounds(10, 12)
    assert _rank_graph_y_tick_step(axis_max - axis_min) == 1
    assert axis_max - axis_min > _RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGE
    assert svg.count('class="rank-graph-gridline-minor"') == axis_max - axis_min
    # 0.5刻みの補助線に対応するラベル(小数)は追加しない
    assert ".5<" not in svg


def test_render_rank_graph_svg_shows_half_step_labels_for_narrow_range():
    """Issue #336: 縦軸の範囲が_RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGE以下と狭いときは、
    0.5刻みも(補助線ではなく)ラベル・短い目盛り線付きの通常の目盛りとして表示する。
    """
    history = _continuous_history([10, 11])

    svg = _render_rank_graph_svg(history)

    axis_min, axis_max = _rank_graph_y_bounds(10, 11)
    assert axis_max - axis_min <= _RANK_GRAPH_Y_HALF_STEP_LABEL_MAX_RANGE
    assert 'class="rank-graph-gridline-minor"' not in svg
    for tick_value in range(axis_min, axis_max):
        assert f'>{tick_value + 0.5:g}<' in svg


def test_render_rank_graph_svg_omits_minor_gridlines_when_step_widens():
    """Issue #146: 外れ値で目盛り間隔が1以外に広がった場合、0.5刻みの補助線は追加しない
    (ユーザーとの相談で決定、issue #146のコメント参照)。
    """
    history = _continuous_history([40, 41, 40, 2, 41, 40, 411, 40])

    svg = _render_rank_graph_svg(history)

    axis_min, axis_max = _rank_graph_y_bounds(2, 411)
    assert _rank_graph_y_tick_step(axis_max - axis_min) != 1
    assert 'class="rank-graph-gridline-minor"' not in svg


def test_render_rank_graph_svg_last_point_stops_short_of_right_edge():
    """一番右の点は、実際の試合数を上回るまで拡張した横軸(x_axis_max)を使うことで
    枠の右端に接しないようにする(縦軸のbounds拡張と同じ考え方、ユーザーとの相談で決定)。
    """
    history = _continuous_history([10, 20, 30])

    svg = _render_rank_graph_svg(history)

    plot_left = _RANK_GRAPH_MARGIN_LEFT
    plot_right = _RANK_GRAPH_VIEWBOX_WIDTH - _RANK_GRAPH_MARGIN_RIGHT
    points_left = plot_left + _RANK_GRAPH_LEFT_PADDING
    x_axis_max_index = _rank_graph_x_axis_max(len(history), _rank_graph_x_tick_step(len(history))) - 1
    expected_right_x = points_left + (plot_right - points_left) * (len(history) - 1) / x_axis_max_index

    assert expected_right_x < plot_right
    assert f'cx="{expected_right_x:.1f}"' in svg


def test_render_rank_graph_svg_first_point_stops_short_of_left_edge():
    """一番左の点が枠の左端に接しないよう、左側にRANK_GRAPH_LEFT_PADDING分の余白を空ける。"""
    history = _continuous_history([10, 20, 30])

    svg = _render_rank_graph_svg(history)

    expected_left_x = _RANK_GRAPH_MARGIN_LEFT + _RANK_GRAPH_LEFT_PADDING
    assert f'cx="{expected_left_x:.1f}"' in svg


def test_render_rank_graph_svg_without_summary_shows_no_stat_tiles():
    history = _continuous_history([10, 20, 15])

    svg = _render_rank_graph_svg(history)

    assert 'class="rank-graph-stat-value"' not in svg
    assert 'class="rank-graph-stat-label"' not in svg


def test_render_rank_graph_svg_with_summary_shows_three_stat_tiles():
    """Issue #313: 現在のランク・最高ランク・配信開始時のランクの3タイルを表示する(案B)。

    3つ目のタイルは配信開始時のランク自体を常に表示し、その右に増減値を
    小さく添える(ユーザーフィードバックにより、増減値だけを大きく出す案から変更)。
    """
    history = _continuous_history([10, 20, 15])
    summary = {"current_rank": 15.0, "max_rank": 22.5, "session_start_rank": 12.0, "delta": 3.0}

    svg = _render_rank_graph_svg(history, summary)

    assert svg.count('class="rank-graph-stat-label"') == 3
    assert ">現在のランク<" in svg
    assert ">最高ランク<" in svg
    assert ">配信開始時<" in svg
    # Issue #(今回のフィードバック): 整数ぴったりの値でも小数第2位まで0埋めで表示する
    assert 'class="rank-graph-stat-value">15.00<' in svg
    assert 'class="rank-graph-stat-value">22.50<' in svg
    assert 'class="rank-graph-stat-value">12.00<' in svg
    assert 'class="rank-graph-stat-delta rank-graph-stat-delta-up" dx="6">+3.00<' in svg


def test_render_rank_graph_svg_summary_delta_down_uses_down_color():
    summary = {"current_rank": 10.0, "max_rank": 20.0, "session_start_rank": 12.5, "delta": -2.5}

    svg = _render_rank_graph_svg(_continuous_history([10]), summary)

    assert 'class="rank-graph-stat-value">12.50<' in svg
    assert 'class="rank-graph-stat-delta rank-graph-stat-delta-down" dx="6">-2.50<' in svg


def test_render_rank_graph_svg_summary_delta_zero_uses_neutral_color():
    """今のセッションでまだランクを賭けた試合が無い場合の代わりの表示(ユーザー確認済み)。"""
    summary = {"current_rank": 10.0, "max_rank": 20.0, "session_start_rank": 10.0, "delta": 0.0}

    svg = _render_rank_graph_svg(_continuous_history([10]), summary)

    assert 'class="rank-graph-stat-delta rank-graph-stat-delta-neutral" dx="6">+0.00<' in svg
    assert "rank-graph-stat-delta-up" not in svg
    assert "rank-graph-stat-delta-down" not in svg


def test_render_rank_graph_svg_summary_with_no_max_rank_shows_dash():
    summary = {"current_rank": 10.0, "max_rank": None, "session_start_rank": 10.0, "delta": 0.0}

    svg = _render_rank_graph_svg(_continuous_history([10]), summary)

    assert ">-<" in svg


def test_render_rank_graph_svg_with_no_data_but_summary_still_shows_stat_tiles():
    """historyが空でもsummary(DB全体からの集計)は独立して出せるため、統計欄だけ表示する。"""
    summary = {"current_rank": 10.0, "max_rank": 20.0, "session_start_rank": 10.0, "delta": 0.0}

    svg = _render_rank_graph_svg([], summary)

    assert "データがありません" in svg
    assert 'class="rank-graph-stat-label"' in svg


def test_fetch_rank_graph_summary_returns_none_when_no_confirmed_rank(tmp_path: Path):
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    assert _fetch_rank_graph_summary(db_path) is None


def test_fetch_rank_graph_summary_uses_session_start_rank_before(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    old_session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=11, league_changed=None, detected_at=now_jst()),
        session_id=old_session_id,
    )
    current_session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=11, rank_after=13, league_changed=None, detected_at=now_jst()),
        session_id=current_session_id,
    )
    _save_match_result(
        conn,
        MatchResult(result="lose", rank_before=13, rank_after=12.5, league_changed=None, detected_at=now_jst()),
        session_id=current_session_id,
    )
    conn.close()

    summary = _fetch_rank_graph_summary(db_path)

    assert summary == {
        "current_rank": 12.5,
        "max_rank": 13.0,
        "session_start_rank": 11.0,
        "delta": 1.5,
    }


def test_fetch_rank_graph_summary_falls_back_to_zero_delta_when_session_has_no_ranked_match(tmp_path: Path):
    """今の配信セッションでまだランクを賭けた試合が無い場合、現在のランクをそのまま
    配信開始時のランクとみなし、増減を0として扱う(ユーザー確認済み)。
    """
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    old_session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=11, league_changed=None, detected_at=now_jst()),
        session_id=old_session_id,
    )
    db.create_session(conn)  # 今のセッション、まだランクを賭けた試合が無い
    conn.close()

    summary = _fetch_rank_graph_summary(db_path)

    assert summary == {
        "current_rank": 11.0,
        "max_rank": 11.0,
        "session_start_rank": 11.0,
        "delta": 0.0,
    }


def test_overlay_rank_graph_page_includes_summary_stats(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=12, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/rank-graph")

    assert response.status_code == 200
    assert "現在のランク" in response.text
    assert "最高ランク" in response.text
    assert "配信開始時" in response.text


def test_overlay_rank_graph_page_embeds_current_between_matches_epoch(tmp_path: Path):
    """Issue #361: match_transition.get_between_matches_epoch()の現在値がsvgへ
    そのまま埋め込まれることを確認する(overlay-refresh.jsのsignalモードがこの値を
    ポーリング前後で比較して登場アニメーションを発火させる)。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))
    before_epoch = match_transition.get_between_matches_epoch()
    match_transition.notify_between_matches()

    response = client.get("/overlay/rank-graph")

    assert response.status_code == 200
    assert f'data-epoch="{before_epoch + 1}"' in response.text


def test_rank_graph_x_axis_max_extends_beyond_uneven_match_count():
    # ユーザーの例: 23試合なら25まで表示する
    assert _rank_graph_x_axis_max(23, 5) == 25


def test_rank_graph_x_axis_max_does_not_widen_when_count_is_exact_multiple():
    """Issue #331: 以前はちょうど20試合でも、一番右の点が軸の端に接してしまうことを
    避けるためさらに1段広げていたが、右側に丸々1目盛り分の空白ができるのが
    気になるというフィードバックを受けて撤廃した(ユーザー確認済み)。
    """
    assert _rank_graph_x_axis_max(20, 5) == 20


def test_rank_graph_x_axis_max_small_count():
    assert _rank_graph_x_axis_max(3, 5) == 5


def test_rank_graph_x_tick_step_stays_five_below_threshold():
    assert _rank_graph_x_tick_step(0) == 5
    assert _rank_graph_x_tick_step(69) == 5


def test_rank_graph_x_tick_step_widens_to_ten_at_threshold():
    """Issue #330: 試合数が70以上になったら目盛り間隔を10刻みに広げる。"""
    assert _rank_graph_x_tick_step(70) == 10
    assert _rank_graph_x_tick_step(200) == 10


def test_rank_graph_x_tick_values_always_includes_one_and_steps_of_five():
    assert _rank_graph_x_tick_values(1, 25, 5) == [1, 5, 10, 15, 20, 25]


def test_rank_graph_x_tick_values_small_axis_max():
    assert _rank_graph_x_tick_values(1, 5, 5) == [1, 5]


def test_rank_graph_x_tick_values_steps_of_ten():
    assert _rank_graph_x_tick_values(1, 30, 10) == [1, 10, 20, 30]


def test_rank_graph_x_tick_values_starts_from_first_shown_match():
    """Issue #436: 通算114試合目・直近100試合なら、15〜120の範囲で目盛りを置く。"""
    assert _rank_graph_x_tick_values(15, 120, 10) == [15, *range(20, 121, 10)]


def test_rank_graph_x_tick_values_skips_multiple_too_close_to_first_shown_match():
    """Issue #436: 左端が倍数のすぐ手前(17)のとき、次の倍数(20)はラベルが重なるため省く。"""
    assert _rank_graph_x_tick_values(17, 120, 10) == [17, *range(30, 121, 10)]


def test_rank_graph_x_tick_values_first_shown_match_on_a_multiple():
    assert _rank_graph_x_tick_values(20, 120, 10) == [20, *range(30, 121, 10)]


def test_render_rank_graph_svg_uses_cumulative_match_numbers_on_x_axis():
    """Issue #436: 通算15〜114試合目の100点を描くと、横軸は15〜120になり、
    一番左の点は枠の左端寄り(余白分)、一番右の点は120より手前に来る。
    """
    history = _continuous_history([40 + (i % 3) for i in range(100)], first_match_number=15)

    svg = _render_rank_graph_svg(history)

    labels = re.findall(r'class="rank-graph-tick-label">(\d+)<', svg)
    assert ">15<" in svg and ">120<" in svg
    assert "1" not in labels and "10" not in labels
    assert svg.count('class="rank-graph-point"') == 100
    points_left = _RANK_GRAPH_MARGIN_LEFT + _RANK_GRAPH_LEFT_PADDING
    plot_right = _RANK_GRAPH_VIEWBOX_WIDTH - _RANK_GRAPH_MARGIN_RIGHT
    expected_last_x = points_left + (plot_right - points_left) * (114 - 15) / (120 - 15)
    assert f'cx="{points_left:.1f}"' in svg
    assert f'cx="{expected_last_x:.1f}"' in svg


def test_render_rank_graph_svg_flat_values_widens_y_axis_around_the_value():
    """全試合が同じランク値でも、軸の下限・上限を1つ広げて点が端に接しないようにする。"""
    history = _continuous_history([42, 42, 42])

    svg = _render_rank_graph_svg(history)

    assert ">41<" in svg
    assert ">42<" in svg
    assert ">43<" in svg


def test_render_rank_graph_svg_always_draws_single_solid_line():
    """Issue #180で導入した「連続していない区間は点線」の区別は、ユーザーとの
    相談で廃止した(2026-08-04)。試合間の値の差が大きくても、常に1本の
    実線(rank-graph-line)のみで描画する。
    """
    history = _continuous_history([38.1, 39.0, 37.6, 37.9])

    svg = _render_rank_graph_svg(history)

    assert svg.count("<polyline") == 1
    assert "rank-graph-line-gap" not in svg


def test_overlay_rank_graph_page_links_transparent_background_stylesheet(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=1, rank_after=2, league_changed=None, detected_at=now_jst()),
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/rank-graph")

    assert response.status_code == 200
    assert '<link rel="stylesheet" href="/static/overlay.css">' in response.text
    assert "<svg" in response.text

    css_response = client.get("/static/overlay.css")
    assert "background: transparent" in css_response.text


def test_aggregate_goal_stats_counts_goals_assists_and_involvement(monkeypatch):
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice,Bob")
    rows = [
        {"scorer_name": "Alice", "assist_name": "Bob"},
        {"scorer_name": "Alice", "assist_name": None},
        {"scorer_name": "Bob", "assist_name": "Alice"},
    ]

    players = _aggregate_goal_stats(rows)

    assert players == [
        {"name": "Alice", "goals": 2, "assists": 1, "involvement": 3},
        {"name": "Bob", "goals": 1, "assists": 1, "involvement": 2},
    ]


def test_aggregate_goal_stats_excludes_disallowed_players(monkeypatch):
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice")
    rows = [{"scorer_name": "Alice", "assist_name": "Stranger"}]

    players = _aggregate_goal_stats(rows)

    assert players == [{"name": "Alice", "goals": 1, "assists": 0, "involvement": 1}]


def test_aggregate_goal_stats_returns_empty_list_for_no_rows_and_no_allowed_players(monkeypatch):
    monkeypatch.delenv("ALLOWED_PLAYERS", raising=False)
    assert _aggregate_goal_stats([]) == []


def test_aggregate_goal_stats_returns_zero_counts_for_allowed_players_with_no_goals(monkeypatch):
    """Issue #271: ゴールが1件も無くても、許可リストプレイヤーは0件として結果に含める。"""
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice,Bob")

    players = _aggregate_goal_stats([])

    assert players == [
        {"name": "Alice", "goals": 0, "assists": 0, "involvement": 0},
        {"name": "Bob", "goals": 0, "assists": 0, "involvement": 0},
    ]


def test_fetch_goal_stats_scoped_to_current_session(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice,Bob")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)

    old_session_id = db.create_session(conn)
    old_match_id = _save_match_result(
        conn,
        MatchResult(result="win", rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        session_id=old_session_id,
    )
    db.save_goal(conn, old_match_id, "Alice", None, now_jst())

    current_session_id = db.create_session(conn)
    current_match_id = _save_match_result(
        conn,
        MatchResult(result="win", rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        session_id=current_session_id,
    )
    db.save_goal(conn, current_match_id, "Bob", "Alice", now_jst())
    conn.close()

    result = _fetch_goal_stats(db_path)

    assert result == [
        {"name": "Bob", "goals": 1, "assists": 0, "involvement": 1},
        {"name": "Alice", "goals": 0, "assists": 1, "involvement": 1},
    ]


def test_fetch_goal_stats_empty_when_no_sessions_and_no_allowed_players(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ALLOWED_PLAYERS", raising=False)
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    assert _fetch_goal_stats(db_path) == []


def test_fetch_goal_stats_zero_counts_when_no_sessions(tmp_path: Path, monkeypatch):
    """Issue #271: 配信セッションが1件も無くても、許可リストプレイヤーは0件として返す。"""
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    assert _fetch_goal_stats(db_path) == [{"name": "Alice", "goals": 0, "assists": 0, "involvement": 0}]


def test_overlay_goal_stats_winrate_page_shows_readable_summary(tmp_path: Path, monkeypatch):
    """Issue #339: /overlay/goal-stats(得点/アシスト)と/overlay/winrate(勝率)を
    1つのウィジェットに統合した上で、ダイバージングバー主体の見た目に刷新した
    (Artifactでのモックアップ比較を経てユーザーと確定)。両方の内容が同じページに
    表示されることを確認する。
    """
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice,Bob")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    match_id = _save_match_result(
        conn,
        MatchResult(result="win", rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    db.save_goal(conn, match_id, "Alice", None, now_jst())
    for result in ["win", "lose"]:
        _save_match_result(
            conn,
            MatchResult(result=result, rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
            session_id=session_id,
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/goal-stats-winrate")

    assert response.status_code == 200
    assert '<link rel="stylesheet" href="/static/overlay.css">' in response.text
    assert '<link rel="stylesheet" href="/static/goal_stats_winrate.css">' in response.text
    assert "今回" in response.text
    assert "3試合" in response.text
    assert '<span class="rate-label">勝率</span><span class="rate-value">66.7%</span>' in response.text
    assert "W2" in response.text
    assert "D0" in response.text
    assert "L1" in response.text
    assert "累計" in response.text
    assert "Alice" in response.text
    assert '<span class="goal-stats-winrate-stat-num" style="color: #5ec8ff;">1</span>' in response.text
    assert '<span class="goal-stats-winrate-stat-num" style="color: #ffc247;">0</span>' in response.text

    css_response = client.get("/static/overlay.css")
    assert "background: transparent" in css_response.text


def test_overlay_goal_stats_winrate_page_hides_name_when_single_allowed_player(tmp_path: Path, monkeypatch):
    """許可リストが1名だけの場合(=配信者本人が自明)は、名前を出さず得点/アシストのみ表示する。"""
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    match_id = _save_match_result(
        conn,
        MatchResult(result="win", rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    db.save_goal(conn, match_id, "Alice", None, now_jst())
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/goal-stats-winrate")

    assert "Alice" not in response.text
    assert '<span class="goal-stats-winrate-stat-num" style="color: #5ec8ff;">1</span>' in response.text
    assert '<span class="goal-stats-winrate-stat-num" style="color: #ffc247;">0</span>' in response.text


def test_overlay_goal_stats_winrate_page_shows_empty_message_and_dash_when_no_matches(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ALLOWED_PLAYERS", raising=False)
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/goal-stats-winrate")

    assert "データがありません" in response.text
    assert '<span class="rate-label">勝率</span><span class="rate-value">-</span>' in response.text


def test_overlay_goal_stats_winrate_page_shows_zero_when_no_goals_yet(tmp_path: Path, monkeypatch):
    """Issue #271: 許可リストプレイヤーがいてもゴールが無い場合は0を表示する(データがありません、ではない)。"""
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice,Bob")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/goal-stats-winrate")

    assert "データがありません" not in response.text
    assert "Alice" in response.text
    assert "Bob" in response.text
    assert '<span class="goal-stats-winrate-stat-num" style="color: #5ec8ff;">0</span>' in response.text
    assert '<span class="goal-stats-winrate-stat-num" style="color: #ffc247;">0</span>' in response.text


def test_overlay_goal_stats_winrate_page_diverging_bar_fill_reflects_win_lose_share(tmp_path: Path, monkeypatch):
    """Issue #339: 中心線から左=勝ち・右=負けに伸びるダイバージングバーの塗り幅は
    「その結果の試合数 / 総試合数 * 50%」であることを確認する(例: 15試合中10勝なら
    10/15*50=33.3...%→33.3%、4敗なら4/15*50=13.3...%→13.3%)。
    """
    monkeypatch.delenv("ALLOWED_PLAYERS", raising=False)
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for result in ["win"] * 10 + ["lose"] * 4 + ["draw"]:
        _save_match_result(
            conn,
            MatchResult(result=result, rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/goal-stats-winrate")

    assert '<div class="goal-stats-winrate-fill win" style="width: 33.3%;"></div>' in response.text
    assert '<div class="goal-stats-winrate-fill lose" style="width: 13.3%;"></div>' in response.text


def test_match_log_returns_recent_results_oldest_first(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for result in ["win", "lose", "draw", "win"]:
        _save_match_result(
            conn,
            MatchResult(result=result, rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/match-log")

    assert response.status_code == 200
    assert response.json() == {"results": ["win", "lose", "draw", "win"]}


def test_match_log_limited_to_fixed_recent_count(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for i in range(15):
        _save_match_result(
            conn,
            MatchResult(result="win", rank_before=i, rank_after=i, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/match-log")

    assert len(response.json()["results"]) == 10


def test_build_match_log_badges_maps_results_to_letters_and_colors():
    """3件(fade_count=3//2=1)のうち先頭1件だけがフェード対象になる。"""
    badges = _build_match_log_badges(["win", "lose", "draw"])

    assert badges == [
        {"letter": "W", "color": "#0ca30c", "opacity": 0.5},
        {"letter": "L", "color": "#d03b3b", "opacity": 1.0},
        {"letter": "D", "color": "#898781", "opacity": 1.0},
    ]


def test_build_match_log_badges_returns_empty_list_for_no_results():
    assert _build_match_log_badges([]) == []


def test_build_match_log_badges_single_result_is_fully_opaque():
    """1件だけの場合はフェード対象(fade_count=1//2=0件)が無いため、常に1.0にする。"""
    badges = _build_match_log_badges(["win"])

    assert badges == [{"letter": "W", "color": "#0ca30c", "opacity": 1.0}]


def test_build_match_log_badges_newer_half_is_never_faded():
    """Issue #262: 新しい方の半分ははっきり見せたいというユーザー要望から、
    フェードするのは古い方の前半count // 2件のみ。後半は常にopacity 1.0にする
    (並び順反転・最新のみ拡大・矢印表示などの他案を見た目付きで比較した上で選ばれた方式)。
    """
    badges = _build_match_log_badges(["win"] * 10)

    opacities = [badge["opacity"] for badge in badges]

    assert opacities[:5] == sorted(opacities[:5])
    assert opacities[0] == 0.5
    assert opacities[4] == 1.0
    assert opacities[5:] == [1.0] * 5


def test_overlay_match_log_page_shows_win_lose_draw_badges(tmp_path: Path):
    """Issue #262: 各試合結果を色分けバッジ(win=緑・lose=赤・draw=グレー)で、
    古い方の半分だけ不透明度のグラデーションを付けて表示する。
    """
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for result in ["win", "win", "lose", "draw"]:
        _save_match_result(
            conn,
            MatchResult(result=result, rank_before=1, rank_after=1, league_changed=None, detected_at=now_jst()),
        )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/match-log")

    assert response.status_code == 200
    assert '<link rel="stylesheet" href="/static/overlay.css">' in response.text
    assert '<link rel="stylesheet" href="/static/match_log.css">' in response.text
    # 4件のうち前半2件(fade_count=4//2=2)だけがフェード対象、後半2件は常に1.0
    expected_badges = [
        '<span class="match-log-badge" style="background-color: #0ca30c; opacity: 0.5;">W</span>',
        '<span class="match-log-badge" style="background-color: #0ca30c; opacity: 1.0;">W</span>',
        '<span class="match-log-badge" style="background-color: #d03b3b; opacity: 1.0;">L</span>',
        '<span class="match-log-badge" style="background-color: #898781; opacity: 1.0;">D</span>',
    ]
    positions = [response.text.index(badge) for badge in expected_badges]
    assert positions == sorted(positions)

    css_response = client.get("/static/overlay.css")
    assert "background: transparent" in css_response.text


def _save_unranked_match(conn, result: str, session_id=None) -> int:
    """ランクを賭けない試合として保存する(room_typeが現在の設定どおりに入る)。

    rank_before/rank_afterが非Noneだと、db.save_match_result()が安全装置として
    room_typeを'random'に強制するため(Issue #358)、専用部屋の試合を作るには
    ランク無しにする必要がある。
    """
    return _save_match_result(
        conn,
        MatchResult(result=result, rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )


def test_match_log_shows_only_random_matches_when_room_type_is_random(tmp_path: Path, monkeypatch):
    """Issue #422: 野良配信中は専用部屋の試合を混ぜない。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    _save_unranked_match(conn, "lose")
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    _save_unranked_match(conn, "win")
    conn.close()

    assert _fetch_match_log(db_path) == ["win"]


def test_match_log_falls_back_to_random_when_room_type_is_unset(tmp_path: Path, monkeypatch):
    """Issue #422: 起動確認ゲート(#379)を通る前・Webのみ起動した場合は野良として扱う。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    _save_unranked_match(conn, "lose")
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    _save_unranked_match(conn, "win")
    conn.close()

    monkeypatch.setattr("nss_tracker.config._current_room_type", None)

    assert _fetch_match_log(db_path) == ["win"]


def test_match_log_crosses_sessions_when_room_type_is_random(tmp_path: Path, monkeypatch):
    """Issue #422: 野良は従来どおり配信セッションをまたいだ直近N件(Issue #99の方針)。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    old_session_id = db.create_session(conn)
    _save_unranked_match(conn, "win", session_id=old_session_id)
    current_session_id = db.create_session(conn)
    _save_unranked_match(conn, "lose", session_id=current_session_id)
    conn.close()

    assert _fetch_match_log(db_path) == ["win", "lose"]


def test_match_log_shows_only_current_session_when_room_type_is_private(tmp_path: Path, monkeypatch):
    """Issue #422: 専用部屋は「その場の結果を見たい」のが目的なので今回の配信の分だけ。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    old_session_id = db.create_session(conn)
    _save_unranked_match(conn, "win", session_id=old_session_id)
    current_session_id = db.create_session(conn)
    _save_unranked_match(conn, "lose", session_id=current_session_id)
    conn.close()

    assert _fetch_match_log(db_path) == ["lose"]


def test_match_log_is_empty_when_current_private_session_has_no_matches(tmp_path: Path, monkeypatch):
    """Issue #422: 専用部屋配信の開始直後は0件から始まる(パネルごと非表示になる)。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    old_session_id = db.create_session(conn)
    _save_unranked_match(conn, "win", session_id=old_session_id)
    db.create_session(conn)  # 今回の配信、まだ1試合も終わっていない
    conn.close()

    assert _fetch_match_log(db_path) == []


def test_match_log_is_empty_when_private_and_no_session_exists(tmp_path: Path, monkeypatch):
    """Issue #422: sessionsが1件も無い場合(main.py未起動でDBだけ見ている等)も空にする。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    _save_unranked_match(conn, "win")
    conn.close()

    assert _fetch_match_log(db_path) == []


def test_overlay_match_log_page_reflects_room_type_filter(tmp_path: Path, monkeypatch):
    """Issue #422: 絞り込みの結果がウィジェットの描画にも反映される。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    _save_unranked_match(conn, "lose")
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    _save_unranked_match(conn, "win")
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/match-log")

    assert ">W</span>" in response.text
    assert ">L</span>" not in response.text


def test_overlay_match_log_page_hides_panel_when_no_matches(tmp_path: Path):
    """Issue #422: バッジが1件も無い間はパネルごと描画しない。

    以前は「データがありません」を表示していたが、専用部屋配信は必ず0件から始まる
    ため、最初の試合が終わるまでこの文言が配信画面に映ってしまう。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/match-log")

    assert response.status_code == 200
    assert "データがありません" not in response.text
    assert "match-log-panel" not in response.text
    # 自動更新のscriptタグは必ず残す。bodyごと空にすると最初の試合が終わっても
    # ウィジェットが復帰しなくなる(Issue #104のbody innerHTML差し替え方式のため)
    assert '<script src="/static/overlay-refresh.js"' in response.text


def test_summarize_vs_slot_ranks_sums_known_members_and_counts_unknown():
    rows = [
        {"rank_tier_label": "∞", "rank_tier": 40},
        {"rank_tier_label": "S", "rank_tier": 9},
        {"rank_tier_label": None, "rank_tier": None},
        {"rank_tier_label": None, "rank_tier": None},
    ]

    summary = _summarize_vs_slot_ranks(rows)

    assert summary == {"total": 39, "known_count": 2, "unknown_count": 2}


def test_summarize_vs_slot_ranks_total_none_when_all_unknown():
    rows = [{"rank_tier_label": None, "rank_tier": None}] * 4

    summary = _summarize_vs_slot_ranks(rows)

    assert summary == {"total": None, "known_count": 0, "unknown_count": 4}


def test_format_vs_rank_value_returns_total_as_string():
    assert _format_vs_rank_value({"total": 160, "known_count": 4, "unknown_count": 0}) == "160"


def test_format_vs_rank_value_returns_dash_when_total_missing():
    """Issue #113/#276: 直近試合自体が無い場合の表示("-" VS "-")と表記を揃える。"""
    assert _format_vs_rank_value({"total": None, "known_count": 0, "unknown_count": 4}) == "-"


# Issue #424: チームカラーの分類。入力値はいずれも実測から採った値
# (fixtures/screenshots・専用部屋配信の実フレーム・DBの保存値)で、根拠は
# web/server.pyの_TEAM_COLOR_HUE_BANDSのコメントとIssue #424を参照
@pytest.mark.parametrize(
    "sampled",
    [
        "#20d0f6",  # DBに最も多い値(自チーム側)
        "#1fd0f6",  # 同上、1ずれた別試合の実測
        "#11d7f9",  # 72/73_matching_hdr_off(ランクバッジ無し)
        "#00c6fc",  # 82_matching_with_rank_4v3_hdr_off
        "#01c8fd",  # 86_matching_with_rank_4v4_hdr_off
        "#0fc1f7",  # 専用部屋配信の実フレーム
        "#3cb7fa",  # 専用部屋配信の実フレーム(相手側、最も色相が高い実測値)
    ],
)
def test_normalize_team_color_classifies_blue_samples(sampled: str):
    assert _normalize_team_color(sampled) == _TEAM_COLOR_BLUE


@pytest.mark.parametrize(
    "sampled",
    [
        "#f059cb",  # DBに最も多い値
        "#f250cf",  # 73_matching_hdr_off_2
        "#f24ec0",  # 72_matching_hdr_off_1(最も色相が低い実測値)
        "#fd64c2",  # 82_matching_with_rank_4v3_hdr_off
        "#fe65b9",  # 86_matching_with_rank_4v4_hdr_off
        "#fa6dcb",  # 専用部屋配信の実フレーム
        "#fa67a8",  # 専用部屋配信の実フレーム(最も色相が高い実測値)
    ],
)
def test_normalize_team_color_classifies_pink_samples(sampled: str):
    assert _normalize_team_color(sampled) == _TEAM_COLOR_PINK


def test_normalize_team_color_recovers_pink_from_partially_offset_roi():
    """Issue #424: ROIが名前タグの端に半分だけかかった値も、色相からピンクに復元する。

    #a66a97はmatches id=3/15/16に実際に保存されている値。彩度92と本来(142〜173)より
    大幅に低いが、色相158はピンクの帯に十分入っているため救える(_TEAM_COLOR_MIN_SATURATION
    をこれより上げると落ちてしまうため、下限を緩くしてある)。
    """
    assert _normalize_team_color("#a66a97") == _TEAM_COLOR_PINK


@pytest.mark.parametrize(
    "sampled",
    [
        "#a6b868",  # 専用部屋配信でROIが芝生に落ちた際の実測値(以下同じ)
        "#76c681",
        "#619247",
        "#bec588",
        "#63a672",
        "#c3dc84",
    ],
)
def test_normalize_team_color_rejects_grass_samples(sampled: str):
    """Issue #424: ランクバッジが無い試合でROIが芝生に落ちた場合は灰色にする。"""
    assert _normalize_team_color(sampled) == _DEFAULT_TEAM_COLOR


@pytest.mark.parametrize(
    "sampled",
    [
        None,  # VS画面を検知できなかった試合(DB上はNULL)
        "",
        "#111111",  # 彩度・明度が低く色相が意味を持たない
        "#222222",
        "#ffffff",  # 彩度が0
        "20d0f6",  # 先頭の#が無い
        "#zzzzzz",  # 16進として解釈できない
        "#20d0f",  # 桁数が足りない
    ],
)
def test_normalize_team_color_falls_back_to_gray(sampled: Optional[str]):
    assert _normalize_team_color(sampled) == _DEFAULT_TEAM_COLOR


def test_normalize_team_color_never_confuses_blue_and_pink_when_roi_is_partially_off():
    """Issue #424: ROIが部分的にずれても、青とピンクを取り違えることはない。

    実測色同士を混合し、分類結果が「正しい色」か「灰色」のどちらかにしかならない
    ことを確認する。これが成り立つため、ROI自体の修正(名前タグの位置に追従させる)は
    行わず、ずれた場合は灰色に倒れるだけで済ませる判断にしている(Issue #424参照)。
    """
    grass_samples = ("#a6b868", "#619247", "#76c681")
    for bar, expected in (("#20d0f6", _TEAM_COLOR_BLUE), ("#f059cb", _TEAM_COLOR_PINK)):
        bar_rgb = _parse_hex_color(bar)
        for grass in grass_samples:
            grass_rgb = _parse_hex_color(grass)
            for percent in range(0, 101, 5):
                ratio = percent / 100
                mixed = "#" + "".join(
                    f"{round(bar_rgb[i] * ratio + grass_rgb[i] * (1 - ratio)):02x}" for i in range(3)
                )
                assert _normalize_team_color(mixed) in (expected, _DEFAULT_TEAM_COLOR), (
                    f"{bar}を{percent}%混ぜた{mixed}が誤った色に分類された"
                )


def test_vs_rank_comparison_endpoint_uses_latest_snapshot(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    db.save_vs_rank_snapshot(
        conn,
        session_id=None,
        mine_ranks=[SlotRank("∞", 40), SlotRank("S", 9), SlotRank(None, None), SlotRank(None, None)],
        opponent_ranks=[SlotRank("A", 29), SlotRank("A", 0), SlotRank(None, None), SlotRank(None, None)],
        mine_team_color="#64bde2",
        opponent_team_color="#f87abe",
        detected_at=now_jst(),
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/vs-rank-comparison")

    assert response.status_code == 200
    # Issue #424: DBには実測値(#64bde2/#f87abe)がそのまま入るが、表示に使う色は
    # 青系/ピンク系の固定色に分類されたものになる
    assert response.json() == {
        "mine": {"total": 39, "known_count": 2, "unknown_count": 2},
        "opponent": {"total": -51, "known_count": 2, "unknown_count": 2},
        "mine_team_color": _TEAM_COLOR_BLUE,
        "opponent_team_color": _TEAM_COLOR_PINK,
    }


def test_vs_rank_comparison_endpoint_uses_newer_snapshot_over_older_one(tmp_path: Path):
    """Issue #145: 試合結果確定を待たず、VS画面確定を検知した瞬間のスナップショットを即座に反映する。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    db.save_vs_rank_snapshot(
        conn,
        session_id=None,
        mine_ranks=[SlotRank("∞", 1)] * 4,
        opponent_ranks=[SlotRank("∞", 1)] * 4,
        mine_team_color="#111111",
        opponent_team_color="#222222",
        detected_at=now_jst(),
    )
    db.save_vs_rank_snapshot(
        conn,
        session_id=None,
        mine_ranks=[SlotRank("∞", 40)] * 4,
        opponent_ranks=[SlotRank("∞", 10)] * 4,
        mine_team_color="#64bde2",
        opponent_team_color="#f87abe",
        detected_at=now_jst(),
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/vs-rank-comparison")

    assert response.json()["mine"]["total"] == 160
    # Issue #424: 古い側の#111111は無彩色で灰色に分類されるため、固定色の青が
    # 返ることで新しい側のスナップショットが使われたことを確認できる
    assert response.json()["mine_team_color"] == _TEAM_COLOR_BLUE


def test_vs_rank_comparison_endpoint_none_when_no_snapshots(tmp_path: Path):
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/vs-rank-comparison")

    assert response.json() == {"mine": None, "opponent": None}


def test_vs_rank_comparison_endpoint_ignores_snapshot_from_previous_session(tmp_path: Path):
    """Issue #359: 配信セッション開始直後は、前回配信の値を初期表示として引きずらない。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    old_session_id = db.create_session(conn)
    db.save_vs_rank_snapshot(
        conn,
        session_id=old_session_id,
        mine_ranks=[SlotRank("∞", 40)] * 4,
        opponent_ranks=[SlotRank("∞", 10)] * 4,
        mine_team_color="#64bde2",
        opponent_team_color="#f87abe",
        detected_at=now_jst(),
    )
    db.create_session(conn)  # 今のセッション、まだVS画面を検知していない
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/vs-rank-comparison")

    assert response.json() == {"mine": None, "opponent": None}


def test_vs_rank_comparison_endpoint_uses_snapshot_from_current_session(tmp_path: Path):
    """Issue #359: 前回配信のスナップショットがあっても、今のセッションの値を優先する。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    old_session_id = db.create_session(conn)
    db.save_vs_rank_snapshot(
        conn,
        session_id=old_session_id,
        mine_ranks=[SlotRank("∞", 1)] * 4,
        opponent_ranks=[SlotRank("∞", 1)] * 4,
        mine_team_color="#111111",
        opponent_team_color="#222222",
        detected_at=now_jst(),
    )
    current_session_id = db.create_session(conn)
    db.save_vs_rank_snapshot(
        conn,
        session_id=current_session_id,
        mine_ranks=[SlotRank("∞", 40)] * 4,
        opponent_ranks=[SlotRank("∞", 10)] * 4,
        mine_team_color="#64bde2",
        opponent_team_color="#f87abe",
        detected_at=now_jst(),
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/vs-rank-comparison")

    assert response.json()["mine"]["total"] == 160
    # Issue #424: 古い側の#111111は無彩色で灰色に分類されるため、固定色の青が
    # 返ることで新しい側のスナップショットが使われたことを確認できる
    assert response.json()["mine_team_color"] == _TEAM_COLOR_BLUE


def test_vs_rank_comparison_endpoint_none_when_latest_snapshot_has_no_vs_data(tmp_path: Path):
    """Issue #145: VS画面を見逃した試合が終わった際、main.pyが空スナップショットを書き込んでリセットする想定。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    db.save_vs_rank_snapshot(
        conn,
        session_id=None,
        mine_ranks=[],
        opponent_ranks=[],
        mine_team_color=None,
        opponent_team_color=None,
        detected_at=now_jst(),
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/vs-rank-comparison")

    assert response.json() == {"mine": None, "opponent": None}


def test_overlay_vs_rank_comparison_page_shows_readable_summary(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    db.save_vs_rank_snapshot(
        conn,
        session_id=None,
        mine_ranks=[SlotRank("∞", 40)] * 4,
        opponent_ranks=[SlotRank("∞", 10)] * 4,
        mine_team_color="#64bde2",
        opponent_team_color="#f87abe",
        detected_at=now_jst(),
    )
    conn.close()

    client = TestClient(create_app(db_path))
    epoch = match_transition.get_between_matches_epoch()

    response = client.get("/overlay/vs-rank-comparison")

    assert response.status_code == 200
    assert '<link rel="stylesheet" href="/static/overlay.css">' in response.text
    assert '<link rel="stylesheet" href="/static/vs_rank_comparison.css">' in response.text
    assert (
        '<span id="vs-rank-value-mine" class="vs-rank-pill" data-animate-on-change="count" '
        f'data-epoch="{epoch}" style="background-color: {_TEAM_COLOR_BLUE};">160</span>' in response.text
    )
    assert (
        '<span id="vs-rank-value-opponent" class="vs-rank-pill" data-animate-on-change="count" '
        f'data-epoch="{epoch}" style="background-color: {_TEAM_COLOR_PINK};">40</span>' in response.text
    )
    assert '<div class="vs-rank-caption">Rank Total</div>' in response.text
    assert "160</span><span class=\"vs-rank-vs\">VS</span><span" in response.text


def test_overlay_vs_rank_comparison_page_shows_dash_placeholders_when_no_data(tmp_path: Path):
    """データが無い場合も表示形式は崩さず、値を"-"にするだけにする(Issue #276)。"""
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))
    epoch = match_transition.get_between_matches_epoch()

    response = client.get("/overlay/vs-rank-comparison")

    assert (
        '<span id="vs-rank-value-mine" class="vs-rank-pill" data-animate-on-change="count" '
        f'data-epoch="{epoch}" style="background-color: #666666;">-</span>' in response.text
    )
    assert '<div class="vs-rank-caption">Rank Total</div>' in response.text


def test_overlay_vs_rank_comparison_page_shows_dash_for_side_with_only_unknown_members(tmp_path: Path):
    """Issue #113/#276: VS画面自体は検知できているが片側が全員不明人数の場合も、"-"で表記を揃える。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    db.save_vs_rank_snapshot(
        conn,
        session_id=None,
        mine_ranks=[SlotRank("∞", 40)] * 4,
        opponent_ranks=[SlotRank(None, None)] * 4,
        mine_team_color="#64bde2",
        opponent_team_color="#f87abe",
        detected_at=now_jst(),
    )
    conn.close()

    client = TestClient(create_app(db_path))
    epoch = match_transition.get_between_matches_epoch()

    response = client.get("/overlay/vs-rank-comparison")

    assert (
        '<span id="vs-rank-value-mine" class="vs-rank-pill" data-animate-on-change="count" '
        f'data-epoch="{epoch}" style="background-color: {_TEAM_COLOR_BLUE};">160</span>' in response.text
    )
    assert (
        '<span id="vs-rank-value-opponent" class="vs-rank-pill" data-animate-on-change="count" '
        f'data-epoch="{epoch}" style="background-color: {_TEAM_COLOR_PINK};">-</span>' in response.text
    )


def test_overlay_vs_rank_comparison_page_uses_default_color_when_team_color_not_detected(tmp_path: Path):
    """Issue #113: VS画面自体は検知できたがチームカラーが未検知(古いDB等)の場合もフォールバック色で表示する。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    db.save_vs_rank_snapshot(
        conn,
        session_id=None,
        mine_ranks=[SlotRank("∞", 40)] * 4,
        opponent_ranks=[SlotRank("∞", 10)] * 4,
        mine_team_color=None,
        opponent_team_color=None,
        detected_at=now_jst(),
    )
    conn.close()

    client = TestClient(create_app(db_path))
    epoch = match_transition.get_between_matches_epoch()

    response = client.get("/overlay/vs-rank-comparison")

    assert (
        '<span id="vs-rank-value-mine" class="vs-rank-pill" data-animate-on-change="count" '
        f'data-epoch="{epoch}" style="background-color: #666666;">160</span>' in response.text
    )
    assert (
        '<span id="vs-rank-value-opponent" class="vs-rank-pill" data-animate-on-change="count" '
        f'data-epoch="{epoch}" style="background-color: #666666;">40</span>' in response.text
    )


def test_overlay_vs_rank_comparison_page_embeds_current_between_matches_epoch(tmp_path: Path):
    """Issue #438: match_transition.get_between_matches_epoch()の現在値がdata-epochへ
    そのまま埋め込まれることを確認する。overlay-refresh.jsのcountモードが、この値を
    見て「試合間リセットによる"-"→数値」(epoch > 0)と「セッション開始直後の初回表示」
    (epoch == 0)を区別し、前者だけカウントアップ演出を再生する。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))
    before_epoch = match_transition.get_between_matches_epoch()
    match_transition.notify_between_matches()

    response = client.get("/overlay/vs-rank-comparison")

    assert response.status_code == 200
    assert response.text.count(f'data-epoch="{before_epoch + 1}"') == 2


def test_percentile_linear_interpolation():
    sorted_values = [1, 2, 3, 4]

    assert _percentile(sorted_values, 0) == 1
    assert _percentile(sorted_values, 25) == 1.75
    assert _percentile(sorted_values, 50) == 2.5
    assert _percentile(sorted_values, 75) == 3.25
    assert _percentile(sorted_values, 100) == 4


def test_percentile_single_value():
    assert _percentile([5], 50) == 5


def test_compute_box_stats_returns_expected_summary():
    stats = _compute_box_stats([1, 2, 3, 4])

    assert stats == {
        "min": 1, "q1": 1.75, "median": 2.5, "q3": 3.25, "max": 4, "mean": 2.5,
        # Issue #463: IQR=1.5 -> フェンスは[-0.5, 5.5]で全件が内側。
        # ヒゲは最小〜最大と一致し、外れ値は0件になる
        "whisker_min": 1, "whisker_max": 4, "outliers": [],
    }


def test_compute_box_stats_returns_none_for_empty_list():
    assert _compute_box_stats([]) is None


def test_compute_box_stats_detects_outliers_with_tukey_fence():
    """Issue #463: 実データ(勝ち76件)と同じ形。Q1=0.17 Q3=0.26 IQR=0.09 ->
    フェンスは[0.035, 0.395]で、0.42/0.44/0.51が外れ値になる。
    """
    values = [0.17] * 20 + [0.22] * 20 + [0.26] * 20 + [0.04, 0.37, 0.42, 0.44, 0.51]

    stats = _compute_box_stats(values)

    assert stats["outliers"] == [0.42, 0.44, 0.51]
    assert stats["whisker_min"] == 0.04
    assert stats["whisker_max"] == 0.37
    # 箱と中央値は外れ値の有無に関係なく同じ(切り替えても動かない)
    assert stats["q1"] == 0.17
    assert stats["q3"] == 0.26
    # 平均は外れ値を含めた全体の平均をそのまま使う(#463、ユーザーとの相談で決定)
    assert stats["mean"] == sum(values) / len(values)


# --- Issue #463: 外れ値を考慮した箱ひげ図(常時表示) ---


def test_render_rank_delta_box_plot_svg_always_draws_outliers():
    """外れ値は中抜きの丸で常に描く(全データ表示との切り替えは行わない)。"""
    values = [0.17] * 20 + [0.22] * 20 + [0.26] * 20 + [0.51]

    svg = _render_rank_delta_box_plot_svg(values, [])

    assert svg.count("rank-delta-outlier") == 1


def test_render_rank_delta_box_plot_svg_whisker_stops_at_the_fence():
    """ヒゲはフェンスの内側の実測値(0.26)までで、外れ値(0.51)までは伸ばさない。"""
    values = [0.17] * 20 + [0.22] * 20 + [0.26] * 20 + [0.51]
    stats = _compute_box_stats(values)

    assert stats["whisker_max"] == 0.26
    assert stats["max"] == 0.51


def test_render_rank_delta_box_plot_svg_axis_still_covers_outliers():
    """Issue #463: 横軸はフェンスではなく実データの最大値から決めるため、
    外れ値の丸も必ず軸の内側に収まる。
    """
    values = [0.17] * 20 + [0.22] * 20 + [0.26] * 20 + [0.51]

    labels = re.compile(r'class="rank-delta-tick-label">([0-9.]+)<').findall(
        _render_rank_delta_box_plot_svg(values, [])
    )

    assert labels[-1] == "0.6"


def test_rank_delta_distribution_endpoint_separates_win_and_lose_and_excludes_draw(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    # Issue #253: 直前の試合のrank_afterは次の試合のrank_beforeで常に補正されるため、
    # 試合間の連続性を保った値にする(そうしないと後続の補正で意図したdeltaが崩れる)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=12, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    _save_match_result(
        conn,
        MatchResult(result="lose", rank_before=12, rank_after=10, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    _save_match_result(
        conn,
        MatchResult(result="draw", rank_before=10, rank_after=10, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-delta-distribution")

    assert response.status_code == 200
    assert response.json() == {"win": [2], "lose": [2]}


def test_rank_delta_distribution_endpoint_excludes_player_shortage_matches(tmp_path: Path, monkeypatch):
    """Issue #463: 味方が抜けて人数差があった試合(#462)は増減の分布から除外する。

    ゲーム内容とは別の理由でゲージが動かなかった試合のため。合計ランク差が大きかった
    ことによるΔ=0(フラグを立てていない試合)は従来どおり含める。
    """
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    kept = _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=12, league_changed=None, detected_at=now_jst()),
    )
    excluded = _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=10, league_changed=None, detected_at=now_jst()),
    )
    zero_delta_kept = _save_match_result(
        conn,
        MatchResult(result="lose", rank_before=10, rank_after=10, league_changed=None, detected_at=now_jst()),
    )
    db.update_match_fields(conn, excluded, player_shortage=True)
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-delta-distribution")

    assert kept and zero_delta_kept
    assert response.json() == {"win": [2], "lose": [0]}


def test_rank_delta_distribution_endpoint_scoped_to_current_session(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    old_session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=15, league_changed=None, detected_at=now_jst()),
        session_id=old_session_id,
    )
    db.create_session(conn)
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-delta-distribution")

    assert response.json() == {"win": [], "lose": []}


def test_rank_delta_distribution_endpoint_empty_when_no_sessions(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-delta-distribution")

    assert response.json() == {"win": [], "lose": []}


def test_rank_delta_distribution_endpoint_uses_all_matches_when_scope_is_all(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    old_session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=13, league_changed=None, detected_at=now_jst()),
        session_id=old_session_id,
    )
    current_session_id = db.create_session(conn)
    # Issue #253: rank_after補正はセッションを跨いでも常に働くため、直前の試合の
    # rank_after(13)と連続するrank_beforeにする
    _save_match_result(
        conn,
        MatchResult(result="lose", rank_before=13, rank_after=12, league_changed=None, detected_at=now_jst()),
        session_id=current_session_id,
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-delta-distribution")

    # scope=allの場合、旧セッションの試合も含めて全期間を対象にする
    assert response.json() == {"win": [3], "lose": [1]}


def test_rank_delta_axis_max_extends_to_next_tenth():
    stats_by_category = {"win": _compute_box_stats([0.55]), "lose": None}

    assert _rank_delta_axis_max(stats_by_category) == 0.6


def test_rank_delta_axis_max_widens_when_max_lands_exactly_on_a_tenth():
    stats_by_category = {"win": _compute_box_stats([0.3]), "lose": None}

    assert _rank_delta_axis_max(stats_by_category) == 0.4


def test_rank_delta_axis_max_default_when_no_data():
    assert _rank_delta_axis_max({"win": None, "lose": None}) == 0.1


def test_render_rank_delta_box_plot_svg_uses_fixed_tenth_tick_step():
    svg = _render_rank_delta_box_plot_svg([0.25], [0.4])

    # 最大値0.4 -> 軸は0.5まで拡張され、0.0刻みで0.1ずつの目盛りが並ぶ
    for expected_label in ["0.0", "0.1", "0.2", "0.3", "0.4", "0.5"]:
        assert f">{expected_label}<" in svg


def test_render_rank_delta_box_plot_svg_always_shows_title():
    assert f'class="rank-delta-title">{_BOX_PLOT_TITLE}<' in _render_rank_delta_box_plot_svg([1, 2], [3, 4])
    assert f'class="rank-delta-title">{_BOX_PLOT_TITLE}<' in _render_rank_delta_box_plot_svg([], [])


def test_render_rank_delta_box_plot_svg_always_shows_panel_behind_other_elements():
    """Issue #113: 配信画面での視認性対策の半透明パネルは、他の要素より先(=一番背面)に描画する。"""
    svg = _render_rank_delta_box_plot_svg([1, 2], [3, 4])

    assert 'class="rank-delta-panel"' in svg
    assert svg.index('class="rank-delta-panel"') < svg.index('class="rank-delta-title"')
    assert 'class="rank-delta-panel"' in _render_rank_delta_box_plot_svg([], [])


def test_render_rank_delta_box_plot_svg_with_no_data_shows_empty_message():
    svg = _render_rank_delta_box_plot_svg([], [])

    assert "データがありません" in svg
    assert "rank-delta-box" not in svg


def test_render_rank_delta_box_plot_svg_draws_both_categories():
    svg = _render_rank_delta_box_plot_svg([1, 2, 3], [4, 5])

    assert svg.count('class="rank-delta-box rank-delta-win"') == 1
    assert svg.count('class="rank-delta-box rank-delta-lose"') == 1
    # Issue #463: クロスフェード用のrank-delta-variableが付くため前方一致で数える
    assert svg.count('class="rank-delta-mean') == 2
    assert svg.count('class="rank-delta-median"') == 2


def test_render_rank_delta_box_plot_svg_handles_one_category_missing():
    svg = _render_rank_delta_box_plot_svg([1, 2, 3], [])

    assert svg.count('class="rank-delta-box rank-delta-win"') == 1
    assert "rank-delta-box rank-delta-lose" not in svg


def test_render_rank_delta_box_plot_svg_single_value_does_not_crash():
    svg = _render_rank_delta_box_plot_svg([2], [3])

    # Issue #463: クロスフェード用のrank-delta-variableが付くため前方一致で数える
    assert svg.count('class="rank-delta-mean') == 2


def test_overlay_rank_delta_distribution_page_links_transparent_background_stylesheet(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    _save_match_result(
        conn,
        MatchResult(result="win", rank_before=10, rank_after=12, league_changed=None, detected_at=now_jst()),
        session_id=session_id,
    )
    conn.close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/rank-delta-distribution")

    assert response.status_code == 200
    assert '<link rel="stylesheet" href="/static/overlay.css">' in response.text
    assert '<link rel="stylesheet" href="/static/rank_delta_distribution.css">' in response.text
    assert "<svg" in response.text

    css_response = client.get("/static/overlay.css")
    assert "background: transparent" in css_response.text


def test_overlay_rank_delta_distribution_page_shows_empty_message_when_no_data(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/rank-delta-distribution")

    assert "データがありません" in response.text


def test_overlay_dive_time_widget_has_left_padding_to_avoid_diamond_clipping(tmp_path: Path):
    """Issue #366: 菱形アイコンは回転により左右にわずかにはみ出すため、
    ビューポート左端で見切れないよう左padding.を確保していることを確認する。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    css_response = client.get("/static/dive_time.css")

    assert "padding-left: 6px;" in css_response.text


def test_overlay_dive_time_page_shows_placeholder_when_unset(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server_module.youtube_chat, "_dive_time_state", None)
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/overlay/dive-time")

    assert '<p class="dive-time-caption">次に潜る時間</p>' in response.text
    assert '<p class="dive-time-value">未設定</p>' in response.text


def test_overlay_dive_time_page_shows_time_value(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        server_module.youtube_chat, "_dive_time_state", server_module.youtube_chat.DiveTimeState(mode="time", time="23:40")
    )
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/overlay/dive-time")

    assert '<p class="dive-time-caption">次に潜る時間</p>' in response.text
    assert '<p class="dive-time-value">23:40</p>' in response.text


def test_overlay_dive_time_page_shows_snipe_target(tmp_path: Path, monkeypatch):
    """Issue #356: prefixがある場合、見出し「スナイプ中」+値行に「prefix配信」を表示する。"""
    monkeypatch.setattr(
        server_module.youtube_chat,
        "_dive_time_state",
        server_module.youtube_chat.DiveTimeState(mode="snipe", snipe_target="たろうさん"),
    )
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/overlay/dive-time")

    assert '<p class="dive-time-caption is-snipe">スナイプ中</p>' in response.text
    assert '<p class="dive-time-value is-snipe-target">たろうさん配信</p>' in response.text


def test_overlay_dive_time_page_hides_value_line_when_snipe_target_is_empty(tmp_path: Path, monkeypatch):
    """Issue #356: prefix無し(コメントが「スナイプ」単独等)の場合、値行自体を表示しない。"""
    monkeypatch.setattr(
        server_module.youtube_chat, "_dive_time_state", server_module.youtube_chat.DiveTimeState(mode="snipe", snipe_target="")
    )
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/overlay/dive-time")

    assert '<p class="dive-time-caption is-snipe">スナイプ中</p>' in response.text
    assert "dive-time-value" not in response.text


def test_overlay_refresh_script_is_served_and_reads_the_page_it_is_embedded_in(tmp_path: Path):
    """Issue #104: 共有の自動更新スクリプトが静的ファイルとして配信され、
    自分自身のURLをfetchし直してbody差し替えする実装になっていることを確認する。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/static/overlay-refresh.js")

    assert response.status_code == 200
    assert "window.location.href" in response.text
    assert "document.body.innerHTML" in response.text


def test_overlay_refresh_script_supports_signal_mode_entrance_animation(tmp_path: Path):
    """Issue #361: #360のcountモード(テキスト比較)とは別に、data-epoch属性の変化を
    比較してnss-animate-entranceクラスを付与するsignalモードが実装されていることを確認する。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/static/overlay-refresh.js")

    assert response.status_code == 200
    assert 'data-animate-on-change="signal"' in response.text
    assert "nss-animate-entrance" in response.text
    assert "data-epoch" in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/overlay/goal-stats-winrate",
        "/overlay/match-log",
        "/overlay/rank-delta-distribution",
        # Issue #419: /overlay/dive-timeは既定より短い間隔を使うため対象外
        # (test_overlay_dive_time_polls_faster_than_other_widgetsで別途検証する)
    ],
)
def test_overlay_pages_include_refresh_script_with_default_interval(tmp_path: Path, path: str, monkeypatch):
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get(path)

    expected_tag = f'<script src="/static/overlay-refresh.js" data-interval-ms="{_OVERLAY_REFRESH_INTERVAL_MS}">'
    assert expected_tag in response.text


def test_overlay_vs_rank_comparison_page_uses_shorter_refresh_interval(tmp_path: Path):
    """#100はVS画面確定後できるだけ早く反映してほしいという要望から、他より短い
    間隔にしている(ユーザーとの相談で決定)。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/vs-rank-comparison")

    expected_tag = (
        f'<script src="/static/overlay-refresh.js" data-interval-ms="{_VS_RANK_COMPARISON_REFRESH_INTERVAL_MS}">'
    )
    assert expected_tag in response.text


def test_overlay_rank_graph_page_uses_shorter_refresh_interval(tmp_path: Path, monkeypatch):
    """Issue #361: 試合間シーンへの切り替わりとポーリング検知のずれを縮めるため、
    他より短い間隔にしている(ユーザーとの相談で決定)。
    """
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/overlay/rank-graph")

    expected_tag = f'<script src="/static/overlay-refresh.js" data-interval-ms="{_RANK_GRAPH_REFRESH_INTERVAL_MS}">'
    assert expected_tag in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/overlay/goal-stats-winrate",
        "/overlay/rank-graph",
        "/overlay/match-log",
        "/overlay/vs-rank-comparison",
        "/overlay/rank-delta-distribution",
        "/overlay/dive-time",
        "/overlay/clock",
    ],
)
def test_overlay_pages_have_no_debug_bg_style_by_default(tmp_path: Path, path: str, monkeypatch):
    """Issue #259: OBSのブラウザソースが実際に使うURL(パラメータ無し)では、
    従来通り透過のまま(<body>にstyle属性を付けない)ことを確認する。
    """
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get(path)

    assert "<body>" in response.text
    assert "background: #000" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/overlay/goal-stats-winrate",
        "/overlay/rank-graph",
        "/overlay/match-log",
        "/overlay/vs-rank-comparison",
        "/overlay/rank-delta-distribution",
        "/overlay/dive-time",
        "/overlay/clock",
    ],
)
def test_overlay_pages_apply_debug_bg_style_when_query_param_present(tmp_path: Path, path: str, monkeypatch):
    """Issue #259: ?debug_bg=1が付いている場合のみ、<body>の背景を黒にする
    (通常のブラウザで白文字が読めるようにするための暫定策)。値そのものは
    見ないため、どんな値でも(空文字含め)パラメータの有無だけで判定する。
    """
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get(path, params={"debug_bg": "1"})

    assert '<body style="background: #000;">' in response.text
    assert _VS_RANK_COMPARISON_REFRESH_INTERVAL_MS < _OVERLAY_REFRESH_INTERVAL_MS


def test_overlay_clock_runs_without_external_script_or_refresh(tmp_path: Path):
    """Issue #584: 時計はページの中だけで動く(外部のスクリプト・bodyの差し替えに頼らない)。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/overlay/clock")

    assert response.status_code == 200
    scripts = re.findall(r'<script src="([^"?]+)', response.text)
    assert scripts == ["/static/overlay_clock.js"]
    stylesheets = re.findall(r'href="(/static/[^"?]+)', response.text)
    assert stylesheets == ["/static/overlay_clock.css"]
    for path in scripts + stylesheets:
        assert client.get(path).status_code == 200


def test_index_page_does_not_include_refresh_script(tmp_path: Path):
    """値確認用の`/`ページはOBSへの配置を想定していないため、自動更新は不要。"""
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    client = TestClient(create_app(db_path))

    response = client.get("/")

    assert "overlay-refresh.js" not in response.text


def _write_admin_env_file(path: Path) -> None:
    path.write_text(
        "ALLOWED_PLAYERS=OldName\n"
        "GOAL_RECORD_MODE=all\n"
        "RANK_GRAPH_MATCH_LIMIT=all\n"
        "RANK_DELTA_DISTRIBUTION_SCOPE=all\n"
        "OBS_SCENE_SWITCHING_ENABLED=true\n"
        "NSS_TRACKER_LOG_LEVEL=DEBUG\n",
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _restore_log_level(monkeypatch):
    """Issue #472: /adminのPOSTはnss_trackerロガーのレベルをその場で差し替えるため、
    テスト間で漏れないよう元に戻す。あわせて、.envの無いCIでも/adminのPOSTが
    ログレベルの現在値(未送信時のフォールバック先)を持てるようにしておく。
    """
    monkeypatch.setenv("NSS_TRACKER_LOG_LEVEL", "DEBUG")
    package_logger = logging.getLogger("nss_tracker")
    original_level = package_logger.level
    yield
    package_logger.setLevel(original_level)


def test_admin_get_shows_current_settings(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ALLOWED_PLAYERS", "Alice,Bob")
    monkeypatch.setenv("GOAL_RECORD_MODE", "allowlist")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "30")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "session")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "false")
    # Issue #379: OBS_SCENE_SWITCHING_ENABLEDは今回の起動で選び直し済みという体で確認する
    # (未確認のままだと現在値によらずプレースホルダーが表示されるため)
    startup_gate.mark_obs_scene_switching_confirmed()
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    assert 'value="Alice,Bob"' in response.text
    assert 'value="30"' in response.text
    assert '<option value="false" selected>' in response.text


def test_admin_get_shows_current_room_type(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    assert '<option value="private" selected>' in response.text


def test_admin_get_room_type_shows_unselected_placeholder_by_default(tmp_path: Path, monkeypatch):
    """Issue #379: room_typeは起動のたびに未選択(None)から始まる。"""
    monkeypatch.setattr("nss_tracker.config._current_room_type", None)
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    select_html = _extract_select_block(response.text, "room_type")
    assert '<option value="" disabled selected>未選択</option>' in select_html
    assert 'value="random" selected' not in select_html
    assert 'value="private" selected' not in select_html


def test_admin_get_shows_detection_paused_false_by_default(tmp_path: Path, monkeypatch):
    """Issue #440: 検知一時停止はプロセス起動のたびに必ずfalse(検知を実行する)から始まる。"""
    monkeypatch.setattr("nss_tracker.detection_pause._paused", False)
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    select_html = _extract_select_block(response.text, "detection_paused")
    assert '<option value="false" selected>' in select_html
    assert 'value="true" selected' not in select_html


def test_admin_get_shows_current_detection_paused_state(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("nss_tracker.detection_pause._paused", True)
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    select_html = _extract_select_block(response.text, "detection_paused")
    assert '<option value="true" selected>' in select_html


def test_admin_get_obs_scene_switching_shows_unselected_placeholder_by_default(tmp_path: Path, monkeypatch):
    """Issue #379: OBS_SCENE_SWITCHING_ENABLEDも.envの現在値によらず、今回の起動で
    まだ選び直していない間はプレースホルダーのまま(前回値をプリフィルしない)。
    """
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    select_html = _extract_select_block(response.text, "obs_scene_switching_enabled")
    assert '<option value="" disabled selected>未選択</option>' in select_html
    assert 'value="true" selected' not in select_html
    assert 'value="false" selected' not in select_html


def _admin_form_data(**overrides) -> dict:
    """Issue #410: /adminは1フォーム・1エンドポイントに統合されたため、
    どの項目を試すテストでも全フィールドを送る必要がある。
    """
    data = {
        "room_type": "random",
        "obs_scene_switching_enabled": "false",
        "allowed_players": "NewName",
        "goal_record_mode": "allowlist",
        "rank_graph_match_limit": "10",
        "rank_delta_distribution_scope": "session",
    }
    data.update(overrides)
    return data


@pytest.fixture
def admin_client(tmp_path: Path, monkeypatch) -> TestClient:
    """/adminへのPOSTは_EDITABLE_ENV_KEYSを.envへ書き込むため、書き込み先を用意する。"""
    env_path = tmp_path / ".env"
    _write_admin_env_file(env_path)
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    monkeypatch.setenv("ALLOWED_PLAYERS", "OldName")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    monkeypatch.setattr("nss_tracker.config._current_room_type", None)
    return TestClient(create_app(tmp_path / "test.db"))


def test_admin_post_room_type_updates_without_persisting_to_env(admin_client: TestClient, monkeypatch):
    """Issue #358: room_typeは_EDITABLE_ENV_KEYSの5項目と異なり、
    os.environ・.envのいずれも変更しないことを確認する(Issue #410でフォームは統合されたが、
    保存先が別である点は変わらない)。
    """
    monkeypatch.delenv("ROOM_TYPE", raising=False)

    response = admin_client.post("/admin", data=_admin_form_data(room_type="private"))

    assert response.status_code == 200
    # Issue #528: 専用部屋を選ぶと部屋の設定画面へ移る
    assert response.url.path == "/private-rooms/new"
    assert "ROOM_TYPE" not in os.environ

    follow_up = admin_client.get("/admin")
    assert '<option value="private" selected>' in follow_up.text


def test_admin_post_room_type_with_invalid_value_shows_error_and_does_not_update(
    admin_client: TestClient, monkeypatch
):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")

    response = admin_client.post("/admin", data=_admin_form_data(room_type="not-a-real-room-type"))

    assert response.status_code == 200
    assert response.url.params["error"]
    assert startup_gate.is_confirmed() is False

    follow_up = admin_client.get("/admin")
    assert '<option value="random" selected>' in follow_up.text


def test_admin_post_does_not_log_settings_update_when_nothing_changed(admin_client: TestClient, monkeypatch, caplog):
    """Issue #440: detection_pausedだけを切り替えて再送信しても、5項目・room_typeの
    値そのものは変わっていないため、その2つの「更新しました」ログは出ないことを確認する。

    detection_pausedが同じフォームに加わったことで、一時停止の切り替えのたびに
    フォーム全体が再送信されるようになり、以前から無条件だったこれら2つのログが
    無関係な送信のたびに出てノイズになっていたため、実際に値が変わった場合だけ
    出すよう修正した(ユーザー報告により発覚)。
    """
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    monkeypatch.setattr("nss_tracker.detection_pause._paused", False)
    # 現在値と全く同じ値を送る(room_typeもOBS設定もALLOWED_PLAYERS等も不変)。
    # admin_clientフィクスチャが設定するenvの現在値(OldName/all/all/all/true)に揃える
    same_data = _admin_form_data(
        room_type="random",
        obs_scene_switching_enabled="true",
        allowed_players="OldName",
        goal_record_mode="all",
        rank_graph_match_limit="all",
        rank_delta_distribution_scope="all",
        detection_paused="true",
    )

    with caplog.at_level("INFO", logger="nss_tracker.web"):
        admin_client.post("/admin", data=same_data)

    assert not any("設定を更新しました" in message for message in caplog.messages)
    assert not any("野良/専用部屋設定を更新しました" in message for message in caplog.messages)
    # detection_paused自体は実際に変わっているので、そちらのログは出る
    assert any("検知一時停止を切り替えました" in message for message in caplog.messages)


def test_admin_post_toggles_detection_pause_without_persisting_to_env(admin_client: TestClient, monkeypatch):
    """Issue #440: detection_pausedはroom_typeと同じく.env/os.environのいずれにも
    書き込まず、起動確認ゲート(startup_gate)の対象にもならないことを確認する。
    """
    monkeypatch.setattr("nss_tracker.detection_pause._paused", False)

    response = admin_client.post("/admin", data=_admin_form_data(detection_paused="true"))

    assert response.status_code == 200
    assert "DETECTION_PAUSED" not in os.environ
    from nss_tracker import detection_pause

    assert detection_pause.is_paused() is True

    follow_up = admin_client.get("/admin")
    assert '<option value="true" selected>' in _extract_select_block(follow_up.text, "detection_paused")


def test_admin_post_without_detection_paused_field_keeps_it_false(admin_client: TestClient, monkeypatch):
    """detection_pausedを送らない送信(既存テストの多くが該当)では、falseのまま扱う。"""
    monkeypatch.setattr("nss_tracker.detection_pause._paused", False)

    response = admin_client.post("/admin", data=_admin_form_data())

    assert response.status_code == 200
    from nss_tracker import detection_pause

    assert detection_pause.is_paused() is False


def test_admin_post_logs_info_message_on_detection_pause_change(admin_client: TestClient, monkeypatch, caplog):
    monkeypatch.setattr("nss_tracker.detection_pause._paused", False)

    with caplog.at_level("INFO", logger="nss_tracker.web"):
        admin_client.post("/admin", data=_admin_form_data(detection_paused="true"))

    assert any("検知一時停止を切り替えました" in message for message in caplog.messages)


def test_admin_post_marks_obs_scene_switching_confirmed(admin_client: TestClient):
    """Issue #379: フォーム送信が成功すると、OBS_SCENE_SWITCHING_ENABLEDを
    今回の起動で明示的に選び直したことになる(startup_gate.can_confirm_startの条件の1つ)。
    """
    assert startup_gate.is_obs_scene_switching_confirmed() is False

    admin_client.post("/admin", data=_admin_form_data())

    assert startup_gate.is_obs_scene_switching_confirmed() is True


def test_admin_css_link_has_cache_busting_version(tmp_path: Path):
    """Issue #410: CSSを修正しても、ブラウザがキャッシュした古い内容を使い続けて
    反映されない問題を避けるため、更新時刻をクエリに付ける。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    match = re.search(r'href="/static/admin\.css\?v=(\d+)"', response.text)
    assert match is not None, response.text
    assert int(match.group(1)) > 0


def test_admin_get_submit_button_is_always_enabled(tmp_path: Path, monkeypatch):
    """Issue #410: 未選択の項目があってもボタン自体は押せる(disabledにしない)。"""
    monkeypatch.setattr("nss_tracker.config._current_room_type", None)
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    assert "disabled>確認完了・接続開始" not in response.text
    assert "<button type=\"submit\">確認完了・接続開始</button>" in response.text


def test_admin_post_confirms_startup_when_both_selected(admin_client: TestClient):
    """Issue #410: 1回の送信で設定の反映と起動確認の両方が完了する。"""
    response = admin_client.post("/admin", data=_admin_form_data())

    assert response.status_code == 200
    assert response.url.path == "/admin"
    assert response.url.params["status"] == "confirmed"
    assert startup_gate.is_confirmed() is True


def test_admin_post_without_both_selections_shows_field_errors(admin_client: TestClient):
    """Issue #410: 未選択の項目はそれぞれの直下にエラーを表示し、起動確認は保留する。"""
    response = admin_client.post(
        "/admin", data=_admin_form_data(room_type="", obs_scene_switching_enabled="")
    )

    assert response.status_code == 200
    assert startup_gate.is_confirmed() is False
    assert response.url.params["error_room_type"]
    assert response.url.params["error_obs_scene_switching"]
    assert "野良/専用部屋を選択してください。" in response.text
    assert "OBSシーン自動切替を選択してください。" in response.text
    # 赤枠(admin.cssの.admin-field.admin-field-error-target)を当てるためのクラスが付く
    assert response.text.count('class="admin-field admin-field-error-target"') == 2


def test_admin_post_with_only_room_type_keeps_it_and_reports_other_field(admin_client: TestClient):
    """Issue #410: 片方だけ選んで送信した場合、選んだ方は反映して残す
    (もう一度選び直さずに済むようにするため)。
    """
    response = admin_client.post(
        "/admin", data=_admin_form_data(room_type="private", obs_scene_switching_enabled="")
    )

    assert startup_gate.is_confirmed() is False
    assert startup_gate.is_obs_scene_switching_confirmed() is False
    assert "error_room_type" not in response.url.params
    assert response.url.params["error_obs_scene_switching"]
    assert '<option value="private" selected>' in response.text


def test_admin_post_with_unselected_obs_keeps_current_env_value(admin_client: TestClient):
    """Issue #410: OBSシーン自動切替が未選択でも、他4項目の更新自体は行う
    (未選択の項目だけ現在値のまま据え置く)。
    """
    admin_client.post("/admin", data=_admin_form_data(obs_scene_switching_enabled=""))

    assert os.environ["OBS_SCENE_SWITCHING_ENABLED"] == "true"
    assert os.environ["ALLOWED_PLAYERS"] == "NewName"


def test_admin_post_after_confirmed_updates_without_reconfirming(admin_client: TestClient):
    """確認完了後は通常の設定変更フォームとして使える(status=updatedに戻る)。"""
    admin_client.post("/admin", data=_admin_form_data())
    assert startup_gate.is_confirmed() is True

    response = admin_client.post("/admin", data=_admin_form_data(allowed_players="Another"))

    assert response.url.params["status"] == "updated"
    assert os.environ["ALLOWED_PLAYERS"] == "Another"


def test_admin_get_shows_update_label_after_confirmed(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")
    startup_gate.mark_obs_scene_switching_confirmed()
    startup_gate.confirm_start()
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    assert "確認完了済みです" in response.text
    assert "確認完了・接続開始" not in response.text
    assert "<button type=\"submit\">更新</button>" in response.text


def test_admin_get_shows_overlay_widget_links(tmp_path: Path):
    """Issue #257: 各overlayウィジェットへのリンク一覧をリンク先付きで表示する。

    Issue #259: 通常のブラウザで開いても白文字が読めるよう、リンク先には
    ?debug_bg=1を付ける(OBS側に登録するURL自体にはこのパラメータを付けない)。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    for path, label in _OVERLAY_WIDGET_LABELS.items():
        assert f'<a href="{path}?debug_bg=1" target="_blank" rel="noopener">{label}</a>' in response.text


def test_admin_get_shows_rank_entry_link(tmp_path: Path):
    """Issue #314: /rank-entryへのリンクを表示する。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    assert '<a href="/rank-entry" target="_blank" rel="noopener">' in response.text


def _extract_admin_details_block(html: str) -> str:
    """Issue #444: 「その他の設定」の折りたたみ(<details>)の中身だけを抜き出す。"""
    match = re.search(r'<details class="admin-details".*?</details>', html, re.DOTALL)
    assert match is not None, "details.admin-details が見つかりません"
    return match.group(0)


def test_admin_get_renders_two_column_layout(tmp_path: Path):
    """Issue #444: ウィジェット一覧と配信設定を2カラムに分ける。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    assert '<div class="admin-layout">' in response.text
    assert '<div class="admin-col-widgets">' in response.text
    assert '<div class="admin-col-settings">' in response.text
    # h1は2カラムの外(全幅)に置く
    assert response.text.index("<h1>配信ダッシュボード</h1>") < response.text.index('<div class="admin-layout">')


def test_admin_get_collapses_only_rarely_changed_fields(tmp_path: Path, monkeypatch):
    """Issue #444: めったに触らない4項目だけを既定で閉じた折りたたみに入れる。

    起動時に決める2項目(野良/専用部屋・OBSシーン自動切替)と、配信中に切り替える
    1項目(検知一時停止)は常時表示のまま。
    """
    monkeypatch.setattr("nss_tracker.detection_pause._paused", False)
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    details = _extract_admin_details_block(response.text)
    assert "<summary>その他の設定(5項目)</summary>" in details
    for collapsed in (
        "allowed_players",
        "goal_record_mode",
        "rank_graph_match_limit",
        "rank_delta_distribution_scope",
        "log_level",
    ):
        assert f'name="{collapsed}"' in details
    for always_visible in ("room_type", "obs_scene_switching_enabled", "detection_paused"):
        assert f'name="{always_visible}"' not in details
    # 既定では閉じた状態(openを付けない)
    assert "<details class=\"admin-details\" id=\"admin-optional-settings\">" in response.text


def test_admin_get_groups_startup_and_live_fields(tmp_path: Path):
    """Issue #444: 起動時に決める項目と配信中に切り替える項目を区切り線で分ける。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert '<p class="admin-group-label">起動時に決める</p>' in response.text
    assert '<p class="admin-group-label">配信中に切り替える</p>' in response.text
    assert '<hr class="admin-group-divider">' in response.text
    # 順序: 起動時に決める -> 区切り線 -> 配信中に切り替える -> 検知一時停止
    startup_index = response.text.index("起動時に決める")
    divider_index = response.text.index('<hr class="admin-group-divider">')
    live_index = response.text.index("配信中に切り替える")
    pause_index = response.text.index('name="detection_paused"')
    assert startup_index < divider_index < live_index < pause_index


def test_admin_get_places_submit_button_after_collapsed_settings(tmp_path: Path):
    """Issue #444: 送信ボタンは折りたたみの下(フォーム最下部)に置く。

    折りたたみの上に置くと、開いて編集したときにボタンより下に入力欄が並び、
    押すために上へ戻ることになるため。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.text.index("</details>") < response.text.index('<button type="submit">')


def test_admin_get_persists_collapsed_state_across_reloads(tmp_path: Path):
    """Issue #444: 折りたたみの開閉状態をlocalStorageで覚える。

    折りたたみ内の項目を直して送信するとPRGリダイレクトでページが再読み込みされる
    ため、覚えないと毎回閉じてしまう。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert "nss-admin-optional-settings-open" in response.text
    assert "localStorage" in response.text


def test_admin_get_shows_dashboard_heading_before_settings_heading(tmp_path: Path):
    """Issue #314: 見出し構成を「配信ダッシュボード」→「ページ一覧」→
    設定の順に再構成したことを確認する(Issue #410でフォーム統合に伴い
    見出しが「配信中の設定」から「配信設定」に、Issue #505で「配信ウィジェット一覧」が
    「ページ一覧」になった)。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert response.status_code == 200
    assert "<h1>配信ダッシュボード</h1>" in response.text
    dashboard_index = response.text.index("配信ダッシュボード")
    widget_list_index = response.text.index("<h2>ページ一覧</h2>")
    settings_index = response.text.index("配信設定")
    assert dashboard_index < widget_list_index < settings_index


def test_admin_link_groups_are_ordered_and_widgets_collapsed(tmp_path: Path):
    """Issue #505: 入力・修正→記録を見る→配信ウィジェット(既定で閉じる)の順に並べる。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    text = client.get("/admin").text

    order = [
        text.index("記録の入力・修正"),
        text.index('href="/rank-entry"'),
        text.index('href="/health-check"'),
        text.index('href="/match-entry"'),
        text.index("記録を見る"),
        text.index('href="/private-rooms"'),
        text.index('<details class="admin-link-group" id="admin-widget-links">'),
        text.index("/overlay/"),
        text.index("<h2>システム</h2>"),
    ]
    assert order == sorted(order)
    # 既定で閉じる(open属性を付けない)。開閉状態はlocalStorageで記憶する
    assert '<details class="admin-link-group" id="admin-widget-links" open' not in text
    # Issue #522: 大会固有のウィジェットの分も数える
    widget_count = len(_OVERLAY_WIDGET_LABELS) + sum(len(m.OVERLAY_LABELS) for m in tournament_registry.MODULES)
    assert f"配信ウィジェット({widget_count})" in text
    assert "nss-admin-widget-links-open" in text


def test_admin_page_link_groups_rejects_unregistered_path(tmp_path: Path, monkeypatch):
    """Issue #505: リンク先のルートが無ければ起動時に気づけるようにする。"""
    monkeypatch.setattr(
        "nss_tracker.web.server._ADMIN_PAGE_LINK_GROUPS",
        (("記録を見る", (("/no-such-page", "存在しないページ"),)),),
    )

    with pytest.raises(RuntimeError, match="/no-such-page"):
        create_app(tmp_path / "test.db")


def test_overlay_widget_links_matches_registered_overlay_routes(tmp_path: Path):
    """全/overlay/xxxルートが漏れなくリンク集に含まれることを確認する。"""
    app = create_app(tmp_path / "test.db")
    registered_paths = {
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith("/overlay/")
    }

    links = _overlay_widget_links(app)

    assert {link["path"] for link in links} == registered_paths
    assert registered_paths  # そもそもoverlayルートが1つも無い状態で通ってしまわないように


def test_overlay_widget_links_raises_when_label_is_missing_for_a_route():
    """新しいoverlayルートを追加したのに_OVERLAY_WIDGET_LABELSへの追記を忘れた場合、
    リンク集を組み立てる時点でRuntimeErrorになり、放置されないようにする。
    """
    app = FastAPI()

    @app.get("/overlay/not-yet-labeled")
    def _unlabeled_overlay():
        return {}

    with pytest.raises(RuntimeError, match="/overlay/not-yet-labeled"):
        _overlay_widget_links(app)


def test_admin_post_updates_settings_and_persists_to_env_file(tmp_path: Path, monkeypatch):
    env_path = tmp_path / ".env"
    _write_admin_env_file(env_path)
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    monkeypatch.setenv("ALLOWED_PLAYERS", "OldName")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.post(
        "/admin",
        data={
            "room_type": "random",
            "allowed_players": "NewName",
            "goal_record_mode": "allowlist",
            "rank_graph_match_limit": "10",
            "rank_delta_distribution_scope": "session",
            "obs_scene_switching_enabled": "false",
        },
    )

    assert response.status_code == 200
    assert response.url.path == "/admin"
    # Issue #410: 未確認状態からの送信は、設定の反映と起動確認の両方が完了する
    assert response.url.params["status"] == "confirmed"
    assert os.environ["ALLOWED_PLAYERS"] == "NewName"
    assert os.environ["RANK_GRAPH_MATCH_LIMIT"] == "10"
    assert os.environ["OBS_SCENE_SWITCHING_ENABLED"] == "false"


def test_admin_post_with_invalid_value_shows_error_and_does_not_update(tmp_path: Path, monkeypatch):
    env_path = tmp_path / ".env"
    _write_admin_env_file(env_path)
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    monkeypatch.setenv("ALLOWED_PLAYERS", "OldName")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.post(
        "/admin",
        data={
            "allowed_players": "NewName",
            "goal_record_mode": "not-a-real-mode",
            "rank_graph_match_limit": "10",
            "rank_delta_distribution_scope": "session",
            "obs_scene_switching_enabled": "true",
        },
    )

    assert response.status_code == 200
    assert response.url.params["error"]
    assert "GOAL_RECORD_MODE" in response.url.params["error"]
    assert os.environ["ALLOWED_PLAYERS"] == "OldName"


def test_admin_post_with_invalid_obs_scene_switching_enabled_shows_error_and_does_not_update(
    tmp_path: Path, monkeypatch
):
    env_path = tmp_path / ".env"
    _write_admin_env_file(env_path)
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    monkeypatch.setenv("ALLOWED_PLAYERS", "OldName")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.post(
        "/admin",
        data={
            "allowed_players": "NewName",
            "goal_record_mode": "allowlist",
            "rank_graph_match_limit": "10",
            "rank_delta_distribution_scope": "session",
            "obs_scene_switching_enabled": "yes",
        },
    )

    assert response.status_code == 200
    assert response.url.params["error"]
    assert "OBS_SCENE_SWITCHING_ENABLED" in response.url.params["error"]
    assert os.environ["OBS_SCENE_SWITCHING_ENABLED"] == "true"


def test_admin_post_logs_info_message_on_success(tmp_path: Path, monkeypatch, caplog):
    """Issue #129: 更新内容はINFOレベルで記録する(DEBUGモードでも表示されるため)。"""
    env_path = tmp_path / ".env"
    _write_admin_env_file(env_path)
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    monkeypatch.setenv("ALLOWED_PLAYERS", "OldName")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    client = TestClient(create_app(tmp_path / "test.db"))

    with caplog.at_level("INFO", logger="nss_tracker.web"):
        client.post(
            "/admin",
            data={
                "allowed_players": "NewName",
                "goal_record_mode": "allowlist",
                "rank_graph_match_limit": "10",
                "rank_delta_distribution_scope": "session",
                "obs_scene_switching_enabled": "true",
            },
        )

    messages = [record.message for record in caplog.records if record.name == "nss_tracker.web"]
    assert any("NewName" in message and "OldName" in message for message in messages)


def test_admin_post_logs_warning_message_on_invalid_value(tmp_path: Path, monkeypatch, caplog):
    """Issue #129: 拒否された更新もWARNINGレベルで記録する。"""
    env_path = tmp_path / ".env"
    _write_admin_env_file(env_path)
    monkeypatch.setattr("nss_tracker.config.find_dotenv", lambda: str(env_path))
    monkeypatch.setenv("ALLOWED_PLAYERS", "OldName")
    monkeypatch.setenv("GOAL_RECORD_MODE", "all")
    monkeypatch.setenv("RANK_GRAPH_MATCH_LIMIT", "all")
    monkeypatch.setenv("RANK_DELTA_DISTRIBUTION_SCOPE", "all")
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    client = TestClient(create_app(tmp_path / "test.db"))

    with caplog.at_level("WARNING", logger="nss_tracker.web"):
        client.post(
            "/admin",
            data={
                "allowed_players": "NewName",
                "goal_record_mode": "not-a-real-mode",
                "rank_graph_match_limit": "10",
                "rank_delta_distribution_scope": "session",
                "obs_scene_switching_enabled": "true",
            },
        )

    messages = [record.message for record in caplog.records if record.name == "nss_tracker.web"]
    assert any("GOAL_RECORD_MODE" in message for message in messages)


def test_rank_entry_get_shows_no_pending_message_when_nothing_pending(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry")

    assert response.status_code == 200
    assert "未確定の試合はありません" in response.text


def test_rank_entry_get_shows_admin_link(tmp_path: Path):
    """Issue #314: /adminへのリンクを表示する。"""
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry")

    assert response.status_code == 200
    assert '<a href="/admin" target="_blank" rel="noopener">' in response.text


def test_rank_entry_get_shows_oldest_pending_match(tmp_path: Path, monkeypatch):
    """クリップが1件も無い場合、Issue #306/#308までと同じくfetch_oldest_pending_manual_rank_match()
    の結果1件(has_clip=False)が埋め込みJSONに含まれることを確認する。

    DEFAULT_CLIPS_DIRを空のtmp_pathに差し替えて隔離する(実際にmain.pyで生成された
    本物のクリップ(clips/rank_entry_clips/配下)を誤って拾わないようにするため)。
    """
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    db.save_match_result(
        conn,
        MatchResult(result="lose", rank_before=38.62, rank_after=38.40, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry")

    assert response.status_code == 200
    clips = _extract_rank_entry_clips(response.text)
    assert len(clips) == 1
    assert clips[0]["result_text"] == "負け"
    assert clips[0]["rank_before"] == 38.62
    assert clips[0]["rank_after_ocr"] == 38.4
    assert clips[0]["has_clip"] is False
    assert clips[0]["recency_label"] == "最新"


def test_rank_entry_get_includes_rank_after_estimate(tmp_path: Path, monkeypatch):
    """Issue #486: 過去の試合から求めた推定値が、rank_after_ocrと並んで埋め込まれる。"""
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    first = db.save_match_result(
        conn,
        MatchResult(result="lose", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    db.save_manual_rank_after(conn, first, 38.40)
    db.save_match_result(
        conn,
        MatchResult(result="lose", rank_before=38.40, rank_after=38.50, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry")

    clips = _extract_rank_entry_clips(response.text)
    assert clips[0]["rank_after_ocr"] == 38.5
    assert clips[0]["rank_after_estimate"] == pytest.approx(38.18)


def test_rank_entry_post_saves_player_shortage_with_rank_after(tmp_path: Path):
    """Issue #462: ランク入力と同じ送信で人数差フラグも保存される。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    client.post(
        "/rank-entry",
        data={"match_id": str(match_id), "rank_after": "39.10", "player_shortage": "on"},
        follow_redirects=False,
    )

    conn = db.connect(db_path)
    row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    conn.close()
    assert row["player_shortage"] == 1
    assert row["rank_after"] == 39.10


def test_rank_entry_post_keeps_player_shortage_when_rank_value_is_invalid(tmp_path: Path):
    """Issue #462: ランク値を打ち間違えてエラーに差し戻されても、チェックは残る。

    チェックまで失われると、エラーのたびに入れ直しになるため。
    """
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.post(
        "/rank-entry",
        data={"match_id": str(match_id), "rank_after": "あ", "player_shortage": "on"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    conn = db.connect(db_path)
    row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    conn.close()
    assert row["player_shortage"] == 1
    assert row["rank_after"] is None


def test_rank_entry_post_saves_rank_after_and_league_changed(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.post("/rank-entry", data={"match_id": str(match_id), "rank_after": "39.10"}, follow_redirects=False)

    assert response.status_code == 303
    # Issue #449: 記録後は最新の試合ではなく、今記録したその試合をもう一度表示する
    assert response.headers["location"] == f"/rank-entry?match_id={match_id}&status=saved"
    conn = db.connect(db_path)
    row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    conn.close()
    assert row["rank_after"] == 39.10
    assert row["league_changed"] == "up"


def test_rank_entry_post_with_non_numeric_value_shows_error(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.post(
        "/rank-entry", data={"match_id": str(match_id), "rank_after": "not-a-number"}, follow_redirects=False
    )

    assert response.status_code == 303
    # Issue #449: エラー時も入力し直す試合が変わらないよう、match_idを保持する
    assert response.headers["location"].startswith(f"/rank-entry?match_id={match_id}&error=")
    conn = db.connect(db_path)
    row = conn.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
    conn.close()
    assert row["rank_after"] is None


def test_rank_entry_post_with_unranked_match_shows_error(tmp_path: Path):
    """ランクを賭けていない試合(rank_beforeがNULL)のmatch_idを指定した場合、
    save_manual_rank_after()のValueErrorがエラー文言として表示されることを確認する。
    """
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.post("/rank-entry", data={"match_id": str(match_id), "rank_after": "39.10"}, follow_redirects=False)

    assert response.status_code == 303
    # Issue #449: エラー時も入力し直す試合が変わらないよう、match_idを保持する
    assert response.headers["location"].startswith(f"/rank-entry?match_id={match_id}&error=")


def test_rank_entry_get_shows_pending_count_when_multiple_pending(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    for _ in range(3):
        db.save_match_result(
            conn,
            MatchResult(result="win", rank_before=38.62, rank_after=38.50, league_changed=None, detected_at=now_jst()),
        )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry")

    assert "未確定の試合: 3件" in response.text


def test_rank_entry_get_does_not_show_pending_count_when_nothing_pending(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    db.save_manual_rank_after(conn, match_id, 38.90)
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry")

    assert "未確定の試合:" not in response.text


def test_rank_entry_get_shows_blocked_message_when_rank_before_chain_unresolved(tmp_path: Path, monkeypatch):
    """Issue #308: rank_beforeのチェーンがまだ解決できていない試合が返ってきた
    場合、入力フォームの代わりに案内文言を表示することを確認する。

    通常の運用では「最古の未確定試合」のrank_beforeは常に解決済みのはずだが
    (それより古い未確定試合が無いという前提が成り立つ)、念のための防御的
    表示なので、直接DBを操作してこの状態を人為的に再現する。
    """
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.execute("UPDATE matches SET rank_before = NULL WHERE id = ?", (match_id,))
    conn.commit()
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry")

    assert response.status_code == 200
    clips = _extract_rank_entry_clips(response.text)
    assert len(clips) == 1
    assert clips[0]["rank_before"] is None
    assert clips[0]["rank_after"] is None


def test_rank_entry_clips_api_returns_empty_list_when_no_clips(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-entry-clips")

    assert response.status_code == 200
    assert response.json() == {"clips": [], "pending_count": 0}


def test_rank_entry_clips_api_returns_clips_newest_first_with_recency_labels(tmp_path: Path, monkeypatch):
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    older_id = db.save_match_result(
        conn,
        MatchResult(
            result="win",
            rank_before=38.62,
            rank_after=38.50,
            league_changed=None,
            detected_at=datetime(2026, 8, 9, 20, 0, tzinfo=timezone.utc),
        ),
    )
    newer_id = db.save_match_result(
        conn,
        MatchResult(
            result="lose",
            rank_before=38.62,
            rank_after=38.10,
            league_changed=None,
            detected_at=datetime(2026, 8, 9, 21, 0, tzinfo=timezone.utc),
        ),
    )
    conn.close()
    (clips_dir / f"{older_id}.mp4").write_bytes(b"dummy")
    (clips_dir / f"{newer_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-entry-clips")

    assert response.status_code == 200
    body = response.json()
    assert body["pending_count"] == 2
    clips = body["clips"]
    assert [clip["match_id"] for clip in clips] == [newer_id, older_id]
    assert [clip["recency_label"] for clip in clips] == ["最新", "1つ前"]
    assert clips[0]["result_text"] == "負け"
    assert clips[1]["result_text"] == "勝ち"
    assert all(clip["has_clip"] for clip in clips)


def test_rank_entry_clips_api_labels_third_clip_as_two_before(tmp_path: Path, monkeypatch):
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    ids = []
    for i in range(3):
        match_id = db.save_match_result(
            conn,
            MatchResult(
                result="win",
                rank_before=38.62,
                rank_after=38.50,
                league_changed=None,
                detected_at=datetime(2026, 8, 9, 20 + i, 0, tzinfo=timezone.utc),
            ),
        )
        ids.append(match_id)
        (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-entry-clips")

    clips = response.json()["clips"]
    assert [clip["match_id"] for clip in clips] == list(reversed(ids))
    assert [clip["recency_label"] for clip in clips] == ["最新", "1つ前", "2つ前"]


def test_rank_entry_clips_api_marks_confirmed_matches(tmp_path: Path, monkeypatch):
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    db.save_manual_rank_after(conn, match_id, 39.00)
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-entry-clips")

    clips = response.json()["clips"]
    assert clips[0]["rank_after"] == 39.00


def test_rank_entry_clips_api_skips_clip_without_matching_db_row(tmp_path: Path, monkeypatch):
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    (clips_dir / "999.mp4").write_bytes(b"dummy")  # DBに対応する試合が無いidを持つファイル
    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-entry-clips")

    assert response.json() == {"clips": [], "pending_count": 0}


def test_rank_entry_clip_file_serves_existing_file(tmp_path: Path, monkeypatch):
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    (clips_dir / "5.mp4").write_bytes(b"dummy video bytes")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry/clips/5.mp4")

    assert response.status_code == 200
    assert response.content == b"dummy video bytes"
    assert response.headers["content-type"] == "video/mp4"


def test_rank_entry_clip_file_404_when_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry/clips/5.mp4")

    assert response.status_code == 404


def test_rank_entry_clips_api_marks_has_gauge_clip_when_present(tmp_path: Path, monkeypatch):
    """Issue #312: 画面全体クリップとゲージクローズアップ動画は別ファイル・別ディレクトリ
    のため、has_gauge_clipは対応するゲージ動画が実際に存在する場合のみtrueになる。
    """
    clips_dir = tmp_path / "clips"
    gauge_clips_dir = tmp_path / "gauge_clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    monkeypatch.setattr(server_module, "GAUGE_CLIPS_DIR", gauge_clips_dir)
    clips_dir.mkdir()
    gauge_clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    with_gauge_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=38.50, league_changed=None, detected_at=now_jst()),
    )
    without_gauge_id = db.save_match_result(
        conn,
        MatchResult(result="lose", rank_before=38.62, rank_after=38.10, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    (clips_dir / f"{with_gauge_id}.mp4").write_bytes(b"dummy")
    (clips_dir / f"{without_gauge_id}.mp4").write_bytes(b"dummy")
    (gauge_clips_dir / f"{with_gauge_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    response = client.get("/api/rank-entry-clips")

    clips_by_id = {clip["match_id"]: clip for clip in response.json()["clips"]}
    assert clips_by_id[with_gauge_id]["has_gauge_clip"] is True
    assert clips_by_id[without_gauge_id]["has_gauge_clip"] is False


def test_rank_entry_gauge_clip_file_serves_existing_file(tmp_path: Path, monkeypatch):
    gauge_clips_dir = tmp_path / "gauge_clips"
    monkeypatch.setattr(server_module, "GAUGE_CLIPS_DIR", gauge_clips_dir)
    gauge_clips_dir.mkdir()
    (gauge_clips_dir / "5.mp4").write_bytes(b"dummy gauge video bytes")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry/gauge-clips/5.mp4")

    assert response.status_code == 200
    assert response.content == b"dummy gauge video bytes"
    assert response.headers["content-type"] == "video/mp4"


def test_rank_entry_gauge_clip_file_404_when_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server_module, "GAUGE_CLIPS_DIR", tmp_path / "gauge_clips")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    response = client.get("/rank-entry/gauge-clips/5.mp4")

    assert response.status_code == 404


def test_start_web_server_thread_serves_requests_and_stops_cleanly(tmp_path: Path):
    """Issue #80のPoC: 別スレッドで起動したuvicornが実際にHTTPリクエストに
    応答し、stop()でスレッドごと正常終了できることを確認する
    (検知ループと同一プロセス内で共存できるかの技術検証)。
    """
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()

    handle = start_web_server_thread(create_app(db_path), host="127.0.0.1", port=8766)
    try:
        response = httpx.get("http://127.0.0.1:8766/api/health", timeout=2.0)
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    finally:
        handle.stop()

    assert not handle.thread.is_alive()


# --- Issue #407: /rank-entry の入力値検証の警告 ---


def _warning_match(result: str, rank_before: float, label_detected=None) -> MatchResult:
    """Issue #306: rank_afterはsave_match_result()では書かれない(手動入力専用)ため、
    ここではrank_before(=rank_before_ocr)までを持つMatchResultを作る。
    確定値は_save_confirmed_match()がsave_manual_rank_after()で入れる。
    """
    return MatchResult(
        result=result,
        rank_before=rank_before,
        rank_after=None,
        league_changed=None,
        detected_at=datetime(2026, 9, 6, 22, 0, tzinfo=timezone.utc),
        league_change_label_detected=label_detected,
    )


def _save_confirmed_match(conn, match: MatchResult, rank_after: float) -> int:
    match_id = db.save_match_result(conn, match)
    db.save_manual_rank_after(conn, match_id, rank_after)
    return match_id


def _setup_warning_client(
    tmp_path: Path, monkeypatch, match: MatchResult, rank_after: Optional[float]
) -> tuple[TestClient, int]:
    """1試合だけ保存し、そのクリップを置いた/rank-entry用のクライアントを返す。"""
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    if rank_after is None:
        match_id = db.save_match_result(conn, match)
    else:
        match_id = _save_confirmed_match(conn, match, rank_after)
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    return TestClient(create_app(db_path)), match_id


def test_rank_entry_clips_api_reports_warning_for_win_with_decrease(tmp_path: Path, monkeypatch):
    client, _ = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.90), 42.75)

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    codes = [w["rule_code"] for w in clips[0]["warnings"]]
    assert codes == ["A"]
    assert clips[0]["warnings"][0]["acknowledged"] is False


def test_rank_entry_clips_api_reports_no_warning_for_normal_match(tmp_path: Path, monkeypatch):
    client, _ = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.20), 42.40)

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert clips[0]["warnings"] == []


def test_rank_entry_clips_api_reports_no_warning_for_pending_match(tmp_path: Path, monkeypatch):
    """rank_afterが未確定の試合は判定できないため、警告を出さない。"""
    client, _ = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.20), None)

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert clips[0]["warnings"] == []


def test_rank_entry_clips_api_uses_next_match_vs_screen_tier(tmp_path: Path, monkeypatch):
    """ルールI: 次の試合のVS画面で読んだ自分の帯と食い違えば警告する。"""
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    first = _save_confirmed_match(conn, _warning_match("lose", 42.40, label_detected="down"), 41.28)
    second = _save_confirmed_match(conn, _warning_match("win", 41.28), 41.50)
    db.save_vs_slot_ranks(
        conn,
        match_id=second,
        mine_ranks=[SlotRank(tier="∞", value=42)],
        opponent_ranks=[],
    )
    conn.close()
    (clips_dir / f"{first}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    target = next(clip for clip in clips if clip["match_id"] == first)
    assert "I" in [w["rule_code"] for w in target["warnings"]]


def test_rank_entry_clips_api_reports_rule_j_for_evenly_matched_zero_delta(tmp_path: Path, monkeypatch):
    """ルールJ: 合計ランク差が小さいのにΔ=0(実データのid=11と同じ形)。"""
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("lose", 42.20), 42.20)
    db.save_vs_slot_ranks(
        conn,
        match_id=match_id,
        mine_ranks=[
            SlotRank(tier="∞", value=42),
            SlotRank(tier="S", value=2),
            SlotRank(tier="A", value=24),
            SlotRank(tier="∞", value=26),
        ],
        opponent_ranks=[
            SlotRank(tier="A", value=27),
            SlotRank(tier="A", value=28),
            SlotRank(tier="∞", value=29),
            SlotRank(tier="∞", value=40),
        ],
    )
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert [w["rule_code"] for w in clips[0]["warnings"]] == ["J"]


def test_rank_entry_clips_api_does_not_report_rule_j_when_player_shortage_is_flagged(
    tmp_path: Path, monkeypatch
):
    """Issue #462: 人数差ありのフラグを立てた試合はルールJが出なくなる。

    ルールJのテストと同じ合計ランク(差が閾値の内側)・同じΔ=0のまま、
    フラグだけを立てた形。あわせてclipsに`player_shortage`が載ることも確認する
    (テンプレート側がチェックボックスの初期状態に使う)。
    """
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("lose", 42.20), 42.20)
    db.save_vs_slot_ranks(
        conn,
        match_id=match_id,
        mine_ranks=[
            SlotRank(tier="∞", value=42),
            SlotRank(tier="S", value=2),
            SlotRank(tier="A", value=24),
            SlotRank(tier="∞", value=26),
        ],
        opponent_ranks=[
            SlotRank(tier="A", value=27),
            SlotRank(tier="A", value=28),
            SlotRank(tier="∞", value=29),
            SlotRank(tier="∞", value=40),
        ],
    )
    db.update_match_fields(conn, match_id, player_shortage=True)
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert clips[0]["warnings"] == []
    assert clips[0]["player_shortage"] is True


def test_rank_entry_clips_api_does_not_report_rule_j_for_draw(tmp_path: Path, monkeypatch):
    """Issue #455: 引き分けはΔ=0が常に正常なため、ルールJの対象にしない。

    上のルールJのテストと同じ合計ランク(差が閾値の内側)のまま結果だけをdrawに
    した形で、実データのid=134(正常な引き分けに毎回警告が出ていた)に相当する。
    """
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("draw", 42.20), 42.20)
    db.save_vs_slot_ranks(
        conn,
        match_id=match_id,
        mine_ranks=[
            SlotRank(tier="∞", value=42),
            SlotRank(tier="S", value=2),
            SlotRank(tier="A", value=24),
            SlotRank(tier="∞", value=26),
        ],
        opponent_ranks=[
            SlotRank(tier="A", value=27),
            SlotRank(tier="A", value=28),
            SlotRank(tier="∞", value=29),
            SlotRank(tier="∞", value=40),
        ],
    )
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert clips[0]["warnings"] == []


def test_rank_entry_css_fits_draw_label_in_result_column(tmp_path: Path):
    """Issue #455: 結果列が32pxだと「引き分け」(4文字)が折り返して行が2行になる。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    css = client.get("/static/rank_entry.css").text

    assert "grid-template-columns: 16px 104px 52px 1fr auto;" in css


def test_rank_entry_warning_acknowledge_hides_and_restores(tmp_path: Path, monkeypatch):
    client, match_id = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.90), 42.75)

    response = client.post(
        "/rank-entry/warnings", data={"match_id": match_id, "rule_code": "A", "action": "acknowledge"}
    )
    assert response.status_code == 200
    clips = client.get("/api/rank-entry-clips").json()["clips"]
    assert clips[0]["warnings"][0]["acknowledged"] is True

    client.post(
        "/rank-entry/warnings", data={"match_id": match_id, "rule_code": "A", "action": "unacknowledge"}
    )
    clips = client.get("/api/rank-entry-clips").json()["clips"]
    assert clips[0]["warnings"][0]["acknowledged"] is False


def test_rank_entry_warning_acknowledge_rejects_unknown_rule_code(tmp_path: Path, monkeypatch):
    client, match_id = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.90), 42.75)

    response = client.post(
        "/rank-entry/warnings", data={"match_id": match_id, "rule_code": "ZZZ", "action": "acknowledge"}
    )

    assert response.status_code == 200
    assert response.url.params["error"]


def test_rank_entry_warning_acknowledge_is_cleared_when_rank_is_corrected(tmp_path: Path, monkeypatch):
    client, match_id = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.90), 42.75)
    client.post("/rank-entry/warnings", data={"match_id": match_id, "rule_code": "A", "action": "acknowledge"})

    client.post("/rank-entry", data={"match_id": match_id, "rank_after": "42.70"})

    clips = client.get("/api/rank-entry-clips").json()["clips"]
    warnings = clips[0]["warnings"]
    assert [w["rule_code"] for w in warnings] == ["A"]
    assert warnings[0]["acknowledged"] is False


# --- Issue #409: ?match_id=N での初期選択(#408からの導線) ---


def test_rank_entry_get_embeds_requested_match_id(tmp_path: Path, monkeypatch):
    client, match_id = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.20), 42.40)

    response = client.get(f"/rank-entry?match_id={match_id}")

    assert response.status_code == 200
    match = re.search(
        r'<script id="rank-entry-initial-match-id" type="application/json">(.*?)</script>', response.text
    )
    assert match is not None
    assert json.loads(match.group(1)) == match_id


def test_rank_entry_get_embeds_null_when_match_id_omitted(tmp_path: Path, monkeypatch):
    client, _ = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.20), 42.40)

    response = client.get("/rank-entry")

    match = re.search(
        r'<script id="rank-entry-initial-match-id" type="application/json">(.*?)</script>', response.text
    )
    assert match is not None
    assert json.loads(match.group(1)) is None


# --- Issue #449: 記録・確認後も同じ試合の表示を維持する ---


def _embedded_initial_match_id(html: str) -> Optional[int]:
    match = re.search(r'<script id="rank-entry-initial-match-id" type="application/json">(.*?)</script>', html)
    assert match is not None, "rank-entry-initial-match-idが見つかりません"
    return json.loads(match.group(1))


def test_rank_entry_post_redirect_reselects_same_match(tmp_path: Path, monkeypatch):
    """記録直後にリダイレクト先を辿ると、最新の試合ではなく今記録したその試合が
    選択された状態で開くことを確認する(以前はmatch_idを持たず最新へ飛んでいた)。
    """
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    (tmp_path / "clips").mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    older_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=38.62, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    db.save_manual_rank_after(conn, older_id, 39.10)
    newer_id = db.save_match_result(
        conn,
        MatchResult(result="lose", rank_before=39.10, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.post("/rank-entry", data={"match_id": str(newer_id), "rank_after": "38.80"})

    assert response.status_code == 200
    assert _embedded_initial_match_id(response.text) == newer_id


def test_rank_entry_warning_ack_redirect_preserves_match_id(tmp_path: Path, monkeypatch):
    """警告の「確認済みにする」ボタンでも、記録と同じ理由で同じ試合に留まる
    (ユーザーとの相談で#449に含めることを決定)。
    """
    client, match_id = _setup_warning_client(tmp_path, monkeypatch, _warning_match("win", 42.90), 42.75)

    response = client.post(
        "/rank-entry/warnings",
        data={"match_id": match_id, "rule_code": "A", "action": "acknowledge"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/rank-entry?match_id={match_id}"


def test_rank_entry_page_persists_scroll_position_across_reload(tmp_path: Path, monkeypatch):
    """記録後の画面更新(POSTの303リダイレクトによる通常のページ遷移)で
    スクロール位置が失われないよう、sessionStorageへ保存・復元することを確認する。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert 'sessionStorage.getItem(key)' in html
    assert 'sessionStorage.setItem(key, String(value))' in html
    assert 'window.addEventListener(\n    "scroll",' in html
    assert "window.scrollTo(0, savedWindowScroll);" in html


def test_rank_entry_selector_restores_scroll_position_after_rebuild(tmp_path: Path, monkeypatch):
    """renderSelector()はrefresh()から5秒おきに呼ばれるたびにinnerHTMLを
    作り直すため、そのままでは毎回スクロール位置が先頭へ戻ってしまう。
    rebuild後に保存済みの位置へ読み戻すことを確認する。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert (
        'selector.addEventListener(\n    "scroll",\n'
        "    function () { writeScrollValue(SCROLL_SELECTOR_KEY, selector.scrollTop); },"
    ) in html
    assert "selector.scrollTop = savedSelectorScroll;" in html


# --- Issue #408: 健全性チェック一覧(/health-check) ---


def _health_check_matches(client: TestClient) -> dict:
    """ページに埋め込まれたJSON(サーバー側の実際の出力)をmatch_id引きで返す。"""
    response = client.get("/health-check")
    assert response.status_code == 200
    payload = re.search(
        r'id="hc-matches-data" type="application/json">(.*?)</script>', response.text, re.S
    )
    assert payload is not None
    return {m["match_id"]: m for m in json.loads(payload.group(1))}


def _setup_health_check(tmp_path: Path, monkeypatch) -> tuple[TestClient, Path]:
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    return TestClient(create_app(tmp_path / "test.db")), tmp_path / "test.db"


def _unranked_match() -> MatchResult:
    return MatchResult(
        result="win",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=datetime(2026, 9, 6, 22, 0, tzinfo=timezone.utc),
    )


def test_health_check_lists_matches_newest_first(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    first = _save_confirmed_match(conn, _warning_match("win", 42.20), 42.40)
    second = _save_confirmed_match(conn, _warning_match("lose", 42.40), 42.18)
    conn.close()

    matches = _health_check_matches(client)

    assert list(matches) == [second, first]


def test_health_check_reports_warnings_and_delta(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.90), 42.75)
    conn.close()

    matches = _health_check_matches(client)

    assert matches[match_id]["delta"] == -0.15
    assert [w["rule_code"] for w in matches[match_id]["warnings"]] == ["A"]


def test_health_check_applies_rule_h(tmp_path: Path, monkeypatch):
    """Issue #408: 次の試合のバッジ読み取り値との乖離は、この一覧だけで判定する。"""
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    first = _save_confirmed_match(conn, _warning_match("win", 42.39), 42.90)
    # 次の試合のrank_before_ocr(=42.51)が、前の試合の確定値42.90と0.39離れている
    _save_confirmed_match(conn, _warning_match("win", 42.51), 42.75)
    conn.close()

    matches = _health_check_matches(client)

    assert "H" in [w["rule_code"] for w in matches[first]["warnings"]]


def test_rank_entry_does_not_apply_rule_h(tmp_path: Path, monkeypatch):
    """同じデータでも/rank-entry(#407)側ではルールHを出さない。

    次の試合が記録されて初めて判定できるため、入力直後の警告としては意味を成さない。
    """
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    first = _save_confirmed_match(conn, _warning_match("win", 42.39), 42.90)
    _save_confirmed_match(conn, _warning_match("win", 42.51), 42.75)
    conn.close()
    (clips_dir / f"{first}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    target = next(clip for clip in clips if clip["match_id"] == first)
    assert "H" not in [w["rule_code"] for w in target["warnings"]]


def test_health_check_marks_rows_with_and_without_clips(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    without_clip = _save_confirmed_match(conn, _warning_match("win", 42.20), 42.40)
    with_clip = _save_confirmed_match(conn, _warning_match("lose", 42.40), 42.18)
    conn.close()
    (tmp_path / "clips" / f"{with_clip}.mp4").write_bytes(b"dummy")

    matches = _health_check_matches(client)

    assert matches[with_clip]["has_clip"] is True
    assert matches[without_clip]["has_clip"] is False
    assert matches[without_clip]["editable"] is True


def test_health_check_applies_rule_k_for_mostly_unread_vs_slots(tmp_path: Path, monkeypatch):
    """Issue #441/#433: 自チーム4人・相手チーム3人が未読(計7人)の場合に警告する。

    ランクを賭けない試合(rank_before/rank_afterともNone)でも判定できる必要がある
    (#433自体がそうだったため)。
    """
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    db.save_vs_slot_ranks(
        conn,
        match_id,
        mine_ranks=[SlotRank(None, None)] * 4,
        opponent_ranks=[SlotRank(None, None), SlotRank("∞", 2), SlotRank(None, None), SlotRank(None, None)],
    )
    conn.close()

    matches = _health_check_matches(client)

    assert [w["rule_code"] for w in matches[match_id]["warnings"]] == ["K"]


def test_health_check_does_not_apply_rule_k_when_fully_unread(tmp_path: Path, monkeypatch):
    """8人とも未読(ランクバッジが一切表示されない試合)は正常系のため警告しない。"""
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    db.save_vs_slot_ranks(
        conn,
        match_id,
        mine_ranks=[SlotRank(None, None)] * 4,
        opponent_ranks=[SlotRank(None, None)] * 4,
    )
    conn.close()

    matches = _health_check_matches(client)

    assert matches[match_id]["warnings"] == []


def test_health_check_does_not_apply_rule_k_when_vs_screen_never_seen(tmp_path: Path, monkeypatch):
    """VS画面自体を見逃した試合(vs_slot_ranksが1行も無い)も正常系のため警告しない。"""
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    matches = _health_check_matches(client)

    assert matches[match_id]["warnings"] == []


def test_health_check_warning_ack_accepts_rule_k(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    db.save_vs_slot_ranks(
        conn,
        match_id,
        mine_ranks=[SlotRank(None, None)] * 4,
        opponent_ranks=[SlotRank(None, None), SlotRank("∞", 2), SlotRank(None, None), SlotRank(None, None)],
    )
    conn.close()

    response = client.post(
        "/health-check/warnings", data={"match_id": match_id, "rule_code": "K", "action": "acknowledge"}
    )

    assert response.status_code == 200
    matches = _health_check_matches(client)
    assert matches[match_id]["warnings"][0]["acknowledged"] is True


def test_health_check_context_includes_raw_result_and_room_type(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    matches = _health_check_matches(client)

    assert matches[match_id]["result"] == "win"
    assert matches[match_id]["room_type"] == "random"


def test_health_check_post_match_updates_result_and_room_type(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    response = client.post(
        "/health-check/match", data={"match_id": match_id, "result": "lose", "room_type": "private"}
    )

    assert response.status_code == 200
    assert response.url.params["status"] == "match-updated"
    matches = _health_check_matches(client)
    assert matches[match_id]["result"] == "lose"
    assert matches[match_id]["room_type"] == "private"


def test_health_check_post_match_sets_and_clears_player_shortage(tmp_path: Path, monkeypatch):
    """Issue #462: クリップが残っていない過去の試合も、一覧から人数差フラグを立てられる。

    checkboxは未チェックだと送信されないため、キーを送らない=False になることも
    あわせて確認する(立てたまま外せない、という事故を防ぐ)。
    """
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    client.post(
        "/health-check/match",
        data={"match_id": match_id, "result": "win", "room_type": "random", "player_shortage": "on"},
    )
    assert _health_check_matches(client)[match_id]["player_shortage"] is True

    client.post(
        "/health-check/match",
        data={"match_id": match_id, "result": "win", "room_type": "random"},
    )
    assert _health_check_matches(client)[match_id]["player_shortage"] is False


def test_health_check_post_match_rejects_invalid_result(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    response = client.post(
        "/health-check/match", data={"match_id": match_id, "result": "not-a-result", "room_type": "random"}
    )

    assert response.status_code == 200
    assert response.url.params["error"]
    matches = _health_check_matches(client)
    assert matches[match_id]["result"] == "win"


def test_health_check_post_match_rejects_missing_match(tmp_path: Path, monkeypatch):
    client, _ = _setup_health_check(tmp_path, monkeypatch)

    response = client.post("/health-check/match", data={"match_id": 999, "result": "win", "room_type": "random"})

    assert response.status_code == 200
    assert response.url.params["error"]


def test_health_check_post_match_delete_removes_match_and_cascades(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    db.save_vs_slot_ranks(
        conn,
        match_id,
        mine_ranks=[SlotRank(None, None)] * 4,
        opponent_ranks=[SlotRank(None, None)] * 4,
    )
    conn.close()

    response = client.post("/health-check/match/delete", data={"match_id": match_id})

    assert response.status_code == 200
    assert response.url.params["status"] == "match-deleted"
    matches = _health_check_matches(client)
    assert match_id not in matches
    conn = db.connect(db_path)
    assert db.fetch_vs_slot_ranks(conn, match_id) == []
    conn.close()


def test_health_check_post_match_delete_removes_clip_files(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    gauge_clips_dir = tmp_path / "gauge_clips"
    monkeypatch.setattr(server_module, "GAUGE_CLIPS_DIR", gauge_clips_dir)
    gauge_clips_dir.mkdir()
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()
    clip_path = tmp_path / "clips" / f"{match_id}.mp4"
    clip_path.write_bytes(b"dummy")
    gauge_clip_path = gauge_clips_dir / f"{match_id}.mp4"
    gauge_clip_path.write_bytes(b"dummy")

    client.post("/health-check/match/delete", data={"match_id": match_id})

    assert not clip_path.exists()
    assert not gauge_clip_path.exists()


def test_health_check_post_match_delete_rejects_missing_match(tmp_path: Path, monkeypatch):
    client, _ = _setup_health_check(tmp_path, monkeypatch)

    response = client.post("/health-check/match/delete", data={"match_id": 999})

    assert response.status_code == 200
    assert response.url.params["error"]


def test_health_check_marks_unranked_match_as_not_editable(tmp_path: Path, monkeypatch):
    """ランクを賭けていない試合はsave_manual_rank_afterが受け付けないため修正できない。"""
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    matches = _health_check_matches(client)

    assert matches[match_id]["editable"] is False
    assert matches[match_id]["warnings"] == []


def test_health_check_post_rank_after_updates_and_cascades(tmp_path: Path, monkeypatch):
    """一覧から直接修正すると、rank_beforeチェーンも連動して直る。"""
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    first = _save_confirmed_match(conn, _warning_match("lose", 42.40, label_detected="down"), 41.28)
    second = _save_confirmed_match(conn, _warning_match("win", 42.29), 42.50)
    conn.close()

    response = client.post("/health-check/rank-after", data={"match_id": first, "rank_after": "42.28"})

    assert response.status_code == 200
    assert response.url.params["status"] == "saved"
    matches = _health_check_matches(client)
    assert matches[first]["rank_after"] == 42.28
    assert matches[first]["league_changed"] is None
    assert matches[second]["rank_before"] == 42.28


def test_health_check_post_rank_after_rejects_non_numeric(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.20), 42.40)
    conn.close()

    response = client.post("/health-check/rank-after", data={"match_id": match_id, "rank_after": "abc"})

    assert response.url.params["error"]
    assert _health_check_matches(client)[match_id]["rank_after"] == 42.40


def test_health_check_post_rank_after_rejects_unranked_match(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    response = client.post("/health-check/rank-after", data={"match_id": match_id, "rank_after": "42.40"})

    assert response.url.params["error"]


def test_health_check_warning_acknowledge_shares_state_with_rank_entry(tmp_path: Path, monkeypatch):
    """Issue #408: 確認済みは#407と同じテーブルなので、両方の画面に反映される。"""
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.90), 42.75)
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    client.post(
        "/health-check/warnings", data={"match_id": match_id, "rule_code": "A", "action": "acknowledge"}
    )

    assert _health_check_matches(client)[match_id]["warnings"][0]["acknowledged"] is True
    clips = client.get("/api/rank-entry-clips").json()["clips"]
    assert clips[0]["warnings"][0]["acknowledged"] is True


def test_health_check_warning_acknowledge_can_be_undone(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.90), 42.75)
    conn.close()
    client.post(
        "/health-check/warnings", data={"match_id": match_id, "rule_code": "A", "action": "acknowledge"}
    )

    client.post(
        "/health-check/warnings", data={"match_id": match_id, "rule_code": "A", "action": "unacknowledge"}
    )

    assert _health_check_matches(client)[match_id]["warnings"][0]["acknowledged"] is False


def test_health_check_warning_acknowledge_rejects_unknown_rule_code(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.90), 42.75)
    conn.close()

    response = client.post(
        "/health-check/warnings", data={"match_id": match_id, "rule_code": "ZZZ", "action": "acknowledge"}
    )

    assert response.url.params["error"]


def test_health_check_counts_only_unacknowledged_warnings(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.90), 42.75)
    conn.close()
    assert "警告のある試合 <b>1</b>" in client.get("/health-check").text

    client.post(
        "/health-check/warnings", data={"match_id": match_id, "rule_code": "A", "action": "acknowledge"}
    )

    assert "警告のある試合 <b>0</b>" in client.get("/health-check").text


def test_health_check_shows_empty_message_without_matches(tmp_path: Path, monkeypatch):
    client, _ = _setup_health_check(tmp_path, monkeypatch)

    response = client.get("/health-check")

    assert response.status_code == 200
    assert "記録された試合がありません。" in response.text


def _match_recorded_at_seconds() -> MatchResult:
    """Issue #432: 記録時刻の秒まで表示を検証するため、秒が0でないdetected_atを持つ試合。"""
    return MatchResult(
        result="win",
        rank_before=42.20,
        rank_after=None,
        league_changed=None,
        detected_at=datetime(2026, 9, 11, 16, 10, 13, tzinfo=timezone.utc),
    )


def test_rank_entry_shows_recorded_at_with_seconds(tmp_path: Path, monkeypatch):
    client, _ = _setup_warning_client(tmp_path, monkeypatch, _match_recorded_at_seconds(), None)

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert clips[0]["detected_at_text"] == "09/11 16:10:13"


def test_health_check_shows_recorded_at_with_seconds(tmp_path: Path, monkeypatch):
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _match_recorded_at_seconds())
    conn.close()

    matches = _health_check_matches(client)

    assert matches[match_id]["detected_at_text"] == "09/11 16:10:13"
    assert "記録時刻" in client.get("/health-check").text


def test_admin_links_to_health_check(tmp_path: Path):
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin")

    assert 'href="/health-check"' in response.text


# --- Issue #477: ランク数値拡大クリップ(Issue #417/#428)を削除した ---


def _rank_entry_page(tmp_path: Path, monkeypatch) -> str:
    """クリップが1件ある状態で/rank-entryを開き、HTMLを返す。"""
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.20), 42.40)
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")

    return TestClient(create_app(db_path)).get("/rank-entry").text


def test_rank_entry_clips_api_no_longer_reports_number_clip(tmp_path: Path, monkeypatch):
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = _save_confirmed_match(conn, _warning_match("win", 42.20), 42.40)
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"dummy")
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert "has_number_clip" not in clips[0]


def test_rank_entry_number_clip_route_is_removed(tmp_path: Path):
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/rank-entry/number-clips/7.mp4")

    assert response.status_code == 404


def test_rank_entry_page_has_no_number_clip_column(tmp_path: Path, monkeypatch):
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "rank-entry-number" not in html
    assert "numberVideo" not in html
    assert "ランク数値拡大" not in html


# --- Issue #448: 全画面・ゲージ拡大の2本を1本のシークバーで同時に操作する ---


def test_rank_entry_page_has_seek_mode_toggle_button(tmp_path: Path, monkeypatch):
    """ゲージ動画の行の末尾に、統一/個別シークを切り替えるボタンがあること。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert 'id="rank-entry-seek-mode-toggle"' in html
    assert "個別シークに切替" in html


def test_rank_entry_page_defaults_to_unified_seek_mode(tmp_path: Path, monkeypatch):
    """既定は統一シーク(true)。ページ再読み込みのたびにこの既定へ戻る。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "let unifiedSeekMode = true;" in html


def test_rank_entry_gauge_seek_forwards_to_others_only_when_unified(tmp_path: Path, monkeypatch):
    """ゲージのシークバーを動かすと、統一モードのときだけ全画面の
    再生位置を同じ割合(currentTime / duration)へ転送する。転送はgaugeSeekInputの
    "input"イベント(ユーザー操作のみで発火)に載せるため、再生中の自動更新
    (timeupdate)では発火しない。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "function syncOthersToGaugeFraction() {" in html
    assert "gaugeSeekInput.addEventListener(\"input\", function () {" in html
    assert "if (unifiedSeekMode) {\n      syncOthersToGaugeFraction();\n    }" in html


def test_rank_entry_seek_mode_toggle_hides_other_seek_bars_when_unified(tmp_path: Path, monkeypatch):
    """統一モードでは全画面のシークバーを隠し、再生ボタン・時刻表示は
    残す(どちらも各動画で独立して動く、モジュールdocstring参照)。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "videoSeekInput.classList.toggle(\"rank-entry-video-seek-hidden\", unifiedSeekMode);" in html
    assert "videoSeekInput.disabled = unifiedSeekMode;" in html


def test_rank_entry_seek_mode_toggle_resyncs_on_return_to_unified(tmp_path: Path, monkeypatch):
    """個別モードで動かした分だけ2本がズレるため、統一モードへ戻した瞬間に
    ゲージ側の現在位置へ合わせ直す。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert (
        'seekModeToggle.addEventListener("click", function () {\n'
        "    unifiedSeekMode = !unifiedSeekMode;\n"
        "    applySeekMode();\n"
        "    if (unifiedSeekMode) {"
    ) in html


def test_rank_entry_css_defines_seek_mode_toggle_style(tmp_path: Path):
    """統一/個別シーク切替ボタンのスタイルが静的ファイル側に用意されていること。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    css = client.get("/static/rank_entry.css").text

    assert ".rank-entry-seek-mode-toggle {" in css
    assert ".rank-entry-video-seek-hidden {" in css


# --- Issue #450: 試合選択リストの表示領域を広げる ---


def test_rank_entry_css_widens_clip_selector_max_height(tmp_path: Path):
    """220pxでは運用してみると小さく感じたため、およそ2倍の440pxに広げたことを確認する。
    保持件数(50件)・1行あたりの高さは変更していない(スクロール枠の高さだけを広げる)。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    css = client.get("/static/rank_entry.css").text

    assert "max-height: 440px;" in css
    assert "max-height: 220px;" not in css


def test_overlay_dive_time_polls_faster_than_other_widgets(tmp_path: Path):
    """Issue #419: YouTube側のポーリングを10秒へ広げた分、こちらを短くして
    画面反映までの体感を取り戻す(ローカルへのアクセスでクォータを消費しない)。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/overlay/dive-time")

    assert response.status_code == 200
    assert str(server_module._DIVE_TIME_REFRESH_INTERVAL_MS) in response.text
    assert server_module._DIVE_TIME_REFRESH_INTERVAL_MS < server_module._OVERLAY_REFRESH_INTERVAL_MS


def _match_with_unreadable_badge() -> MatchResult:
    """Issue #446: 結果バナー確定時のバッジは読めなかったが、VS画面では自分の
    ランクバッジを読めていた試合(実配信のid=101/107/109と同じ状況)。
    """
    return MatchResult(
        result="lose",
        rank_before=None,
        rank_after=None,
        league_changed=None,
        detected_at=datetime(2026, 9, 6, 22, 30, tzinfo=timezone.utc),
        vs_mine_ranks=[SlotRank("∞", 45), SlotRank(None, None), SlotRank(None, None), SlotRank(None, None)],
    )


def test_rank_entry_marks_match_with_unreadable_badge_as_rank_staked(tmp_path: Path, monkeypatch):
    """Issue #446: バッジ未読の試合でもVS画面で自分のランクを読めていれば、
    rank_stakedが立ち、直前の試合の確定値からrank_beforeが解決されて入力できる。
    """
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    first_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=45.20, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    db.save_manual_rank_after(conn, first_id, 45.10)
    db.save_match_result(conn, _match_with_unreadable_badge())
    conn.close()
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    latest = clips[0]
    assert latest["rank_staked"] is True
    assert latest["rank_before"] == 45.10


def test_rank_entry_marks_unranked_match_as_not_rank_staked(tmp_path: Path, monkeypatch):
    """Issue #446: ランクを賭けていない試合はrank_stakedがFalseになり、
    テンプレート側で「待っても解消しない」旨のメッセージに切り替わる。
    """
    clips_dir = tmp_path / "clips"
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", clips_dir)
    clips_dir.mkdir()
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="draw", rank_before=None, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    (clips_dir / f"{match_id}.mp4").write_bytes(b"")
    client = TestClient(create_app(db_path))

    clips = client.get("/api/rank-entry-clips").json()["clips"]

    assert clips[0]["rank_staked"] is False
    assert clips[0]["rank_before"] is None


def test_rank_entry_page_has_separate_messages_for_both_blocked_reasons(tmp_path: Path, monkeypatch):
    """Issue #446: rank_beforeがNULLになる2つの理由で別々の文言を出す
    (以前はどちらも「先に直前の試合を確定させてください」だった)。
    """
    monkeypatch.setattr(server_module, "DEFAULT_CLIPS_DIR", tmp_path / "clips")
    db_path = tmp_path / "test.db"
    db.connect(db_path).close()
    client = TestClient(create_app(db_path))

    html = client.get("/rank-entry").text

    assert "先に直前の試合を確定させてください" in html
    assert "ランクを賭けていない試合として記録されています" in html


def test_health_check_marks_match_with_unreadable_badge_as_editable(tmp_path: Path, monkeypatch):
    """Issue #446: バッジ未読でもVS画面で自分のランクを読めていれば修正できる。"""
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    first_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=45.20, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    db.save_manual_rank_after(conn, first_id, 45.10)
    match_id = db.save_match_result(conn, _match_with_unreadable_badge())
    conn.close()

    matches = _health_check_matches(client)

    assert matches[match_id]["editable"] is True


# --- Issue #457: ランク入力欄を整数部・小数部に分け、整数部に増減ボタンを付ける ---


def test_rank_entry_splits_rank_input_into_tier_and_fraction(tmp_path: Path, monkeypatch):
    """帯番号(整数部)と溜まり具合(小数部)を別々の入力欄にする。

    整数部は自動検知どおりで合っていることが多く、直したいのは小数部だけという
    場面が多いため、まとめて打ち直さずに済むようにする。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert 'tierInput.id = "rank_after_tier";' in html
    assert 'fractionInput.id = "rank_after_fraction";' in html
    # 旧実装(値をまとめて入力する単一のnumber入力欄)が残っていないこと
    assert 'input.step = "0.01";' not in html


def test_rank_entry_zero_pads_fraction_when_filling_inputs(tmp_path: Path, monkeypatch):
    """小数部は2桁に0埋めして表示する(46.5を"5"と出すと.05と.50を区別できない)。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "function splitRank(value) {" in html
    assert 'String(hundredths - tier * 100).padStart(2, "0")' in html


def test_rank_entry_combines_split_inputs_into_single_rank_after_field(tmp_path: Path, monkeypatch):
    """送信時は従来どおり1つのrank_afterへ結合する(サーバー側は変更不要)。

    整数部が空のときは空文字のまま送り、既存の「数値を入力してください」の
    エラー表示に委ねる。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert 'combined.type = "hidden";' in html
    assert 'combined.name = "rank_after";' in html
    assert 'form.addEventListener("submit", function () {' in html
    assert 'combined.value = tier === "" ? "" : tier + "." + (fraction === "" ? "0" : fraction);' in html


def test_rank_entry_tier_steppers_change_value_by_one(tmp_path: Path, monkeypatch):
    """整数部の上下ボタンは押すたびに1ずつ増減する(上限・下限は設けない)。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert '[["▲", 1], ["▼", -1]].forEach(function (pair) {' in html
    assert "inputRow.appendChild(buildStepField(tierInput, 100));" in html


# --- Issue #474: 小数部にも増減ボタンを付け、長押しで連続増減できるようにする ---


def test_rank_entry_fraction_steppers_change_value_by_hundredth(tmp_path: Path, monkeypatch):
    """小数部の上下ボタンは0.01ずつ増減する(整数部と同じ見た目のボタンを共用する)。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "inputRow.appendChild(buildStepField(fractionInput, 1));" in html
    assert "attachRepeatingPress(stepButton, function () { stepBy(pair[1] * unitHundredths); });" in html


def test_rank_entry_step_keeps_fraction_two_digits_and_carries_into_tier(tmp_path: Path, monkeypatch):
    """増減は0.01単位の整数で計算し、繰り上がり・繰り下がりを帯番号へ反映し、
    小数部は常に2桁へ0埋めする("05"が"6"になって.60として送信される不具合の防止)。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "function stepRankParts(tierText, fractionText, deltaHundredths) {" in html
    # 小数部は送信時と同じく「小数点以下の桁をそのまま並べたもの」として読む
    assert 'Math.round(parseFloat("0." + digits) * 100)' in html
    assert "const nextTier = Math.floor(total / 100);" in html
    assert 'fraction: String(total - nextTier * 100).padStart(2, "0")' in html


def test_rank_entry_step_marks_user_selected(tmp_path: Path, monkeypatch):
    """増減した場合も、定期更新でこの試合から勝手に離れないようにする。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert (
        "      fractionInput.value = parts.fraction;\n"
        "      userSelected = true;"
    ) in html


def test_rank_entry_fraction_arrow_keys_and_wheel_use_same_step(tmp_path: Path, monkeypatch):
    """小数部の↑↓キー・ホイールはtype=numberの既定の増減を使わず、ボタンと同じ増減にする。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert 'fractionInput.addEventListener("keydown", function (event) {' in html
    assert 'stepBy(event.key === "ArrowUp" ? 1 : -1);' in html
    assert 'fractionInput.addEventListener("wheel", function (event) {' in html
    # ホイールはこの欄にフォーカスがあるときだけ奪う(それ以外はページのスクロールに任せる)
    assert "if (document.activeElement !== fractionInput || event.deltaY === 0) return;" in html
    assert "}, { passive: false });" in html


def test_rank_entry_step_buttons_repeat_while_pressed(tmp_path: Path, monkeypatch):
    """増減ボタンは長押しで連続して増減し、離す・外れると止まる。

    キーボード(Enter/Space)で押した場合はclickだけが届くため、clickはdetailが0の
    ときだけ反応させ、マウス操作でpointerdownと二重に増減しないようにする。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "function attachRepeatingPress(button, action) {" in html
    assert "repeatTimer = setInterval(action, REPEAT_INTERVAL_MS);" in html
    assert '["pointerup", "pointerleave", "pointercancel", "blur"].forEach(function (type) {' in html
    assert "if (event.detail === 0) action();" in html


def test_rank_entry_copy_button_fills_both_inputs(tmp_path: Path, monkeypatch):
    """「推定値を使う」は分割後も残し、推定値を両方の欄へ分けて反映する。

    Issue #486: 反映する値は過去の試合から求めた推定値を優先し、無ければ
    自動検知値(rank_after_ocr)にフォールバックする(suggestedRank)。
    """
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "推定値を使う" in html
    assert (
        "      copyButton.addEventListener(\"click\", function () {\n"
        "        fillInputs(suggestedRank(clip));\n"
        "        fractionInput.focus();"
    ) in html


def test_rank_entry_focuses_fraction_input_on_open(tmp_path: Path, monkeypatch):
    """直すのは小数部だけという場面が多いため、開いた直後は小数部にフォーカスする。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert "    fractionInput.focus();\n    fractionInput.select();\n  }" in html


def test_rank_entry_css_defines_tier_stepper_style(tmp_path: Path):
    """分割入力欄・増減ボタンのスタイルが静的ファイル側に用意されていること。"""
    client = TestClient(create_app(tmp_path / "test.db"))

    css = client.get("/static/rank_entry.css").text

    assert ".rank-entry-tier-field {" in css
    assert ".rank-entry-tier-steppers {" in css
    assert ".rank-entry-tier-step {" in css
    assert ".rank-entry-input-fraction {" in css


# --- Issue #456: /rank-entryに試合idを表示する ---


def test_rank_entry_shows_match_id_above_recorded_at(tmp_path: Path, monkeypatch):
    """ログ(grep)・DBと突き合わせられるよう、記録時刻の上に試合idを出す。"""
    html = _rank_entry_page(tmp_path, monkeypatch)

    assert (
        '    addRow(info, "試合ID", clip.match_id);\n'
        '    addRow(info, "記録時刻", clip.detected_at_text);'
    ) in html


def test_api_virtual_camera_status_reflects_current_status(tmp_path: Path, monkeypatch):
    """Issue #470: /adminの表示がポーリングで使う、仮想カメラの状態のAPI。"""
    db_path = tmp_path / "test.db"
    client = TestClient(create_app(db_path))

    monkeypatch.setattr(virtual_camera_status, "_status", "inactive")
    assert client.get("/api/virtual-camera-status").json() == {"status": "inactive"}

    monkeypatch.setattr(virtual_camera_status, "_status", "active")
    assert client.get("/api/virtual-camera-status").json() == {"status": "active"}


def test_admin_renders_virtual_camera_status_placeholder(tmp_path: Path, monkeypatch):
    """Issue #470: 初期表示の状態をdata属性で渡し、スクリプトがそれを描画する。"""
    monkeypatch.setattr(virtual_camera_status, "_status", "inactive")
    client = TestClient(create_app(tmp_path / "test.db"))

    html = client.get("/admin").text

    assert 'id="virtual-camera-status"' in html
    assert 'data-status="inactive"' in html
    assert 'data-confirmed="false"' in html


def test_admin_get_shows_current_log_level(tmp_path: Path, monkeypatch):
    """Issue #472: ログレベルは.envの現在値をプリフィルする(起動確認ゲートの対象外)。"""
    monkeypatch.setenv("NSS_TRACKER_LOG_LEVEL", "INFO")
    client = TestClient(create_app(tmp_path / "test.db"))

    select_html = _extract_select_block(client.get("/admin").text, "log_level")

    assert '<option value="INFO" selected>' in select_html
    assert '<option value="DEBUG" selected>' not in select_html


def test_admin_post_changes_log_level_immediately_and_persists(admin_client: TestClient, tmp_path: Path):
    """Issue #472: 再起動しなくてもその場でロガーのレベルが変わり、.envにも残る。"""
    package_logger = logging.getLogger("nss_tracker")
    package_logger.setLevel(logging.DEBUG)

    admin_client.post("/admin", data=_admin_form_data(log_level="INFO"))

    assert package_logger.level == logging.INFO
    assert os.environ["NSS_TRACKER_LOG_LEVEL"] == "INFO"
    assert dotenv_values(tmp_path / ".env")["NSS_TRACKER_LOG_LEVEL"] == "INFO"


def test_admin_post_without_log_level_keeps_current_level(admin_client: TestClient):
    """Issue #472: ログレベルを送らなかった場合は現在値のまま変えない。"""
    package_logger = logging.getLogger("nss_tracker")
    package_logger.setLevel(logging.DEBUG)

    admin_client.post("/admin", data=_admin_form_data())

    assert package_logger.level == logging.DEBUG
    assert os.environ["NSS_TRACKER_LOG_LEVEL"] == "DEBUG"


def test_rank_entry_exclude_post_toggles_excluded(tmp_path: Path):
    """Issue #479: /rank-entryのチェックボックスから記録対象外を切り替えられる。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    match_id = db.save_match_result(
        conn,
        MatchResult(result="win", rank_before=3.81, rank_after=None, league_changed=None, detected_at=now_jst()),
    )
    conn.close()
    client = TestClient(create_app(db_path))

    response = client.post(
        "/rank-entry/exclude", data={"match_id": str(match_id), "excluded": "on"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/rank-entry?match_id={match_id}&status=excluded"
    conn = db.connect(db_path)
    assert db.fetch_match(conn, match_id)["excluded"] == 1
    assert db.fetch_pending_manual_rank_match_count(conn) == 0
    conn.close()

    response = client.post("/rank-entry/exclude", data={"match_id": str(match_id)}, follow_redirects=False)

    assert response.headers["location"] == f"/rank-entry?match_id={match_id}&status=included"
    conn = db.connect(db_path)
    assert db.fetch_match(conn, match_id)["excluded"] == 0
    conn.close()


def test_matches_count_ignores_excluded_matches(tmp_path: Path):
    """Issue #479: 記録対象外の試合は勝率の集計(累計・今回とも)に数えない。"""
    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    session_id = db.create_session(conn)
    kept = _save_unranked_match(conn, "win", session_id=session_id)
    excluded = _save_unranked_match(conn, "lose", session_id=session_id)
    db.set_match_excluded(conn, excluded, True)
    conn.close()
    assert kept

    assert server_module._fetch_matches_count(db_path) == {"total": 1, "win": 1, "lose": 0, "draw": 0}
    assert server_module._fetch_matches_count(db_path, session_id=session_id)["total"] == 1


def test_health_check_post_match_sets_excluded(tmp_path: Path, monkeypatch):
    """Issue #479: クリップの無い試合も一覧から記録対象外にでき、警告判定の対象から外れる。"""
    client, db_path = _setup_health_check(tmp_path, monkeypatch)
    conn = db.connect(db_path)
    match_id = db.save_match_result(conn, _unranked_match())
    conn.close()

    client.post(
        "/health-check/match",
        data={"match_id": match_id, "result": "win", "room_type": "random", "excluded": "on"},
    )

    match = _health_check_matches(client)[match_id]
    assert match["excluded"] is True
    assert match["warnings"] == []
    assert match["editable"] is False

    client.post("/health-check/match", data={"match_id": match_id, "result": "win", "room_type": "random"})
    assert _health_check_matches(client)[match_id]["excluded"] is False


def test_admin_shows_shutdown_button_outside_settings_form(tmp_path: Path, monkeypatch):
    """Issue #485: 終了ボタンは左カラム(ウィジェット一覧の下)に置き、設定フォーム(POST /admin)
    とは別のフォームにする。押すとまず警告画面(GET /admin/shutdown)を開くだけで、終了はしない。
    """
    monkeypatch.setenv("OBS_SCENE_SWITCHING_ENABLED", "true")
    client = TestClient(create_app(tmp_path / "test.db"))

    html = client.get("/admin").text

    widgets_col = html[html.index('class="admin-col-widgets"') : html.index('class="admin-col-settings"')]
    assert '<form method="get" action="/admin/shutdown">' in widgets_col
    settings_form = html[html.index('<form method="post" action="/admin">') : html.index("</form>", html.index('<form method="post" action="/admin">'))]
    assert "/admin/shutdown" not in settings_form
    assert shutdown_request.is_requested() is False


def test_admin_shutdown_confirm_page_does_not_request_shutdown(tmp_path: Path):
    client = TestClient(create_app(tmp_path / "test.db"))

    response = client.get("/admin/shutdown")

    assert response.status_code == 200
    assert '<form method="post" action="/admin/shutdown"' in response.text
    assert 'href="/admin"' in response.text
    assert shutdown_request.is_requested() is False


def test_admin_shutdown_post_requests_shutdown_and_logs_once(tmp_path: Path, caplog):
    """Issue #485: 同意されたら終了を要求し、リダイレクトせず「終了しました」のページをその場で返す
    (この後Webサーバーも止まるため)。重ねて送信されてもログは1回だけ出す。
    """
    client = TestClient(create_app(tmp_path / "test.db"))

    with caplog.at_level(logging.INFO, logger="nss_tracker.web"):
        first = client.post("/admin/shutdown", follow_redirects=False)
        second = client.post("/admin/shutdown", follow_redirects=False)

    assert first.status_code == 200
    assert "システムを終了しました" in first.text
    assert second.status_code == 200
    assert shutdown_request.is_requested() is True
    assert [r.getMessage() for r in caplog.records].count("設定画面(/admin)からシステムの終了が要求されました") == 1


# --- Issue #506: 専用部屋の区切り ---


def test_admin_new_private_room_button_opens_setup_page(admin_client: TestClient, monkeypatch):
    """Issue #528: 「新しい専用部屋を始める」は部屋の設定画面を開く(部屋はそこで作る)。"""
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")

    text = admin_client.get("/admin").text

    assert 'id="new-private-room-form" method="get" action="/private-rooms/new"' in text


def test_api_private_room_status(admin_client: TestClient, monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    monkeypatch.setattr(match_activity, "_in_progress", True)
    private_room.notify_ranked_match(datetime(2026, 12, 1, 23, 4, 5, tzinfo=JST))

    data = admin_client.get("/api/private-room-status").json()

    assert data == {
        "room_type": "random",
        "in_progress": True,
        "new_room_requested": True,
        "auto_switched_at": "23:04:05",
        # Issue #519: 大会の部屋を選んでいないとき
        "tournament_selected": False,
        "tournament_label": None,
    }


def test_admin_post_does_not_revert_room_type_switched_after_page_was_rendered(admin_client: TestClient, monkeypatch):
    """ページを開いた後にランクを賭けた試合の検知で野良へ切り替わっていた場合、選択欄を
    触らずに(古い「専用部屋」のまま)送信しても、専用部屋へ戻さない。
    """
    monkeypatch.setattr("nss_tracker.config._current_room_type", "random")

    admin_client.post("/admin", data=_admin_form_data(room_type="private", room_type_rendered="private"))

    assert get_room_type() == "random"


def test_admin_post_applies_room_type_chosen_again(admin_client: TestClient, monkeypatch):
    """選択欄で選び直した場合(表示時の値と違う)は反映し、自動切り替えの表示を消す。"""
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")
    private_room.notify_ranked_match(datetime(2026, 12, 1, 23, 0, tzinfo=JST))

    admin_client.post("/admin", data=_admin_form_data(room_type="private", room_type_rendered="random"))

    assert get_room_type() == "private"
    assert private_room.get_auto_switched_at() is None


def test_admin_page_shows_new_private_room_button(admin_client: TestClient, monkeypatch):
    monkeypatch.setattr("nss_tracker.config._current_room_type", "private")

    text = admin_client.get("/admin").text

    assert 'action="/private-rooms/new"' in text
    assert 'name="room_type_rendered" value="private"' in text
