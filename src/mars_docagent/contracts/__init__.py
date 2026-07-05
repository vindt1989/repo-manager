from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator


CONTRACT_NAMES = {
    "repo_fingerprint",
    "explorer_hypotheses",
    "investigation_plan",
    "subgraph_result",
    "system_understanding",
    "analyst_checkpoint",
    "documentation_units",
    "reviewer_report",
}
V24_CONTRACT_NAMES = {"semantic_summary", "security_contract_v24", "error_contract_v24"}
ALL_CONTRACT_NAMES = CONTRACT_NAMES | V24_CONTRACT_NAMES


class ContractValidationError(ValueError):
    def __init__(self, contract: str, path: str, cause: str) -> None:
        self.contract = contract
        self.path = path
        self.cause = cause
        super().__init__(f"{contract} at {path or '<root>'}: {cause}")


@lru_cache(maxsize=None)
def load_contract(name: str) -> dict[str, Any]:
    if name not in ALL_CONTRACT_NAMES:
        raise KeyError(f"unknown documentation contract: {name}")
    resource = files(__package__).joinpath(f"{name}.schema.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def validate_contract(name: str, value: object) -> None:
    errors = sorted(Draft202012Validator(load_contract(name)).iter_errors(value), key=lambda item: list(item.absolute_path))
    if errors:
        error = errors[0]
        path = ".".join(str(item) for item in error.absolute_path)
        raise ContractValidationError(name, path, error.message)
