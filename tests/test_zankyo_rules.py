"""Issue #522: 大会「残響」のHPの計算のテスト。期待値はルールの文章から手で計算したもの。"""

from dataclasses import replace

import pytest

from nss_tracker.players import PeakRank
from nss_tracker.tournaments.zankyo_01 import rules
from nss_tracker.tournaments.zankyo_01.rules import RULES, GoalInput, MatchInput, calc_bouts

_NO = {"mine": None, "opponent": None}


def _rank(value, tier="∞"):
    return PeakRank(tier, value)


def _goal(side, rank=45, **kwargs):
    return GoalInput(key="g", side=side, rank=_rank(rank) if rank is not None else None, **kwargs)


def _own(done_by):
    """done_byがしたオウンゴール(点は相手に入る)。"""
    return GoalInput(key="o", side=rules.other_side(done_by), own_goal=True)


def _match(*goals, items=None, legs=None, **kwargs):
    return MatchInput(key="m", goals=goals, items={**_NO, **(items or {})}, legs=legs or {}, **kwargs)


def _only(*matches, rule=RULES):
    bouts = calc_bouts(list(matches), rule)
    assert len(bouts) == 1
    return bouts[0]


@pytest.mark.parametrize(
    ("rank", "damage"),
    [
        (_rank(49), 10), (_rank(40), 10), (_rank(39), 15), (_rank(30), 15), (_rank(29), 20), (_rank(20), 20),
        (_rank(19), 25), (_rank(10), 25), (_rank(9), 30), (_rank(0), 30), (_rank(9, "S"), 35), (_rank(5, "B"), 35),
        (None, None),
    ],
)  # fmt: skip
def test_damage_by_peak_rank(rank, damage):
    assert rules.base_damage(rank) == damage


def test_hp_carries_over_matches():
    bout = _only(_match(_goal("mine", 45), _goal("opponent", 25)), _match(_goal("mine", 5)))
    assert bout.matches[0].hp_after == {"mine": 80, "opponent": 90}
    assert bout.hp == {"mine": 80, "opponent": 60}
    assert bout.winner is None


def test_zero_hp_ends_the_bout_and_ignores_later_goals():
    s_rank = GoalInput(key="s", side="mine", rank=_rank(5, "S"))
    bout = _only(_match(s_rank, s_rank, s_rank, _goal("opponent", 45)))
    assert bout.hp == {"mine": 100, "opponent": 0}
    assert (bout.winner, bout.win_reason) == ("mine", "相手のHPが0")
    assert bout.matches[0].goals[-1].ignored


def test_match_after_decision_starts_next_bout_from_100():
    s_rank = GoalInput(key="s", side="mine", rank=_rank(5, "S"))
    first, second = calc_bouts([_match(s_rank, s_rank, s_rank), _match(_goal("opponent"))])
    assert first.winner == "mine"
    assert (second.number, second.matches[0].number, second.hp) == (2, 1, {"mine": 90, "opponent": 100})


def test_more_hp_after_five_matches_wins():
    bout = _only(_match(_goal("mine")), *[_match() for _ in range(4)])
    assert (bout.winner, bout.win_reason) == ("mine", "5試合終了時の残りHP")


def test_unfinished_fifth_match_is_not_decided():
    bout = _only(_match(_goal("mine")), *[_match() for _ in range(3)], _match(finished=False))
    assert bout.winner is None


def test_tie_goes_to_sudden_death_and_first_goal_wins():
    matches = [_match() for _ in range(5)]
    assert _only(*matches).winner is None
    bout = _only(*matches, _match(_goal("opponent"), _goal("mine")))
    assert bout.matches[5].sudden_death
    assert (bout.winner, bout.hp) == ("opponent", {"mine": 100, "opponent": 100})
    assert _only(*matches, _match(_own("mine"))).winner == "opponent"


def test_more_leg_bands_reduce_damage_taken():
    legs = {"mine": 2, "opponent": 1}
    bout = _only(_match(_goal("opponent", 35), _goal("mine", 35), legs=legs))
    assert bout.hp == {"mine": 88, "opponent": 85}  # 15×0.8=12 / 15のまま
    same = _only(_match(_goal("opponent", 35), legs={"mine": 2, "opponent": 2}))
    assert same.hp["mine"] == 85


def test_own_goal_damage_grows_within_a_match_and_resets():
    bout = _only(_match(_own("mine"), _own("mine"), _own("opponent"), _own("mine")), _match(_own("mine")))
    assert bout.matches[0].hp_after == {"mine": 100 - 10 - 15 - 20, "opponent": 90}
    assert bout.hp["mine"] == 45


def test_attack_item_adds_10_for_one_match_but_not_own_goals():
    bout = _only(_match(_goal("mine", 45), _own("opponent"), items={"mine": "attack"}), _match(_goal("mine", 45)))
    assert bout.matches[0].hp_after["opponent"] == 100 - 20 - 10
    assert bout.hp["opponent"] == 60


@pytest.mark.parametrize(("before", "damage"), [(True, 16), (False, 18)])
def test_attack_item_and_reduction_order(before, damage):
    match = _match(_goal("mine", 45), items={"mine": "attack"}, legs={"opponent": 1})
    assert _only(match, rule=replace(RULES, attack_before_reduction=before)).hp["opponent"] == 100 - damage


