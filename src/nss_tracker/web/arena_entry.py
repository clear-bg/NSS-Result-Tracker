"""アリーナの集計表の入力の読み取りと、保存前の確認(Issue #580)。

自分が参加しない回をDiscordの表を見ながら入力するときのための確認で、次の2つを1回の画面でまとめて出す
(ページはarena_pages.py、部品はtemplates/arena.htmlの`arena-confirm`)。

- **プレイヤーDBに無い名前**: 新しく追加するか、登録済みの人のエイリアスにするかを名前ごとに選ぶ。
  似た名前の人がいるときだけ、選ぶまで進めないようにする(打ち間違いや表記違いで同じ人が2人に
  ならないように)。プレイヤーを追加するのは、他の入力がすべて正しいと確かめた後
- **同じ回の二重登録**: 同じ8人で、開催日時の差がDUPLICATE_WINDOW以内の回を知らせる。続けて
  もう1セット遊ぶこともあるため、止めはしない
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Sequence

from nss_tracker import players as player_rules
from nss_tracker.arena import core
from nss_tracker.arena.core import ArenaInputError
from nss_tracker.database import arena as arena_db
from nss_tracker.database import players as player_db
from nss_tracker.participants import name_distance
from nss_tracker.players import PlayerInput
from nss_tracker.timeutil import JST

HELD_AT_FORMAT = "%Y-%m-%dT%H:%M"
DUPLICATE_WINDOW = timedelta(hours=3)
# 名前の距離(0=一致)がこれ以下の人を「似た名前」として出す。2文字の名前の1文字違い(0.5)は含めない
SIMILAR_MAX_DISTANCE = 0.4
_SIMILAR_COUNT = 3
CHOICE_NEW = "new"

ROUNDS = tuple(range(1, core.TOTAL_ROUNDS + 1))


def parse_held_at(text: str) -> datetime:
    try:
        return datetime.strptime(text, HELD_AT_FORMAT).replace(tzinfo=JST)
    except ValueError:
        raise ArenaInputError("開催日時を入力してください") from None


def parse_winners(data, prefix: str) -> list[int]:
    values = [str(data.get(f"{prefix}_{round_no}", "")) for round_no in ROUNDS]
    return [int(value) if value in ("1", "2") else 0 for value in values]


def parse_form(data) -> dict:
    """送られてきた集計表の内容。誤りがあっても、入力値のまま同じページに出せる形にする。"""
    season_text = str(data.get("season_id", "")).strip()
    winners = parse_winners(data, "winner")
    return {
        "names": [str(data.get(f"name_{slot}", "")).strip() for slot in range(core.SLOT_COUNT)],
        "winners": winners,
        "manual": winners,
        "held_at": str(data.get("held_at", "")).strip(),
        "season_id": int(season_text) if season_text.isdigit() else None,
        "memo": str(data.get("memo", "")),
    }


def check_basics(conn: sqlite3.Connection, form: dict) -> datetime:
    """名前以外の入力を確かめて、開催日時を返す。"""
    held_at = parse_held_at(form["held_at"])
    if form["season_id"] is None:
        raise ArenaInputError("記録先のシーズンを選んでください")
    if any(winner == 0 for winner in form["winners"]):
        raise ArenaInputError(f"{core.TOTAL_ROUNDS}ラウンドすべての勝利チームを入力してください")
    if arena_db.fetch_season(conn, form["season_id"]) is None:
        raise ArenaInputError("記録先のシーズンが見つかりません")
    return held_at


@dataclass
class Confirmation:
    """保存する前に確かめてもらう内容。どちらも空なら確かめることは無い。"""

    names: list[dict] = field(default_factory=list)  # プレイヤーDBに無い名前
    duplicates: list[dict] = field(default_factory=list)  # 同じ回かもしれない保存済みの回

    @property
    def duplicate_ids(self) -> str:
        return ",".join(str(item["id"]) for item in self.duplicates)


@dataclass
class Lineup:
    """名前から決めた8人。まだ追加していない人は負の仮のIDにしておく。"""

    player_ids: list[int]
    creates: dict[int, str]  # 仮のID → 追加する名前
    aliases: list[tuple[int, str]]  # (プレイヤーのID, 追加するエイリアス)

    def register(self, conn: sqlite3.Connection) -> list[int]:
        """プレイヤーとエイリアスを追加して、8人のIDを返す。"""
        created = {
            temporary_id: player_db.create_player(conn, PlayerInput(name, None, None, None))
            for temporary_id, name in self.creates.items()
        }
        for player_id, alias in self.aliases:
            player_db.add_alias(conn, player_id, alias)
        return [created.get(player_id, player_id) for player_id in self.player_ids]


def _similar_players(name: str, players: Sequence[player_db.Player]) -> list[player_db.Player]:
    scored = []
    for player in players:
        distance = min(name_distance(name, text) for text in [player.name, *(a.alias for a in player.aliases)])
        if distance <= SIMILAR_MAX_DISTANCE:
            scored.append((distance, player.name, player))
    return [player for _, _, player in sorted(scored, key=lambda item: item[:2])[:_SIMILAR_COUNT]]


def _name_choices(data) -> dict[str, str]:
    names, choices = data.getlist("unknown_name"), data.getlist("unknown_choice")
    return {player_rules.name_key(str(name)): str(choice) for name, choice in zip(names, choices)}


def resolve_lineup(conn: sqlite3.Connection, names: Sequence[str], data) -> tuple[Optional[Lineup], list[dict]]:
    """8人の名前を決める。確かめる名前が残っていれば(None, 確認画面に出す名前)を返す。"""
    if any(not name for name in names):
        raise ArenaInputError(f"プレイヤーを{core.SLOT_COUNT}人入力してください")
    choices = _name_choices(data)
    players = {player.id: player for player in player_db.fetch_players(conn)}
    lineup = Lineup([], {}, [])
    unknown: dict[str, dict] = {}
    decided: dict[str, int] = {}
    for name in names:
        key = player_rules.name_key(name)
        player_id = player_db.find_player_id_by_display_name(conn, name)
        if player_id is None and key not in decided:
            try:
                player_rules.clean_name(name)
            except player_rules.PlayerInputError as exc:
                raise ArenaInputError(str(exc)) from None
            choice = choices.get(key, "")
            if choice == CHOICE_NEW:
                decided[key] = -len(lineup.creates) - 1
                lineup.creates[decided[key]] = name
            elif choice.isdigit() and int(choice) in players:
                decided[key] = int(choice)
                lineup.aliases.append((int(choice), name))
            else:
                decided[key] = 0
            similar = [player.name for player in _similar_players(name, list(players.values()))]
            # 似た名前の人がいなければ「新しく追加する」を選んでおく
            unknown[key] = {
                "name": name,
                "similar": similar,
                "choice": choice or ("" if similar else CHOICE_NEW),
            }
        lineup.player_ids.append(player_id if player_id is not None else decided[key])
    if any(player_id == 0 for player_id in decided.values()):
        return None, list(unknown.values())
    if len(set(lineup.player_ids)) != core.SLOT_COUNT:
        raise ArenaInputError("同じプレイヤーが2か所に入っています")
    return lineup, list(unknown.values())


def find_duplicates(
    conn: sqlite3.Connection, player_ids: Sequence[int], held_at: datetime, ignore_id: Optional[int] = None
) -> list[arena_db.ArenaSession]:
    """同じ8人(並び順は問わない)で、開催日時が近い保存済みの回。"""
    return [
        session
        for session in arena_db.fetch_sessions(conn)
        if session.id != ignore_id
        and {player.player_id for player in session.players} == set(player_ids)
        and abs(session.held_at - held_at) <= DUPLICATE_WINDOW
    ]


def confirm_duplicates(sessions: Sequence[arena_db.ArenaSession], data) -> list[dict]:
    """確認画面に出す、同じ回かもしれない回。すべて確認済みなら空。"""
    confirmed = set(str(data.get("confirmed_duplicates", "")).split(","))
    if all(str(session.id) in confirmed for session in sessions):
        return []
    return [{"id": session.id, "held_at": f"{session.held_at:%Y/%m/%d %H:%M}"} for session in sessions]
