"""大会を選んでいる間に使うOBSのシーン(Issue #566)。

大会ごとのコード(registry.pyのMODULES)が`OBS_SCENES`として持つ。registry.pyと各大会の
パッケージの両方から使うため、どちらにも依存しないここに置く。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class TournamentObsScenes:
    in_match: str  # 試合中のシーン名
    between_matches: str  # 試合間のシーン名
    browser_sources: tuple[str, ...] = ()  # 使い始めるときに再読み込みするブラウザソース名
