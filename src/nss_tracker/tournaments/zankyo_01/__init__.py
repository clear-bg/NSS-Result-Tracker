"""大会「残響」(大会ID zankyo_01)の体力制のルール・表示(Issue #522)。

- rules.py: HPの計算(DB/Webに依存しない)。主催者に確認する点と仮の解釈もここ
- store.py: 独自テーブル(アイテム等の手入力)と、部屋の試合を集める処理
- pages.py: HP・アイテム入力のページとOBSウィジェット

ルールの原文の要約と、主催者に確認する点はdocs/tournaments/zankyo_01.md。
入口の決まりはnss_tracker.tournaments.registry参照。
"""

from nss_tracker.tournaments.zankyo_01.store import CODE, ensure_schema, on_match_saved

OVERLAY_LABELS = {"/overlay/zankyo_01/hp": "残響 HP"}
ADMIN_LINKS = (("/tournaments/zankyo_01/hp", "残響 HP・アイテム入力"),)


def room_page(room_id: int) -> tuple[str, str]:
    return f"/tournaments/zankyo_01/hp/{room_id}", "HP・アイテム入力"


def register_routes(app, context) -> None:
    from nss_tracker.tournaments.zankyo_01 import pages

    pages.register_routes(app, context)


__all__ = ["ADMIN_LINKS", "CODE", "OVERLAY_LABELS", "ensure_schema", "on_match_saved", "register_routes", "room_page"]
