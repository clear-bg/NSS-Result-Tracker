"""大会・アリーナの部屋を選んでいる間に使うOBSのシーン(Issue #566、#571)。

大会ごとのコード(tournaments/registry.pyのMODULES)が`OBS_SCENES`として、アリーナはroom_scenes.pyが
持つ。registry.pyと各大会のパッケージの両方から使うため、どこにも依存しないここに置く。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class RoomObsScenes:
    in_match: str  # 試合中のシーン名
    between_matches: str  # 試合間のシーン名。試合中と同じなら、試合の開始・終了では切り替えない
    browser_sources: tuple[str, ...] = ()  # 使い始めるときに再読み込みするブラウザソース名

    @property
    def is_single(self) -> bool:
        return self.in_match == self.between_matches
