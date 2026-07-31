"""Build a reduced environment for commands executed inside target projects."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping


_DEFAULT_ALLOWED_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LANG",
        "LANGUAGE",
        "TERM",
        "COLORTERM",
        "CI",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "JAVA_HOME",
        "JDK_HOME",
        "MAVEN_HOME",
        "M2_HOME",
        "GRADLE_HOME",
        "GRADLE_USER_HOME",
        "NODE_PATH",
        "NVM_DIR",
        "GOROOT",
        "GOPATH",
        "GOMODCACHE",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "SDKROOT",
        "DEVELOPER_DIR",
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "SystemRoot",
        "ComSpec",
        "PATHEXT",
    }
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def sanitized_subprocess_env(
    extra: Mapping[str, str] | None = None,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a toolchain-oriented environment without console/model secrets.

    Additional variables are passed only when their names are explicitly listed
    in ``GSD_TARGET_ENV_ALLOWLIST``. The allowlist itself is not forwarded.
    """

    source_env = os.environ if source is None else source
    explicitly_allowed = {
        name.strip()
        for name in source_env.get("GSD_TARGET_ENV_ALLOWLIST", "").split(",")
        if _ENV_NAME_RE.fullmatch(name.strip())
    }
    allowed_names = _DEFAULT_ALLOWED_NAMES | explicitly_allowed
    result = {
        name: value
        for name, value in source_env.items()
        if name in allowed_names or name.startswith("LC_")
    }
    if extra:
        result.update({name: str(value) for name, value in extra.items()})
    return result
