import copy
import numpy as np
import pytest

from ati_shared_sdk.common.ml_offline_rl_evaluation import (
    trajectory_importance, logging_design_control, logged_action_probabilities)
from ati_shared_sdk.common.ml_rl_logging import EpisodeMixtureLogger, POLICY_ID, validate_episode_logging


def test_common_log_scale_recovers_equal_tiny_and_huge_weights_without_softening_zero():
    # A naive trajectory product underflows/overflows, although true Kish ESS=2.
    for pi,mu in [([.1,.9,0.],[.9,.1,0.]),([.9,.1,0.],[.1,.9,0.])]:
        result=trajectory_importance(target_probabilities=[pi]*2000,
            behavior_probabilities=[mu]*2000, actions=[-1]*2000,
            episode_ids=['a']*1000+['b']*1000)
        assert result['diagnostics']['effectiveEpisodes']==2.
        assert result['diagnostics']['effectiveEpisodeFraction']==1.
        assert result['diagnostics']['completeMatchingEpisodes']==2
        assert result['weights'].tolist()==[1.,1.]
    zero=trajectory_importance(target_probabilities=[[0.,1.,0.]]*2,
        behavior_probabilities=[[.9,.1,0.]]*2,actions=[-1]*2,episode_ids=['a','b'])
    assert zero['diagnostics']['effectiveEpisodes']==0
    assert zero['diagnostics']['exactZeroFromActionMismatchEpisodes']==2
    assert zero['diagnostics']['positiveWeightsBelowFloatRange']==0


def test_stable_weights_preserve_analytic_nonuniform_ess_and_zero_paths():
    r=trajectory_importance(target_probabilities=[[1.,0.,0.]]*3,
        behavior_probabilities=[[.5,.5,0.],[.25,.75,0.],[.5,.5,0.]],
        actions=[-1,-1,0],episode_ids=['a','b','c'])
    assert r['diagnostics']['effectiveEpisodes']==pytest.approx(36/20)
    assert r['diagnostics']['effectiveEpisodeFraction']==pytest.approx(.6)
    assert r['weights'].tolist()==[.5,1.,0.]
    assert r['diagnostics']['firstMismatchHistogram']=={'0':1}


def policy():
    return {'policyId':POLICY_ID,'seed':20261023,'deadband':.0001,
        'explorationProbability':.0001,'episodeExplorationProbability':.04,
        'collectionWarmupBars':3,'trendFeatureIndex':0}


def sample():
    logger=EpisodeMixtureLogger(policy());rows=[]
    for day in range(500):
        for step in range(65):
            # Varying sign distinguishes trend from constant-policy components.
            slope=.001 if step%9 < 5 else -.001
            probabilities,action,posterior=logger.step(str(day),step,slope)
            rows.append({'episodeId':str(day),'step':step,'behaviorAction':action,
                'behaviorActionProbabilities':probabilities,'behaviorPolicyState':posterior,
                'observation':{'features':[slope],'currentPosition':0}})
    return rows


def test_episode_mixture_exact_conditionals_and_predeclared_positive_control():
    rows=sample();p=policy();validate_episode_logging(rows,p)
    assert all(np.allclose(logged_action_probabilities(r,p),r['behaviorActionProbabilities']) for r in rows)
    assert all(min(r['behaviorActionProbabilities'])>0 for r in rows if r['step']>=3)
    control=logging_design_control(rows,lookback=4,behavior_policy=p)
    assert control['qualifiedLearnedCandidate'] is False
    assert control['trajectoryDiagnostics']['effectiveEpisodeFraction']>=.9
    assert control['trajectoryDiagnostics']['targetActionSupport']==1.
    assert control['trajectoryDiagnostics']['completeMatchingEpisodes']>=450
    # The conditional after history generally differs from the initial mixture.
    assert any(r['step']>3 and not np.allclose(r['behaviorPolicyState'],[.96,.04/3,.04/3,.04/3]) for r in rows)


def test_mixture_rejects_rewritten_propensities_history_or_actions():
    rows=sample()[:65]
    for field,value in [('behaviorAction',0),('behaviorActionProbabilities',[.1,.8,.1]),
                        ('behaviorPolicyState',[0.,1.,0.,0.])]:
        bad=copy.deepcopy(rows);bad[10][field]=value
        if bad==rows:continue
        with pytest.raises(ValueError,match='history_or_propensity'):
            validate_episode_logging(bad,policy())
    with pytest.raises(ValueError,match='discontinuity'):
        validate_episode_logging(rows[1:],policy())
