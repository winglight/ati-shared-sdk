"""Neutral underlying identifier; provider qualification decides actual support."""
from typing import Annotated
from pydantic import StringConstraints

UnderlyingSymbol = Annotated[str, StringConstraints(pattern=r'^[A-Z][A-Z0-9.]{0,9}$')]
