"""Stable financial identity, independent of connection profile and generation."""

import re

from .account_evidence import account_key
from .canonical import digest
from .errors import require
from .models import ExecutionTarget


def option_execution_key(target: ExecutionTarget, raw_execution_id: str, contract_id: str) -> str:
    require(type(raw_execution_id) is str and 0 < len(raw_execution_id) <= 128 and raw_execution_id == raw_execution_id.strip(),
            "EXECUTION_ID_INVALID", "A complete unmodified native execution ID is required.")
    require(type(contract_id) is str and bool(re.fullmatch(r"opt_[0-9a-f]{64}", contract_id)),
            "CONTRACT_MISMATCH", "A canonical option contract ID is required.")
    return "opt:" + digest([account_key(target), raw_execution_id, contract_id])
