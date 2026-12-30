"""専用部屋の区切りに関するインメモリ状態(Issue #506)。

専用部屋の試合は、`database/db.py`の`save_match_result()`が保存時点の「現在の部屋」
(同じ起動の中で最後に専用部屋の試合が入った部屋)へ割り当てる。この割り当てを
次の専用部屋の試合から新しい部屋に切り替えるきっかけが2つあり、どちらもここの
「新しい部屋を始める」要求として持つ。

- `/admin`の「新しい専用部屋を始める」ボタン(試合の合間に、別の部屋へ移ったとき)
- ランクを賭けた試合(VS画面で自分のランクバッジを読めた試合)の検知。ランクを
  賭けた試合は野良でしか成立しないため、確実に一度部屋を出ている

要求は次に専用部屋の試合を保存したときに消費される(`consume_new_room_request()`)。
押したあと試合が無いまま再度押しても要求が1つ立っているだけなので、空の部屋は
作られない。

ランクを賭けた試合を検知したときに野良/専用部屋の設定がまだ専用部屋のままなら、
設定を自動で野良へ切り替える(`notify_ranked_match()`)。設定が専用部屋のままだと
直近試合結果ログ(`/overlay/match-log`、Issue #422)に野良の試合が出ないため。
切り替えたことは`/admin`に表示するため時刻を覚えておき、専用部屋を選び直したら消す。

Issue #519: 大会の練習・本番の部屋は、/adminで選んだ内容(大会・区分と、続きから入る
既存の部屋か新しい部屋か)をここに持ち、保存時はそれに従う(`TournamentSelection`)。
大会を選んでいる間は「新しい部屋を始める」要求を使わない(ランクを賭けた試合で立つ
要求より大会の選択を優先する。野良へ自動で切り替えても選択は覚えておき、専用部屋を
選び直したときは同じ部屋の続きが既定になる)。新しい部屋を選んでいた場合は、最初の
試合で作った部屋を選択に書き戻し、以後はその部屋の続きとして記録する。

Issue #569: アリーナの部屋も同じ考え方で持つ(`ArenaSelection`)。大会とアリーナは同時には
選べない。大会と違い、野良へ自動で切り替えたらアリーナの選択は忘れる。14試合が終わる前に
ランクを賭けた試合を検知した場合は、切り替え自体をしない(main.pyの`_handle_ranked_match`。
アリーナの途中で野良に行くことはなく、誤検知と考えられるため、ユーザーとの相談で決定)。

`detection_pause.py`・`match_activity.py`と同じ「DBを経由しない一過性のインメモリ状態」
パターンで、プロセス起動のたびにリセットされる(起動ごとに新しい部屋から始まるため、
起動をまたいで持ち越す必要が無い)。書き込み(メインループ・uvicornのスレッドプール)と
読み取りが別スレッドのため、ロックで保護する。
"""

import logging
import threading
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Optional, Union

from nss_tracker.config import get_room_type, set_room_type

logger = logging.getLogger("nss_tracker.private_room")

_lock = threading.Lock()
_new_room_requested = False
# Issue #528: 部屋の設定画面で作った普通の専用部屋。以後の専用部屋の試合はこの部屋に入る
_active_room_id: Optional[int] = None
_auto_switched_at: Optional[datetime] = None


@dataclass(frozen=True)
class TournamentSelection:
    """/adminで選んだ大会の部屋(Issue #519)。room_idがNoneなら次の試合で新しい部屋を作る。"""

    tournament_id: int
    kind: str  # 'practice' / 'main'
    room_id: Optional[int] = None


@dataclass(frozen=True)
class ArenaSelection:
    """/adminで選んだアリーナの部屋(Issue #569)。room_idがNoneなら新しい部屋を作る。"""

    room_id: Optional[int] = None


RoomSelection = Union[TournamentSelection, ArenaSelection]

_tournament_selection: Optional[TournamentSelection] = None
_arena_selection: Optional[ArenaSelection] = None


def request_new_room() -> bool:
    """次の専用部屋の試合から新しい部屋にする。既に要求済みだった場合はFalseを返す。

    部屋の設定画面で作った部屋(set_active_room)も手放す。
    """
    global _new_room_requested, _active_room_id
    with _lock:
        _active_room_id = None
        if _new_room_requested:
            return False
        _new_room_requested = True
        return True


