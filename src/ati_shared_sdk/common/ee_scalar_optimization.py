"""Explicit static EE optimization leaves; not permission for arbitrary numerics.

The caller freezes a concrete index path, values and semantic anchor in its
manifest. Runtime validation still compiles the entire EE Spec separately.
"""
from collections.abc import Mapping
from copy import deepcopy
import math

from .exit_protection import ProtectionActivation, ProtectionReference

SCALAR_CONTRACT_VERSION = 'ee-static-scalar-optimization.v1'


def scalar_contract(path, anchor):
    """Resolve only the four supported non-RR leaves against a frozen anchor."""
    if (not isinstance(path, list) or len(path) < 4 or path[0] != 'rules'
            or type(path[1]) is not int or path[1] < 0 or path[2] != 'triggerParams'
            or not isinstance(anchor, Mapping)):
        raise ValueError('invalid_static_ee_scalar_binding')
    semantic = anchor.get('semantic')
    suffix = path[3:]
    common = {'contractVersion', 'ruleId', 'semantic', 'layer', 'enabled'}
    if (anchor.get('contractVersion') != SCALAR_CONTRACT_VERSION
            or not isinstance(anchor.get('ruleId'), str) or not anchor['ruleId'].strip()
            or anchor.get('enabled') is not True):
        raise ValueError('invalid_static_ee_scalar_anchor')
    if semantic == 'break_even.after_rr' and suffix == ['activateAtRR']:
        expected, layer, minimum, exclusive = common, 'profit', 0, False
    elif semantic == 'hard_stop.atr_multiple' and suffix == ['value']:
        expected, layer, minimum, exclusive = common | {'mode', 'unit'}, 'risk', 0, True
        if anchor.get('mode') != 'atr_multiple' or anchor.get('unit') != 'atr':
            raise ValueError('invalid_static_ee_scalar_anchor')
    elif (semantic == 'protection.staged' and len(suffix) == 4
          and suffix[0] == 'stages' and type(suffix[1]) is int and suffix[1] >= 0
          and suffix[2:] in (['activation', 'threshold'], ['reference', 'distance'])):
        expected = common | {'stageId', 'activationMetric', 'referenceMode', 'updateOn'}
        layer, minimum = 'profit', 0
        exclusive = suffix[2] == 'reference'
        if (not isinstance(anchor.get('stageId'), str) or not anchor['stageId'].strip()
                or anchor.get('activationMetric') != 'profit_r'
                or anchor.get('referenceMode') != 'atr'
                or anchor.get('updateOn') != 'on_price_update'):
            raise ValueError('invalid_static_ee_scalar_anchor')
    else:
        raise ValueError('unsupported_static_ee_scalar_path')
    if set(anchor) != expected or anchor.get('layer') != layer:
        raise ValueError('invalid_static_ee_scalar_anchor')
    return {'contractVersion': SCALAR_CONTRACT_VERSION, 'minimum': minimum,
            'exclusiveMinimum': exclusive, 'path': deepcopy(path), 'anchor': dict(anchor)}


def validate_scalar_value(value, contract):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('static_ee_scalar_requires_finite_number')
    if value < contract['minimum'] or (contract['exclusiveMinimum'] and value == contract['minimum']):
        raise ValueError('static_ee_scalar_out_of_range')
    # The declared nested numeric bounds also pass their authoritative models.
    leaf = contract['path'][-2:]
    if leaf == ['activation', 'threshold']:
        ProtectionActivation.model_validate({'metric': 'profit_r', 'threshold': value})
    elif leaf == ['reference', 'distance']:
        ProtectionReference.model_validate({'mode': 'atr', 'distance': value})


def verify_scalar_anchor(spec, path, anchor):
    scalar_contract(path, anchor)
    try:
        row = spec['rules'][path[1]]
        observed = {'contractVersion': SCALAR_CONTRACT_VERSION,
                    **{key: row[key] for key in ('ruleId', 'semantic', 'layer', 'enabled')}}
        if len(path) == 7:
            stage = row['triggerParams']['stages'][path[4]]
            observed.update(stageId=stage['stageId'], activationMetric=stage['activation']['metric'],
                            referenceMode=stage['reference']['mode'], updateOn=stage['updateOn'])
        elif anchor['semantic'] == 'hard_stop.atr_multiple':
            observed.update({key: row['triggerParams'][key] for key in ('mode', 'unit')})
        if observed != anchor:
            raise ValueError('static_ee_scalar_anchor_changed')
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError('static_ee_scalar_anchor_missing') from exc
