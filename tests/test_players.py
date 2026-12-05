"""Issue #517: プレイヤーDB(入力の検証・照合キー・並び順、DB、/playersページ)のテスト。

名前はすべて架空のもの(実在のプレイヤー名をテストに書かない)。
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from nss_tracker import players as player_rules
from nss_tracker.database import players as player_db
from nss_tracker.database.db import connect
from nss_tracker.players import PeakRank, PlayerInput, PlayerInputError
from nss_tracker.web.server import create_app


def _input(name, both=None, leg=None, memo=None):
    return PlayerInput(name, both, leg, memo)


# --- 入力の検証・照合キー -------------------------------------------------


def test_name_key_ignores_width_and_case():
    assert player_rules.name_key("ＡＢＣ") == player_rules.name_key("abc") == player_rules.name_key(" Abc ")
    assert player_rules.name_key("ｶｲ") == player_rules.name_key("カイ")


def test_parse_player_input_accepts_one_rank_only():
    parsed = player_rules.parse_player_input(
        name=" Taro ", both_tier="", both_value="", leg_tier="S", leg_value="９", memo="  "
    )
    assert parsed == PlayerInput("Taro", None, PeakRank("S", 9), None)


def test_parse_player_input_allows_no_rank():
    """Issue #528: 専用部屋の設定画面から最高ランク無しで追加できるよう、どちらも任意にした。"""
    parsed = player_rules.parse_player_input(name="Taro", both_tier="", both_value="", leg_tier="", leg_value="", memo="")
    assert parsed == PlayerInput("Taro", None, None, None)


@pytest.mark.parametrize(
    ("tier", "value", "message"),
    [
        ("∞", "", "数値を入力"),
        ("", "3", "帯を選んで"),
        ("S", "10", "0〜9"),
        ("∞", "50", "0〜49"),
        ("A", "1.5", "整数"),
        ("Z", "1", "帯が正しくありません"),
    ],
)
def test_parse_peak_rank_rejects_invalid_values(tier, value, message):
    with pytest.raises(PlayerInputError, match=message):
        player_rules.parse_peak_rank(tier, value, "両手の最高ランク")


def test_parse_player_input_requires_name():
    with pytest.raises(PlayerInputError, match="名前を入力"):
        player_rules.parse_player_input(name="  ", both_tier="∞", both_value="1", leg_tier="", leg_value="", memo="")


@dataclass
class _Row:
    name: str
    both_hands: Optional[PeakRank]
    leg_band: Optional[PeakRank]


def test_sort_players_orders_by_rank_and_keeps_missing_last():
    rows = [
        _Row("s9", PeakRank("S", 9), None),
        _Row("none", None, PeakRank("A", 1)),
        _Row("inf1", PeakRank("∞", 1), None),
        _Row("a29", PeakRank("A", 29), None),
        _Row("inf45", PeakRank("∞", 45), None),
    ]
    descending = [row.name for row in player_rules.sort_players(rows, "both", descending=True)]
    ascending = [row.name for row in player_rules.sort_players(rows, "both", descending=False)]
    assert descending == ["inf45", "inf1", "s9", "a29", "none"]
    assert ascending == ["a29", "s9", "inf1", "inf45", "none"]


def test_sort_players_by_name_ignores_case():
    rows = [_Row("bob", None, None), _Row("Alice", None, None), _Row("carol", None, None)]
    assert [row.name for row in player_rules.sort_players(rows, "name", descending=False)] == ["Alice", "bob", "carol"]


# --- DB -------------------------------------------------------------------


def test_create_and_fetch_player_with_aliases():
    conn = connect(":memory:")
    player_id = player_db.create_player(conn, _input("Taro", PeakRank("∞", 45), None, "メモ"))
    player_db.add_alias(conn, player_id, "taro_nss")
    player_db.add_alias(conn, player_id, "Tar0", source="ocr")

    player = player_db.fetch_player(conn, player_id)

    assert (player.name, player.both_hands, player.leg_band, player.memo) == ("Taro", PeakRank("∞", 45), None, "メモ")
    assert [(alias.alias, alias.source) for alias in player.aliases] == [("taro_nss", "manual"), ("Tar0", "ocr")]


def test_names_and_aliases_are_unique_across_players():
    conn = connect(":memory:")
    taro = player_db.create_player(conn, _input("Taro", PeakRank("∞", 1)))
    hana = player_db.create_player(conn, _input("Hana", PeakRank("S", 2)))
    player_db.add_alias(conn, taro, "TT")

    with pytest.raises(PlayerInputError, match="既にいます"):
        player_db.create_player(conn, _input("ｔａｒｏ", PeakRank("A", 1)))
    with pytest.raises(PlayerInputError, match="エイリアスに登録"):
        player_db.create_player(conn, _input("tt", PeakRank("A", 1)))
    with pytest.raises(PlayerInputError, match="エイリアスに登録"):
        player_db.add_alias(conn, hana, "ｔｔ")
    with pytest.raises(PlayerInputError, match="既にいます"):
        player_db.add_alias(conn, hana, "TARO")
    with pytest.raises(PlayerInputError, match="名前と同じ"):
        player_db.add_alias(conn, hana, "hana")


def test_update_player_allows_keeping_own_name_and_rejects_others():
    conn = connect(":memory:")
    taro = player_db.create_player(conn, _input("Taro", PeakRank("∞", 1)))
    player_db.create_player(conn, _input("Hana", PeakRank("S", 2)))

    player_db.update_player(conn, taro, _input("TARO", None, PeakRank("A", 3), None))
    assert player_db.fetch_player(conn, taro).name == "TARO"
    with pytest.raises(PlayerInputError, match="既にいます"):
        player_db.update_player(conn, taro, _input("hana", PeakRank("∞", 1)))


