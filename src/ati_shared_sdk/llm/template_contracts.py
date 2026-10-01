"""Admin references to repository-owned prompt/schema authorities.

References pin source hashes. This catalog never accepts schema bodies or paths
from administrators; runtime contract composition remains owned by its builders.
"""
from hashlib import sha256
from pathlib import Path

_AUTHORITIES = (
    ('workflow.schema', 'Core Graph / Workflow schema', 'schema', 'common/schemas/strategy_spec.py'),
    ('workflow.rules', 'Workflow generation conventions', 'convention', 'common/workflow_runtime/llm_contract.py'),
    ('strategy.profiles', 'Strategy prompt profiles', 'prompt', 'common/strategy_prompt_profiles.py'),
    ('runtime.policy', 'Runtime policy conventions', 'convention', 'common/runtime_policy_contracts.py'),
)


def template_contract_catalog() -> list[dict[str, str]]:
    root = Path(__file__).resolve().parents[1]
    items = []
    for identity, name, kind, source in _AUTHORITIES:
        digest = sha256((root / source).read_bytes()).hexdigest()
        items.append({'id': identity, 'name': name, 'kind': kind, 'version': digest,
                      'ref': identity + '@' + digest, 'source': source})
    return items


def validate_template_contract_refs(refs) -> tuple[str, ...]:
    refs = tuple(refs)
    if len(refs) != len(set(refs)):
        raise ValueError('AI_TEMPLATE_CONTRACT_DUPLICATE')
    allowed = {item['ref'] for item in template_contract_catalog()}
    if any(ref not in allowed for ref in refs):
        raise ValueError('AI_TEMPLATE_CONTRACT_UNKNOWN_OR_STALE')
    return refs
