"""Exact user-confirmed limit order submitted by the authenticated Options service."""
from datetime import date
from typing import Literal, Sequence
from pydantic import model_serializer, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier, account_key
from .canonical import decimal_string, decimal_value, digest, exact_sum, utc_datetime
from .contract import content_hash
from .economics import execution_legs, expiry_risk
from .errors import OptionDomainError, require
from .intraday_paper import copilot_paper_order
from .models import EconomicLeg, OptionExecutionSpec, OptionOrderGroupCommand, OptionPlanSpec
from .protection import ProtectionOrdersQuery
from .profit_target_trail import supports_profit_target_trail
from .schedule import ny_date
from .semantics import validate_legs, validate_semantics


def copilot_structure(legs: Sequence[EconomicLeg]) -> Literal['LONG', 'DEBIT_VERTICAL']:
    """Classify by canonical contract and strike order, independently of leg display order."""
    require(len(legs) in (1, 2), 'PAPER_SCOPE_INVALID', 'Only longs and debit verticals are supported.')
    wire = [leg.model_dump(mode='json') for leg in legs]
    right = 'CALL' if legs[0].contract.right == 'C' else 'PUT'
    family = f'LONG_{right}' if len(legs) == 1 else f'{right}_DEBIT_VERTICAL'
    try:
        for leg in wire:
            validate_semantics('CanonicalContract', leg['contract'])
        validate_legs(wire, family)
    except OptionDomainError as exc:
        raise OptionDomainError('PAPER_SCOPE_INVALID', 'Expected a standard long or a 1:1 debit vertical.') from exc
    return 'LONG' if len(legs) == 1 else 'DEBIT_VERTICAL'


def copilot_entry_structure(spec: OptionPlanSpec | OptionExecutionSpec) -> Literal['LONG', 'DEBIT_VERTICAL']:
    """Check the net entry and total cash risk before reservation and native execution."""
    structure = copilot_structure(spec.legs)
    contracts = spec.groups * sum(abs(leg.ratio) for leg in spec.legs)
    limit = decimal_value(spec.order_policy.entry_signed_limit)
    slip = decimal_value(spec.order_policy.max_adverse_slippage)
    require(1 <= contracts <= min(100, spec.risk_policy.max_contracts) and limit > 0 and slip >= 0,
            'PAPER_SCOPE_INVALID', 'The scheduled contract count or net debit is invalid.')
    worst = exact_sum([limit, slip])
    if structure == 'DEBIT_VERTICAL':
        first, second = (decimal_value(leg.contract.strike) for leg in spec.legs)
        width = exact_sum([first, second.copy_negate()]).copy_abs()
        require(worst < width, 'PAPER_SCOPE_INVALID', 'Net debit including slippage must be below spread width.')
    payoff = expiry_risk(spec.legs, groups=spec.groups, entry_signed_price=decimal_string(worst))
    require(not payoff.unbounded and payoff.max_loss_cash is not None
            and payoff.max_loss_cash <= decimal_value(spec.risk_policy.max_loss_cash),
            'PAPER_SCOPE_INVALID', 'Combined loss at the worst allowed price exceeds the order risk limit.')
    return structure


