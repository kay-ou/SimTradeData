# -*- coding: utf-8 -*-
"""
Project path management

Provides unified path access for all project code.
"""

import shutil
from pathlib import Path


def get_project_root() -> Path:
    """Get project root directory

    Returns the project root directory from any location.

    Returns:
        Path object for project root
    """
    current = Path(__file__).resolve()

    # Find pyproject.toml going up
    for parent in [current] + list(current.parents):
        if (parent / "pyproject.toml").exists():
            return parent

    # Fallback: fixed level (current file in src/simtradelab/)
    return current.parent.parent.parent


def get_data_path() -> Path:
    """Get data directory path"""
    import os
    from simtradedata.config.local_settings import load_settings
    configured = os.environ.get("SIMTRADE_DATABASE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    repository = os.environ.get("SIMTRADE_DATA_DIR")
    if repository:
        return Path(repository).expanduser().resolve() / "data"
    configured = load_settings().get("data_dir")
    if configured:
        return Path(configured).expanduser().resolve()
    return get_project_root() / "data"


def get_strategies_path() -> Path:
    """Get strategies directory path"""
    return get_project_root() / "strategies"


# Convenient access
PROJECT_ROOT = get_project_root()
DATA_PATH = get_data_path()
STRATEGIES_PATH = get_strategies_path()

# DuckDB database paths
DUCKDB_PATH = DATA_PATH / "cn.duckdb"
US_DUCKDB_PATH = DATA_PATH / "us.duckdb"
HK_DUCKDB_PATH = DATA_PATH / "hk.duckdb"
TW_DUCKDB_PATH = DATA_PATH / "tw.duckdb"
DE_DUCKDB_PATH = DATA_PATH / "de.duckdb"


def safe_rmtree(path: Path) -> None:
    """Remove a directory tree with basic safety guards.

    Refuses to delete top-level system paths to prevent catastrophic
    data loss from misconfigured output directories.
    """
    resolved = path.resolve()
    dangerous = {Path("/"), Path.home()}
    if resolved in dangerous or len(resolved.parts) <= 2:
        raise ValueError(
            f"Refusing to delete unsafe path: {resolved}. "
            f"Check output_dir configuration."
        )
    shutil.rmtree(path)

