"""Export deterministic FastAPI OpenAPI JSON schema for `openapi-typescript`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VENV_DIR = REPO_ROOT / ".venv"
VENV_PYTHON = VENV_DIR / "bin" / "python"

try:
    import fastapi  # noqa: F401
except ModuleNotFoundError:
    if VENV_PYTHON.is_file() and Path(sys.prefix).resolve() != VENV_DIR.resolve():
        os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), *sys.argv])
    raise

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from forgecruise.api.app import create_app  # noqa: E402
from forgecruise.config import ProjectConfig, runtime_db_path, save_config, specs_root_path  # noqa: E402
from forgecruise.specs import FilesystemSpecStore  # noqa: E402
from forgecruise.store import RuntimeStore  # noqa: E402


def export_openapi_dict() -> dict[str, object]:
    """Build an isolated temporary FastAPI instance and return its OpenAPI schema."""
    with tempfile.TemporaryDirectory(prefix="fc-openapi-") as tmp:
        workspace = Path(tmp)
        cfg = ProjectConfig(project_name="forgecruise")
        save_config(workspace, cfg)
        FilesystemSpecStore(specs_root_path(workspace, cfg), repo_root=workspace).ensure_dirs()
        with RuntimeStore(runtime_db_path(workspace)) as store:
            app = create_app(workspace, store=store, web_dist_dir=workspace / "no-dist")
            schema: dict[str, object] = app.openapi()
            return schema


def main() -> None:
    parser = argparse.ArgumentParser(description="Export ForgeCruise OpenAPI JSON.")
    parser.add_argument("--out", type=Path, default=None, help="Optional output file path.")
    args = parser.parse_args()

    rendered = json.dumps(export_openapi_dict(), indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)


if __name__ == "__main__":
    main()
