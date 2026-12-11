"""Exact user-confirmed limit order submitted by the authenticated Options service."""
from pydantic import model_serializer, model_validator

from .account_evidence import EvidenceModel, Identifier, account_key
from .canonical import digest
from .contract import content_hash
from .economics import execution_legs
from .errors import require
from .models import OptionExecutionSpec, OptionOrderGroupCommand
from .protection import ProtectionOrdersQuery
from .profit_target_trail import supports_profit_target_trail


class ConfirmedOptionOpen(EvidenceModel):
    order_id: Identifier
    spec: OptionExecutionSpec
    trail_stop_enabled: bool = False
    profit_target_trail_enabled: bool = False

    @model_serializer(mode='wrap')
    def preserve_original_open_request(self, handler):
        result = handler(self)
        if not self.trail_stop_enabled:
            result.pop('trail_stop_enabled', None)
        if not self.profit_target_trail_enabled:
            result.pop('profit_target_trail_enabled', None)
        return result

    @model_validator(mode='after')
    def direct_limit(self):
        entry = self.spec.entry_policy
        require(entry.mode == 'MANUAL_START' and entry.trigger == 'IMMEDIATE_WHEN_ELIGIBLE'
                and entry.schedule is None and entry.underlying_trigger is None and entry.closed_bar_trigger is None
                and self.spec.order_policy.order_type == 'LMT'
                and self.spec.confirmation.manual_override_reason == 'USER_FIXED_PER_LEG_LIMIT_PRICES',
                'CONFIRMED_OPEN_INVALID', 'An exact manually confirmed direct limit is required.')
        require(len(self.order_id) <= 120, 'CONFIRMED_OPEN_INVALID', 'Order identity is too long.')
        require(not self.trail_stop_enabled or self.spec.plan_profile != 'T07',
                'EXIT_RULE_INVALID', 'Trail Stop and an explicit T07 trailing rule are separate choices.')
        require(not self.profit_target_trail_enabled or (not self.trail_stop_enabled and
                supports_profit_target_trail(self.spec.exit_policy)), 'PROFIT_TARGET_TRAIL_UNAVAILABLE',
                'After-target trailing requires a fixed take-profit and no other trailing rule.')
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
