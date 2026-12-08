from pathlib import Path
from typing import Any

import yaml

EXAMPLE = Path(__file__).resolve().parents[1] / "profiles" / "example.yaml"


def _load() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    return data


def _ids(node: Any) -> list[str]:
    """Collect every `id` value anywhere in the document."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "id" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_ids(value))
    elif isinstance(node, list):
        for item in node:  # pyright: ignore[reportUnknownVariableType]
            found.extend(_ids(item))
    return found


def test_example_profile_has_required_fields() -> None:
    profile = _load()["profile"]
    for field in ("id", "target_roles", "experience_band", "locations", "weights"):
        assert field in profile


def test_weights_sum_to_100() -> None:
    assert sum(_load()["profile"]["weights"].values()) == 100


def test_experience_bank_ids_are_unique() -> None:
    ids = _ids(_load()["experience_bank"])
    assert ids
    assert len(ids) == len(set(ids))
