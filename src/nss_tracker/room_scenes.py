"""大会・アリーナの部屋を選んでいる間だけ、OBSシーン自動切替の行き先を専用のシーンにする(Issue #566、#571)。

/adminで専用部屋を選び、専用のシーンを持つ大会(registry.pyのOBS_SCENES)の部屋か、アリーナの
部屋を選んでいる間はそのシーンを、それ以外では普段のシーン(`.env`のOBS_SCENE_IN_MATCH等)を使う。
「新しい部屋」を選んだだけでまだ部屋を作っていない間は、枠にも出すものが無いため普段のシーンの
ままにし、部屋ができた時点で切り替える。

アリーナのシーンは1つだけで、試合の開始・終了では切り替えない(試合の合間に見せたい情報が
あまり無く、途中で切り上げて設定画面へ移ることも多いため。ユーザーとの相談で決定)。

検知ループが毎フレーム`sync()`を呼ぶ。選択が変わったときだけDBを読む。
"""

import logging
import sqlite3
from typing import Optional, Union

from nss_tracker import private_room
from nss_tracker.config import get_room_type
from nss_tracker.obs_control import ObsSceneController
from nss_tracker.obs_scenes import RoomObsScenes
from nss_tracker.tournaments import registry

logger = logging.getLogger("nss_tracker.room_scenes")

# OBS側のシーン・ソースの名前(Issue #571)。OBSで名前を変えたらここも揃える
ARENA_OBS_SCENES = RoomObsScenes(in_match="アリーナ", between_matches="アリーナ", browser_sources=("アリーナ 枠",))

_ARENA = "arena"


def _selected() -> Optional[Union[int, str]]:
    """選んでいる大会のID、アリーナなら_ARENA。どちらの部屋も選んでいなければNone。"""
    if get_room_type() != "private":
        return None
    selection = private_room.get_room_selection()
    if selection is None or selection.room_id is None:
        return None
    return _ARENA if isinstance(selection, private_room.ArenaSelection) else selection.tournament_id


def _scenes_for(conn: sqlite3.Connection, selected: Optional[Union[int, str]]) -> Optional[RoomObsScenes]:
    if selected is None:
        return None
    if selected == _ARENA:
        return ARENA_OBS_SCENES
    try:
        return registry.obs_scenes(conn, selected)
    except sqlite3.Error as exc:
        logger.warning("大会用のOBSシーンを調べられませんでした。普段のシーンを使います: %s", exc)
        return None


class RoomSceneSync:
    def __init__(self) -> None:
        self._selected: Optional[Union[int, str]] = None
        self._scenes: Optional[RoomObsScenes] = None

    def sync(self, conn: sqlite3.Connection, controller: ObsSceneController, in_match: bool) -> None:
        """選んでいる大会・アリーナが変わっていれば、使うシーンを変えて今の状態のシーンへ切り替える。"""
        selected = _selected()
        if selected == self._selected:
            return
        self._selected = selected
        scenes = _scenes_for(conn, selected)
        if scenes == self._scenes:
            return
        self._scenes = scenes
        controller.use_room_scenes(scenes, in_match)
