"""renamer 本地修复测试：英文标题回退提取 / 手动规则 DB 优先。"""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from video_organizer.core.renamer import VideoRenamer
from video_organizer.core.renamer.renamer import VideoRenamer as RenamerImpl



class TestExtractEnglishTitle:
    def test_bracket_chinese_stripped(self):
        name = "[落魄家庭] Rain Dogs 2023 S01E01 2160p WEB-DL H265.mkv"
        assert RenamerImpl._extract_english_title_from_path(name) == "Rain Dogs"

    def test_dotted_title(self):
        name = "Liao.Zhai.2026.S01E04.2160p.WEB-DL.mkv"
        assert RenamerImpl._extract_english_title_from_path(name) == "Liao Zhai"

    def test_empty(self):
        assert RenamerImpl._extract_english_title_from_path("") == ""


class TestManualRulesDbPriority:
    def _patch_db(self, rule_texts):
        from unittest.mock import MagicMock

        rows = []
        for text in rule_texts:
            row = MagicMock()
            row.rule_text = text
            row.enabled = True
            rows.append(row)
        session = MagicMock()
        session.query.return_value.filter.return_value.order_by.return_value.all.return_value = rows
        ctx = MagicMock()
        ctx.__enter__.return_value = session
        ctx.__exit__.return_value = False
        return patch(
            "video_organizer.database.session.get_session_local",
            return_value=lambda: ctx,
        )

    def test_db_rules_preferred_over_ini(self):
        config = {
            "manual_rules": {
                "enabled": True,
                "rules": [{"rule": "block: INI", "enabled": True}],
            }
        }
        with self._patch_db(["block: DB1", "block: DB2"]):
            renamer = VideoRenamer("your_tmdb_api_key", config=config)
        assert renamer.rule_engine is not None
        assert len(renamer.rule_engine.rules) == 2

    def test_ini_fallback_when_db_empty(self):
        config = {
            "manual_rules": {
                "enabled": True,
                "rules": [{"rule": "block: INI", "enabled": True}],
            }
        }
        with self._patch_db([]):
            renamer = VideoRenamer("your_tmdb_api_key", config=config)
        assert renamer.rule_engine is not None
        assert len(renamer.rule_engine.rules) == 1
