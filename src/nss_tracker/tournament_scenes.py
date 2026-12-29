"""大会を選んでいる間だけ、OBSシーン自動切替の行き先を大会用のシーンにする(Issue #566)。

/adminで専用部屋を選び、専用のシーンを持つ大会(registry.pyのOBS_SCENES)の部屋を選んでいる間は
その大会のシーンを、それ以外では普段のシーン(`.env`のOBS_SCENE_IN_MATCH等)を使う。
「新しい部屋」を選んだだけでまだ部屋を作っていない間は、大会のウィジェットにも出すものが無い
ため普段のシーンのままにし、部屋ができた時点で切り替える。

検知ループが毎フレーム`sync()`を呼ぶ。選択が変わったときだけDBを読む。
"""

import logging
import sqlite3
from typing import Optional

from nss_tracker import private_room
from nss_tracker.config import get_room_type
from nss_tracker.obs_control import ObsSceneController
from nss_tracker.tournaments import registry
from nss_tracker.tournaments.obs_scenes import TournamentObsScenes

logger = logging.getLogger("nss_tracker.tournament_scenes")


def _selected_tournament_id() -> Optional[int]:
    if get_room_type() != "private":
        return None
    selection = private_room.get_tournament_selection()
    if selection is None or selection.room_id is None:
        return None
    return selection.tournament_id


class TournamentSceneSync:
    def __init__(self) -> None:
        self._tournament_id: Optional[int] = None
        self._scenes: Optional[TournamentObsScenes] = None

    def sync(self, conn: sqlite3.Connection, controller: ObsSceneController, in_match: bool) -> None:
        """選んでいる大会が変わっていれば、使うシーンを変えて今の状態のシーンへ切り替える。"""
        tournament_id = _selected_tournament_id()
        if tournament_id == self._tournament_id:
            return
        self._tournament_id = tournament_id
        try:
            scenes = registry.obs_scenes(conn, tournament_id) if tournament_id is not None else None
        except sqlite3.Error as exc:
            logger.warning("大会用のOBSシーンを調べられませんでした。普段のシーンを使います: %s", exc)
            scenes = None
        if scenes == self._scenes:
            return
        self._scenes = scenes
        controller.use_tournament_scenes(scenes, in_match)
