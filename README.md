# ATI Shared SDK

Private Python SDK shared by the ATI local runtime and ATI Cloud services.

This repository is private and is not published to public package indexes. Consumers must pin a
specific Git commit through the private `packages/ati-shared-sdk` submodule and install the package
from that checked-out directory.

Service applications, deployment scripts, environment files, and UI code do not belong in this
package. Only stable cross-project infrastructure and runtime contracts may be added.

Private `common.options.underlying_market` DTOs and `underlying_client` carry
owner-scoped SPY/QQQ stock chart history and reference quotes through existing
Market/Runner infrastructure. They validate the full execution context, raw
history window, stream owner/sequence and display source. They do not extend
OptionExecutionSpec/Selection exchange contracts or authorize stock/option
orders; underlying reference prices are independent of liquidation economics.
