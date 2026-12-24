"""Issue #553: アリーナ(チーム分け・勝数と順位・レート計算・シーズン・セッションの保存)のテスト。

名前はすべて架空のもの(実在のプレイヤーをテストに書かない)。レートの期待値は実装の出力を
写さず、式(K × (勝数 − 期待勝数))から手で求めた値を書いている。
"""

from datetime import date, datetime, timedelta
from itertools import combinations

import pytest

from nss_tracker.arena import core
from nss_tracker.arena.core import ArenaInputError, SeasonPeriod, SessionResult
from nss_tracker.database import arena as arena_db
from nss_tracker.database import players as player_db
from nss_tracker.database.db import connect
from nss_tracker.players import PlayerInput, PlayerInputError
from nss_tracker.timeutil import JST

_HELD_AT = datetime(2026, 12, 20, 21, 0, tzinfo=JST)
_ALL_BLUE = [core.BLUE] * core.TOTAL_ROUNDS
# 全ラウンド青が勝ったときの勝数 = 各スロットが青に入るラウンドの数(表から手で数えた値)
_BLUE_ROUNDS_PER_SLOT = [14, 6, 6, 6, 6, 6, 6, 6]


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "arena.db")
    yield connection
    connection.close()


def _players(conn, count=8, prefix="架空"):
    return [player_db.create_player(conn, PlayerInput(f"{prefix}{index}", None, None, None)) for index in range(count)]


# --- チーム分け・勝数・順位 ---


def test_every_round_splits_into_four_blue_and_four_orange():
    for round_no in range(1, core.TOTAL_ROUNDS + 1):
        teams = [core.team_of(round_no, slot) for slot in range(core.SLOT_COUNT)]
        assert teams.count(core.BLUE) == 4
        assert teams.count(core.ORANGE) == 4
        assert teams[0] == core.BLUE  # 部屋主は常に青


def test_every_pair_is_teammates_six_times_and_opponents_eight_times():
    for a, b in combinations(range(core.SLOT_COUNT), 2):
        together = sum(
            core.team_of(round_no, a) == core.team_of(round_no, b) for round_no in range(1, core.TOTAL_ROUNDS + 1)
        )
        assert together == 6, (a, b)


def test_team_of_rejects_out_of_range():
    with pytest.raises(ValueError):
        core.team_of(15, 0)
    with pytest.raises(ValueError):
        core.team_of(1, 8)


def test_count_wins_all_blue():
    assert core.count_wins(_ALL_BLUE) == _BLUE_ROUNDS_PER_SLOT


def test_count_wins_skips_rounds_not_entered():
    # 1ラウンド目は青(スロット0〜3)、2ラウンド目はオレンジ(スロット1,3,5,7)、残りは未入力
    assert core.count_wins([core.BLUE, core.ORANGE, 0]) == [1, 2, 1, 2, 0, 1, 0, 1]


def test_rank_by_wins_ties_share_rank_and_skip():
    assert core.rank_by_wins([14, 6, 6, 6, 6, 6, 6, 6]) == [1, 2, 2, 2, 2, 2, 2, 2]
    assert core.rank_by_wins([9, 9, 7, 7, 7, 5, 6, 6]) == [1, 1, 3, 3, 3, 8, 6, 6]


def test_validate_session():
    core.validate_session(list(range(8)), _ALL_BLUE)
    with pytest.raises(ArenaInputError):
        core.validate_session(list(range(7)), _ALL_BLUE)
    with pytest.raises(ArenaInputError):
        core.validate_session([0, 1, 2, 3, 4, 5, 6, None], _ALL_BLUE)
    with pytest.raises(ArenaInputError):
        core.validate_session([0, 1, 2, 3, 4, 5, 6, 6], _ALL_BLUE)
    with pytest.raises(ArenaInputError):
        core.validate_session(list(range(8)), _ALL_BLUE[:13])
    with pytest.raises(ArenaInputError):
        core.validate_session(list(range(8)), _ALL_BLUE[:13] + [0])


# --- レート ---


def test_rate_session_equal_ratings():
    # 全員1500なら期待勝数は14×0.5=7。14勝は+16×7=112、6勝は16×(6−7)=−16
    ratings = {slot: 1500.0 for slot in range(8)}
    wins = dict(enumerate(_BLUE_ROUNDS_PER_SLOT))
    result = core.rate_session(ratings, wins)
    assert result[0] == pytest.approx(1612.0)
    assert all(result[slot] == pytest.approx(1484.0) for slot in range(1, 8))
    assert sum(result.values()) == pytest.approx(1500.0 * 8)


