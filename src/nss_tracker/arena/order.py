"""部屋での並び順の推定(Issue #557)。DB/Webに依存しない純粋な処理。

NSS-Order-Estimatorの`OrderSorter`・シミュレーション画面の計算を移したもの。

- 部屋に入ると、参加者は部屋主を先頭に、ゲームが内部で持つ何らかの順序で並ぶ。同じ2人は
  いつも同じ前後関係になるという前提で、観測した並びの「隣どうし」を「前の人 → 後ろの人」という
  関係(ペア)として集め、そこから全体の順序を推定する
- **部屋主は必ず先頭に来るため、部屋主とその次の人のペアは使わない**(2番目以降の隣どうしだけ)
- 全体の順序は、ペアを辺とするグラフを強連結成分に分け(互いに前後が矛盾する人たちを
  1つのまとまりにする)、まとまりどうしを上から順に層に並べて求める。同じ層の人どうしは
  前後が分からない(同じ順位として扱う)
"""

from collections import Counter, deque
from dataclasses import dataclass
from typing import Callable, Hashable, Iterable, Optional, Sequence

Pair = tuple[Hashable, Hashable]  # (前の人, 後ろの人)

# 観測として記録できる人数。ペアが1つはできるよう、部屋主+2人以上
MIN_OBSERVATION_PLAYERS = 3
MAX_OBSERVATION_PLAYERS = 8


class OrderInputError(ValueError):
    """並びの入力の誤り。メッセージはそのまま画面に出す。"""


def validate_lineup(player_ids: Sequence[Hashable]) -> None:
    """観測として記録する並び(先頭が部屋主)を確かめる。"""
    if not MIN_OBSERVATION_PLAYERS <= len(player_ids) <= MAX_OBSERVATION_PLAYERS:
        raise OrderInputError(
            f"並びは部屋主を含めて{MIN_OBSERVATION_PLAYERS}〜{MAX_OBSERVATION_PLAYERS}人で入力してください"
        )
    if len(set(player_ids)) != len(player_ids):
        raise OrderInputError("同じプレイヤーが2か所に入っています")


def pairs_from_lineup(player_ids: Sequence[Hashable]) -> list[Pair]:
    """並び(先頭が部屋主)から、隣どうしのペアを取り出す。部屋主とのペアは含めない。"""
    return [(player_ids[index], player_ids[index + 1]) for index in range(1, len(player_ids) - 1)]


def count_pairs(lineups: Iterable[Sequence[Hashable]]) -> Counter:
    """複数の並びから、ペアごとの観測した回数を数える。"""
    counts: Counter = Counter()
    for lineup in lineups:
        counts.update(pairs_from_lineup(lineup))
    return counts


def _adjacency(pairs: Iterable[Pair]) -> dict[Hashable, list[Hashable]]:
    adjacency: dict[Hashable, list[Hashable]] = {}
    for before, after in pairs:
        adjacency.setdefault(before, [])
        adjacency.setdefault(after, [])
        if after not in adjacency[before]:
            adjacency[before].append(after)
    return adjacency


