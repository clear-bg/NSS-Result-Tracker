"""Issue #580: アリーナの結果の入力(未登録の名前の登録・回を直す・二重登録の知らせ)のテスト。

名前はすべて架空のもの。
"""

import pytest
from test_arena_pages import _NAMES, _form, _sessions, client  # noqa: F401 (clientはfixture)
from test_arena_rooms import _create_room, _private_room_type  # noqa: F401 (fixture)

from nss_tracker import private_room
from nss_tracker.arena import core
from nss_tracker.database import arena as arena_db
from nss_tracker.database import arena_rooms as arena_room_db
from nss_tracker.database import players as player_db
from nss_tracker.database.db import connect, create_session


@pytest.fixture(autouse=True)
def _reset_selection():
    yield
    private_room.set_room_selection(None)


def _players(db_path):
    conn = connect(db_path)
    try:
        return {player.name: player for player in player_db.fetch_players(conn)}
    finally:
        conn.close()


def _post(test_client, url="/arena", choices=None, confirmed=None, **overrides):
    data = _form(**overrides)
    data["unknown_name"] = [name for name, _ in choices or []]
    data["unknown_choice"] = [choice for _, choice in choices or []]
    if confirmed is not None:
        data["confirmed_duplicates"] = confirmed
    return test_client.post(url, data=data, follow_redirects=False)


# --- 未登録の名前 ---


def test_unknown_names_are_confirmed_before_saving(client):  # noqa: F811
    test_client, db_path = client
    names = ["見知らぬひと", "かくうゼロ2"] + _NAMES[2:]
    page = _post(test_client, names=names)
    assert page.status_code == 200
    assert "まだ保存していません" in page.text
    assert 'name="unknown_name" value="見知らぬひと"' in page.text
    # 似た名前の人がいなければ「新しく追加する」を選んでおき、いれば選ばせる
    assert page.text.count('<option value="new" selected>') == 1
    assert "似た名前: 架空0" in page.text  # エイリアス「かくうゼロ」に似ている
    assert 'value="見知らぬひと"' in page.text and 'data-from-server="true"' in page.text
    assert _sessions(db_path) == [] and len(_players(db_path)) == 8

    # 片方だけ選んで送っても、まだ何も登録しない
    page = _post(test_client, names=names, choices=[("見知らぬひと", "new"), ("かくうゼロ2", "")])
    assert "まだ保存していません" in page.text
    assert len(_players(db_path)) == 8

    response = _post(test_client, names=names, choices=[("見知らぬひと", "new"), ("かくうゼロ2", "1")])
    assert response.status_code == 303
    (session,) = _sessions(db_path)
    assert [player.name for player in session.players[:2]] == ["見知らぬひと", "架空0"]
    players = _players(db_path)
    assert len(players) == 9
    assert [alias.alias for alias in players["架空0"].aliases] == ["かくうゼロ", "かくうゼロ2"]


@pytest.mark.parametrize(
    "overrides, choices, message",
    [
        ({"winner": "0"}, [("だれか", "new")], "14ラウンドすべて"),
        ({"held_at": ""}, [("だれか", "new")], "開催日時を入力してください"),
        ({"season_id": "99"}, [("だれか", "new")], "記録先のシーズンが見つかりません"),
        # 選んだ人が既に8人の中にいる
        ({}, [("だれか", "3")], "同じプレイヤーが2か所に入っています"),
        ({"names": ["だれか", "だれか"] + _NAMES[2:]}, [("だれか", "new")], "同じプレイヤーが2か所に入っています"),
        ({"names": ["あ" * 51] + _NAMES[1:]}, [], "50文字以内"),
    ],
)
def test_nothing_is_registered_when_other_input_is_wrong(client, overrides, choices, message):  # noqa: F811
    test_client, db_path = client
    response = _post(test_client, choices=choices, **{"names": ["だれか"] + _NAMES[1:], **overrides})
    assert response.status_code == 400
    assert message in response.text
    players = _players(db_path)
    assert len(players) == 8 and sum(len(player.aliases) for player in players.values()) == 1
    assert _sessions(db_path) == []


# --- 二重登録 ---


def test_same_players_near_the_same_time_are_warned_but_can_be_saved(client):  # noqa: F811
    test_client, db_path = client
    assert _post(test_client).status_code == 303
    # 並び順が違っても同じ8人なら知らせる。ちょうど3時間差までが対象
    reordered = list(reversed(_NAMES))
    page = _post(test_client, names=reordered, held_at="2026-12-25T00:30")
    assert page.status_code == 200
    assert "同じ8人の回が" in page.text and 'name="confirmed_duplicates" value="1"' in page.text
    assert len(_sessions(db_path)) == 1
    assert _post(test_client, names=reordered, held_at="2026-12-25T00:30", confirmed="1").status_code == 303
    assert _post(test_client, held_at="2026-12-24T18:29").status_code == 303
    assert len(_sessions(db_path)) == 3


