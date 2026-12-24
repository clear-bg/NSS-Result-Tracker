"""Issue #557: 並び順の推定(arena/order.py)のテスト。"""

import pytest

from nss_tracker.arena import order


def test_pairs_skip_the_host():
    assert order.pairs_from_lineup(["host", "a", "b", "c"]) == [("a", "b"), ("b", "c")]
    assert order.pairs_from_lineup(["host", "a"]) == []
    counts = order.count_pairs([["h", "a", "b"], ["x", "a", "b", "c"]])
    assert counts == {("a", "b"): 2, ("b", "c"): 1}


@pytest.mark.parametrize("lineup", [["h", "a"], list("abcdefghi"), ["h", "a", "a"]])
def test_validate_lineup_rejects(lineup):
    with pytest.raises(order.OrderInputError):
        order.validate_lineup(lineup)


def test_sort_layers_chain_and_unrelated_nodes_share_a_layer():
    pairs = [("a", "b"), ("b", "c"), ("x", "c")]
    assert order.sort_layers(pairs) == [["a", "x"], ["b"], ["c"]]
    assert order.sort_layers([]) == []


def test_sort_layers_puts_contradicting_players_in_one_layer():
    pairs = [("a", "b"), ("b", "c"), ("c", "b"), ("c", "d")]
    assert order.sort_layers(pairs) == [["a"], ["b", "c"], ["d"]]
    assert [sorted(group) for group in order.contradictions(pairs)] == [["b", "c"]]
    assert order.contradictions([("a", "b")]) == []
    cycle = order.find_cycle(pairs, ["b", "c"])
    assert cycle[0] == cycle[-1] and set(cycle) == {"b", "c"}


def test_sort_layers_handles_a_long_chain_without_recursion_error():
    pairs = [(index, index + 1) for index in range(5000)]
    layers = order.sort_layers(pairs)
    assert len(layers) == 5001 and layers[0] == [0] and layers[-1] == [5000]


def test_find_path():
    pairs = [("a", "b"), ("b", "c"), ("a", "c"), ("x", "y")]
    assert order.find_path(pairs, "a", "c") == ["a", "c"]
    assert order.find_path(pairs, "c", "a") is None
    assert order.find_path(pairs, "a", "y") is None
    assert order.find_path(pairs, "nobody", "a") is None


def test_predict_host_first_then_layers_then_unknown():
    layers = [["a"], ["b", "c"], ["d"]]
    # 入力: 部屋主d(本来は一番下の層)、未登録、c、a、b
    entries = [(0, "d"), (1, None), (2, "c"), (3, "a"), (4, "b"), (5, "zzz")]
    result = order.predict(entries, layers)
    assert [item.input_index for item in result] == [0, 3, 2, 4, 1, 5]
    assert [item.order for item in result] == [1, 2, 3, 3, 5, 5]
    assert [item.tied for item in result] == [False, False, True, True, True, True]
    assert result[0].is_host and result[0].known
    assert [item.known for item in result[-2:]] == [False, False]


def test_predict_host_is_never_tied():
    # 部屋主と次の人が同じ層でも、部屋主は固定なので同じ順位にしない
    result = order.predict([(0, "a"), (1, "b")], [["a", "b"]])
    assert [(item.order, item.tied) for item in result] == [(1, False), (2, False)]


# --- 保存とページ ---

from pathlib import Path  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from nss_tracker.database import arena_order as order_db  # noqa: E402
from nss_tracker.database import players as player_db  # noqa: E402
from nss_tracker.database.db import connect  # noqa: E402
from nss_tracker.players import PlayerInput, PlayerInputError  # noqa: E402
from nss_tracker.web.server import create_app  # noqa: E402

_NAMES = [f"架空{index}" for index in range(10)]


@pytest.fixture
def client(tmp_path: Path):
    db_path = tmp_path / "test.db"
    test_client = TestClient(create_app(db_path))
    conn = connect(db_path)
    for name in _NAMES:
        player_db.create_player(conn, PlayerInput(name, None, None, None))
    player_db.add_alias(conn, 3, "みっつめ")
    conn.close()
    test_client.get("/arena")  # 最初のシーズンを作る
    return test_client, db_path


def _lineups(db_path):
    conn = connect(db_path)
    try:
        return order_db.fetch_lineups(conn)
    finally:
        conn.close()


def _arena_form(names):
    data = {f"name_{slot}": name for slot, name in enumerate(names)}
    data.update({f"winner_{round_no}": "1" for round_no in range(1, 15)})
    data.update({"held_at": "2026-12-24T21:30", "season_id": "1", "memo": ""})
    return data


