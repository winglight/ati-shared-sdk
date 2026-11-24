"""Explicit product quantity controls; these are not capital or margin budgets."""
from dataclasses import dataclass
import json
from typing import Annotated, Literal

from pydantic import Field


PositionQuantityCaps = dict[
    Literal["MNQ", "QQQ"], Annotated[int, Field(strict=True, gt=0, le=2**53 - 1)]
]
POSITION_QUANTITY_ASSET_TYPES = {"MNQ": "FUT", "QQQ": "STK"}


@dataclass(frozen=True)
class PositionQuantityLimits:
    profile_id: str
    environment: str
    quantities: dict[str, int]

    @classmethod
    def from_json(cls, value):
        if not value:
            return None
        data = json.loads(value)
        if (not isinstance(data, dict) or set(data) != {'profileId','environment','symbols'}
                or data['environment'] != 'PAPER' or not isinstance(data['profileId'],str)
                or not data['profileId'] or not isinstance(data['symbols'],dict)
                or not data['symbols'] or not set(data['symbols']) <= {'MNQ','QQQ'}
                or any(type(n) is not int or n <= 0 for n in data['symbols'].values())):
            raise ValueError('Explicit paper profile and positive whole MNQ/QQQ quantities are required')
        return cls(data['profileId'],data['environment'],dict(data['symbols']))

    def covers(self, profile_id, environment, symbol, sec_type):
        return (profile_id == self.profile_id and environment == self.environment
                and symbol in self.quantities and sec_type == POSITION_QUANTITY_ASSET_TYPES[symbol])
