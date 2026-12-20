"""M6 adapters. No implicit remote, credential or account discovery."""

import os

from forgecruise.models import Project
from forgecruise.ports import VCSProvider

from .hosted import BitbucketCloudAdapter, BitbucketDCAdapter, GitHubAdapter, GitLabAdapter
from .local import LocalBareGitAdapter


def build_vcs(project: Project, state_dir) -> VCSProvider:
    if project.vcs_adapter == "local-bare":
        return LocalBareGitAdapter(state_dir)

    providers = {
        c.provider_name: c
        for c in (GitHubAdapter, GitLabAdapter, BitbucketCloudAdapter, BitbucketDCAdapter)
    }
    if project.vcs_adapter not in providers:
        raise ValueError("Unsupported VCS adapter")
    enabled = (
        os.getenv("FORGECRUISE_VCS_PROJECT") == project.project_id
        and os.getenv("FORGECRUISE_VCS_PROVIDER") == project.vcs_adapter
    )

    def setting(name):
        return os.getenv("FORGECRUISE_VCS_" + name, "") if enabled else ""

    return providers[project.vcs_adapter](
        state_dir,
        project_id=project.project_id,
        repository=setting("REPOSITORY"),
        token=setting("TOKEN"),
        origin=setting("ORIGIN"),
        write=setting("WRITE") == "1",
        webhook_secret=setting("WEBHOOK_SECRET"),
    )