def test_rate_session_uses_average_of_others():
    # 1900と1500の2人が7勝ずつ。1900側の期待勝数は14/(1+10^-1)=12.7272…、差は−5.7272…×16=−91.636…
    result = core.rate_session({"high": 1900.0, "low": 1500.0}, {"high": 7, "low": 7})
    assert result["high"] == pytest.approx(1900.0 - 16 * (140 / 11 - 7))
    assert result["low"] == pytest.approx(1500.0 + 16 * (7 - 14 / 11))


def test_rate_session_never_goes_below_zero_and_single_player_unchanged():
    assert core.rate_session({"a": 10.0, "b": 10.0}, {"a": 0, "b": 14})["a"] == 0.0
    assert core.rate_session({"a": 1234.0}, {"a": 14}) == {"a": 1234.0}


def test_replay_applies_sessions_in_held_order_regardless_of_input_order():
    wins = dict(enumerate(_BLUE_ROUNDS_PER_SLOT))
    first = SessionResult(2, _HELD_AT, wins)
    second = SessionResult(1, _HELD_AT + timedelta(days=1), {slot: 7 for slot in range(8)})
    standings = core.replay([second, first])
    # 1回目で0番が1612、他が1484。2回目は全員7勝なので、高い0番が下がり他が上がる
    assert [point.session_id for point in standings[0].history] == [2, 1]
    assert standings[0].history[0].rating == pytest.approx(1612.0)
    assert standings[0].rating < 1612.0
    assert standings[1].rating > 1484.0
    assert standings[0].sessions == 2
    assert standings[0].round_wins == 21
    assert standings[0].rounds == 28
    assert standings[0].last_played_at == _HELD_AT + timedelta(days=1)


def test_replay_new_player_starts_from_default():
    standings = core.replay([SessionResult(1, _HELD_AT, {slot: 7 for slot in range(8)})])
    assert all(standing.rating == pytest.approx(core.DEFAULT_RATING) for standing in standings.values())


# --- シーズンの期間 ---


def test_validate_season_period():
    others = [SeasonPeriod(1, date(2026, 1, 1), date(2026, 3, 31)), SeasonPeriod(2, date(2026, 4, 1), None)]
    # 自分自身とは比べない
    core.validate_season_period(SeasonPeriod(1, date(2026, 1, 1), date(2026, 3, 30)), others)
    with pytest.raises(ArenaInputError):
        core.validate_season_period(SeasonPeriod(1, date(2026, 2, 1), date(2026, 1, 31)), others)
    with pytest.raises(ArenaInputError):
        core.validate_season_period(SeasonPeriod(1, date(2026, 1, 1), date(2026, 4, 1)), others)
    # 終了日の無いシーズンはずっと続くものとして比べる
    with pytest.raises(ArenaInputError):
        core.validate_season_period(SeasonPeriod(3, date(2027, 1, 1), date(2027, 1, 31)), others)
    with pytest.raises(ArenaInputError):
        core.validate_season_period(SeasonPeriod(3, date(2025, 12, 1), None), others)
    core.validate_season_period(SeasonPeriod(3, date(2025, 12, 1), date(2025, 12, 31)), others)


def test_next_season_dates():
    today = date(2026, 12, 24)
    assert core.next_season_dates(None, today) == (None, today)
    assert core.next_season_dates(date(2026, 12, 1), today) == (date(2026, 12, 23), today)
    # 今のシーズンが今日始まったばかりなら、今日で終えて明日から
    assert core.next_season_dates(today, today) == (today, date(2026, 12, 25))


# --- DB: シーズン ---


def test_first_season_is_created_once(conn):
    season = arena_db.ensure_first_season(conn, date(2026, 12, 24))
    assert (season.name, season.start_date, season.end_date, season.is_active) == ("Season1", date(2026, 12, 24), None, True)
    assert arena_db.ensure_first_season(conn, date(2026, 12, 25)).id == season.id
    assert len(arena_db.fetch_seasons(conn)) == 1


def test_start_new_season_closes_the_active_one(conn):
    first = arena_db.start_new_season(conn, date(2026, 12, 1))
    second = arena_db.start_new_season(conn, date(2026, 12, 24))
    first = arena_db.fetch_season(conn, first.id)
    assert (first.is_active, first.end_date) == (False, date(2026, 12, 23))
    assert (second.name, second.is_active, second.start_date) == ("Season2", True, date(2026, 12, 24))
    assert arena_db.fetch_active_season(conn).id == second.id
    assert [season.id for season in arena_db.fetch_seasons(conn)] == [second.id, first.id]


def test_set_active_season_keeps_exactly_one_active(conn):
    first = arena_db.start_new_season(conn, date(2026, 12, 1))
    arena_db.start_new_season(conn, date(2026, 12, 24))
    arena_db.set_active_season(conn, first.id)
    assert [season.is_active for season in arena_db.fetch_seasons(conn)] == [False, True]


