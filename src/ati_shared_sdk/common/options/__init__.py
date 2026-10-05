"""Independent option-domain contracts and deterministic algorithms.

No database, network, broker session, or legacy strategy engine belongs here.
Validation of these objects does not authorize an order.
"""

from .errors import OptionDomainError

__all__ = ["OptionDomainError"]
