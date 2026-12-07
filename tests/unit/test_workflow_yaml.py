"""Check every checked-in GitHub Actions workflow with the pinned YAML parser."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
FILES = sorted((*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")))


def test_workflow_inventory_is_not_empty():
    assert FILES


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.name)
def test_workflow_is_valid_yaml(path):
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    assert isinstance(document.get("jobs"), dict)