class ConfirmedOptionOpen(EvidenceModel):
    order_id: Identifier
    spec: OptionExecutionSpec
    trail_stop_enabled: bool = False
    profit_target_trail_enabled: bool = False
    profit_target_trail_profile: Literal['PROFIT_LOCK'] | None = None
    automation_grant_id: Hash | None = None

    @model_serializer(mode='wrap')
    def preserve_original_open_request(self, handler):
        result = handler(self)
        if not self.trail_stop_enabled:
            result.pop('trail_stop_enabled', None)
        if not self.profit_target_trail_enabled:
            result.pop('profit_target_trail_enabled', None)
        if self.profit_target_trail_profile is None:
            result.pop('profit_target_trail_profile', None)
        if self.automation_grant_id is None:
            result.pop('automation_grant_id', None)
        return result

    @model_validator(mode='after')
    def direct_limit(self):
        entry = self.spec.entry_policy
        authority = ('LOCAL_PAPER_AUTOMATION_GRANT' if self.automation_grant_id else 'USER_FIXED_PER_LEG_LIMIT_PRICES')
        require(entry.mode == 'MANUAL_START' and entry.trigger == 'IMMEDIATE_WHEN_ELIGIBLE'
                and entry.schedule is None and entry.underlying_trigger is None and entry.closed_bar_trigger is None
                and self.spec.order_policy.order_type == 'LMT'
                and self.spec.confirmation.manual_override_reason == authority,
                'CONFIRMED_OPEN_INVALID', 'An exact authenticated direct limit is required.')
        require(self.order_id.startswith('auto_') == bool(self.automation_grant_id),
                'PAPER_SCOPE_INVALID', 'Automatic order identity requires a recorded paper grant.')
        if self.automation_grant_id:
            require(self.spec.execution_target.environment == 'PAPER' and self.spec.exit_policy.overnight == 'DENY',
                    'PAPER_SCOPE_INVALID', 'An automatic opening must be an intraday PAPER order.')
            contract = self.spec.legs[0].contract
            if copilot_paper_order(self.order_id):
                copilot_entry_structure(self.spec)
                dte = (date.fromisoformat(contract.expiry) - date.fromisoformat(entry.trade_date)).days
                due = utc_datetime(self.spec.exit_policy.due_at)
                require(0 <= dte <= 30
                        and ny_date(utc_datetime(entry.valid_from)) == ny_date(due) == entry.trade_date
                        and utc_datetime(entry.entry_deadline) < due,
                        'PAPER_SCOPE_INVALID', 'The scheduled quantity, expiry or intraday window is invalid.')
            else:
                require(self.spec.groups == 1 and contract.underlying == 'QQQ' and len(self.spec.legs) == 1
                        and self.spec.legs[0].ratio == 1 and contract.multiplier == 100,
                        'PAPER_SCOPE_INVALID', 'A legacy grant covers only one long QQQ contract.')
        require(len(self.order_id) <= 120, 'CONFIRMED_OPEN_INVALID', 'Order identity is too long.')
        require(not self.trail_stop_enabled or self.spec.plan_profile != 'T07',
                'EXIT_RULE_INVALID', 'Trail Stop and an explicit T07 trailing rule are separate choices.')
        require(not self.profit_target_trail_enabled or (not self.trail_stop_enabled and
                supports_profit_target_trail(self.spec.exit_policy)), 'PROFIT_TARGET_TRAIL_UNAVAILABLE',
                'After-target trailing requires a fixed take-profit and no other trailing rule.')
        if self.profit_target_trail_profile is not None:
            require(self.profit_target_trail_enabled and self.spec.groups == 1 and len(self.spec.legs) == 1
                    and self.spec.legs[0].ratio == 1 and self.spec.exit_policy.overnight == 'DENY',
                    'PROFIT_LOCK_SCOPE_INVALID', 'Profit lock requires one long option contract held intraday.')
        return self

    def scope(self):
        spec = self.spec
        target = spec.execution_target
        return ProtectionOrdersQuery(context=target, protection_session_id='protection-'+digest([account_key(target), self.order_id]),
            basket_id=spec.basket_id, round_id=self.order_id,
            plan_hash=content_hash('OptionExecutionSpec', spec.model_dump(mode='json')))

    def command(self, epoch):
        scope, spec = self.scope(), self.spec
        group = dict(order_group_id=self.order_id+'_open', intent_id=self.order_id+'_intent', command_id=self.order_id,
            basket_id=scope.basket_id, round_id=scope.round_id, plan_hash=scope.plan_hash, execution_target=scope.context,
            action='OPEN', groups=spec.groups, legs=execution_legs(spec.legs, 'OPEN'),
            signed_limit=spec.order_policy.entry_signed_limit, time_in_force=spec.order_policy.time_in_force,
            reservation_id=None, protection_session_id=scope.protection_session_id, guardian_epoch=epoch,
            close_permit_id=None, status='PENDING')
        body = dict(order_group=group, bindings=spec.bindings, quote_snapshot_hash=spec.confirmation.review_snapshot_hash,
            expires_at=spec.entry_policy.entry_deadline, closing_lot_allocations=[], payload_hash='0'*64)
        # Hash the same wire values the journal and Runner will independently validate.
        group['execution_target'] = scope.context.model_dump(mode='json')
        group['legs'] = [leg.model_dump(mode='json') for leg in group['legs']]
        body['bindings'] = [binding.model_dump(mode='json') for binding in body['bindings']]
        body['payload_hash'] = content_hash('OptionOrderGroupCommand', body)
        return OptionOrderGroupCommand.model_validate(body)
