"""大会「残響」のルールによるHPの計算(Issue #522)。DBにもWebにも依存しない純粋な処理。

主催者のページのルール(2026/12/03 07:18更新版):
- 両チームHP100で始まり、1対戦は最大5試合。HPは試合をまたいで引き継ぐ
- 得点すると相手にダメージ。得点者の最高ランクが低いほど大きい(DAMAGE_BY_RANK)。
  レッグバンドで出る人はレッグバンドの最高ランクを使う(ユーザー確認済み)
- 相手のHPを0にしたら勝ち。5試合で残りHPが多い方の勝ち。同じなら6試合目を行い、先に得点した
  チームの勝ち
- レッグバンドの人数が相手より多いチームは、受けるダメージが20%減る
- オウンゴールは、したチームが10ダメージを受け、回数が増えるごとに+5。回数は試合ごとに
  戻る(ユーザー確認済み)。アイテムの効果は対象外
- アイテム(1対戦中1試合のみ): 攻撃増加=その試合の与えるダメージ+10、体力回復=その試合の
  1ゴールごとに10回復、無失点ならさらに+10
- 部屋が落ちた試合も1試合と数える。部屋主のチームのアイテムは消費、相手のアイテムは復活。
  部屋主でないチームが全員落ちたら、そのチームの敗退

ルールの文章だけでは決められない点は`Rules`の項目にしてあり、仮の解釈を既定値にしている。
主催者に確認できたら`RULES`の値を変える(過去の対戦も新しい解釈で計算し直される)。確認する点の
一覧は`OPEN_QUESTIONS`(HPのページに出す)とdocs/tournaments/zankyo_01.md。

計算はcalc_bouts()に試合を順番に渡すだけで、途中の値は保存しない。得点者を直す・アイテムを
入れ直すと、その対戦の全試合が計算し直される。
"""

from dataclasses import dataclass, field
from typing import Optional

from nss_tracker.players import PeakRank

SIDES = ("mine", "opponent")

ITEM_ATTACK = "attack"
ITEM_HEAL = "heal"
ITEMS = {ITEM_ATTACK: "攻撃増加", ITEM_HEAL: "体力回復"}

INITIAL_HP = 100
MAX_MATCHES = 5
ATTACK_BONUS = 10
HEAL_PER_GOAL = 10
CLEAN_SHEET_HEAL = 10
OWN_GOAL_BASE = 10
OWN_GOAL_STEP = 5
LEG_BAND_REDUCTION_PERCENT = 20

# ∞帯は数値の下限ごと(高い順)。S以下は一律
DAMAGE_BY_RANK = ((40, 10), (30, 15), (20, 20), (10, 25), (0, 30))
DAMAGE_BELOW_INFINITY = 35

INCIDENT_DROP_HOST_MINE = "drop_host_mine"
INCIDENT_DROP_HOST_OPPONENT = "drop_host_opponent"
INCIDENT_FORFEIT_MINE = "forfeit_mine"
INCIDENT_FORFEIT_OPPONENT = "forfeit_opponent"
INCIDENTS = {
    INCIDENT_DROP_HOST_MINE: "部屋が落ちた(部屋主: 自チーム)",
    INCIDENT_DROP_HOST_OPPONENT: "部屋が落ちた(部屋主: 相手)",
    INCIDENT_FORFEIT_MINE: "自チームの敗退(全員落ちた)",
    INCIDENT_FORFEIT_OPPONENT: "相手の敗退(全員落ちた)",
}


@dataclass(frozen=True)
class Rules:
    """主催者に確認する点の解釈。既定値は仮の解釈。"""

    damage_per_point: bool = False  # Trueならゴールデンボール(2点)はダメージ・回復も2倍
    single_item_per_bout: bool = True  # 1対戦で攻撃増加・体力回復のどちらか片方だけ
    attack_before_reduction: bool = True  # 攻撃増加の+10をしてから20%減らす
    own_goal_reduced: bool = True  # オウンゴールの被ダメージにもレッグバンドの20%減が効く
    cap_hp: bool = True  # 回復しても100を超えない
    heal_immediately: bool = True  # 1ゴールごとの回復はゴールの瞬間(Falseなら試合後にまとめて)
    own_goal_breaks_clean_sheet: bool = True  # オウンゴールだけの失点でも無失点とみなさない
    keep_damage_on_drop: bool = True  # 部屋が落ちた試合の、それまでのダメージ・回復を残す


RULES = Rules()

