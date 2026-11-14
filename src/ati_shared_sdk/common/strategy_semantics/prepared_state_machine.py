"""Private, independently owned scalar plans for immutable runtime programs.

Only internal engines may retain these objects alongside their compiled-config
cache. They never contain market rows, machine state or checkpoints. Public
compiled programs and ASTs retain their ordinary mutable behavior.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from . import state_machine as sm, window_dsl as wd


@dataclass(frozen=True)
class _PreparedStateMachine:
    program: sm.CompiledStateMachineProgram
    machine_evaluators: dict[int, Any]
    window_evaluators: dict[str, Any]
    enabled: bool = True

    def compatible(self) -> bool:
        return (self.enabled
                and sm.scan_state_machine is sm._CANONICAL_SCAN_STATE_MACHINE
                and sm.evaluate_expression is wd._CANONICAL_EVALUATE_EXPRESSION
                and wd.evaluate_expression is wd._CANONICAL_EVALUATE_EXPRESSION
                and sm.evaluate_window_program is wd._CANONICAL_EVALUATE_WINDOW_PROGRAM
                and wd.evaluate_window_program is wd._CANONICAL_EVALUATE_WINDOW_PROGRAM
                and wd._eval is wd._CANONICAL_SCALAR_EVAL
                and wd._eval_call is wd._CANONICAL_SCALAR_CALL
                and sm._prepare_scalar_expression is wd._CANONICAL_PREPARE_SCALAR
                and wd._prepare_scalar_expression is wd._CANONICAL_PREPARE_SCALAR)


def _prepare_state_machine(program: sm.CompiledStateMachineProgram) -> _PreparedStateMachine:
    # Do not borrow a public mutable AST: callers may continue editing it.
    owned = deepcopy(program)
    if owned.registered_program is not None or not _PreparedStateMachine(owned, {}, {}).compatible():
        return _PreparedStateMachine(owned, {}, {}, enabled=False)
    expressions = list(owned.exports.values())
    for machine in owned.machines:
        for transition in machine.transitions:
            expressions.extend([transition.when, *transition.assignments.values()])
    return _PreparedStateMachine(
        owned,
        {id(expression): wd._prepare_scalar_expression(expression.tree.body)
         for expression in expressions},
        {name: wd._prepare_scalar_expression(expression.tree.body)
         for name, expression in owned.windows.outputs.items()},
    )


def _scan_prepared_state_machine(rows, prepared: _PreparedStateMachine, **kwargs):
    """Use the canonical scan, retaining every validation and checkpoint step."""
    if prepared.compatible():
        return sm.scan_state_machine(rows, prepared.program, _prepared_scalar=prepared, **kwargs)
    return sm.scan_state_machine(rows, prepared.program, **kwargs)
