"""Explicit research fee override, separate from immutable Pine semantics."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class SourceExecutionFeeOverride(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, revalidate_instances='always')
    schemaVersion: Literal['source-execution-fee-override.v1'] = 'source-execution-fee-override.v1'
    selectionBasis: Literal['EXPLICIT_RESEARCH_FEE_PROFILE'] = 'EXPLICIT_RESEARCH_FEE_PROFILE'
    sourceContractHash: str = Field(pattern=r'^[0-9a-f]{64}$')
    instrumentId: Literal['future.MNQ', 'future.NQ']
    feeProfileId: Literal['fee_profile.ibkr_default.v2']
    feeProfileVersion: str
    feeProfileHash: str = Field(pattern=r'^sha256:[0-9a-f]{64}$')

    @property
    def override_hash(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode='json'),sort_keys=True,separators=(',',':')).encode()).hexdigest()


def fee_override_per_side(raw):
    """Only the registered, fixed symmetric futures profile is supported here."""
    from .execution_templates import resolve_fee_profile, calculate_fill_fees, FeeFill
    override = SourceExecutionFeeOverride.model_validate(raw)
    profile = resolve_fee_profile(override.feeProfileId, version=override.feeProfileVersion)
    if profile.profile_hash != override.feeProfileHash or profile.currency != 'USD':
        raise ValueError('source_fee_profile_identity_changed')
    product = override.instrumentId.split('.',1)[1]
    active = [component for component in profile.components
              if not component.asset_classes or 'FUT' in component.asset_classes]
    if (len(active) != 1 or active[0].type != 'product_round_turn'
            or active[0].allocate_to_sides != 'half_each_side'
            or product not in active[0].product_rates):
        raise ValueError('source_fee_profile_not_fixed_symmetric')
    # Verify fixed, symmetric quantity-linear economics, not a price-dependent
    # approximation. Only this exact registered profile ID is admitted above.
    fees = [float(calculate_fill_fees(profile, FeeFill(product=product,assetClass='FUT',
        side=side,quantity=quantity,price=price)).total)/quantity
        for side in ('buy','sell') for quantity in (1,2) for price in (1,10000)]
    if any(not math.isfinite(fee) or fee <= 0 or fee != fees[0] for fee in fees):
        raise ValueError('source_fee_profile_not_fixed_symmetric')
    return fees[0]


def resolve_source_fee_override(contract, raw):
    if raw is None:
        return None
    override = SourceExecutionFeeOverride.model_validate(raw)
    if override.sourceContractHash != contract.contract_hash or override.instrumentId != contract.instrumentId:
        raise ValueError('source_fee_override_source_mismatch')
    fee_override_per_side(override)
    return override


def freeze_source_fee_override(contract, profile_id):
    from .execution_templates import resolve_fee_profile
    profile = resolve_fee_profile(profile_id)
    override = SourceExecutionFeeOverride(sourceContractHash=contract.contract_hash,
        instrumentId=contract.instrumentId,feeProfileId=profile_id,
        feeProfileVersion=profile.version,feeProfileHash=profile.profile_hash)
    return resolve_source_fee_override(contract, override)


def source_fee_per_side(contract, override=None):
    owner = resolve_source_fee_override(contract, override)
    return contract.commissionPerContract if owner is None else fee_override_per_side(owner)
