"""Shared pytest fixtures for isolated temporary Git repositories and ForgeCruise workspaces."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from forgecruise.config import ProjectConfig, runtime_db_path, save_config, specs_root_path
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore


def init_git_repo(repo_dir: Path, *, default_branch: str = "main") -> Path:
    """Initialize a deterministic local Git repository with an initial commit."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_base = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git_base, "init", "-b", default_branch], cwd=repo_dir, check=True)
    subprocess.run([*git_base, "config", "user.name", "ForgeCruise Test"], cwd=repo_dir, check=True)
    subprocess.run(
        [*git_base, "config", "user.email", "test@forgecruise.local"],
        cwd=repo_dir,
        check=True,
    )

    (repo_dir / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo_dir / "app").mkdir(exist_ok=True)
    (repo_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n',
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir(exist_ok=True)
    (repo_dir / "tests" / "test_service.py").write_text(
        "from app.service import greet\n\n\n"
        "def test_greet() -> None:\n"
        "    assert greet('world') == 'hello world'\n",
        encoding="utf-8",
    )
    (repo_dir / ".gitignore").write_text(".forgecruise/state/\n__pycache__/\n", encoding="utf-8")

    subprocess.run([*git_base, "add", "."], cwd=repo_dir, check=True)
    subprocess.run(
        [*git_base, "commit", "-m", "chore: bootstrap fixture repo"],
        cwd=repo_dir,
        check=True,
    )
    return repo_dir


@pytest.fixture()
def git_repo_factory() -> Callable[[Path], Path]:
    """Provide a factory creating uninitialized bare-working-tree Git repositories."""
    return lambda path: init_git_repo(path)


@pytest.fixture()
def temp_repo(tmp_path: Path) -> Path:
    """Provide an isolated temporary Git repository configured with `.forgecruise/config.yaml`."""
    repo = init_git_repo(tmp_path / "repo")
    cfg = ProjectConfig(
        project_name="demo-app",
        default_branch="main",
        default_verify_cmd="pytest -q",
    )
    save_config(repo, cfg)
    FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo).ensure_dirs()
    return repo


@pytest.fixture()
def runtime_store(temp_repo: Path) -> Iterator[RuntimeStore]:
    """Provide an open SQLite WAL `RuntimeStore` inside `temp_repo`."""
    store = RuntimeStore(runtime_db_path(temp_repo))
    try:
        yield store
    finally:
        store.close()
