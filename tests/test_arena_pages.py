"""Issue #554: アリーナの集計ページ(/arena)のテスト。名前はすべて架空のもの。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nss_tracker.arena import core
from nss_tracker.database import arena as arena_db
from nss_tracker.database import players as player_db
from nss_tracker.database.db import connect
from nss_tracker.players import PlayerInput
from nss_tracker.web.server import create_app

_NAMES = [f"架空{index}" for index in range(8)]


@pytest.fixture
def client(tmp_path: Path):
    db_path = tmp_path / "test.db"
    test_client = TestClient(create_app(db_path))
    conn = connect(db_path)
    for name in _NAMES:
        player_db.create_player(conn, PlayerInput(name, None, None, None))
    player_db.add_alias(conn, 1, "かくうゼロ")
    conn.close()
    test_client.get("/arena")  # ページを開くと最初のシーズン(id=1)ができる
    return test_client, db_path


def _form(names=_NAMES, winner="1", season_id="1", held_at="2026-12-24T21:30", memo=""):
    data = {f"name_{slot}": name for slot, name in enumerate(names)}
    data.update({f"winner_{round_no}": winner for round_no in range(1, core.TOTAL_ROUNDS + 1)})
    data.update({"held_at": held_at, "season_id": season_id, "memo": memo})
    return data


def _sessions(db_path):
    conn = connect(db_path)
    try:
        return arena_db.fetch_sessions(conn)
    finally:
        conn.close()


def test_arena_page_shows_empty_sheet_and_creates_first_season(client):
    test_client, db_path = client
    page = test_client.get("/arena")
    assert page.status_code == 200
    assert page.text.count('class="arena-row"') == 9  # 見出し + 8人
    assert page.text.count("arena-round-btn\"") == core.TOTAL_ROUNDS
    assert 'name="name_7"' in page.text
    assert "Season1(進行中)" in page.text
    assert 'data-from-server="false"' in page.text
    # スロット0は全ラウンド青、1ラウンド目はスロット0〜3が青
    assert page.text.count("arena-team-1") == page.text.count("arena-team-2") == 8 * core.TOTAL_ROUNDS // 2


def test_arena_save_and_show_saved_sheet(client):
    test_client, db_path = client
    response = test_client.post("/arena", data=_form(memo="初回"), follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/arena?season=1&status=saved&saved=1"
    (session,) = _sessions(db_path)
    assert [player.name for player in session.players] == _NAMES
    assert [player.wins for player in session.players] == [14, 6, 6, 6, 6, 6, 6, 6]
    assert f"{session.held_at:%Y-%m-%d %H:%M}" == "2026-12-24 21:30"
    assert session.memo == "初回"
    # 保存後は保存した内容を表に出したままにし、二重に保存しないよう印を付ける
    page = test_client.get(response.headers["location"])
    assert "結果を保存しました。" in page.text
    assert 'data-just-saved="true"' in page.text
    assert 'value="架空0"' in page.text
    assert "部屋主: 架空0 | 1位: 架空0、2位: 架空1、2位: 架空2" in page.text


def test_arena_save_accepts_alias(client):
    test_client, db_path = client
    response = test_client.post("/arena", data=_form(names=["かくうゼロ"] + _NAMES[1:]), follow_redirects=False)
    assert response.status_code == 303
    assert _sessions(db_path)[0].host.name == "架空0"


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"names": ["だれか"] + _NAMES[1:]}, "プレイヤーDBに無い名前があります: だれか"),
        ({"names": [""] + _NAMES[1:]}, "プレイヤーを8人入力してください"),
        ({"names": [_NAMES[1]] + _NAMES[1:]}, "同じプレイヤーが2か所に入っています"),
        ({"winner": "0"}, "14ラウンドすべての勝利チームを入力してください"),
        ({"held_at": ""}, "開催日時を入力してください"),
        ({"season_id": "99"}, "記録先のシーズンが見つかりません"),
    ],
)
def test_arena_save_rejects_bad_input_and_keeps_it(client, overrides, message):
    test_client, db_path = client
    response = test_client.post("/arena", data=_form(**overrides))
    assert response.status_code == 400
    assert message in response.text
    assert 'data-from-server="true"' in response.text
    assert 'value="架空7"' in response.text
    assert _sessions(db_path) == []


def test_arena_session_detail_memo_and_delete(client):
    test_client, db_path = client
    test_client.post("/arena", data=_form(winner="2"))
    detail = test_client.get("/arena/sessions/1")
    assert detail.status_code == 200
    assert '<span class="arena-name-text">架空0</span>' in detail.text
    assert "arena-name-input" not in detail.text
    assert 'data-filename="ArenaTable_20261224_2130"' in detail.text

    response = test_client.post("/arena/sessions/1/memo", data={"memo": "あとで書いた"}, follow_redirects=False)
    assert response.headers["location"] == "/arena/sessions/1?status=memo_saved"
    assert _sessions(db_path)[0].memo == "あとで書いた"
    assert "あとで書いた" in test_client.get("/arena").text

    response = test_client.post("/arena/sessions/1/delete", follow_redirects=False)
    assert response.headers["location"] == "/arena?season=1&status=deleted"
    assert _sessions(db_path) == []
    assert test_client.get("/arena/sessions/1").status_code == 404
    assert test_client.post("/arena/sessions/1/delete", follow_redirects=False).status_code == 404
    assert test_client.post("/arena/sessions/1/memo", data={"memo": "x"}, follow_redirects=False).status_code == 404


def test_arena_history_is_filtered_by_season(client):
    test_client, db_path = client
    test_client.post("/arena", data=_form(memo="前のシーズン"))
    conn = connect(db_path)
    second = arena_db.start_new_season(conn)
    conn.close()
    test_client.post("/arena", data=_form(season_id=str(second.id), memo="今のシーズン"))
    current = test_client.get("/arena").text
    assert "今のシーズン" in current and "前のシーズン" not in current
    previous = test_client.get("/arena?season=1").text
    assert "前のシーズン" in previous and "今のシーズン" not in previous


def test_admin_links_to_arena_page(client):
    test_client, _ = client
    assert 'href="/arena"' in test_client.get("/admin").text


# --- Issue #555: シーズン管理 ---


def _seasons(db_path):
    conn = connect(db_path)
    try:
        return {season.name: season for season in arena_db.fetch_seasons(conn)}
    finally:
        conn.close()


def test_arena_seasons_page_lists_seasons_and_links_from_arena(client):
    test_client, db_path = client
    assert 'href="/arena/seasons"' in test_client.get("/arena").text
    page = test_client.get("/arena/seasons")
    assert page.status_code == 200
    assert '<div class="arena-season-current-name">Season1</div>' in page.text
    assert "進行中にする" not in page.text  # 進行中のシーズンしか無い
    assert "/arena/seasons/1/delete" not in page.text


def test_arena_season_start_new_activate_and_delete(client):
    test_client, db_path = client
    response = test_client.post("/arena/seasons/new", follow_redirects=False)
    assert response.headers["location"] == "/arena/seasons?status=started"
    seasons = _seasons(db_path)
    assert seasons["Season2"].is_active and not seasons["Season1"].is_active
    assert seasons["Season1"].end_date is not None
    page = test_client.get("/arena/seasons?status=started").text
    assert "新しいシーズンを始めました。" in page
    assert "/arena/seasons/1/activate" in page and "/arena/seasons/2/activate" not in page
    # 進行中のシーズンは削除できない
    assert test_client.post("/arena/seasons/2/delete").status_code == 400

    response = test_client.post("/arena/seasons/1/activate", follow_redirects=False)
    assert response.headers["location"] == "/arena/seasons?status=activated"
    assert _seasons(db_path)["Season1"].is_active
    # 最新で、進行中でなく、セッションが無いので削除できる
    assert "/arena/seasons/2/delete" in test_client.get("/arena/seasons").text
    response = test_client.post("/arena/seasons/2/delete", follow_redirects=False)
    assert response.headers["location"] == "/arena/seasons?status=deleted"
    assert list(_seasons(db_path)) == ["Season1"]
    assert test_client.post("/arena/seasons/2/activate").status_code == 404


def test_arena_season_with_sessions_cannot_be_deleted(client):
    test_client, db_path = client
    test_client.post("/arena/seasons/new")
    test_client.post("/arena", data=_form(season_id="2"))
    test_client.post("/arena/seasons/1/activate")
    assert "/arena/seasons/2/delete" not in test_client.get("/arena/seasons").text
    response = test_client.post("/arena/seasons/2/delete")
    assert response.status_code == 400
    assert "削除できません" in response.text
    assert "Season2" in _seasons(db_path)


def test_arena_season_edit(client):
    test_client, db_path = client
    page = test_client.get("/arena/seasons?edit=1").text
    assert 'action="/arena/seasons/1" class="arena-fields"' in page
    response = test_client.post(
        "/arena/seasons/1",
        data={"name": " 冬の陣 ", "start_date": "2026-11-01", "end_date": "2026-12-31"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/arena/seasons?status=updated"
    season = _seasons(db_path)["冬の陣"]
    assert (season.start_date.isoformat(), season.end_date.isoformat()) == ("2026-11-01", "2026-12-31")
    # 終了日を空欄にすると未定に戻る
    test_client.post("/arena/seasons/1", data={"name": "冬の陣", "start_date": "2026-11-01", "end_date": ""})
    assert _seasons(db_path)["冬の陣"].end_date is None
    assert test_client.post("/arena/seasons/99", data={"name": "x", "start_date": "2026-11-01"}).status_code == 404


@pytest.mark.parametrize(
    "data, message",
    [
        ({"name": "", "start_date": "2026-01-01", "end_date": ""}, "シーズンの名前を入力してください"),
        ({"name": "あ", "start_date": "", "end_date": ""}, "開始日を入力してください"),
        ({"name": "あ", "start_date": "2026-13-01", "end_date": ""}, "開始日の日付が正しくありません"),
        ({"name": "あ", "start_date": "2026-02-01", "end_date": "2026-01-01"}, "終了日は開始日以降の日付にしてください"),
        ({"name": "あ", "start_date": "2000-01-01", "end_date": ""}, "指定した期間は他のシーズンと重なっています"),
    ],
)
def test_arena_season_edit_rejects_bad_input_and_keeps_it(client, data, message):
    test_client, db_path = client
    test_client.post("/arena/seasons/new")
    before = _seasons(db_path)["Season2"]
    response = test_client.post("/arena/seasons/2", data=data)
    assert response.status_code == 400
    assert message in response.text
    assert f'name="start_date" value="{data["start_date"]}"' in response.text
    assert _seasons(db_path)["Season2"] == before


# --- Issue #556: データページ ---


def test_arena_data_page_without_sessions(client):
    test_client, _ = client
    assert 'href="/arena/data"' in test_client.get("/arena").text
    page = test_client.get("/arena/data")
    assert page.status_code == 200
    assert "この期間のセッションはまだありません。" in page.text


def test_arena_data_page_ranking_and_player_detail(client):
    test_client, _ = client
    test_client.post("/arena", data=_form())  # 全ラウンド青の勝ち: 架空0が14勝、他は6勝
    test_client.post("/arena", data=_form(held_at="2026-12-25T21:00"))
    page = test_client.get("/arena/data").text
    assert "この期間のセッション: 2件" in page
    assert page.index("架空0</a>") < page.index("架空1</a>")  # レートの高い順
    assert "プレイヤーを選ぶと、戦績が表示されます。" in page

    detail = test_client.get("/arena/data?player=1").text
    assert '<h2 class="arena-data-name">架空0 <span class="arena-heading-sub">1位</span></h2>' in detail
    assert '<div class="arena-tile-value">2<small>回</small></div>' in detail
    assert '<div class="arena-tile-sub">28 / 28</div>' in detail
    assert 'class="arena-chart"' in detail and detail.count('class="arena-chart-dot"') == 2
    assert detail.count('href="/arena/sessions/') == 2
    assert "味方 12ラウンド・12勝" in detail
    # 架空1から見ると、相手のときに一度も勝てていない架空0が先頭に出る
    rival = test_client.get("/arena/data?player=2").text
    assert "対戦 16ラウンド・0勝" in rival
    assert '<span class="arena-team-rate">100.0%</span>' in rival and '<span class="arena-team-rate">0.0%</span>' in rival


def test_arena_data_page_season_filter_and_unknown_values(client):
    test_client, db_path = client
    test_client.post("/arena", data=_form())
    conn = connect(db_path)
    arena_db.start_new_season(conn)
    conn.close()
    # 既定は進行中のシーズン(セッションなし)。全期間・前のシーズンを選べば出る
    assert "この期間のセッションはまだありません。" in test_client.get("/arena/data").text
    assert "この期間のセッション: 1件" in test_client.get("/arena/data?season=all").text
    assert "この期間のセッション: 1件" in test_client.get("/arena/data?season=1").text
    # 無いシーズン・その期間に出ていないプレイヤーは無視する
    assert test_client.get("/arena/data?season=99&player=1").status_code == 200
    assert "プレイヤーを選ぶと" in test_client.get("/arena/data?season=all&player=999").text
