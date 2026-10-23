"""Predeclared collection, exact mixture weights and actual execution history."""
import asyncio
import copy
import math

import numpy as np
import pytest
from ati_shared_sdk.common.ml_canonical_rl import collect_episodes
from ati_shared_sdk.common.ml_rl_logging import (FROZEN_POLICY_ID, FrozenCandidateLogger,
    candidate_fingerprint, validate_candidate_logging)
from ati_shared_sdk.common.ml_offline_rl_evaluation import trajectory_importance, logged_action_probabilities
from test_canonical_rl_execution import market


def candidate(width):
    return {'candidateId':'fixed-before-collection','implementation':'LINEAR_DISCRETE_IQL_V1',
        'normalization':{'mean':[0.]*width,'scale':[1.]*width},
        'policy':{'weights':[[0.]*width]*3,'bias':[0.,0.,1.]}}


def policy(model, warmup=0):
    return {'policyId':FROZEN_POLICY_ID,'candidateFingerprint':candidate_fingerprint(model),
        'candidateEpisodeMass':.98,'explorationProbability':.0001,'seed':20261023,
        'collectionWarmupBars':warmup,'trendFeatureIndex':0,'deadband':.0001}


def test_complete_cohorts_have_exact_bounded_weights_without_dropping_days():
    p=policy(candidate(1));logger=FrozenCandidateLogger(p)
    target=[];behavior=[];actions=[];ids=[]
    for day in range(416):
        for step in range(62):
            probs,action,_=logger.step(str(day),step,-.001,1)
            target.append([0.,0.,1.]);behavior.append(probs);actions.append(action);ids.append(day)
    result=trajectory_importance(target_probabilities=target,behavior_probabilities=behavior,
        actions=actions,episode_ids=ids)
    d=result['diagnostics']
    assert d['episodes']==416 and d['eligibleTransitions']==416*62
    assert d['effectiveEpisodeFraction']>=.9
    assert d['maximumNormalizedWeight']<.003
    assert d['maximumLogTrajectoryWeight']<=math.log(1/(.98*(1-2*.0001/3)**62))+1e-10
    assert d['weightComputation']=='LOG_SPACE_COMMON_SCALE_NO_CLIPPING'
    assert d['completeMatchingEpisodes']<416  # Nonmatches retained with exact zero.


def test_real_shared_replay_candidate_uses_own_account_history_and_exact_fee_receipts():
    bars,calendar,adapter=market();model=candidate(40);p=policy(model,warmup=3)
    rows,proof=asyncio.run(collect_episodes(bars,columns={'trend_slope_24':[-.001]*len(bars)},
        feature_names=['trend_slope_24'],calendar=calendar,adapter=adapter,
        evaluation={'policy':p,'candidate':model,'episodeIds':[d['date'] for d in calendar]}))
    validate_candidate_logging(rows,p,model,lookback=4)
    assert all(np.allclose(logged_action_probabilities(r,p),r['behaviorActionProbabilities']) for r in rows)
    assert len(rows)==3*77
    assert all(r['executionOutcome']['positionAfter']==0 for r in rows if r['terminal'])
    assert sum(r['executionOutcome']['commissionUsd'] for r in rows)==pytest.approx(1.24*proof['closedTrades'])
    corrupt=copy.deepcopy(rows);corrupt[4]['targetPolicyAction']=-1
    with pytest.raises(ValueError,match='history_or_propensity'):
        validate_candidate_logging(corrupt,p,model,lookback=4)
    altered=copy.deepcopy(model);altered['policy']['bias']=[1.,0.,0.]
    with pytest.raises(ValueError,match='binding_mismatch'):
        validate_candidate_logging(rows,p,altered,lookback=4)
    with pytest.raises(ValueError,match='incomplete'):
        validate_candidate_logging(rows[1:],p,model,lookback=4)


@pytest.mark.parametrize('key,value',[('candidateEpisodeMass',1.),('candidateEpisodeMass',True),
    ('explorationProbability',0.),('explorationProbability',float('nan')),('seed',True)])
def test_invalid_collection_configuration_is_rejected(key,value):
    p=policy(candidate(1));p[key]=value
    with pytest.raises(ValueError,match='configuration_invalid'):FrozenCandidateLogger(p)
