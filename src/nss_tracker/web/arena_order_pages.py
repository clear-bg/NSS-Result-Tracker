"""部屋での並び順の推定ページ(/arena/order、Issue #557)。

NSS-Order-Estimatorの「順序推定」タブ(シミュレーション)と、メインタブのグラフ表示を移したもの。
OBSには載せない。/arenaから開く。

- 8人の名前(1番目が部屋主)を入れて「並び順を予測」すると、これまでに見た並びから推定した
  順に並べる。結果は「アリーナ集計へ渡す」で集計表の名前の欄に入れられる(ブラウザのlocalStorageの
  下書きに書いて/arenaへ移る)
- 同じ入力欄から「この並びを観測として記録」もできる(アリーナ以外の部屋で見た並び用。
  アリーナのセッションの並びは保存時に自動で推定に入る、`database/arena_order.py`参照)
- 全体の順序(層)、前後が矛盾している人たち、2人の間の関係、関係のグラフ、最近の並びを出す
- /adminでアリーナの新しい部屋を選んでいるときは、部屋の設定画面(参加者8人の入力)へも渡せる(Issue #569)
- 予測はURLのクエリ(`?p=..`を8つ)で持つ(何も保存しない)
- 自動更新はしない
"""

import logging
import sqlite3
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from nss_tracker import private_room
from nss_tracker.arena import order
from nss_tracker.arena.order import OrderInputError
from nss_tracker.database import arena_order as order_db
from nss_tracker.database import players as player_db

_logger = logging.getLogger("nss_tracker.web")

_INPUT_COUNT = order.MAX_OBSERVATION_PLAYERS
_RECENT_LIMIT = 30
_STATUS_MESSAGES = {
    "recorded": "並びを観測として記録しました。",
    "recorded_contradiction": "並びを記録しました。この並びは、これまでの順序と矛盾しています(下の「前後が矛盾している人たち」を確かめてください)。",
    "deleted": "観測を取り消しました。",
}

# グラフの寸法
_NODE_W = 96
_NODE_H = 26
_NODE_GAP_X = 14
_ROW_GAP_Y = 44
_ROW_MAX = 8
_GRAPH_LEFT = 34
_GRAPH_PAD = 12


def _build_graph(layers: list[list[int]], counts: dict, names: dict[int, str], contra: set[int], marked: set[int]):
    """関係のグラフ(SVGに描く座標)。層を上から順の行に並べ、ペアを矢印で結ぶ。"""
    if not layers:
        return None
    rows: list[tuple[int, list[int]]] = []  # (層の番号, その行の人)。人数の多い層は折り返す
    for number, layer in enumerate(layers, start=1):
        for start in range(0, len(layer), _ROW_MAX):
            rows.append((number, layer[start : start + _ROW_MAX]))
    inner_w = _ROW_MAX * _NODE_W + (_ROW_MAX - 1) * _NODE_GAP_X
    width = _GRAPH_LEFT + inner_w + _GRAPH_PAD
    position: dict[int, tuple[float, float]] = {}
    nodes = []
    labels = []
    previous_number = None
    for row_index, (number, members) in enumerate(rows):
        y = _GRAPH_PAD + row_index * (_NODE_H + _ROW_GAP_Y)
        row_w = len(members) * _NODE_W + (len(members) - 1) * _NODE_GAP_X
        x = _GRAPH_LEFT + (inner_w - row_w) / 2
        if number != previous_number:
            labels.append({"y": y + _NODE_H / 2 + 4, "text": str(number)})
            previous_number = number
        for member in members:
            position[member] = (x, y)
            nodes.append(
                {
                    "x": x,
                    "y": y,
                    "name": names.get(member, "?"),
                    "contra": member in contra,
                    "marked": member in marked,
                }
            )
            x += _NODE_W + _NODE_GAP_X
    edges = []
    for (before, after), count in sorted(counts.items(), key=lambda item: item[1]):
        (bx, by), (ax, ay) = position[before], position[after]
        title = f"{names.get(before, '?')} → {names.get(after, '?')}({count}回)"
        stroke = min(1.2 + 0.6 * (count - 1), 3.6)
        if ay > by:
            path = f"M{bx + _NODE_W / 2:.1f},{by + _NODE_H} L{ax + _NODE_W / 2:.1f},{ay - 3}"
            backward = False
        else:
            # 同じ行・上の行へ向かう矢印(前後が矛盾している人どうし)は、弧にして見分ける
            x1, x2 = bx + _NODE_W / 2, ax + _NODE_W / 2
            bend = max(18, abs(x2 - x1) * 0.18)
            path = f"M{x1:.1f},{by} C{x1:.1f},{by - bend:.1f} {x2:.1f},{ay - bend:.1f} {x2:.1f},{ay - 3}"
            backward = True
        edges.append({"path": path, "title": title, "stroke": round(stroke, 1), "backward": backward})
    height = _GRAPH_PAD * 2 + len(rows) * _NODE_H + (len(rows) - 1) * _ROW_GAP_Y
    return {
        "width": width,
        "height": height,
        "node_w": _NODE_W,
        "node_h": _NODE_H,
        "nodes": nodes,
        "edges": edges,
        "labels": labels,
    }


