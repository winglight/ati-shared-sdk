"""An optional, request-local bound for a prepaid, pinned model invocation."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .request_budget import validate_request_budget


@dataclass(frozen=True, slots=True)
class LlmExecutionBudget:
    provider_id: str
    model: str
    max_total_tokens: int

    def __post_init__(self):
        if not self.provider_id.strip() or not self.model.strip() or type(self.max_total_tokens) is not int or self.max_total_tokens < 1:
            raise ValueError("AI_EXECUTION_BUDGET_INVALID")


@dataclass(slots=True)
class LlmExecutionContext:
    budget: LlmExecutionBudget
    dispatch_count: int = 0


_execution = ContextVar("llm_execution_budget", default=None)


@contextmanager
def llm_execution_budget(budget: LlmExecutionBudget):
    context = LlmExecutionContext(budget)
    token = _execution.set(context)
    try:
        yield context
    finally:
        _execution.reset(token)


def current_execution_budget():
    context = _execution.get()
    return context.budget if context is not None else None


def mark_execution_dispatched():
    context = _execution.get()
    if context is not None:
        context.dispatch_count += 1


def bound_request_payload(payload, *, model, parameter, native=True):
    """Bound the actual complete wire payload; estimates are never billing receipts."""
    budget = current_execution_budget()
    if budget is None:
        return payload.get(parameter)
    if not native:
        raise ValueError("AI_METERED_PROVIDER_REQUIRED")
    if model != budget.model or payload.get("model") != budget.model or payload.get("previous_response_id"):
        raise ValueError("AI_EXECUTION_PIN_CHANGED")
    configured = payload.get(parameter)
    # Measure the whole provider payload, including all rendered instructions and
    # attachments. Leave room for the output-limit field's additional digits.
    payload[parameter] = 1
    receipt = validate_request_budget(payload, model=model, output_tokens=1)
    input_bound = receipt["inputTokenUpperBound"]
    if input_bound is None:
        raise ValueError("AI_EXECUTION_INPUT_BOUND_UNKNOWN")
    maximum = budget.max_total_tokens - input_bound - 16
    if configured is not None:
        maximum = min(maximum, configured)
    if maximum < 1:
        raise ValueError("AI_EXECUTION_TOKEN_BUDGET_EXCEEDED")
    payload[parameter] = maximum
    final = validate_request_budget(payload, model=model, output_tokens=maximum)
    if final["inputTokenUpperBound"] + maximum > budget.max_total_tokens:
        raise ValueError("AI_EXECUTION_TOKEN_BUDGET_EXCEEDED")
    return maximum