# 主催者に確認する点(確認する点, 仮の解釈)。docs/tournaments/zankyo_01.mdと揃える
OPEN_QUESTIONS = (
    ("ゴールデンボール(2点)のダメージは1ゴール分か、2倍か(体力回復の「1ゴール10回復」も同じ)", "1ゴール分"),
    ("攻撃増加と体力回復は、別の試合なら1対戦で両方使えるか、どちらか片方だけか", "片方だけ"),
    ("攻撃増加の+10と、レッグバンドの20%減はどちらを先に計算するか", "+10してから20%減らす(∞40台なら16)"),
    ("オウンゴールの被ダメージにもレッグバンドの20%減は効くか", "効く"),
    ("回復でHPが100を超えることはあるか", "100が上限"),
    ("「1ゴール10回復」はゴールの瞬間か、試合が終わってからか", "ゴールの瞬間(無失点の+10だけ試合後)"),
    ("オウンゴールだけで失点した試合は「無失点」に入るか", "入らない"),
    ("部屋が落ちた試合の、それまでのダメージ・回復は残るか", "残る"),
    ("試合の途中で相手のHPが0になったら、その時点で対戦は終わりか", "その時点で終わり"),
    ("6試合目(サドンデス)でアイテムを使えるか", "使えない"),
    ("6試合目(サドンデス)でオウンゴールが先に出たら、相手チームの勝ちでよいか", "相手チームの勝ち"),
)


@dataclass(frozen=True)
class GoalInput:
    """ゴール1件。sideは点が入った側(オウンゴールなら、したチームの相手)。分からなければNone。"""

    key: str
    side: Optional[str]
    own_goal: bool = False
    rank: Optional[PeakRank] = None  # 得点者の、出場スタイル側の最高ランク
    points: Optional[int] = None


@dataclass(frozen=True)
class MatchInput:
    key: str
    goals: tuple[GoalInput, ...] = ()
    items: dict[str, Optional[str]] = field(default_factory=dict)
    legs: dict[str, int] = field(default_factory=dict)  # 陣営ごとのレッグバンドの人数
    finished: bool = True
    counted: bool = True  # Falseなら対戦の計算に入れない
    incident: Optional[str] = None
    starts_new_bout: bool = False


@dataclass(frozen=True)
class GoalResult:
    key: str
    target: Optional[str]  # ダメージを受けた側
    damage: int  # 計算上のダメージ
    formula: str  # 「15 +10 ×0.8」のような内訳
    healed: int  # 得点した側の回復(上限で切った後の実際の増分)
    hp: dict[str, int]  # このゴールの後のHP
    problem: Optional[str] = None  # 計算できなかった理由
    ignored: bool = False  # 決着後・計算の対象外の試合のゴール


@dataclass
class MatchCalc:
    key: str
    number: Optional[int]  # 対戦の中で何試合目か(計算の対象外ならNone)
    hp_before: dict[str, int]
    hp_after: dict[str, int]
    goals: list[GoalResult]
    sudden_death: bool = False
    reduced_side: Optional[str] = None  # 受けるダメージが20%減る側
    clean_sheet_heal: dict[str, int] = field(default_factory=dict)
    decided: bool = False  # この試合で決着したか
    warnings: list[str] = field(default_factory=list)


@dataclass
class BoutCalc:
    number: int
    matches: list[MatchCalc] = field(default_factory=list)
    hp: dict[str, int] = field(default_factory=lambda: {side: INITIAL_HP for side in SIDES})
    winner: Optional[str] = None
    win_reason: Optional[str] = None
    # 陣営ごとの、消費したアイテム→使った試合の番号
    items_used: dict[str, dict[str, int]] = field(default_factory=lambda: {side: {} for side in SIDES})

    @property
    def match_count(self) -> int:
        return sum(1 for match in self.matches if match.number is not None)


def other_side(side: str) -> str:
    return "opponent" if side == "mine" else "mine"


def base_damage(rank: Optional[PeakRank]) -> Optional[int]:
    """得点者の最高ランクによるダメージ。最高ランクが分からなければNone。"""
    if rank is None:
        return None
    if rank.tier != "∞":
        return DAMAGE_BELOW_INFINITY
    return next(damage for minimum, damage in DAMAGE_BY_RANK if rank.value >= minimum)


def reduced_side(legs: dict[str, int]) -> Optional[str]:
    """レッグバンドの人数が相手より多く、受けるダメージが減る側。同じならNone。"""
    mine, opponent = legs.get("mine", 0), legs.get("opponent", 0)
    if mine == opponent:
        return None
    return "mine" if mine > opponent else "opponent"


def available_items(bout: Optional[BoutCalc], side: str, rules: Rules = RULES) -> set[str]:
    """これから始まる試合でその側が使えるアイテム(対戦が無ければ・決着済みなら次の対戦として両方)。"""
    if bout is None or bout.winner is not None:
        return set(ITEMS)
    if bout.match_count >= MAX_MATCHES:
        return set()
    used = bout.items_used[side]
    if used and rules.single_item_per_bout:
        return set()
    return set(ITEMS) - set(used)