def test_arena_sessions_count_as_lineups_and_disappear_when_deleted(client):
    test_client, db_path = client
    test_client.post("/arena", data=_arena_form(_NAMES[:8]))
    (lineup,) = _lineups(db_path)
    assert lineup.source == order_db.SOURCE_ARENA and lineup.player_ids == tuple(range(1, 9))
    page = test_client.get("/arena/order").text
    assert "これまでに見た並び 1件・前後の関係 6組" in page
    assert 'href="/arena/sessions/1"' in page
    test_client.post("/arena/sessions/1/delete")
    assert _lineups(db_path) == []
    assert "まだ並びのデータがありません" in test_client.get("/arena/order").text


def test_record_and_delete_manual_observation(client):
    test_client, db_path = client
    assert 'href="/arena/order"' in test_client.get("/arena").text
    # 途中の空欄は詰める。エイリアスでも入力できる
    response = test_client.post(
        "/arena/order/observations", data={"p": ["架空0", "架空1", "", "みっつめ", "架空4"]}, follow_redirects=False
    )
    assert response.headers["location"] == "/arena/order?status=recorded"
    (lineup,) = _lineups(db_path)
    assert lineup.source == order_db.SOURCE_MANUAL and lineup.player_ids == (1, 2, 3, 5)
    assert "取り消す" in test_client.get("/arena/order").text
    # 逆の並びを記録すると、矛盾として知らせる
    response = test_client.post(
        "/arena/order/observations", data={"p": ["架空0", "架空4", "架空2", "架空1"]}, follow_redirects=False
    )
    assert response.headers["location"] == "/arena/order?status=recorded_contradiction"
    page = test_client.get("/arena/order").text
    assert "前後が矛盾している人たち" in page and "arena-order-edge-back" in page
    # 観測に入っているプレイヤーは削除できない
    conn = connect(db_path)
    with pytest.raises(PlayerInputError):
        player_db.delete_player(conn, 2)
    conn.close()

    newest = _lineups(db_path)[0].source_id
    response = test_client.post(f"/arena/order/observations/{newest}/delete", follow_redirects=False)
    assert response.headers["location"] == "/arena/order?status=deleted"
    assert len(_lineups(db_path)) == 1
    assert "前後が矛盾している人たち" not in test_client.get("/arena/order").text
    assert test_client.post(f"/arena/order/observations/{newest}/delete").status_code == 404


@pytest.mark.parametrize(
    "names, message",
    [
        (["", "架空1", "架空2"], "1番目(部屋主)を入力してください"),
        (["架空0", "架空1"], "並びは部屋主を含めて3〜8人で入力してください"),
        (["架空0", "架空1", "だれか"], "プレイヤーDBに無い名前があります: だれか"),
        (["架空0", "架空1", "架空1"], "同じプレイヤーが2か所に入っています"),
    ],
)
def test_record_rejects_bad_input_and_keeps_it(client, names, message):
    test_client, db_path = client
    response = test_client.post("/arena/order/observations", data={"p": names})
    assert response.status_code == 400
    assert message in response.text
    assert f'value="{names[1]}"' in response.text
    assert _lineups(db_path) == []


def test_predict_page(client):
    test_client, _ = client
    test_client.post("/arena/order/observations", data={"p": ["架空0", "架空1", "架空2", "架空3"]})
    # 部屋主は架空3(本来は一番後ろ)。架空2・架空1は逆順に入力、未登録の名前とデータの無い人も混ぜる
    page = test_client.get("/arena/order", params={"p": ["架空3", "架空2", "だれか", "架空1", "架空9"]}).text
    names = ["架空3", "架空1", "架空2", "だれか", "架空9"]
    positions = [page.index(f'<span class="arena-order-name">{name}</span>') for name in names]
    assert positions == sorted(positions)
    assert "部屋主(固定)" in page and "プレイヤーDBに無い名前" in page and "データなし" in page
    assert 'id="arena-order-transfer"' in page  # アリーナ集計へ渡すボタン
    assert "arena-order-node-marked" in page
    # エイリアスで入れた人は正式な名前を添える
    assert "← 架空2" in test_client.get("/arena/order", params={"p": ["架空0", "みっつめ"]}).text


def test_path_between_two_players(client):
    test_client, _ = client
    test_client.post("/arena/order/observations", data={"p": ["架空0", "架空1", "架空2", "架空3"]})
    test_client.post("/arena/order/observations", data={"p": ["架空0", "架空7", "架空8"]})
    assert "架空1 → 架空2 → 架空3" in test_client.get("/arena/order?a=2&b=4").text
    assert "架空1 → 架空2 → 架空3" in test_client.get("/arena/order?a=4&b=2").text  # 逆に選んでも前の人から出す
    assert "架空1と架空7の前後は、まだ分かっていません。" in test_client.get("/arena/order?a=2&b=8").text
