import os
from pathlib import Path

import pytest


@pytest.fixture(params=["xml", "java"])
def sany_helper(request):
    if request.param == "xml":
        return None
    helper = os.environ.get("TLA_MCP_SANY_HELPER")
    if not helper:
        pytest.skip("Set TLA_MCP_SANY_HELPER to the compiled graph helper JAR")
    return Path(helper).resolve(strict=True)