def set_active_room(room_id: int) -> None:
    """部屋の設定画面で作った普通の専用部屋を、以後の専用部屋の試合の部屋にする(Issue #528)。

    新しい部屋の要求は下ろす(この部屋がその「新しい部屋」にあたるため)。
    """
    global _new_room_requested, _active_room_id
    with _lock:
        _active_room_id = room_id
        _new_room_requested = False


def get_active_room() -> Optional[int]:
    with _lock:
        return _active_room_id


def is_new_room_requested() -> bool:
    with _lock:
        return _new_room_requested


def consume_new_room_request() -> bool:
    """要求が立っていればTrueを返して下ろす(専用部屋の試合を保存するときに呼ぶ)。"""
    global _new_room_requested
    with _lock:
        requested = _new_room_requested
        _new_room_requested = False
        return requested


def notify_ranked_match(now: datetime) -> bool:
    """ランクを賭けた試合を検知したことを伝える。設定を自動で野良へ切り替えたらTrueを返す。

    設定に関わらず新しい部屋の要求を立てる(野良へ正しく切り替えてあった場合も、
    次に専用部屋で遊ぶときは別の部屋として始まるようにするため)。アリーナの選択は忘れる(Issue #569)。
    """
    global _auto_switched_at, _arena_selection
    request_new_room()
    with _lock:
        _arena_selection = None
    if get_room_type() != "private":
        return False
    set_room_type("random")
    with _lock:
        _auto_switched_at = now
    logger.warning(
        "野良/専用部屋の設定が専用部屋のままランクを賭けた試合を検知したため、野良に切り替えました"
        "(次に専用部屋で遊ぶときは/adminで選び直してください。新しい部屋として記録します)"
    )
    return True


def get_auto_switched_at() -> Optional[datetime]:
    """設定を自動で野良へ切り替えた時刻(切り替えていない、または選び直した後はNone)。"""
    with _lock:
        return _auto_switched_at


def clear_auto_switch_notice() -> None:
    """/adminで専用部屋を選び直したときに、自動切り替えの表示を消す。"""
    global _auto_switched_at
    with _lock:
        _auto_switched_at = None


def get_tournament_selection() -> Optional[TournamentSelection]:
    """/adminで選んだ大会の部屋。普通の専用部屋を選んでいればNone(Issue #519)。"""
    with _lock:
        return _tournament_selection


def get_arena_selection() -> Optional[ArenaSelection]:
    """/adminで選んだアリーナの部屋。アリーナを選んでいなければNone(Issue #569)。"""
    with _lock:
        return _arena_selection


def get_room_selection() -> Optional[RoomSelection]:
    """/adminで選んだ大会またはアリーナの部屋。普通の専用部屋を選んでいればNone。"""
    with _lock:
        return _tournament_selection or _arena_selection


def set_room_selection(selection: Optional[RoomSelection]) -> None:
    """大会・アリーナの部屋の選択を変える(Noneなら普通の専用部屋)。

    大会・アリーナから普通の専用部屋に戻したときは新しい部屋の要求を立てる。普通の専用部屋は
    「同じ起動の中で最後に普通の専用部屋の試合が入った部屋」に入るため、大会・アリーナの前に
    遊んでいた部屋へ戻ってしまわないようにする。
    """
    global _tournament_selection, _arena_selection
    with _lock:
        previous = _tournament_selection or _arena_selection
        _tournament_selection = selection if isinstance(selection, TournamentSelection) else None
        _arena_selection = selection if isinstance(selection, ArenaSelection) else None
    if previous is not None and selection is None:
        request_new_room()


def set_tournament_selection(selection: Optional[TournamentSelection]) -> None:
    """大会の部屋の選択を変える(set_room_selection参照)。"""
    set_room_selection(selection)


def bind_arena_room(room_id: int) -> None:
    """新しく作ったアリーナの部屋を選択に書き戻す(以後はその部屋の続きとして記録する)。"""
    global _arena_selection
    with _lock:
        if _arena_selection is not None and _arena_selection.room_id is None:
            _arena_selection = ArenaSelection(room_id)


def bind_tournament_room(room_id: int) -> None:
    """新しく作った大会の部屋を選択に書き戻す(以後はその部屋の続きとして記録する)。"""
    global _tournament_selection
    with _lock:
        if _tournament_selection is not None and _tournament_selection.room_id is None:
            _tournament_selection = replace(_tournament_selection, room_id=room_id)
