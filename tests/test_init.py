"""Baseline identity tests for the personal fork."""

import json
from pathlib import Path
import re

from custom_components.qweather_pro.const import DOMAIN


def test_domain_and_fork_version_remain_compatible() -> None:
    """Keep the upstream domain while using neutral four-part release versions."""
    manifest = json.loads(
        Path("custom_components/qweather_pro/manifest.json").read_text(
            encoding="utf-8"
        )
    )

    assert DOMAIN == "qweather_pro"
    assert manifest["domain"] == DOMAIN
    assert re.fullmatch(r"1\.1\.6\.\d+", manifest["version"]) is not None