def test_ensure_first_season_does_not_create_when_none_is_active(conn):
    season = arena_db.start_new_season(conn, date(2026, 12, 1))
    conn.execute("UPDATE arena_seasons SET is_active = 0 WHERE id = ?", (season.id,))
    conn.commit()
    with pytest.raises(ArenaInputError):
        arena_db.ensure_first_season(conn)


def test_update_season_rejects_overlap_and_blank_name(conn):
    first = arena_db.start_new_season(conn, date(2026, 12, 1))
    second = arena_db.start_new_season(conn, date(2026, 12, 24))
    with pytest.raises(ArenaInputError):
        arena_db.update_season(conn, first.id, "前期", date(2026, 12, 1), date(2026, 12, 24))
    with pytest.raises(ArenaInputError):
        arena_db.update_season(conn, first.id, "  ", date(2026, 12, 1), date(2026, 12, 23))
    arena_db.update_season(conn, first.id, "前期", date(2026, 11, 1), date(2026, 12, 20))
    updated = arena_db.fetch_season(conn, first.id)
    assert (updated.name, updated.start_date, updated.end_date) == ("前期", date(2026, 11, 1), date(2026, 12, 20))
    assert arena_db.fetch_season(conn, second.id).start_date == date(2026, 12, 24)


def test_delete_season_only_latest_inactive_without_sessions(conn):
    first = arena_db.start_new_season(conn, date(2026, 12, 1))
    second = arena_db.start_new_season(conn, date(2026, 12, 24))
    with pytest.raises(ArenaInputError):  # 進行中
        arena_db.delete_season(conn, second.id)
    with pytest.raises(ArenaInputError):  # 最新ではない
        arena_db.delete_season(conn, first.id)
    arena_db.set_active_season(conn, first.id)
    arena_db.save_session(conn, second.id, _HELD_AT, _players(conn), _ALL_BLUE)
    with pytest.raises(ArenaInputError):  # セッションがある
        arena_db.delete_season(conn, second.id)
    arena_db.delete_session(conn, arena_db.fetch_sessions(conn)[0].id)
    arena_db.delete_season(conn, second.id)
    assert [season.id for season in arena_db.fetch_seasons(conn)] == [first.id]


# --- DB: セッション ---


def test_save_and_fetch_session(conn):
    season = arena_db.ensure_first_season(conn)
    player_ids = _players(conn)
    session_id = arena_db.save_session(conn, season.id, _HELD_AT, player_ids, _ALL_BLUE, memo="  練習  ")
    session = arena_db.fetch_session(conn, session_id)
    assert session.held_at == _HELD_AT
    assert session.memo == "練習"
    assert session.winners == tuple(_ALL_BLUE)
    assert [player.player_id for player in session.players] == player_ids
    assert [player.wins for player in session.players] == _BLUE_ROUNDS_PER_SLOT
    assert [player.rank for player in session.players] == [1, 2, 2, 2, 2, 2, 2, 2]
    assert session.host.name == "架空0"
    assert arena_db.fetch_season(conn, season.id).session_count == 1


def test_save_session_rejects_bad_input_without_writing(conn):
    season = arena_db.ensure_first_season(conn)
    player_ids = _players(conn)
    with pytest.raises(ArenaInputError):
        arena_db.save_session(conn, season.id, _HELD_AT, player_ids[:7] + [player_ids[0]], _ALL_BLUE)
    with pytest.raises(ArenaInputError):
        arena_db.save_session(conn, season.id, _HELD_AT, player_ids[:7] + [99999], _ALL_BLUE)
    with pytest.raises(ArenaInputError):
        arena_db.save_session(conn, season.id + 1, _HELD_AT, player_ids, _ALL_BLUE)
    assert arena_db.fetch_sessions(conn) == []


def test_fetch_sessions_newest_first_and_by_season(conn):
    first = arena_db.start_new_season(conn, date(2026, 12, 1))
    second = arena_db.start_new_season(conn, date(2026, 12, 24))
    player_ids = _players(conn)
    old = arena_db.save_session(conn, first.id, _HELD_AT, player_ids, _ALL_BLUE)
    new = arena_db.save_session(conn, second.id, _HELD_AT + timedelta(days=5), player_ids, _ALL_BLUE)
    # 後から保存しても、開催日時が古ければ後ろに並ぶ
    older = arena_db.save_session(conn, first.id, _HELD_AT - timedelta(days=1), player_ids, _ALL_BLUE)
    assert [session.id for session in arena_db.fetch_sessions(conn)] == [new, old, older]
    assert [session.id for session in arena_db.fetch_sessions(conn, first.id)] == [old, older]


def test_update_session_memo(conn):
    season = arena_db.ensure_first_season(conn)
    session_id = arena_db.save_session(conn, season.id, _HELD_AT, _players(conn), _ALL_BLUE)
    arena_db.update_session_memo(conn, session_id, "あとで書いたメモ")
    assert arena_db.fetch_session(conn, session_id).memo == "あとで書いたメモ"
    with pytest.raises(ValueError):
        arena_db.update_session_memo(conn, session_id + 1, "x")