def strongly_connected_components(pairs: Iterable[Pair]) -> list[list[Hashable]]:
    """ペアを辺とするグラフの強連結成分(Tarjanのアルゴリズム、再帰を使わない形)。"""
    adjacency = _adjacency(pairs)
    index_of: dict[Hashable, int] = {}
    low: dict[Hashable, int] = {}
    on_stack: set[Hashable] = set()
    stack: list[Hashable] = []
    components: list[list[Hashable]] = []
    counter = 0
    for root in adjacency:
        if root in index_of:
            continue
        work = [(root, iter(adjacency[root]))]
        index_of[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, neighbors = work[-1]
            advanced = False
            for neighbor in neighbors:
                if neighbor not in index_of:
                    index_of[neighbor] = low[neighbor] = counter
                    counter += 1
                    stack.append(neighbor)
                    on_stack.add(neighbor)
                    work.append((neighbor, iter(adjacency[neighbor])))
                    advanced = True
                    break
                if neighbor in on_stack:
                    low[node] = min(low[node], index_of[neighbor])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index_of[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(component)
    return components


def sort_layers(pairs: Iterable[Pair], sort_key: Optional[Callable] = None) -> list[list[Hashable]]:
    """全体の順序を、上から順の層のリストで返す。

    前後が矛盾する人たち(強連結成分)は1つのまとまりとして同じ層に入れる。前に来る人が
    いなくなったまとまりから順に層にしていく(同じ層の人どうしは前後が分からない)。
    層の中は`sort_key`の順(まとまりごと)。
    """
    pairs = list(pairs)
    adjacency = _adjacency(pairs)
    components = strongly_connected_components(pairs)
    component_of = {node: index for index, members in enumerate(components) for node in members}
    successors: dict[int, set[int]] = {index: set() for index in range(len(components))}
    in_degree = {index: 0 for index in range(len(components))}
    for node, neighbors in adjacency.items():
        for neighbor in neighbors:
            source, target = component_of[node], component_of[neighbor]
            if source != target and target not in successors[source]:
                successors[source].add(target)
                in_degree[target] += 1
    queue = deque(index for index in range(len(components)) if in_degree[index] == 0)
    layers: list[list[Hashable]] = []
    while queue:
        layer: list[Hashable] = []
        for _ in range(len(queue)):
            index = queue.popleft()
            layer.extend(sorted(components[index], key=sort_key))
            for target in successors[index]:
                in_degree[target] -= 1
                if in_degree[target] == 0:
                    queue.append(target)
        layers.append(layer)
    return layers


def contradictions(pairs: Iterable[Pair]) -> list[list[Hashable]]:
    """前後が矛盾している人たちのまとまり(2人以上の強連結成分)。"""
    return [members for members in strongly_connected_components(pairs) if len(members) > 1]


def find_path(pairs: Iterable[Pair], start: Hashable, end: Hashable) -> Optional[list[Hashable]]:
    """`start`から`end`へ「前 → 後ろ」の関係をたどる最短の道筋。無ければNone。"""
    adjacency = _adjacency(pairs)
    if start not in adjacency:
        return None
    queue = deque([[start]])
    visited = {start}
    while queue:
        path = queue.popleft()
        if path[-1] == end:
            return path
        for neighbor in adjacency[path[-1]]:
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append(path + [neighbor])
    return None


def find_cycle(pairs: Iterable[Pair], members: Iterable[Hashable]) -> Optional[list[Hashable]]:
    """矛盾しているまとまりの中の輪を1つ返す(例: [A, B, C, A])。"""
    members = set(members)
    inside = [(before, after) for before, after in pairs if before in members and after in members]
    for before, after in inside:
        back = find_path(inside, after, before)
        if back is not None:
            return [before] + back
    return None


@dataclass(frozen=True)
class Prediction:
    """予測した並びの1人分。"""

    input_index: int  # 入力した欄の位置(0が部屋主)
    order: int  # 予測した順位(1から。同じ層の人は同じ順位)
    tied: bool  # 前後が分からない人が他にいる
    is_host: bool
    known: bool  # 順序のデータがある人か


def predict(entries: Sequence[tuple[int, Optional[Hashable]]], layers: Sequence[Sequence[Hashable]]) -> list[Prediction]:
    """入力した参加者の並び順を予測する。

    `entries`は(入力した欄の位置, プレイヤー(未登録ならNone))。欄の位置0が部屋主で、必ず先頭。
    他の人は全体の順序(層)の上から順、データの無い人は最後。同じ層の人どうしは入力した順に
    並べ、同じ順位にする。
    """
    layer_of = {node: index for index, layer in enumerate(layers) for node in layer}
    unknown = len(layers)

    def depth(entry: tuple[int, Optional[Hashable]]) -> int:
        return layer_of.get(entry[1], unknown) if entry[1] is not None else unknown

    ordered = sorted(entries, key=lambda entry: (-1 if entry[0] == 0 else depth(entry), entry[0]))
    orders: list[int] = []
    tied: list[bool] = []
    for position, entry in enumerate(ordered):
        previous = ordered[position - 1] if position else None
        if previous is not None and previous[0] != 0 and entry[0] != 0 and depth(previous) == depth(entry):
            orders.append(orders[-1])
            tied[-1] = True
            tied.append(True)
        else:
            orders.append(position + 1)
            tied.append(False)
    return [
        Prediction(entry[0], orders[position], tied[position], entry[0] == 0, depth(entry) != unknown)
        for position, entry in enumerate(ordered)
    ]
