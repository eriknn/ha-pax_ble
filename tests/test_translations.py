"""Home Assistant ignores a translated text whose placeholders differ from the English one."""

import json
import re
from pathlib import Path

import pytest

TRANSLATIONS = Path(__file__).parents[1] / "custom_components/pax_ble/translations"


def _placeholders(language):
    def flatten(node, path=""):
        for key, value in node.items():
            if isinstance(value, dict):
                yield from flatten(value, f"{path}{key}.")
            else:
                yield f"{path}{key}", set(re.findall(r"{(\w+)}", value))

    return dict(flatten(json.loads((TRANSLATIONS / f"{language}.json").read_text())))


@pytest.mark.parametrize("language", sorted(p.stem for p in TRANSLATIONS.glob("*.json")))
def test_same_texts_and_placeholders_as_english(language):
    assert _placeholders(language) == _placeholders("en")
