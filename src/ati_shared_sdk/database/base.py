
from dataclasses import dataclass
from datetime import datetime
import sys


_DATACLASS_KWARGS: dict[str, object] = {}
if sys.version_info >= (3, 10):
    _DATACLASS_KWARGS["slots"] = True


@dataclass(**_DATACLASS_KWARGS)
class BaseModel:
    """Lightweight base class for records persisted in MariaDB."""

    id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def as_dict(self) -> dict[str, object | None]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


__all__ = ["BaseModel"]
