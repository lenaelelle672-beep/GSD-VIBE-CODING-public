import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from utils.subprocess_env import sanitized_subprocess_env


def test_sanitized_environment_keeps_toolchain_and_drops_secrets():
    source = {
        "PATH": "/usr/bin",
        "HOME": "/tmp/example-home",
        "LANG": "en_US.UTF-8",
        "LLM_API_KEY": "secret-value",
        "GSD_CONSOLE_TOKEN": "secret-value",
        "OPENROUTER_API_KEY": "secret-value",
    }

    result = sanitized_subprocess_env(source=source)

    assert result == {
        "PATH": "/usr/bin",
        "HOME": "/tmp/example-home",
        "LANG": "en_US.UTF-8",
    }


def test_sanitized_environment_supports_explicit_passthrough():
    source = {
        "PATH": "/usr/bin",
        "PROJECT_TEST_TOKEN": "explicit-value",
        "GSD_TARGET_ENV_ALLOWLIST": "PROJECT_TEST_TOKEN, INVALID-NAME",
    }

    result = sanitized_subprocess_env(
        source=source,
        extra={"PW_TEST_CONNECT_WS_ENDPOINT": "ws://127.0.0.1:9222"},
    )

    assert result == {
        "PATH": "/usr/bin",
        "PROJECT_TEST_TOKEN": "explicit-value",
        "PW_TEST_CONNECT_WS_ENDPOINT": "ws://127.0.0.1:9222",
    }
