"""Ветки мини-валидатора JSON Schema (app/eval/contract.py): неподдержанный тип, битые $ref, maxItems."""
import pytest

from app.eval import contract


def test_unsupported_type_is_schema_error():
    with pytest.raises(contract.SchemaError, match="unsupported type 'decimal'"):
        contract.validate(1, {"type": "decimal"})


def test_non_local_ref_is_schema_error():
    with pytest.raises(contract.SchemaError, match="only local \\$ref"):
        contract.validate(1, {"$ref": "https://example.test/schema.json"})


@pytest.mark.parametrize("ref", ["#/$defs/missing", "#/$defs/leaf/deeper"])
def test_unresolved_ref_is_schema_error(ref):
    schema = {"$defs": {"leaf": "not-an-object"}, "$ref": ref}
    with pytest.raises(contract.SchemaError, match="unresolved \\$ref"):
        contract.validate(1, schema)


def test_resolved_ref_validates():
    schema = {"$defs": {"n": {"type": "integer"}}, "$ref": "#/$defs/n"}
    assert contract.validate(1, schema) == []
    assert contract.validate("x", schema) == ["$: expected integer, got str"]


def test_max_items():
    schema = {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": "number"}}
    assert contract.validate([1, 2.5], schema) == []
    assert contract.validate([1, 2, 3], schema) == ["$: expected at most 2 items, got 3"]
    assert contract.validate([], schema) == ["$: expected at least 1 items, got 0"]
    assert contract.validate([True], schema) == ["$[0]: expected number, got bool"]


def test_additional_properties_schema_and_null():
    schema = {"type": "object", "additionalProperties": {"type": ["string", "null"]}}
    assert contract.validate({"a": "x", "b": None}, schema) == []
    assert contract.validate({"a": 1}, schema) == ["$.a: expected string|null, got int"]


def test_errors_are_capped():
    schema = {"type": "array", "items": {"type": "string"}}
    errors = contract.validate(list(range(contract.MAX_ERRORS + 10)), schema)
    assert len(errors) == contract.MAX_ERRORS
