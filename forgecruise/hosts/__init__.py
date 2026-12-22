"""Git hosting adapters for Local, GitHub CLI, GitLab REST API v4, and Bitbucket."""

from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.github import (
    GitHostError,
    GitHubAppTokenProvider,
    GitHubAppVerification,
    GitHubCLIAdapter,
    decode_private_key_material,
)
from forgecruise.hosts.gitlab import GitLabAdapter, HttpResponse
from forgecruise.hosts.local import LocalGitAdapter

__all__ = [
    "BitbucketAdapter",
    "GitHostError",
    "GitHubAppTokenProvider",
    "GitHubAppVerification",
    "GitHubCLIAdapter",
    "GitLabAdapter",
    "HttpResponse",
    "LocalGitAdapter",
    "decode_private_key_material",
]
