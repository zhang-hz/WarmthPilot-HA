"""Manifest、中文字符串与源码服务白名单的静态检查。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from custom_components.heatpump_bridge.bridge_client import snapshot_timeout_for_poll

COMPONENT_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = COMPONENT_DIR.parents[1]
_CJK = re.compile(r"[\u4e00-\u9fff]")


def test_manifest_metadata() -> None:
    manifest = json.loads((COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "heatpump_bridge"
    assert manifest["version"] == "0.1.1"
    assert manifest["config_flow"] is True
    assert manifest["single_config_entry"] is True
    assert manifest["requirements"] == []
    assert manifest["documentation"].startswith("https://")
    assert manifest["issue_tracker"].startswith("https://")
    assert manifest["codeowners"] == ["@zhang-hz"]
    assert manifest["iot_class"] == "local_polling"
    assert _CJK.search(manifest["name"])


def _flatten(value, prefix="") -> dict[str, str]:
    result: dict[str, str] = {}
    for key, item in value.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(item, dict):
            result.update(_flatten(item, path))
        else:
            result[path] = item
    return result


def test_strings_source_is_english_and_zh_hans_matches() -> None:
    """Custom integrations must ship translations/en.json; strings.json is its
    English source. HA does not read strings.json at runtime."""
    strings = json.loads((COMPONENT_DIR / "strings.json").read_text(encoding="utf-8"))
    en = json.loads(
        (COMPONENT_DIR / "translations" / "en.json").read_text(encoding="utf-8")
    )
    zh_hans = json.loads(
        (COMPONENT_DIR / "translations" / "zh-Hans.json").read_text(encoding="utf-8")
    )
    assert strings == en
    assert set(_flatten(strings)) == set(_flatten(zh_hans))

    english = _flatten(strings)
    chinese = _flatten(zh_hans)
    for key, value in english.items():
        assert not _CJK.search(value), (key, value)
        assert _CJK.search(chinese[key]), (key, chinese[key])

    for section in ("config", "options"):
        for step in strings[section]["step"].values():
            assert step["title"]
            assert step["description"]
            for label in step["data"].values():
                assert label
        for message in strings[section].get("error", {}).values():
            assert message
    for message in strings["config"]["abort"].values():
        assert message


def test_hacs_manifest_present() -> None:
    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"]
    assert hacs["homeassistant"] == "2024.11.0"


def test_component_source_only_names_allowed_climate_service() -> None:
    forbidden = (
        "set_hvac_mode",
        "set_fan_mode",
        "set_preset_mode",
        "set_swing_mode",
        "set_humidity",
        "turn_on",
        "turn_off",
        "defrost",
        "water_pump",
    )
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in COMPONENT_DIR.glob("*.py")
        if path.name != "diagnostics.py"
    )
    for name in forbidden:
        assert name not in source, name
    assert source.count("set_temperature") >= 1


def test_request_timeout_shorter_than_poll_interval() -> None:
    for interval in (10, 15, 30, 300):
        timeout = snapshot_timeout_for_poll(interval)
        assert 3.0 <= timeout < interval
