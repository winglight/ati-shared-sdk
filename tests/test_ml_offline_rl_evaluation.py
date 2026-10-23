import pytest
from ati_shared_sdk.common.ml_offline_rl_evaluation import discounted_episode_summary


def test_behavior_return_uses_candidate_discount_and_decision_window():
    rewards={'episode-a':[1.,2.,3.], 'episode-b':[1.,2.,3.]}
    result=discounted_episode_summary(rewards,discount=.5)
    assert result['mean']==result['lower95']==result['upper95']==2.75
    assert discounted_episode_summary(rewards,discount=1)['mean']==6.
    assert discounted_episode_summary(rewards,discount=0)['mean']==1.
    assert result['protocol']['clock']=='FIRST_ELIGIBLE_DECISION'
    assert result==discounted_episode_summary(rewards,discount=.5)


@pytest.mark.parametrize('discount',[-1,1.01,True,float('nan')])
def test_rejects_invalid_return_protocol(discount):
    with pytest.raises(ValueError):
        discounted_episode_summary({'a':[1.],'b':[2.]},discount=discount)


@pytest.mark.parametrize('rewards',[{'a':[1.]},{'a':[],'b':[2.]},{'a':[float('inf')],'b':[2.]}])
def test_rejects_missing_or_invalid_episode_evidence(rewards):
    with pytest.raises(ValueError):
        discounted_episode_summary(rewards,discount=.99)


def test_ope_evaluates_shared_runtime_argmax_rather_than_actor_sampling():
    import numpy as np
    from ati_shared_sdk.common.ml_offline_rl_evaluation import deployed_policy_probabilities
    candidate = {'implementation':'LINEAR_DISCRETE_IQL_V1',
        'normalization':{'mean':[0.], 'scale':[1.]},
        'policy':{'weights':[[-1.],[0.],[1.]],'bias':[0.,.2,0.]}}
    assert deployed_policy_probabilities(candidate, np.asarray([[-2.],[0.],[2.]])).tolist() == [
        [1.,0.,0.], [0.,1.,0.], [0.,0.,1.]]


def test_known_deterministic_logger_cannot_invent_counterfactual_support():
    from ati_shared_sdk.common.ml_offline_rl_evaluation import logged_action_probabilities
    policy={'policyId':'CAUSAL_TREND_POSITION_V1'}
    assert logged_action_probabilities({'behaviorAction':1},policy).tolist()==[0.,0.,1.]
    with pytest.raises(ValueError, match='deterministic_logger'):
        logged_action_probabilities({'behaviorAction':1,'behaviorActionProbabilities':[.1,.1,.8]},policy)


@pytest.mark.parametrize('raw',[[.1,.1,.7],[0.,1.,0.],[0.,float('nan'),1.],[0.,False,1.]])
def test_invalid_logging_distribution_is_rejected(raw):
    from ati_shared_sdk.common.ml_offline_rl_evaluation import logged_action_probabilities
    with pytest.raises(ValueError):
        logged_action_probabilities({'behaviorAction':1,'behaviorActionProbabilities':raw}, {'policyId':'external'})


def test_unknown_logger_requires_actual_sampling_probabilities():
    from ati_shared_sdk.common.ml_offline_rl_evaluation import logged_action_probabilities
    with pytest.raises(ValueError,match='propensity_missing'):
        logged_action_probabilities({'behaviorAction':0},{'policyId':'unknown'})


def test_closed_loop_observations_follow_evaluated_policy_positions():
    from ati_shared_sdk.common.ml_offline_rl_evaluation import deployed_policy_rollout
    candidate={'implementation':'LINEAR_DISCRETE_IQL_V1',
        'normalization':{'mean':[0.,0.],'scale':[1.,1.]},
        'policy':{'weights':[[0.,2.],[0.,0.],[0.,-2.]],'bias':[0.,-100.,1.]}}
    rows=[{'episodeId':'one','step':step,'split':'VALIDATION',
           'observation':{'features':[0.],'currentPosition':0}} for step in range(3)]
    frames=deployed_policy_rollout(candidate,rows,lookback=1)
    assert [f['action'] for f in frames]==[1,-1,1]
    assert [f['previousPosition'] for f in frames]==[0,1,-1]
    assert [f['state'][-1] for f in frames]==[0,1,-1]
    assert all(row['observation']['currentPosition']==0 for row in rows)


def test_seeded_logger_distribution_is_causal_and_checkable():
    from ati_shared_sdk.common.ml_offline_rl_evaluation import causal_trend_logging_distribution, logged_action_probabilities
    policy={'policyId':'CAUSAL_EPSILON_TREND_POSITION_V1', 'trendFeatureIndex':0,
            'deadband':.0001,'explorationProbability':.02,'explorationProtocol':'EPSILON_UNIFORM_ALL_ACTIONS'}
    raw=causal_trend_logging_distribution(.01,deadband=.0001,exploration=.02)
    assert raw==pytest.approx([.02/3,.02/3,.98+.02/3])
    row={'behaviorAction':1,'observation':{'features':[.01]},'behaviorActionProbabilities':raw}
    assert logged_action_probabilities(row,policy).tolist()==raw
    row['behaviorActionProbabilities']=[.01,.01,.98]
    with pytest.raises(ValueError,match='distribution_mismatch'):
        logged_action_probabilities(row,policy)


def test_logged_canonical_policy_with_zero_trajectory_support_is_unestimable():
    from ati_shared_sdk.common.ml_offline_rl_evaluation import logged_policy_summary
    rows=[{'episodeId':day,'step':i,'reward':.001,
           'observation':{'features':[0.], 'currentPosition':0},
           'behaviorAction':1,'behaviorActionProbabilities':[.1,.1,.8]}
          for day in ['a','b'] for i in range(4)]
    result=logged_policy_summary(rows,lookback=2,choose_action=lambda _:0,behavior_policy={'policyId':'external'})
    assert result['estimable'] is False
    assert result['mean'] is result['lower95'] is None
    assert result['failureCode']=='ZERO_TRAJECTORY_SUPPORT'


def test_collection_warmup_has_actual_degenerate_propensity():
    from ati_shared_sdk.common.ml_offline_rl_evaluation import logged_action_probabilities
    policy={'policyId':'CAUSAL_EPSILON_TREND_POSITION_V1','collectionWarmupBars':3,
            'trendFeatureIndex':0,'deadband':.0001,'explorationProbability':.3,
            'explorationProtocol':'EPSILON_UNIFORM_ALL_ACTIONS'}
    row={'step':1,'behaviorAction':0,'observation':{'features':[.1]},'behaviorActionProbabilities':[0.,1.,0.]}
    assert logged_action_probabilities(row,policy).tolist()==[0.,1.,0.]
    row['behaviorActionProbabilities']=[.1,.8,.1]
    with pytest.raises(ValueError,match='distribution_mismatch'):
        logged_action_probabilities(row,policy)
