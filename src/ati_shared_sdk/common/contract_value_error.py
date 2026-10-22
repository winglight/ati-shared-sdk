"""Stable field-addressable value contract error."""
from dataclasses import dataclass

@dataclass
class ContractError(ValueError):
    """A stable, field-addressable contract validation failure."""

    code: str
    message: str
    field_path: str | None = None

    def __str__(self) -> str:
        return self.message
