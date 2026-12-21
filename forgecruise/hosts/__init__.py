"""Git hosting adapters (`LocalGitAdapter`, `GitHubCLIAdapter`, and GitHub App auth)."""

from forgecruise.hosts.github import (
    GitHostError,
    GitHubAppTokenProvider,
    GitHubCLIAdapter,
    resolve_github_app_provider,
)
from forgecruise.hosts.local import LocalGitAdapter

__all__ = [
    "GitHostError",
    "GitHubAppTokenProvider",
    "GitHubCLIAdapter",
    "LocalGitAdapter",
    "resolve_github_app_provider",
]
