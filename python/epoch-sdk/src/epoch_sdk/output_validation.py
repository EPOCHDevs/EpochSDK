"""Validate named output values and native table-reference structure."""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Annotated, Literal

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError as JsonValidationError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)
from referencing import Registry

from .contracts import (
    AiTextSkipped,
    Column,
    Contract,
    DomainError,
    JsonOutputRequest,
    OutputName,
    OutputRequest,
    TableOutputRequest,
    TextOutputRequest,
)
from .errors import EpochError


class MaterializedOutput(BaseModel):
    """Closed result boundary; arbitrary JSON is confined to a JSON output value."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    name: OutputName


type Cell = str | int | float | bool | None


class TableOrder(Contract):
    field_id: str = Field(min_length=1)
    descending: bool = False


class TableReference(Contract):
    """A projection of one immutable execution relation, read in bounded pages."""

    execution_id: str = Field(min_length=1)
    table: str = Field(min_length=1)
    field_ids: list[str] = Field(min_length=1)
    row_count: int = Field(ge=0, le=9007199254740991)
    order_by: list[TableOrder] = Field(default_factory=lambda: list[TableOrder]())

    @field_validator("field_ids")
    @classmethod
    def exact_fields(cls, value: list[str]) -> list[str]:
        if any(not field for field in value) or len(value) != len(set(value)):
            raise ValueError("Table fields must be nonempty and unique")
        return value


class TableValue(MaterializedOutput):
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {
                    "required": ["rows"],
                    "properties": {"rows": {"type": "array"}},
                    "not": {"required": ["source"]},
                },
                {
                    "required": ["source"],
                    "properties": {"source": {"type": "object"}},
                    "not": {"required": ["rows"]},
                },
            ]
        }
    )
    type: Literal["table"]
    columns: list[Column] = Field(alias="schema")
    rows: list[list[Cell]] | None = None
    source: TableReference | None = None

    @model_validator(mode="after")
    def one_representation(self) -> TableValue:
        if (self.rows is None) == (self.source is None):
            raise ValueError("A table has either complete inline rows or a saved source reference")
        if {"rows", "source"} <= self.model_fields_set:
            raise ValueError("Omit the unused table representation instead of sending null")
        return self


class GeneratedTextFailure(Contract):
    """A terminal model producer failure; native computation remains available."""
    producer_id: str = Field(min_length=1)
    code: Literal["text_timeout", "text_rate_limited", "text_transport", "text_invalid", "text_unavailable", "text_unconfirmed"]
    message: str = Field(min_length=1)


class JsonValueOutput(MaterializedOutput):
    model_config = ConfigDict(json_schema_extra={
        "if": {"anyOf": [
            {"required": ["text_failures"], "properties": {"text_failures": {"type": "array"}}},
            {"required": ["ai_text"], "properties": {"ai_text": {"type": "object"}}},
        ]},
        "then": {"properties": {"value": {"type": "null"}}},
    })
    type: Literal["json"]
    value: JsonValue
    text_failures: list[GeneratedTextFailure] | None = Field(default=None, min_length=1, max_length=16)
    ai_text: AiTextSkipped | None = None

    @model_validator(mode="after")
    def unavailable_value(self) -> JsonValueOutput:
        if self.text_failures is not None and (self.value is not None or
                len({failure.producer_id for failure in self.text_failures}) != len(self.text_failures)):
            raise ValueError("Unavailable generated JSON has a null value and distinct producer failures")
        if self.ai_text is not None and self.value is not None:
            raise ValueError("Skipped generated JSON has a null value")
        return self

    @property
    def unavailable_reason(self) -> str | None:
        messages = [f"{failure.code}: {failure.message}" for failure in self.text_failures or []]
        if self.ai_text is not None:
            messages.append("AI generation was skipped because its usage limit was reached.")
        return "; ".join(messages) if messages else None

    @field_validator("value")
    @classmethod
    def finite_json(cls, value: JsonValue) -> JsonValue:
        def check(item: JsonValue) -> None:
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("JSON numbers must be finite")
            if isinstance(item, list):
                for child in item:
                    check(child)
            elif isinstance(item, dict):
                for child in item.values():
                    check(child)

        check(value)
        return value


class TextValue(MaterializedOutput):
    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["ai_text"], "properties": {"ai_text": {"type": "object"}}},
        "then": {"properties": {"value": {"const": ""}}},
    })
    type: Literal["text"]
    format: Literal["plain", "markdown"]
    value: str
    ai_text: AiTextSkipped | None = None

    @model_validator(mode="after")
    def skipped_is_empty(self) -> TextValue:
        if self.ai_text is not None and self.value != "":
            raise ValueError("Skipped AI text must be empty")
        return self


type OutputValue = Annotated[TableValue | JsonValueOutput | TextValue, Field(discriminator="type")]
OUTPUT_VALUES = TypeAdapter(list[OutputValue])


def _fail(message: str, execution_id: str | None) -> EpochError:
    return EpochError(
        DomainError(code="OUTPUT_VALIDATION_FAILED", message=message, retryable=False),
        execution_id=execution_id,
    )


def _valid_cell(column: Column, value: Cell) -> bool:
    if value is None:
        return column.nullable
    if column.type == "string":
        return type(value) is str
    if column.type == "boolean":
        return type(value) is bool
    if column.type == "float64":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return False
        try:
            return math.isfinite(value)
        except OverflowError:
            return False
    if not isinstance(value, str):
        return False
    if column.type == "int64":
        return (
            len(value) <= 20
            and bool(re.fullmatch(r"-?(0|[1-9][0-9]*)", value))
            and -(2**63) <= int(value) < 2**63
        )
    try:
        if column.type == "date":
            return bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)) and bool(
                date.fromisoformat(value)
            )
        if not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})",
            value,
        ):
            return False
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def columns_match(expected: list[Column], actual: list[Column]) -> bool:
    """Compare declared columns, accepting a historical non-null result for omitted nullability."""
    return len(expected) == len(actual) and all(
        wanted.model_dump(exclude={"nullable"}) == returned.model_dump(exclude={"nullable"})
        and ("nullable" not in wanted.model_fields_set or wanted.nullable == returned.nullable)
        for wanted, returned in zip(expected, actual, strict=True)
    )


def declarations_match(expected: list[OutputRequest], actual: list[OutputRequest]) -> bool:
    if len(expected) != len(actual):
        return False
    for wanted, returned in zip(expected, actual, strict=True):
        if isinstance(wanted, TableOutputRequest) and isinstance(returned, TableOutputRequest):
            if (wanted.model_dump(exclude={"columns"}) != returned.model_dump(exclude={"columns"})
                    or not columns_match(wanted.columns, returned.columns)):
                return False
        elif wanted != returned:
            return False
    return True


def validate_outputs(
    declarations: list[OutputRequest],
    values: list[OutputValue],
    *,
    execution_id: str | None = None,
) -> list[OutputValue]:
    """Require every named output and validate supplied values or reference shape.

    Native references require Backend's complete-projection validation at
    publication. Validating a reference or a page does not certify other rows.
    """
    expected = {output.name: output for output in declarations}
    actual = {output.name: output for output in values}
    if (
        len(expected) != len(declarations)
        or len(actual) != len(values)
        or expected.keys() != actual.keys()
    ):
        raise _fail(
            "Returned output names must match every requested name exactly once.", execution_id
        )
    for name, declaration in expected.items():
        value = actual[name]
        if isinstance(declaration, TableOutputRequest) and isinstance(value, TableValue):
            if not columns_match(declaration.columns, value.columns):
                raise _fail(f"Output {name}: ordered columns and annotations differ.", execution_id)
            if value.source is not None and len(value.source.field_ids) != len(value.columns):
                raise _fail(f"Output {name}: source fields differ from its columns.", execution_id)
            for index, row in enumerate(value.rows or []):
                if len(row) != len(declaration.columns) or any(
                    not _valid_cell(column, cell)
                    for column, cell in zip(value.columns, row, strict=False)
                ):
                    raise _fail(
                        f"Output {name}: row {index} violates its declared schema.", execution_id
                    )
        elif isinstance(declaration, JsonOutputRequest) and isinstance(value, JsonValueOutput):
            if value.text_failures is not None or value.ai_text is not None:
                # This is a typed unavailable outcome, not a value satisfying
                # the successful result schema. Sibling native parts remain valid.
                continue
            validator = Draft202012Validator(
                declaration.json_schema,
                registry=Registry(),
                format_checker=FormatChecker(),
            )
            try:
                # jsonschema leaves its public validate(*args, **kwargs) untyped.
                validator.validate(value.value)  # pyright: ignore[reportUnknownMemberType]
            except JsonValidationError as error:
                path = "/".join(str(item) for item in error.absolute_path)
                raise _fail(
                    f"Output {name}: JSON value fails its schema at /{path}.", execution_id
                ) from error
        elif isinstance(declaration, TextOutputRequest) and isinstance(value, TextValue):
            if declaration.format != value.format:
                raise _fail(f"Output {name}: text format differs from the request.", execution_id)
        else:
            raise _fail(f"Output {name}: result type differs from the request.", execution_id)
    return [actual[output.name] for output in declarations]