@pytest.mark.parametrize(("reduced", "damage"), [(True, 8), (False, 10)])
def test_own_goal_reduction_can_be_switched(reduced, damage):
    match = _match(_own("mine"), legs={"mine": 1})
    assert _only(match, rule=replace(RULES, own_goal_reduced=reduced)).hp["mine"] == 100 - damage


def test_heal_item_heals_per_goal_and_clean_sheet():
    hurt = _match(_goal("opponent", 25), _goal("opponent", 25))
    bout = _only(hurt, _match(_goal("mine"), items={"mine": "heal"}))
    assert bout.matches[1].goals[0].healed == 10
    assert bout.matches[1].clean_sheet_heal == {"mine": 10}
    assert bout.hp == {"mine": 80, "opponent": 90}


def test_heal_is_capped_at_100_and_own_goal_breaks_clean_sheet():
    assert _only(_match(_goal("mine"), items={"mine": "heal"})).hp["mine"] == 100
    match = _match(_goal("mine"), items={"mine": "heal"})
    assert _only(match, rule=replace(RULES, cap_hp=False)).hp["mine"] == 120
    own = _match(_own("mine"), items={"mine": "heal"})
    assert _only(own).hp["mine"] == 90
    assert _only(own, rule=replace(RULES, own_goal_breaks_clean_sheet=False)).hp["mine"] == 100


def test_opponents_own_goal_does_not_heal():
    hurt = _match(_goal("opponent", 25))
    bout = _only(hurt, _match(_own("opponent"), _goal("opponent", 45), items={"mine": "heal"}))
    assert bout.hp["mine"] == 70


def test_clean_sheet_heal_waits_for_the_end_of_the_match():
    hurt = _match(_goal("opponent", 25))
    assert _only(hurt, _match(items={"mine": "heal"}, finished=False)).hp["mine"] == 80
    assert _only(hurt, _match(items={"mine": "heal"})).hp["mine"] == 90


def test_golden_ball_counts_once_by_default():
    match = _match(_goal("mine", 35, points=2))
    assert _only(match).hp["opponent"] == 85
    assert _only(match, rule=replace(RULES, damage_per_point=True)).hp["opponent"] == 70


def test_item_reuse_is_warned():
    used = _match(items={"mine": "attack"})
    assert _only(used, _match(items={"mine": "attack"})).matches[1].warnings
    assert _only(used, _match(items={"mine": "heal"})).matches[1].warnings
    assert not _only(used, _match(items={"opponent": "attack"})).matches[1].warnings


def test_available_items():
    assert rules.available_items(None, "mine") == {"attack", "heal"}
    bout = _only(_match(items={"mine": "attack"}))
    assert rules.available_items(bout, "mine") == set()
    assert rules.available_items(bout, "opponent") == {"attack", "heal"}
    assert rules.available_items(bout, "mine", replace(RULES, single_item_per_bout=False)) == {"heal"}
    assert rules.available_items(_only(*[_match() for _ in range(5)]), "mine") == set()


def test_room_drop_restores_only_the_guests_item_and_counts_as_a_match():
    dropped = _match(
        _goal("mine"), items={"mine": "attack", "opponent": "heal"}, incident=rules.INCIDENT_DROP_HOST_MINE
    )
    bout = _only(dropped)
    assert bout.match_count == 1
    assert bout.items_used == {"mine": {"attack": 1}, "opponent": {}}
    assert bout.hp["opponent"] == 80
    assert _only(dropped, rule=replace(RULES, keep_damage_on_drop=False)).hp["opponent"] == 100


def test_forfeit_decides_the_bout():
    bout = _only(_match(incident=rules.INCIDENT_FORFEIT_MINE))
    assert bout.winner == "opponent"


def test_unknown_side_or_rank_is_reported_and_does_no_damage():
    bout = _only(_match(GoalInput(key="a", side=None), _goal("mine", None)))
    assert bout.hp == {"mine": 100, "opponent": 100}
    assert all(goal.problem for goal in bout.matches[0].goals)


def test_uncounted_match_changes_nothing():
    bout = _only(_match(_goal("mine")), _match(_goal("mine"), counted=False), _match(_goal("mine")))
    assert [match.number for match in bout.matches] == [1, None, 2]
    assert bout.hp["opponent"] == 80


def test_manual_new_bout_resets_hp_and_items():
    first, second = calc_bouts([_match(_goal("mine"), items={"mine": "attack"}), _match(starts_new_bout=True)])
    assert first.winner is None
    assert second.hp == {"mine": 100, "opponent": 100}
    assert rules.available_items(second, "mine") == {"attack", "heal"}


def test_open_questions_match_the_document():
    """ページに出す確認事項と、docsの一覧がずれていないこと。"""
    from pathlib import Path

    text = (Path(__file__).parent.parent / "docs" / "tournaments" / "zankyo_01.md").read_text(encoding="utf-8")
    for question, assumption in rules.OPEN_QUESTIONS:
        assert question in text
        assert assumption in text
