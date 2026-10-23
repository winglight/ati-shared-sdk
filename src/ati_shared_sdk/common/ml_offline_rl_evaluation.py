"""Shared return protocol for offline policy and behavior comparisons."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
import numpy as np


def discounted_episode_summary(
    episode_rewards: Mapping[str, Sequence[float]], *, discount: float,
    confidence: float = .95, seed: int = 20260905, replicates: int = 500,
) -> dict:
    """Compare the same decision windows using the same discount convention.

    Rewards are ordered from the first eligible decision of each episode, not
    its raw market-data start. The caller must supply the exact windows used by
    its candidate estimator; no behavior-policy summary from another horizon
    or discount protocol is interchangeable with these returns.
    """
    if (isinstance(discount, bool) or not isinstance(discount, (int, float))
            or not math.isfinite(discount) or not 0 <= discount <= 1
            or isinstance(confidence, bool) or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence) or not .5 <= confidence < 1
            or isinstance(replicates, bool) or not isinstance(replicates, int) or replicates < 1
            or len(episode_rewards) < 2):
        raise ValueError('offline_rl_return_protocol_invalid')
    returns = []
    for rewards in episode_rewards.values():
        if not rewards:
            raise ValueError('offline_rl_episode_rewards_empty')
        if any(isinstance(value, bool) or not isinstance(value, (int, float))
               or not math.isfinite(value) for value in rewards):
            raise ValueError('offline_rl_episode_reward_invalid')
        total = math.fsum((float(discount) ** step) * float(value) for step, value in enumerate(rewards))
        if not math.isfinite(total):
            raise ValueError('offline_rl_episode_return_nonfinite')
        returns.append(total)
    samples = np.asarray(returns, dtype=np.float64)
    rng = np.random.default_rng(seed)
    bootstrap = np.asarray([np.mean(samples[rng.integers(0, len(samples), size=len(samples))])
                            for _ in range(replicates)])
    alpha = (1 - confidence) / 2
    return {'episodes': len(samples), 'mean': round(float(np.mean(samples)), 10),
            'lower95': round(float(np.quantile(bootstrap, alpha)), 10),
            'upper95': round(float(np.quantile(bootstrap, 1 - alpha)), 10),
            'protocol': {'schemaVersion': 'ml-discounted-episode-return.v1',
                         'discount': float(discount), 'confidence': float(confidence),
                         'bootstrapReplicates': replicates, 'clock': 'FIRST_ELIGIBLE_DECISION',
                         'source': 'OBSERVED_VALIDATION_REWARDS'}}


def logged_action_probabilities(row: Mapping, behavior_policy: Mapping) -> np.ndarray:
    """Use the logging distribution, never substitute a fitted behavior model.

    Legacy causal-trend artifacts have a known deterministic logger. Such a
    logger provides no counterfactual action support, even if BC is uncertain.
    """
    action = row.get("behaviorAction")
    if isinstance(action, bool) or action not in (-1, 0, 1):
        raise ValueError("offline_rl_logged_action_invalid")
    raw = row.get("behaviorActionProbabilities")
    if raw is None:
        if behavior_policy.get("policyId") != "CAUSAL_TREND_POSITION_V1":
            raise ValueError("offline_rl_logging_propensity_missing")
        raw = [float(action == value) for value in (-1, 0, 1)]
    if (not isinstance(raw, list) or len(raw) != 3
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) or not 0 <= v <= 1 for v in raw)
            or not math.isclose(math.fsum(raw), 1., abs_tol=1e-12, rel_tol=0.)
            or raw[action + 1] <= 0):
        raise ValueError("offline_rl_logging_propensity_invalid")
    if behavior_policy.get("policyId") == "CAUSAL_EPSILON_TREND_POSITION_V1":
        if behavior_policy.get("explorationProtocol") != "EPSILON_UNIFORM_ALL_ACTIONS":
            raise ValueError("offline_rl_logging_protocol_unsupported")
        index = behavior_policy.get("trendFeatureIndex")
        features = (row.get("observation") or {}).get("features")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0 or not isinstance(features, list) or index >= len(features):
            raise ValueError("offline_rl_logging_feature_contract_invalid")
        expected = causal_trend_logging_distribution(features[index], deadband=behavior_policy.get("deadband"),
                                                      exploration=behavior_policy.get("explorationProbability"))
        warmup = behavior_policy.get("collectionWarmupBars", 0)
        if warmup:
            if not isinstance(warmup,int) or warmup < 0 or not isinstance(row.get('step'),int):
                raise ValueError("offline_rl_collection_warmup_invalid")
            if row['step'] < warmup:
                expected = [0.,1.,0.]
        if not np.allclose(raw, expected, atol=1e-12, rtol=0.):
            raise ValueError("offline_rl_logging_distribution_mismatch")
    from .ml_rl_logging import POLICY_ID, components
    if behavior_policy.get("policyId") == POLICY_ID:
        posterior = np.asarray(row.get("behaviorPolicyState"), dtype=np.float64)
        if (posterior.shape != (4,) or not np.isfinite(posterior).all()
                or np.any(posterior < 0) or not np.isclose(posterior.sum(), 1., atol=1e-12, rtol=0)):
            raise ValueError("offline_rl_episode_mixture_posterior_invalid")
        slope = row['observation']['features'][behavior_policy['trendFeatureIndex']]
        expected = ([0.,1.,0.] if row['step'] < behavior_policy['collectionWarmupBars'] else
            posterior @ components(slope, deadband=behavior_policy['deadband'],
                                   exploration=behavior_policy['explorationProbability']))
        if not np.allclose(raw, expected, atol=1e-12, rtol=0):
            raise ValueError("offline_rl_logging_distribution_mismatch")
    from .ml_rl_logging import FROZEN_POLICY_ID
    if behavior_policy.get('policyId') == FROZEN_POLICY_ID:
        posterior = np.asarray(row.get('behaviorPolicyState'), dtype=np.float64)
        if (posterior.shape != (2,) or not np.isfinite(posterior).all()
                or np.any(posterior < 0) or not np.isclose(posterior.sum(), 1., atol=1e-12, rtol=0)):
            raise ValueError('offline_rl_episode_mixture_posterior_invalid')
        delta = behavior_policy['explorationProbability']
        target = np.full(3, delta/3.)
        target[row['targetPolicyAction']+1] += 1-delta
        trend = causal_trend_logging_distribution(
            row['observation']['features'][behavior_policy['trendFeatureIndex']],
            deadband=behavior_policy['deadband'], exploration=delta)
        expected = ([0.,1.,0.] if row['step'] < behavior_policy['collectionWarmupBars'] else
                    posterior @ np.vstack([target, trend]))
        if not np.allclose(raw, expected, atol=1e-12, rtol=0):
            raise ValueError('offline_rl_logging_distribution_mismatch')
    probabilities = np.asarray(raw, dtype=np.float64)
    if behavior_policy.get("policyId") == "CAUSAL_TREND_POSITION_V1" and probabilities[action + 1] != 1.:
        raise ValueError("offline_rl_deterministic_logger_probability_mismatch")
    return probabilities


def deployed_policy_probabilities(candidate: Mapping, raw_states: np.ndarray) -> np.ndarray:
    """Distribution of the deployed argmax policy, using its shared scorer.

    Actor softmax scores express confidence. The inference runtime executes
    argmax rather than sampling them; OPE must evaluate that same policy.
    """
    from .ml_model_runtime import score_discrete_target_position_policy
    names = [f"state_{i}" for i in range(raw_states.shape[1])]
    model = {"schemaVersion": "ati-discrete-target-position-policy.v1",
             "algorithm": candidate.get("implementation"), "actions": [-1, 0, 1],
             "featureNames": names, "normalization": candidate.get("normalization"),
             "policy": candidate.get("policy")}
    probabilities = np.zeros((len(raw_states), 3), dtype=np.float64)
    for index, state in enumerate(raw_states):
        action, _, _ = score_discrete_target_position_policy(model, state, feature_names=names)
        probabilities[index, action + 1] = 1.
    return probabilities


def causal_trend_logging_distribution(slope: float, *, deadband: float, exploration: float = 0.) -> list[float]:
    """Causal, known-propensity logger used to collect research episodes.

    Epsilon exploration samples uniformly from all three actions. The exact
    collection distribution is retained, including the preferred-action mass.
    This is a collection policy, not a learned trading policy.
    """
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in (slope, deadband, exploration)) or not 0 < deadband < 1 or not 0 <= exploration < 1:
        raise ValueError("offline_rl_logging_protocol_invalid")
    preferred = 1 if slope > deadband else -1 if slope < -deadband else 0
    result = [exploration / 3.] * 3
    result[preferred + 1] += 1. - exploration
    return result


def causal_episode_rollout(rows: Sequence[Mapping], *, lookback: int, choose_action) -> list[dict]:
    """Roll a price-taker policy forward with its own previous target position.

    Logged positions may initialize the pre-decision lookback only. Subsequent
    observations use the evaluated policy's position, exactly as inference does.
    """
    if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback < 1:
        raise ValueError("offline_rl_rollout_lookback_invalid")
    episodes: dict[str, list[Mapping]] = {}
    for row in rows:
        episodes.setdefault(str(row["episodeId"]), []).append(row)
    frames = []
    for episode_id, episode in episodes.items():
        ordered = sorted(episode, key=lambda row: row["step"])
        if len(ordered) < lookback:
            continue
        if len({row.get("split") for row in ordered}) != 1:
            raise ValueError("offline_rl_rollout_split_invalid")
        history = []
        previous = ordered[lookback-1]["observation"]["currentPosition"]
        for index, row in enumerate(ordered):
            position = row["observation"]["currentPosition"] if index < lookback-1 else previous
            history.append([*row["observation"]["features"], position])
            if index < lookback-1:
                continue
            state = [v for window in history[-lookback:] for v in window]
            action = choose_action(state)
            if isinstance(action, bool) or action not in (-1, 0, 1):
                raise ValueError("offline_rl_rollout_action_invalid")
            frames.append({"episodeId":episode_id, "row":row, "state":state,
                           "previousPosition":previous, "action":int(action)})
            previous = int(action)
    return frames


def deployed_policy_rollout(candidate: Mapping, rows: Sequence[Mapping], *, lookback: int) -> list[dict]:
    def choose(state):
        return int(np.argmax(deployed_policy_probabilities(candidate, np.asarray([state]))[0])) - 1
    return causal_episode_rollout(rows, lookback=lookback, choose_action=choose)


def logged_policy_summary(rows, *, lookback, choose_action, behavior_policy, discount=1.):
    """Trajectory WIS on real logged execution, never an invented counterfactual fill.

    A zero-support result is explicitly unestimable. Training can complete while
    OPE/promotion remains blocked; no zero-return replacement is made.
    """
    episodes={}
    for row in rows:episodes.setdefault(row['episodeId'],[]).append(row)
    totals=[];targets=[];behaviors=[];actions=[];identifiers=[]
    from .ml_rl_logging import validate_episode_logging
    validate_episode_logging(rows, behavior_policy)
    for episode in episodes.values():
        ordered=sorted(episode,key=lambda r:r['step'])
        if len(ordered)<lookback:continue
        total=0.
        for i in range(lookback-1,len(ordered)):
            state=[float(v) for r in ordered[i-lookback+1:i+1]
                   for v in [*r['observation']['features'],r['observation']['currentPosition']]]
            action=choose_action(state)
            if action not in (-1,0,1):raise ValueError('offline_rl_evaluation_action_invalid')
            row=ordered[i]
            targets.append([float(action==a) for a in (-1,0,1)])
            behaviors.append(logged_action_probabilities(row,behavior_policy))
            actions.append(row['behaviorAction']);identifiers.append(row['episodeId'])
            total+=discount**(i-lookback+1)*float(row['reward'])
        totals.append(total)
    if len(totals)<2:raise ValueError('offline_rl_evaluation_episodes_insufficient')
    importance=trajectory_importance(target_probabilities=targets, behavior_probabilities=behaviors,
        actions=actions,episode_ids=identifiers)
    values=np.asarray(totals);w=importance['weights']
    protocol={'schemaVersion':'ml-logged-canonical-wis.v1','discount':discount,
              'source':'SDK_CANONICAL_EXECUTION_RECEIPTS','bootstrapReplicates':500,
              'supportDiagnostics':importance['diagnostics']}
    empty={'episodes':len(values),'mean':None,'lower95':None,'upper95':None,
           'estimable':False,'failureCode':'ZERO_TRAJECTORY_SUPPORT','protocol':protocol}
    if not np.isfinite(w).all() or w.sum()<=0:return empty
    mean=float(w@values/w.sum());rng=np.random.default_rng(20261023);boot=[]
    for _ in range(500):
        chosen=rng.integers(0,len(values),len(values));mass=w[chosen].sum()
        if mass<=0:return {**empty,'mean':mean,'failureCode':'BOOTSTRAP_TRAJECTORY_SUPPORT_INSUFFICIENT'}
        boot.append(float(w[chosen]@values[chosen]/mass))
    return {'episodes':len(values),'mean':mean,'lower95':float(np.quantile(boot,.025)),
            'upper95':float(np.quantile(boot,.975)),'estimable':True,'protocol':protocol}


def trajectory_importance(*, target_probabilities, behavior_probabilities, actions, episode_ids):
    """Exact zero stays zero; common log scaling preserves WIS and Kish ESS.

    A positive path lost through floating-point products is a numerical issue;
    an action with zero target probability is a mathematical zero. No clipping,
    smoothing, dropping episodes or policy softening is permitted here.
    """
    target = np.asarray(target_probabilities, dtype=np.float64)
    behavior = np.asarray(behavior_probabilities, dtype=np.float64)
    a = np.asarray(actions)
    if (target.ndim != 2 or target.shape[1] != 3 or behavior.shape != target.shape
            or a.shape != (len(target),) or len(episode_ids) != len(target) or not len(target)
            or not np.isfinite(target).all() or not np.isfinite(behavior).all()
            or np.any(target < 0) or np.any(behavior < 0)
            or not np.allclose(target.sum(axis=1), 1., atol=1e-12, rtol=0)
            or not np.allclose(behavior.sum(axis=1), 1., atol=1e-12, rtol=0)
            or not np.isin(a, [-1,0,1]).all() or a.dtype.kind == 'b'):
        raise ValueError('offline_rl_importance_input_invalid')
    selected = a.astype(np.int64)+1
    pi = target[np.arange(len(a)), selected]
    mu = behavior[np.arange(len(a)), selected]
    if np.any(mu <= 0):
        raise ValueError('offline_rl_importance_logged_action_has_zero_propensity')
    episodes = {}
    for i, episode in enumerate(episode_ids):
        episodes.setdefault(episode, []).append(i)
    logs=[]; prefixes=[]; mismatch_prefixes=[]; lengths=[]; maximum=0.
    unsupported = np.sum(target*(behavior == 0), axis=1)
    for indexes in episodes.values():
        lengths.append(len(indexes))
        exact_zero = next((j for j,i in enumerate(indexes) if pi[i] == 0), None)
        prefixes.append(len(indexes) if exact_zero is None else exact_zero)
        if exact_zero is not None:mismatch_prefixes.append(exact_zero)
        logs.append(-math.inf if exact_zero is not None else math.fsum(math.log(pi[i])-math.log(mu[i]) for i in indexes))
        maximum = max(maximum, max(float(pi[i]/mu[i]) for i in indexes))
    logw=np.asarray(logs); finite=np.isfinite(logw)
    weights=np.zeros(len(logw), dtype=np.float64)
    if finite.any():weights[finite]=np.exp(logw[finite]-np.max(logw[finite]))
    ess=float(weights.sum()**2 / (weights@weights)) if weights.sum() else 0.
    normalized = weights / weights.sum() if weights.sum() else weights
    diagnostics={'maximumNormalizedWeight':float(normalized.max()),
        'topThreeNormalizedWeightMass':float(np.sort(normalized)[-3:].sum()),
        'maximumLogTrajectoryWeight':float(logw[finite].max()) if finite.any() else None,
        'schemaVersion':'ml-trajectory-support-diagnostics.v1',
        'episodes':len(episodes),'eligibleTransitions':len(a),
        'completeMatchingEpisodes':int(finite.sum()),
        'exactZeroFromActionMismatchEpisodes':int((~finite).sum()),
        'positiveWeightsBelowFloatRange':int(np.sum(logw[finite] < math.log(float(np.nextafter(0.,1.))))),
        'positiveWeightsAboveFloatRange':int(np.sum(logw[finite] > math.log(np.finfo(np.float64).max))),
        'matchingActionRate':float(np.mean(pi > 0)),
        'maximumMatchingPrefixSteps':max(prefixes),
        'firstMismatchHistogram':{str(k):mismatch_prefixes.count(k) for k in sorted(set(mismatch_prefixes))},
        'episodeLengthHistogram':{str(k):lengths.count(k) for k in sorted(set(lengths))},
        'maximumStepRatio':maximum,'targetActionSupport':float(np.mean(1.-unsupported)),
        'effectiveEpisodes':ess,'effectiveEpisodeFraction':ess/len(episodes),
        'weightComputation':'LOG_SPACE_COMMON_SCALE_NO_CLIPPING',
        'failureCause':'NO_COMPLETE_MATCHING_TRAJECTORIES' if not finite.any() else None}
    return {'weights':weights,'logWeights':logw,'diagnostics':diagnostics}


def logging_design_control(rows, *, lookback, behavior_policy):
    """A predeclared causal trend control, never a trained model's admission."""
    from .ml_rl_logging import validate_episode_logging
    validate_episode_logging(rows, behavior_policy)
    eligible=[r for r in rows if r['step'] >= lookback-1]
    targets=[]
    for r in eligible:
        slope=r['observation']['features'][behavior_policy['trendFeatureIndex']]
        deadband=behavior_policy['deadband']
        action=1 if slope>deadband else -1 if slope < -deadband else 0
        targets.append([float(action==a) for a in (-1,0,1)])
    diagnostic=trajectory_importance(target_probabilities=targets,
        behavior_probabilities=[logged_action_probabilities(r,behavior_policy) for r in eligible],
        actions=[r['behaviorAction'] for r in eligible],episode_ids=[r['episodeId'] for r in eligible])['diagnostics']
    return {'policyId':'PREDECLARED_CAUSAL_TREND_CONTROL','qualifiedLearnedCandidate':False,
            'purpose':'SAMPLING_DESIGN_POSITIVE_CONTROL_ONLY','trajectoryDiagnostics':diagnostic}