def _reduce(damage: int) -> int:
    # ダメージは必ず5の倍数なので端数は出ない
    return damage * (100 - LEG_BAND_REDUCTION_PERCENT) // 100


def _goal_damage(goal: GoalInput, own_goal_count: int, attack: bool, reduce: bool, rules: Rules) -> tuple[int, str]:
    """ゴール1件のダメージと内訳。rankが分からない(オウンゴール以外の)ゴールは呼ぶ前に除くこと。"""
    if goal.own_goal:
        damage = OWN_GOAL_BASE + OWN_GOAL_STEP * (own_goal_count - 1)
        formula = str(damage)
        if reduce and rules.own_goal_reduced:
            return _reduce(damage), f"{formula} ×0.8"
        return damage, formula
    damage = base_damage(goal.rank)
    formula = str(damage)
    if attack and rules.attack_before_reduction:
        damage += ATTACK_BONUS
        formula += f" +{ATTACK_BONUS}"
    if reduce:
        damage = _reduce(damage)
        formula = f"({formula}) ×0.8" if " " in formula else f"{formula} ×0.8"
    if attack and not rules.attack_before_reduction:
        damage += ATTACK_BONUS
        formula += f" +{ATTACK_BONUS}"
    if rules.damage_per_point and goal.points == 2:
        damage *= 2
        formula = f"({formula}) ×2" if " " in formula else f"{formula} ×2"
    return damage, formula


def goal_damages(match: MatchInput, rules: Rules = RULES) -> list[tuple[Optional[str], int]]:
    """ゴールごとの(ダメージを受けた側, ダメージ)。HP・決着・5試合の区切りに関係なく数える(練習の累計用)。

    どちらの得点か分からないゴールの側はNone、最高ランクが分からない人のゴールは0ダメージ。
    """
    reduced = reduced_side(match.legs)
    own_goals = {side: 0 for side in SIDES}
    result: list[tuple[Optional[str], int]] = []
    for goal in match.goals:
        if goal.side is None:
            result.append((None, 0))
            continue
        target = other_side(goal.side)
        if goal.own_goal:
            own_goals[target] += 1
        elif goal.rank is None:
            result.append((target, 0))
            continue
        attack = match.items.get(goal.side) == ITEM_ATTACK
        damage, _ = _goal_damage(goal, own_goals[target], attack, reduced == target, rules)
        result.append((target, damage))
    return result


def _heal(hp: dict[str, int], side: str, amount: int, rules: Rules) -> int:
    """回復して、実際に増えた量を返す。"""
    before = hp[side]
    hp[side] = before + amount
    if rules.cap_hp:
        hp[side] = max(before, min(INITIAL_HP, hp[side]))
    return hp[side] - before


def _calc_goals(match: MatchInput, calc: MatchCalc, hp: dict[str, int], bout: BoutCalc, rules: Rules) -> dict[str, int]:
    """試合のゴールを順に計算する(hpを書き換える)。試合後にまとめて入れる回復の量を返す。"""
    own_goals = {side: 0 for side in SIDES}
    deferred = {side: 0 for side in SIDES}
    for goal in match.goals:
        if bout.winner is not None:
            calc.goals.append(GoalResult(goal.key, None, 0, "", 0, dict(hp), ignored=True))
            continue
        if goal.side is None:
            calc.goals.append(GoalResult(goal.key, None, 0, "", 0, dict(hp), problem="どちらの得点か分かりません"))
            continue
        target = other_side(goal.side)
        if goal.own_goal:
            own_goals[target] += 1
        if calc.sudden_death:
            # 先に得点したチームの勝ち。ダメージは計算しない
            calc.goals.append(GoalResult(goal.key, target, 0, "", 0, dict(hp)))
            bout.winner, bout.win_reason = goal.side, "サドンデスで先に得点"
            continue
        if not goal.own_goal and goal.rank is None:
            calc.goals.append(GoalResult(goal.key, target, 0, "", 0, dict(hp), problem="得点者の最高ランクが分かりません"))
            continue
        damage, formula = _goal_damage(
            goal,
            own_goals[target],
            attack=match.items.get(goal.side) == ITEM_ATTACK,
            reduce=calc.reduced_side == target,
            rules=rules,
        )
        hp[target] = max(0, hp[target] - damage)
        healed = 0
        if match.items.get(goal.side) == ITEM_HEAL and not goal.own_goal:
            amount = HEAL_PER_GOAL * (2 if rules.damage_per_point and goal.points == 2 else 1)
            if rules.heal_immediately:
                healed = _heal(hp, goal.side, amount, rules)
            else:
                deferred[goal.side] += amount
        calc.goals.append(GoalResult(goal.key, target, damage, formula, healed, dict(hp)))
        if hp[target] == 0:
            bout.winner, bout.win_reason = goal.side, "相手のHPが0"
    return deferred


