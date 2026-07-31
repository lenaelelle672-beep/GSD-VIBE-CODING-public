import os
import shutil
import subprocess
import urllib.error
import urllib.request

import pytest


GRAPH_URL = os.environ.get("GSD_CONSOLE_GRAPH_URL", "http://localhost:8999/graph")
EXPECTED_MARKERS = ("System Graphify", "Harness")


def _console_ready(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            response.read(1)
        return True
    except (OSError, urllib.error.URLError):
        return False


def physical_lightpanda_strike(url: str = GRAPH_URL) -> str:
    """Use Lightpanda directly instead of Playwright as a CDP bridge."""
    lightpanda = shutil.which("lightpanda")
    if not lightpanda:
        pytest.skip("Lightpanda CLI is not installed")

    if not _console_ready(url):
        pytest.skip(f"GSD web console is not reachable at {url}")

    result = subprocess.run(
        [lightpanda, "fetch", "--dump", "html", "--wait-ms", "1000", url],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr or result.stdout

    html = result.stdout or ""
    assert any(marker in html for marker in EXPECTED_MARKERS), html[:1000]
    return html


@pytest.mark.integration
@pytest.mark.browser
def test_physical_lightpanda_strike():
    physical_lightpanda_strike()


if __name__ == "__main__":
    print(physical_lightpanda_strike())
