import os
import subprocess
from pathlib import Path

import pytest

from overleaf_mcp.security.askpass import git_auth_env


@pytest.mark.skipif(os.name != "posix", reason="tests execution of the POSIX askpass script")
def test_git_askpass_outputs_token_only_for_the_password_prompt():
    with git_auth_env("synthetic-fixture") as env:
        script = Path(env["GIT_ASKPASS"])
        username = subprocess.check_output([str(script), "Username for repository:"], text=True)
        password = subprocess.check_output([str(script), "Password for repository:"], text=True)
        unknown = subprocess.run([str(script), "unexpected"], capture_output=True, check=False)
        assert username.strip() == "git"
        assert password.strip() == "synthetic-fixture"
        assert unknown.returncode != 0 and not unknown.stdout
    assert not script.exists()
