"""Read-only FastAPI application and demo workspace factory."""

from forgecruise.api.app import create_app, create_workspace_app
from forgecruise.demo import create_demo_workspace

__all__ = ["create_app", "create_demo_workspace", "create_workspace_app"]
