from pathlib import Path


def project_directory() -> Path:
    """Locate external configuration in editable and installed deployments."""
    cwd = Path.cwd()
    if (cwd / "config" / "content_watchlist.yaml").is_file():
        return cwd
    return Path(__file__).resolve().parents[1]


def config_directory() -> Path:
    return project_directory() / "config"
