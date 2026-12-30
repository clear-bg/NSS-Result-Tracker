"""テンプレート全体の書き間違いを調べるテスト。"""

from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src" / "nss_tracker"
_TEMPLATES = sorted(_SRC.rglob("*.html"))


@pytest.mark.parametrize("path", _TEMPLATES, ids=lambda path: path.name)
def test_script_tags_are_closed(path: Path):
    """閉じ忘れがあると、そのページのボタンが何も言わずに全部効かなくなる(Issue #569で発覚)。"""
    text = path.read_text(encoding="utf-8")
    assert text.count("<script") == text.count("</script>")
