# Explicit strategy-session deadline opening price

`strategy-session-close.v1` supports the optional field
`liquidationPricePolicy: "deadline_bar_open"`. This is a source-strategy execution
contract, not an account Risk rule or an additional EE rule.

When explicitly selected, the existing native session policy waits for the bar
whose **opening timestamp equals the frozen session close minus
`forceCloseBeforeCloseMinutes`**, then uses its actual `open`. It does not use the
preceding bar's close, the target bar's future close, a later opening price, or a
backdated fill. Missing the deadline bar or its valid opening price fails closed.
This policy remains effective with Strategy Risk disabled. It does not change the
independent Risk rule's own liquidation price semantics or weaken its cutoff.

If the field is absent or `null`, it is omitted from serialized contracts and
all previous native liquidation behavior remains unchanged. Existing
`researchObservedBarPolicy` behavior also remains unchanged; this new field does
not grant permission to manufacture or bypass that policy's admission contract.
A valid authoritative frozen session calendar is still required.

Entry admission remains strictly `moment < close - max(noEntry, forceClose)`.
No offset default is introduced. In a synthetic five-minute grid with a
16:00 session close and an explicitly chosen force-close offset of 5, an entry
at 15:50 requires `5 <= noEntryBeforeCloseMinutes < 10`; an offset of 10 rejects
15:50. A signal from the 15:45–15:50 bar is known at 15:50 and can target the
15:50 next-bar opening, not 15:55. Analogous synthetic early-close and DST tests
verify timestamps, but they do not establish an authoritative market calendar
or authorize a particular strategy's parameter choices.

Tests: `tests/test_strategy_session_deadline_open.py`, plus existing session,
no-overnight, observed-bar and source-execution contract suites. Synthetic native
replay checks preserve actual quantity and normal fee calculation, and compare
whole versus split-at-deadline execution without introducing a new calculation
engine.
