from pathlib import Path

from app.config_paths import config_directory, project_directory
from app.content_watchlist import load_content_watchlist


def test_external_config_is_found_from_working_directory(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "content_watchlist.yaml").write_text("companies: []\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert project_directory() == tmp_path
    assert config_directory() == config
    load_content_watchlist.cache_clear()
    assert load_content_watchlist() == []
    load_content_watchlist.cache_clear()