def test_different_players_are_not_warned(client):  # noqa: F811
    test_client, db_path = client
    _post(test_client)
    response = _post(test_client, names=["だれか"] + _NAMES[1:], choices=[("だれか", "new")])
    assert response.status_code == 303
    # 新しく追加した人の名前は、次からはそのまま使える。同じ8人になるので知らせる
    page = _post(test_client, names=["だれか"] + _NAMES[1:])
    assert 'name="confirmed_duplicates" value="2"' in page.text and "unknown_name" not in page.text


# --- 保存した回を直す ---


def test_saved_session_can_be_edited(client):  # noqa: F811
    test_client, db_path = client
    _post(test_client, memo="残るメモ")
    assert 'href="/arena/sessions/1/edit"' in test_client.get("/arena/sessions/1").text
    page = test_client.get("/arena/sessions/1/edit").text
    assert 'action="/arena/sessions/1/edit"' in page and 'data-edit="true"' in page
    assert 'value="2026-12-24T21:30"' in page and 'value="架空7"' in page
    assert 'name="memo"' not in page and "アリーナ履歴" not in page and " readonly" not in page

    conn = connect(db_path)
    before = arena_db.fetch_standings(conn)
    second = arena_db.start_new_season(conn)
    conn.close()
    names = ["だれか"] + _NAMES[2:] + [_NAMES[1]]
    edit = {"names": names, "winner": "2", "season_id": str(second.id), "held_at": "2026-12-20T20:00"}
    page = _post(test_client, "/arena/sessions/1/edit", **edit)
    assert "まだ保存していません" in page.text and 'action="/arena/sessions/1/edit"' in page.text
    response = _post(test_client, "/arena/sessions/1/edit", choices=[("だれか", "new")], **edit)
    assert response.headers["location"] == "/arena/sessions/1?status=edited"
    assert "この回を直しました。" in test_client.get("/arena/sessions/1?status=edited").text
    (session,) = _sessions(db_path)
    assert [player.name for player in session.players] == names
    assert set(session.winners) == {core.ORANGE}
    assert (session.season_id, session.memo) == (second.id, "残るメモ")
    assert f"{session.held_at:%Y-%m-%d %H:%M}" == "2026-12-20 20:00"
    # レートは直した内容から計算し直される
    conn = connect(db_path)
    after = arena_db.fetch_standings(conn)
    conn.close()
    assert before[1].rating > core.DEFAULT_RATING and 1 not in after


def test_editing_only_results_does_not_ask_about_duplicates_again(client):  # noqa: F811
    test_client, db_path = client
    _post(test_client)
    _post(test_client, held_at="2026-12-24T22:40", confirmed="1")
    url = "/arena/sessions/2/edit"
    assert _post(test_client, url, winner="2", held_at="2026-12-24T22:40").status_code == 303
    # 開催日時を変えたときは、直している回以外と比べる
    page = _post(test_client, url, held_at="2026-12-24T22:50")
    assert 'name="confirmed_duplicates" value="1"' in page.text


def test_edit_rejects_bad_input_and_unknown_session(client):  # noqa: F811
    test_client, db_path = client
    _post(test_client)
    response = _post(test_client, "/arena/sessions/1/edit", winner="0")
    assert response.status_code == 400 and "14ラウンドすべて" in response.text
    assert 'action="/arena/sessions/1/edit"' in response.text
    assert set(_sessions(db_path)[0].winners) == {core.BLUE}
    assert test_client.get("/arena/sessions/9/edit").status_code == 404
    assert _post(test_client, "/arena/sessions/9/edit").status_code == 404


def test_names_of_a_room_session_cannot_be_edited(client):  # noqa: F811
    test_client, db_path = client
    conn = connect(db_path)
    room_id = _create_room(conn, create_session(conn))
    data = {**_form(), "room_id": str(room_id)}
    assert test_client.post("/arena", data=data, follow_redirects=False).status_code == 303
    page = test_client.get("/arena/sessions/1/edit").text
    assert "名前は直せません" in page and page.count(" readonly") == 8
    # 名前を送っても無視し、勝利チームと開催日時だけを直す
    response = _post(
        test_client, "/arena/sessions/1/edit", names=["だれか"] + _NAMES[1:], winner="2", held_at="2026-12-24T20:00"
    )
    assert response.status_code == 303
    (session,) = _sessions(db_path)
    assert [player.name for player in session.players] == _NAMES
    assert set(session.winners) == {core.ORANGE}
    # 部屋に残っている内容も揃える(配信画面の枠と、削除して途中に戻したときのため)
    room = arena_room_db.fetch_room(conn, room_id)
    assert room.winners == session.winners and room.held_at == session.held_at
    with pytest.raises(core.ArenaInputError):
        arena_db.update_session(conn, 1, 1, session.held_at, list(range(8, 0, -1)), session.winners)
    conn.close()
