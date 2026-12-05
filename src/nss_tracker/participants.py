"""VS画面で読んだ名前を、試合の出場者(プレイヤーDBのプレイヤー)へ割り当てる(Issue #529)。

DB/Webに依存しない純粋な処理。候補の集め方(部屋のメンバー・大会のエントリー)と保存は
database/participants.py が行う。

- 名前の近さは、照合キー(NFKC正規化+大文字/小文字を区別しない、空白を除く)どうしの
  編集距離を長い方の文字数で割った値(0=一致、1=全く違う)。候補のプレイヤーは名前を
  複数持てる(ゲーム内の名前・エイリアス等)ので、その中で一番近いものを使う
- 8人の名前タグに候補を**重複なく**割り当てる(全体の距離の合計が最小になる組み合わせ)。
  #520の検証で、OCRの結果をそのまま使うと112人中72人、一番近い候補を選ぶだけだと100人、
  重複なく割り当てると111人が合った
- **遠すぎるもの(`MAX_DISTANCE`を超えるもの)は割り当てない**(未確定のまま残す)。
  #520の素材(専用部屋14回×8人)の実測で、正しい候補との距離は1文字の名前を除いて
  最大0.71、正しくない候補で一番近いものでも0.83以上だったため、その間の0.75にした
  - 1文字の名前が別の漢字1文字に読まれると距離が1.0になり、割り当てられない(実測で
    112人中11人)。誤読した形をOCR由来のエイリアスとして登録すれば(#530)、次回から
    距離0で決まる
- 名前タグが読めなかった(OCRが何も返さなかった)場合は、余った候補を入れずに未確定の
  まま残す(根拠の無い割り当てを残さないため、ユーザーとの相談で決定)
- 陣営(自チーム/相手チーム)ごとに候補を分けられる(大会の部屋で、相手チームを指定した
  場合)。同じプレイヤーが両方の陣営の候補に入っていてもよいが、割り当ては1人1か所

**得点・アシストの結び付け(Issue #530、link_goal)**: ゴールの得点者・アシスト者の名前を、
その試合の出場者(陣営ごと)へ結び付ける。距離と上限(`MAX_DISTANCE`)は出場者と同じ。
#520のゴールの素材(50件)で、0.6〜0.8のどこでも43件が正しく決まり誤りは0件だった
- 一番近い候補が2人以上並んだら決めない(未確定)
- 得点者を先に決め、アシスト者は得点者と同じ陣営の、得点者以外の候補から選ぶ(アシストは
  味方からしか出ないため)。得点者が決まらなければ陣営で絞らずに探す
"""

import unicodedata
from dataclasses import dataclass
from typing import Optional

# 割り当てる距離の上限(モジュールdocstring参照)
MAX_DISTANCE = 0.75

SIDES = ("mine", "opponent")

# 割り当ての計算で使うコスト。割り当てない(ダミーの列)を、上限を超える候補より
# 必ず安くし、上限以内の候補より必ず高くする
_UNASSIGNED_COST = 1.0
_FORBIDDEN_COST = 2.0


def match_key(text: str) -> str:
    """名前の近さを測るための照合キー。players.name_keyと同じ正規化に加えて空白を除く
    (OCRは名前の途中の空白を検出したりしなかったりするため)。"""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _edit_distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current = [i]
        for j, char_b in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b)))
        previous = current
    return previous[-1]


def name_distance(a: str, b: str) -> float:
    """2つの名前の距離(0=一致、1=全く違う)。"""
    key_a, key_b = match_key(a), match_key(b)
    longest = max(len(key_a), len(key_b))
    if longest == 0:
        return 0.0
    return _edit_distance(key_a, key_b) / longest


@dataclass(frozen=True)
class Candidate:
    """割り当ての候補になるプレイヤー。namesは照らし合わせる名前(ゲーム内の名前・エイリアス等)。"""

    player_id: int
    names: tuple[str, ...]


@dataclass(frozen=True)
class Tag:
    """VS画面の名前タグ1つ分。read_nameはOCRで読んだ名前(読めなければNone)。"""

    side: str
    slot: int
    read_name: Optional[str]


@dataclass(frozen=True)
class Assignment:
    side: str
    slot: int
    player_id: Optional[int]  # 割り当てなかった(未確定)ならNone
    distance: Optional[float]  # 割り当てた候補との距離(割り当てなかったらNone)


def _min_cost_assignment(cost: list[list[float]]) -> list[int]:
    """行数<=列数のコスト行列で、各行に別々の列を割り当てて合計を最小にする(ハンガリー法)。

    各行に割り当てた列の番号を返す。
    """
    rows = len(cost)
    if rows == 0:
        return []
    cols = len(cost[0])
    inf = float("inf")
    u = [0.0] * (rows + 1)
    v = [0.0] * (cols + 1)
    owner = [0] * (cols + 1)  # owner[j]: 列jに割り当てた行(1始まり、0なら空き)
    way = [0] * (cols + 1)
    for i in range(1, rows + 1):
        owner[0] = i
        j0 = 0
        min_values = [inf] * (cols + 1)
        used = [False] * (cols + 1)
        while True:
            used[j0] = True
            i0 = owner[j0]
            delta = inf
            j1 = 0
            for j in range(1, cols + 1):
                if used[j]:
                    continue
                current = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if current < min_values[j]:
                    min_values[j] = current
                    way[j] = j0
                if min_values[j] < delta:
                    delta = min_values[j]
                    j1 = j
            for j in range(cols + 1):
                if used[j]:
                    u[owner[j]] += delta
                    v[j] -= delta
                else:
                    min_values[j] -= delta
            j0 = j1
            if owner[j0] == 0:
                break
        while True:
            j1 = way[j0]
            owner[j0] = owner[j1]
            j0 = j1
            if j0 == 0:
                break
    assigned = [0] * rows
    for j in range(1, cols + 1):
        if owner[j] != 0:
            assigned[owner[j] - 1] = j - 1
    return assigned


