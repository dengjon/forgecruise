import os

import pytest

from forgecruise.errors import ValidationError
from forgecruise.l1 import run_l1


def test_invalid_policy():
    with pytest.raises(ValidationError):
        run_l1(policy="unknown")


@pytest.mark.skipif(os.environ.get("FORGECRUISE_DOCKER_TEST") != "1", reason="real Docker opt-in")
@pytest.mark.parametrize("policy", ["policy-v1", "policy-v2"])
def test_l1(policy):
    result = run_l1(policy=policy)
    assert result["passed"], result["scenarios"]
    assert len(result["scenarios"]) == 4
    assert result["total_tokens"] == 0
    assert result["total_wall_ms"] > 0
    assert result["scenarios"]["normal"]["parallel"] == (policy == "policy-v2")
