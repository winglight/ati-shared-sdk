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
    totals=[];weights=[]
    for episode in episodes.values():
        ordered=sorted(episode,key=lambda r:r['step'])
        if len(ordered)<lookback:continue
        total=0.;weight=1.
        for i in range(lookback-1,len(ordered)):
            state=[float(v) for r in ordered[i-lookback+1:i+1]
                   for v in [*r['observation']['features'],r['observation']['currentPosition']]]
            action=choose_action(state)
            if action not in (-1,0,1):raise ValueError('offline_rl_evaluation_action_invalid')
            row=ordered[i];prop=logged_action_probabilities(row,behavior_policy)[row['behaviorAction']+1]
            weight*=float(action==row['behaviorAction'])/float(prop)
            total+=discount**(i-lookback+1)*float(row['reward'])
        totals.append(total);weights.append(weight)
    if len(totals)<2:raise ValueError('offline_rl_evaluation_episodes_insufficient')
    values=np.asarray(totals);w=np.asarray(weights)
    protocol={'schemaVersion':'ml-logged-canonical-wis.v1','discount':discount,
              'source':'SDK_CANONICAL_EXECUTION_RECEIPTS','bootstrapReplicates':500}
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
