"""Typed immutable selection identity. Hashes are integrity, not read permission."""
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field

class SourceSelectionBinding(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True,revalidate_instances='always')
    schemaVersion: Literal['source-selection-binding.v1']='source-selection-binding.v1'
    policyHash: str=Field(pattern=r'^[a-f0-9]{64}$')
    selectionHash: str=Field(pattern=r'^[a-f0-9]{64}$')
    selectionId: str=Field(min_length=1,max_length=191)
    stage: Literal['R03','R05']
