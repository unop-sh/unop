"""The presets, through the seam of core."""

import subprocess
import sys

from unop.defaults import oauth


def test_presets_have_public_addresses_only() -> None:
    presets = oauth.presets()
    assert set(presets) >= {"google", "microsoft", "github", "slack", "atlassian", "linear", "notion", "hubspot", "salesforce"}
    for preset in presets.values():
        assert set(preset) == {"auth_url", "token_url", "default_scopes"}
        assert all(preset[key].startswith("https://") for key in ("auth_url", "token_url"))
    assert oauth.preset("github")["scope"] == "read:user"


def test_the_command_lists_them() -> None:
    done = subprocess.run([sys.executable, "-m", "unop.cli", "oauth", "presets"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and "accounts.google.com" in done.stdout, done.stderr
