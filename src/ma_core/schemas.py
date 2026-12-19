"""JSON Schema Draft 2020-12 loader and validator backed by schemas/*.json."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from ma_core.config import SCHEMAS_DIR


class SchemaValidationError(ValueError):
    """Raised when a payload violates its JSON Schema contract."""


@lru_cache(maxsize=16)
def load_schema(schema_filename: str, schemas_dir: Path = SCHEMAS_DIR) -> dict[str, Any]:
    path = schemas_dir / schema_filename
    if not path.is_file():
        raise FileNotFoundError(f"Schema '{path}' not found")
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=16)
def _validator_for(schema_filename: str) -> Draft202012Validator:
    schema = load_schema(schema_filename)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_payload(schema_filename: str, data: dict[str, Any]) -> None:
    validator = _validator_for(schema_filename)
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        loc = ".".join(str(p) for p in first.path) or "<root>"
        raise SchemaValidationError(f"{schema_filename} validation error at '{loc}': {first.message}")
