# Explicit graph exit ownership (BUG828)

A connected `decision.signal_rule_engine.exitRules` emits exit intent. Strategy
v3's authoritative EE spec must explicitly consume that intent. New Cloud
definition admission calls `validate_signal_exit_ownership`; old model reads,
historical results, and runtime arbitration are unchanged. Existing enabled
partial and route-scoped signal consumers remain valid explicit choices.

`with_close_only_signal_exit_owner(workflow, rule_id=...)` creates a detached,
reviewable definition candidate. It appends only one enabled state rule using
`reverse_signal.reduce_then_close`, `any_route` and `close_only`. It refuses to
replace any existing enabled signal owner. The caller must review and save the
candidate through native owner/configuration CAS as a new immutable draft.
The helper does not save, freeze, dispatch, revise old evidence or authorize
research. It does not repair data coverage or claim economic performance.

The BBE73 frozen C1 graph has a 15:50 bar-close exit and exact 15:55 next-open
contract, but its only EE rule was `opening-reference-stop`. A real graph/native
Cloud regression reproduces that omission and verifies the explicit candidate
closes both long and short at the actual 15:55 opening price, once, including
pending-order serialization and a new runner consuming the restored session.

The same regression exposed a terminal liquidation hole: an unfilled exact
exit could be replaced by `flatten_at_end` at the final close. The shared order
owner now raises the existing `exact_next_bar_open_exit_unavailable` diagnostic
before terminal settlement. Single and multiple-lot replay check both final
session and final-chunk boundaries; all lots are checked before any settlement.
Nonfinal chunks preserve pending orders. Nonexact/legacy terminal policy stays
available. Fees, quantities, stops, actual quote times and fills are untouched.