def assign(tags: list[Tag], candidates: dict[str, list[Candidate]]) -> list[Assignment]:
    """名前タグに候補を重複なく割り当てる。candidatesは陣営("mine"/"opponent")ごとの候補。

    戻り値はtagsと同じ順。読めなかったタグ・遠すぎるタグはplayer_idがNone。
    """
    readable = [index for index, tag in enumerate(tags) if tag.read_name and match_key(tag.read_name)]
    player_ids: list[int] = []
    names: dict[int, set[str]] = {}
    allowed: dict[str, set[int]] = {side: set() for side in SIDES}
    for side, side_candidates in candidates.items():
        for candidate in side_candidates:
            if candidate.player_id not in names:
                player_ids.append(candidate.player_id)
                names[candidate.player_id] = set()
            names[candidate.player_id].update(name for name in candidate.names if name and match_key(name))
            allowed.setdefault(side, set()).add(candidate.player_id)

    distances: dict[tuple[int, int], float] = {}
    cost: list[list[float]] = []
    for row, index in enumerate(readable):
        tag = tags[index]
        line = []
        for player_id in player_ids:
            if player_id not in allowed.get(tag.side, set()) or not names[player_id]:
                line.append(_FORBIDDEN_COST)
                continue
            distance = min(name_distance(tag.read_name, name) for name in names[player_id])
            distances[(row, player_id)] = distance
            line.append(distance if distance <= MAX_DISTANCE else _FORBIDDEN_COST)
        # 割り当てない(未確定)ためのダミーの列。どの行も選べるよう行の数だけ用意する
        line.extend([_UNASSIGNED_COST] * len(readable))
        cost.append(line)

    chosen: dict[int, tuple[int, float]] = {}
    for row, column in enumerate(_min_cost_assignment(cost)):
        if column < len(player_ids) and cost[row][column] <= MAX_DISTANCE:
            player_id = player_ids[column]
            chosen[readable[row]] = (player_id, distances[(row, player_id)])

    results = []
    for index, tag in enumerate(tags):
        player_id, distance = chosen.get(index, (None, None))
        results.append(Assignment(tag.side, tag.slot, player_id, distance))
    return results


def _closest(name: Optional[str], candidates: list[Candidate]) -> Optional[int]:
    """名前に一番近い候補のplayer_id。上限を超える・一番近い候補が2人以上並ぶ場合はNone。"""
    if not name or not match_key(name):
        return None
    best: dict[int, float] = {}
    for candidate in candidates:
        distances = [name_distance(name, other) for other in candidate.names if other and match_key(other)]
        if distances:
            distance = min(distances)
            if distance < best.get(candidate.player_id, float("inf")):
                best[candidate.player_id] = distance
    if not best:
        return None
    ordered = sorted(best.items(), key=lambda item: item[1])
    player_id, distance = ordered[0]
    if distance > MAX_DISTANCE:
        return None
    if len(ordered) > 1 and ordered[1][1] == distance:
        return None
    return player_id


def _merged_candidates(candidates: dict[str, list[Candidate]]) -> dict[int, Candidate]:
    """陣営をまたいで同じプレイヤーの候補を1つにまとめる(照らし合わせる名前は合わせる)。"""
    everyone: dict[int, Candidate] = {}
    for side_candidates in candidates.values():
        for candidate in side_candidates:
            if candidate.player_id in everyone:
                merged = everyone[candidate.player_id].names + candidate.names
                everyone[candidate.player_id] = Candidate(candidate.player_id, tuple(dict.fromkeys(merged)))
            else:
                everyone[candidate.player_id] = candidate
    return everyone


def link_scorer(scorer_name: Optional[str], candidates: dict[str, list[Candidate]]) -> Optional[int]:
    """得点者を候補(陣営は問わない)へ結び付ける。決まらなければNone。"""
    return _closest(scorer_name, list(_merged_candidates(candidates).values()))


def link_assist(
    assist_name: Optional[str], candidates: dict[str, list[Candidate]], scorer_id: Optional[int]
) -> Optional[int]:
    """アシスト者を結び付ける。得点者が決まっていれば、その人と同じ陣営の得点者以外から選ぶ。"""
    everyone = _merged_candidates(candidates)
    if scorer_id is None:
        pool = list(everyone.values())
    else:
        teammates = {
            candidate.player_id
            for side_candidates in candidates.values()
            if any(candidate.player_id == scorer_id for candidate in side_candidates)
            for candidate in side_candidates
            if candidate.player_id != scorer_id
        }
        pool = [everyone[player_id] for player_id in teammates]
    return _closest(assist_name, pool)


def link_goal(
    scorer_name: Optional[str], assist_name: Optional[str], candidates: dict[str, list[Candidate]]
) -> tuple[Optional[int], Optional[int]]:
    """ゴールの得点者・アシスト者を候補へ結び付ける(モジュールdocstring参照)。

    candidatesは陣営ごとの候補(その試合の出場者等)。戻り値は(得点者, アシスト者)のplayer_id
    (決まらなければNone)。
    """
    scorer_id = link_scorer(scorer_name, candidates)
    return scorer_id, link_assist(assist_name, candidates, scorer_id)