def test_find_player_id_by_display_name_uses_name_and_aliases():
    conn = connect(":memory:")
    taro = player_db.create_player(conn, _input("Taro", PeakRank("∞", 1)))
    player_db.add_alias(conn, taro, "タロウ")

    assert player_db.find_player_id_by_display_name(conn, "ＴＡＲＯ") == taro
    assert player_db.find_player_id_by_display_name(conn, "ﾀﾛｳ") == taro
    assert player_db.find_player_id_by_display_name(conn, "unknown") is None


def test_delete_player_removes_aliases():
    conn = connect(":memory:")
    taro = player_db.create_player(conn, _input("Taro", PeakRank("∞", 1)))
    player_db.add_alias(conn, taro, "TT")

    player_db.delete_player(conn, taro)

    assert player_db.fetch_players(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM player_aliases").fetchone()[0] == 0
    # 消したエイリアスは別の人に付け直せる
    hana = player_db.create_player(conn, _input("Hana", PeakRank("S", 2)))
    player_db.add_alias(conn, hana, "TT")


def test_delete_alias_requires_matching_player():
    conn = connect(":memory:")
    taro = player_db.create_player(conn, _input("Taro", PeakRank("∞", 1)))
    hana = player_db.create_player(conn, _input("Hana", PeakRank("S", 2)))
    alias_id = player_db.add_alias(conn, taro, "TT")

    with pytest.raises(ValueError):
        player_db.delete_alias(conn, hana, alias_id)
    player_db.delete_alias(conn, taro, alias_id)
    assert player_db.fetch_player(conn, taro).aliases == ()


def test_schema_allows_player_without_any_rank():
    """Issue #528: 最高ランクはどちらも任意。帯と数値の片方だけは引き続き弾く。"""
    conn = connect(":memory:")
    conn.execute("INSERT INTO players (name, name_key, created_at, updated_at) VALUES ('x', 'x', 'now', 'now')")
    with pytest.raises(Exception):
        conn.execute(
            "INSERT INTO players (name, name_key, both_rank_tier, created_at, updated_at) "
            "VALUES ('y', 'y', 'S', 'now', 'now')"
        )


# --- /players ページ --------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path):
    db_path = tmp_path / "test.db"
    return TestClient(create_app(db_path)), db_path


def test_players_page_creates_player_and_keeps_sort(client):
    test_client, db_path = client
    response = test_client.post(
        "/players",
        data={"name": "Taro", "both_tier": "∞", "both_value": "45", "memo": "", "sort": "leg", "dir": "asc"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/players?sort=leg&dir=asc&open=1&status=created"
    page = test_client.get(response.headers["location"])
    assert "Taro" in page.text and "∞45" in page.text
    assert '<details class="pl-player" id="player-1" open>' in page.text


def test_players_page_shows_error_and_keeps_input(client):
    test_client, _ = client
    response = test_client.post(
        "/players", data={"name": "Taro", "both_tier": "∞", "both_value": "", "leg_tier": "", "leg_value": ""}
    )

    assert response.status_code == 400
    assert "両手の最高ランクの数値を入力してください" in response.text
    assert 'value="Taro"' in response.text
    assert '<form class="pl-edit-form pl-add-form" id="pl-add-form" method="post" action="/players">' in response.text


def test_players_page_sorts_by_rank_order(client):
    test_client, db_path = client
    conn = connect(db_path)
    for name, both in [("Low", PeakRank("S", 9)), ("High", PeakRank("∞", 1)), ("NoBoth", None)]:
        player_db.create_player(conn, _input(name, both, PeakRank("A", 1)))
    conn.close()

    page = test_client.get("/players?sort=both&dir=desc").text

    assert page.index("High") < page.index("Low") < page.index("NoBoth")


def test_players_page_marks_ocr_aliases_and_memo(client):
    test_client, db_path = client
    conn = connect(db_path)
    taro = player_db.create_player(conn, _input("Taro", PeakRank("∞", 1), memo="キャプテン"))
    player_db.add_alias(conn, taro, "Tar0", source="ocr")
    conn.close()

    page = test_client.get("/players").text

    assert "OCR 1" in page
    assert 'aria-label="メモあり"' in page
    # メモの本文は一覧の行(summary)には出さず、開いたときの入力欄にだけ出す
    summary = page[page.index("<summary") : page.index("</summary>")]
    assert "キャプテン" not in summary


def test_players_page_alias_and_delete_flow(client):
    test_client, db_path = client
    conn = connect(db_path)
    taro = player_db.create_player(conn, _input("Taro", PeakRank("∞", 1)))
    conn.close()

    added = test_client.post(f"/players/{taro}/aliases", data={"alias": "TT"}, follow_redirects=False)
    assert added.status_code == 303
    duplicate = test_client.post(f"/players/{taro}/aliases", data={"alias": "taro"})
    assert duplicate.status_code == 400 and "名前と同じ" in duplicate.text

    conn = connect(db_path)
    alias_id = player_db.fetch_player(conn, taro).aliases[0].id
    conn.close()
    assert test_client.post(f"/players/{taro}/aliases/{alias_id}/delete", follow_redirects=False).status_code == 303
    assert test_client.post(f"/players/{taro}/delete", follow_redirects=False).status_code == 303
    assert test_client.post(f"/players/{taro}/delete", follow_redirects=False).status_code == 404


def test_admin_links_to_players_page(client):
    test_client, _ = client
    assert 'href="/players"' in test_client.get("/admin").text
