"""Release CLI entry point. Isolated Python with only the frozen dependency tree."""

import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "src"), str(root / "vendor")]

from forgecruise.cli import main  # noqa: E402

raise SystemExit(main())