def register_routes(
    app: FastAPI,
    db_path: Path,
    templates: Jinja2Templates,
    static_asset_version: Callable[[str], str],
    connect: Callable[[Path], sqlite3.Connection],
) -> None:
    """/arena/order以下のルートをappに登録する。"""

    def render(
        request: Request,
        inputs: list[str],
        *,
        run: bool,
        path_from: Optional[int] = None,
        path_to: Optional[int] = None,
        status: Optional[str] = None,
        error: Optional[str] = None,
        status_code: int = 200,
    ):
        inputs = [value.strip() for value in inputs][:_INPUT_COUNT]
        inputs += [""] * (_INPUT_COUNT - len(inputs))
        conn = connect(db_path)
        try:
            lineups = order_db.fetch_lineups(conn)
            players = player_db.fetch_players(conn)
            resolved = [player_db.find_player_id_by_display_name(conn, name) if name else None for name in inputs]
        finally:
            conn.close()
        names = {player.id: player.name for player in players}
        counts = order.count_pairs(lineup.player_ids for lineup in lineups)
        pairs = list(counts)
        layers = order.sort_layers(pairs, sort_key=lambda player_id: names.get(player_id, "").casefold())
        groups = order.contradictions(pairs)
        contra = {member for group in groups for member in group}

        results = None
        if run and any(inputs):
            entries = [(index, resolved[index]) for index, name in enumerate(inputs) if name]
            results = []
            tie_groups: dict[int, int] = {}
            for item in order.predict(entries, layers):
                name = inputs[item.input_index]
                player_id = resolved[item.input_index]
                if item.is_host:
                    note = "部屋主(固定)"
                elif player_id is None:
                    note = "プレイヤーDBに無い名前"
                elif not item.known:
                    note = "データなし"
                elif names[player_id] != name:
                    note = f"← {names[player_id]}"
                else:
                    note = ""
                if item.tied:
                    tie_groups.setdefault(item.order, len(tie_groups))
                results.append(
                    {
                        "order": item.order,
                        "name": name,
                        "note": note,
                        "tied": item.tied,
                        "tie_group": tie_groups.get(item.order, 0) % 3 if item.tied else None,
                        "is_host": item.is_host,
                    }
                )
            if entries and entries[0][0] != 0:
                error = error or "1番目(部屋主)が空欄です。入力した中で最初の人を部屋主として扱っていません"

        room_setup_url = None
        if results and private_room.get_arena_selection() == private_room.ArenaSelection(None):
            room_setup_url = "/private-rooms/new?" + urlencode([("p", item["name"]) for item in results])

        path = None
        if path_from in names and path_to in names and path_from != path_to:
            forward = order.find_path(pairs, path_from, path_to)
            backward = None if forward else order.find_path(pairs, path_to, path_from)
            found = forward or backward
            path = {
                "names": [names[player_id] for player_id in found] if found else None,
                "first": names[path_from],
                "second": names[path_to],
                "both": bool(forward) and order.find_path(pairs, path_to, path_from) is not None,
            }

        marked = {player_id for player_id in resolved if player_id is not None} if run else set()
        known_ids = {player_id for pair in pairs for player_id in pair}
        context = {
            "arena_css_version": static_asset_version("arena.css"),
            "inputs": inputs,
            "results": results,
            "room_setup_url": room_setup_url,
            "transfer_names": [item["name"] for item in results] if results else [],
            "layers": [
                [{"name": names.get(member, "?"), "contra": member in contra} for member in layer] for layer in layers
            ],
            "contradictions": [
                {
                    "names": sorted((names.get(member, "?") for member in group), key=str.casefold),
                    "cycle": " → ".join(names.get(member, "?") for member in (order.find_cycle(pairs, group) or [])),
                }
                for group in groups
            ],
            "graph": _build_graph(layers, counts, names, contra, marked),
            "path": path,
            "path_from": path_from,
            "path_to": path_to,
            "path_players": sorted(
                ({"id": player_id, "name": names.get(player_id, "?")} for player_id in known_ids),
                key=lambda row: row["name"].casefold(),
            ),
            "recent": [
                {
                    "id": lineup.source_id,
                    "manual": lineup.source == order_db.SOURCE_MANUAL,
                    "at": f"{lineup.observed_at:%Y/%m/%d %H:%M}",
                    "names": list(lineup.names),
                }
                for lineup in lineups[:_RECENT_LIMIT]
            ],
            "lineup_count": len(lineups),
            "pair_count": len(pairs),
            "recent_limit": _RECENT_LIMIT,
            "player_names": sorted((player.name for player in players), key=str.casefold),
            "status_message": _STATUS_MESSAGES.get(status or ""),
            "error": error,
        }
        return templates.TemplateResponse(request, "arena_order.html", context, status_code=status_code)

    @app.get("/arena/order")
    def arena_order_page(
        request: Request,
        p: list[str] = Query(default=[]),
        a: Optional[int] = None,
        b: Optional[int] = None,
        status: Optional[str] = None,
    ):
        """並び順の予測と、これまでに分かっている順序。`p`は入力した名前(1番目が部屋主)。"""
        return render(request, p, run=bool(p), path_from=a, path_to=b, status=status)

    @app.post("/arena/order/observations")
    async def arena_order_record(request: Request):
        """入力した並びを観測として記録する(先頭が部屋主。途中の空欄は詰める)。"""
        data = await request.form()
        inputs = [str(value) for value in data.getlist("p")]
        names = [value.strip() for value in inputs]
        conn = connect(db_path)
        try:
            try:
                if not names or not names[0]:
                    raise OrderInputError("1番目(部屋主)を入力してください")
                entered = [name for name in names if name]
                player_ids = [player_db.find_player_id_by_display_name(conn, name) for name in entered]
                missing = [name for name, player_id in zip(entered, player_ids) if player_id is None]
                if missing:
                    raise OrderInputError(
                        f"プレイヤーDBに無い名前があります: {'、'.join(missing)}(/playersで追加してください)"
                    )
                order_db.add_observation(conn, player_ids)
                pairs = list(order.count_pairs(lineup.player_ids for lineup in order_db.fetch_lineups(conn)))
            except OrderInputError as exc:
                _logger.warning("並び順の観測を記録できませんでした: %s", exc)
                return render(request, inputs, run=False, error=str(exc), status_code=400)
        finally:
            conn.close()
        contra = {member for group in order.contradictions(pairs) for member in group}
        conflicted = any(
            before in contra and after in contra for before, after in order.pairs_from_lineup(player_ids)
        )
        return RedirectResponse(
            f"/arena/order?status={'recorded_contradiction' if conflicted else 'recorded'}", status_code=303
        )

    @app.post("/arena/order/observations/{observation_id}/delete")
    def arena_order_delete(observation_id: int):
        conn = connect(db_path)
        try:
            if not order_db.delete_observation(conn, observation_id):
                raise HTTPException(status_code=404, detail="観測が見つかりません")
        finally:
            conn.close()
        return RedirectResponse("/arena/order?status=deleted", status_code=303)