# --- DB: レート ---


def test_standings_per_season_and_all_time(conn):
    first = arena_db.start_new_season(conn, date(2026, 12, 1))
    second = arena_db.start_new_season(conn, date(2026, 12, 24))
    player_ids = _players(conn)
    arena_db.save_session(conn, first.id, _HELD_AT, player_ids, _ALL_BLUE)
    arena_db.save_session(conn, second.id, _HELD_AT + timedelta(days=5), player_ids, _ALL_BLUE)
    host = player_ids[0]
    # シーズンごとのレートは、そのシーズンのセッションだけで初期値から求める
    assert arena_db.fetch_standings(conn, first.id)[host].rating == pytest.approx(1612.0)
    assert arena_db.fetch_standings(conn, second.id)[host].rating == pytest.approx(1612.0)
    all_time = arena_db.fetch_standings(conn)[host]
    assert all_time.sessions == 2
    assert all_time.round_wins == 28
    assert 1612.0 < all_time.rating < 1724.0  # 2回目は格上として当たるため、上がり幅が小さくなる


def test_deleting_a_session_reverts_the_ratings(conn):
    season = arena_db.ensure_first_season(conn)
    player_ids = _players(conn)
    session_id = arena_db.save_session(conn, season.id, _HELD_AT, player_ids, _ALL_BLUE)
    assert arena_db.fetch_standings(conn)[player_ids[0]].rating == pytest.approx(1612.0)
    arena_db.delete_session(conn, session_id)
    assert arena_db.fetch_standings(conn) == {}
    assert conn.execute("SELECT COUNT(*) FROM arena_rounds").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM arena_session_players").fetchone()[0] == 0


def test_player_in_a_session_cannot_be_deleted(conn):
    season = arena_db.ensure_first_season(conn)
    player_ids = _players(conn)
    session_id = arena_db.save_session(conn, season.id, _HELD_AT, player_ids, _ALL_BLUE)
    with pytest.raises(PlayerInputError):
        player_db.delete_player(conn, player_ids[0])
    arena_db.delete_session(conn, session_id)
    player_db.delete_player(conn, player_ids[0])


# --- Issue #556: プレイヤーごとの戦績・相性 ---


def test_player_details_counts_team_rounds_and_ranks():
    # 全ラウンド青が勝つ: スロット0は14勝で1位、スロット1は青の6ラウンドだけ勝つ
    lineup = core.SessionLineup(list(range(10, 18)), [core.BLUE] * core.TOTAL_ROUNDS)
    host = core.player_details(10, [lineup]).stats
    assert (host.sessions, host.firsts, host.average_rank) == (1, 1, 1.0)
    assert (host.blue_rounds, host.blue_wins, host.orange_rounds) == (14, 14, 0)
    other = core.player_details(11, [lineup]).stats
    assert (other.blue_rounds, other.blue_wins, other.orange_rounds, other.orange_wins) == (6, 6, 8, 0)
    assert (other.firsts, other.average_rank, other.rounds, other.round_wins) == (0, 2.0, 14, 6)


def test_player_details_affinity_is_from_own_point_of_view():
    lineup = core.SessionLineup(list(range(10, 18)), [core.BLUE] * core.TOTAL_ROUNDS)
    details = core.player_details(11, [lineup, lineup])
    # 部屋主とは味方で6ラウンド×2(すべて勝ち)、相手で8ラウンド×2(すべて負け)
    assert (details.partners[10].rounds, details.partners[10].wins) == (12, 12)
    assert (details.rivals[10].rounds, details.rivals[10].wins) == (16, 0)
    assert all(item.rounds == 12 for item in details.partners.values())
    assert all(item.rounds == 16 for item in details.rivals.values())
    assert details.best_partners()[0].player_id == 10
    # 相手のときに一度も勝てていない部屋主が先頭。出すのは3人まで
    worst = details.worst_rivals()
    assert worst[0].player_id == 10 and len(worst) == core.AFFINITY_TOP_COUNT


def test_player_details_ignores_sessions_without_the_player_and_short_affinities():
    lineup = core.SessionLineup(list(range(10, 18)), [core.BLUE] * 4 + [0] * 10)
    details = core.player_details(99, [lineup])
    assert details.stats.sessions == 0 and details.stats.average_rank is None
    # 4ラウンドだけのセッション: 一緒に遊んだラウンドが5未満の相手は相性に出さない
    details = core.player_details(10, [lineup])
    assert max(item.rounds for item in details.partners.values()) < core.AFFINITY_MIN_ROUNDS
    assert details.best_partners() == [] and details.worst_rivals() == []