def _is_clean_sheet(match: MatchInput, side: str, rules: Rules) -> bool:
    for goal in match.goals:
        # どちらの得点か分からないゴールがあれば、無失点とは言い切れない
        if goal.side is None:
            return False
        if goal.side == other_side(side) and (rules.own_goal_breaks_clean_sheet or not goal.own_goal):
            return False
    return True


def _use_items(match: MatchInput, calc: MatchCalc, bout: BoutCalc, rules: Rules) -> None:
    """使ったアイテムを数え、使えないはずのものがあれば知らせる(計算自体は入力どおり行う)。"""
    restored = {
        INCIDENT_DROP_HOST_MINE: "opponent",
        INCIDENT_DROP_HOST_OPPONENT: "mine",
    }.get(match.incident)
    labels = {"mine": "自チーム", "opponent": "相手"}
    for side in SIDES:
        item = match.items.get(side)
        if item is None:
            continue
        used = bout.items_used[side]
        if calc.sudden_death:
            calc.warnings.append(f"{labels[side]}: 6試合目(サドンデス)ではアイテムを使えません")
        elif item in used:
            calc.warnings.append(f"{labels[side]}: {ITEMS[item]}は{used[item]}試合目で使用済みです")
        elif used and rules.single_item_per_bout:
            other = next(iter(used))
            calc.warnings.append(f"{labels[side]}: {used[other]}試合目で{ITEMS[other]}を使用済みです(1対戦で片方だけ)")
        if side != restored:
            used.setdefault(item, calc.number)


def _calc_match(match: MatchInput, bout: BoutCalc, rules: Rules) -> MatchCalc:
    number = bout.match_count + 1
    hp = dict(bout.hp)
    calc = MatchCalc(
        key=match.key,
        number=number,
        hp_before=dict(hp),
        hp_after=hp,
        goals=[],
        sudden_death=number > MAX_MATCHES,
        reduced_side=reduced_side(match.legs),
    )
    _use_items(match, calc, bout, rules)
    deferred = _calc_goals(match, calc, hp, bout, rules)

    dropped = match.incident in (INCIDENT_DROP_HOST_MINE, INCIDENT_DROP_HOST_OPPONENT)
    if match.finished and bout.winner is None and not calc.sudden_death:
        for side in SIDES:
            if deferred[side]:
                _heal(hp, side, deferred[side], rules)
            # 部屋が落ちた試合でアイテムが復活する側には、無失点の回復を付けない
            restored = dropped and match.incident == (
                INCIDENT_DROP_HOST_OPPONENT if side == "mine" else INCIDENT_DROP_HOST_MINE
            )
            if match.items.get(side) == ITEM_HEAL and not restored and _is_clean_sheet(match, side, rules):
                calc.clean_sheet_heal[side] = _heal(hp, side, CLEAN_SHEET_HEAL, rules)
        if dropped and not rules.keep_damage_on_drop:
            hp.update(calc.hp_before)
            calc.clean_sheet_heal.clear()
    if match.incident in (INCIDENT_FORFEIT_MINE, INCIDENT_FORFEIT_OPPONENT) and bout.winner is None:
        bout.winner = "opponent" if match.incident == INCIDENT_FORFEIT_MINE else "mine"
        bout.win_reason = "相手の敗退"
    if match.finished and bout.winner is None and number == MAX_MATCHES and hp["mine"] != hp["opponent"]:
        bout.winner = "mine" if hp["mine"] > hp["opponent"] else "opponent"
        bout.win_reason = f"{MAX_MATCHES}試合終了時の残りHP"
    calc.decided = bout.winner is not None
    bout.hp = dict(hp)
    return calc


def calc_bouts(matches: list[MatchInput], rules: Rules = RULES) -> list[BoutCalc]:
    """試合を順番に計算し、対戦ごとにまとめる。

    対戦は、前の対戦が決着した後の試合と、`starts_new_bout`の試合から新しく始まる。計算の対象外
    (counted=False)の試合は、その時点の対戦の中に並べるだけで数えない。
    """
    bouts: list[BoutCalc] = []
    for match in matches:
        starts_new_bout = match.counted and bool(bouts) and bouts[-1].match_count > 0 and (
            match.starts_new_bout or bouts[-1].winner is not None
        )
        if not bouts or starts_new_bout:
            bouts.append(BoutCalc(number=len(bouts) + 1))
        bout = bouts[-1]
        if not match.counted:
            hp = dict(bout.hp)
            goals = [GoalResult(goal.key, None, 0, "", 0, hp, ignored=True) for goal in match.goals]
            bout.matches.append(MatchCalc(match.key, None, dict(hp), dict(hp), goals))
            continue
        bout.matches.append(_calc_match(match, bout, rules))
    return bouts
