# BBE73 bounded calendar technical revision

`common.market_data.bbe73_calendar` supplies a read-only, deterministic calendar
snapshot and a narrowly constrained definition patch. It does not create plans,
start research, access prices, repair missing data, or grant qualification.

## Evidence

The module records all holiday and early-closing dates from these NYSE/ICE
notices, plus the exceptional Carter closure, and cross-checks every scheduled
session against the SDK's existing `exact_session_schedule` XNYS implementation:

- [2019–2021](https://ir.theice.com/press/news-details/2018/NYSE-Group-Announces-2019-2020-and-2021-Holiday-and-Early-Closings-Calendar/default.aspx)
- [2022–2024](https://ir.theice.com/press/news-details/2021/NYSE-Group-Announces-2022-2023-and-2024-Holiday-and-Early-Closings-Calendar/default.aspx)
- [2023–2025](https://ir.theice.com/press/news-details/2022/NYSE-Group-Announces-2023-2024-and-2025-Holiday-and-Early-Closings-Calendar/default.aspx)
- [2025-01-09 closure](https://ir.theice.com/press/news-details/2024/The-New-York-Stock-Exchange-Will-Close-Markets-on-January-9-to-Honor-the-Passing-of-Former-President-Jimmy-Carter-on-National-Day-of-Mourning/default.aspx)

`exchange_calendars` is not the official publisher. Its package version and the
canonical UTC schedule are bound into the snapshot hash. A schedule disagreement
fails closed. Supported local-date bounds are 2019-05-06 through 2025-12-31,
inclusive. An explicit `warmupStartDate` extends the calendar before the first
scoring date by six complete sessions (holidays/early closes excluded), using the
verified 2019–2025 tables. `warmupScored=false`; this is not proof that source
bars exist. No 2026 calendar/price inputs are used.

## Consumer contract

1. Read the exact owner/tenant source branch, frozen parent plan, configuration
   hash and strategy artifact. Preserve original artifacts and run history.
2. Call `build_bbe73_calendar_snapshot(start_date, end_date)`; review its hash.
3. Call `patch_bbe73_calendar(workflow, snapshot)`. The helper regenerates the
   evidence and rejects tampering. It only replaces the three original 2025
   calendar predicates with membership in `parameters.fullSessionDates`, replaces
   those calendar parameters, and updates calendar metadata. All other fields
   remain unchanged. It does not accept arbitrary expression patches.
4. Persist only through a formal owner/CAS/idempotent technical-revision path,
   creating a new immutable DRAFT and recording exact source/target hashes and
   diff. Never overwrite a frozen plan, borrow old PASS gates, or call this a
   numeric-threshold optimization. This helper itself does not provide that path.
5. Dataset development and causal-input windows must be validated against the
   snapshot by the consumer. Enlarging them is a separate approved R03 revision.
   A declared dataset end that includes sealed holdout is not authority to read
   holdout. Unsupported/out-of-scope dates are technical missing, not economic
   zero signals. Final validation outside 2025 needs separate evidence.

Calendar validity is not physical coverage. Existing exact session coverage must
still detect entirely absent days and missing bars; the original state machine
still requires six complete prior sessions, retains 5-day TR/opening ratio logic,
and its missing-bar latch. Prefix data cannot be silently shortened or invented.
The 15:50 closed-bar exit still requires the exact real 15:55 next opening, not
an overnight fallback. Early-close sessions remain excluded, as in the original
strategy, rather than shifting exits or changing the TR history. Quantity 100,
fees, EE, risk policy and source identity are untouched.
