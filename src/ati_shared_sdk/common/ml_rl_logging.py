"""Known-propensity loggers. Episode mixtures retain exact history conditionals."""
from __future__ import annotations

import hashlib
import math
import numpy as np

POLICY_ID = 'CAUSAL_EPISODE_MIXTURE_POSITION_V1'


def uniform(seed, key):
    return int.from_bytes(hashlib.sha256(f'{seed}:{key}'.encode()).digest()[:8], 'big') / 2**64


def draw(probabilities, value):
    cumulative = 0.
    for index, probability in enumerate(probabilities):
        cumulative += probability
        if value < cumulative:
            return index
    return len(probabilities) - 1


def components(slope, *, deadband, exploration):
    from .ml_offline_rl_evaluation import causal_trend_logging_distribution
    trend = causal_trend_logging_distribution(slope, deadband=deadband, exploration=exploration)
    constants = np.full((3, 3), exploration / 3., dtype=np.float64)
    constants[np.arange(3), np.arange(3)] += 1. - exploration
    return np.vstack([trend, constants])


class EpisodeMixtureLogger:
    """One policy component per episode; small step exploration keeps positivity.

    The recorded propensity marginalizes the latent component conditional on
    the observed action history. Recording its selected component probability
    instead would be a biased importance ratio. Randomness is not a hidden
    market/account state, nor an input exposed to the learned trading policy.
    """
    def __init__(self, policy):
        self.policy = policy
        self.state = {}
        e = policy['episodeExplorationProbability']
        delta = policy['explorationProbability']
        if (not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                    and math.isfinite(v) for v in (e, delta))
                or not 0 < e < 1 or not 0 < delta < 1
                or not isinstance(policy['seed'], int) or isinstance(policy['seed'], bool)):
            raise ValueError('offline_rl_episode_mixture_configuration_invalid')
        self.prior = np.array([1.-e, e/3., e/3., e/3.])

    def step(self, episode, step, slope):
        if episode not in self.state:
            self.state[episode] = (self.prior.copy(),
                draw(self.prior, uniform(self.policy['seed'], episode+':component')), 0)
        posterior, component, expected_step = self.state[episode]
        if step != expected_step:
            raise ValueError('offline_rl_episode_mixture_step_discontinuity')
        before = posterior.copy()
        if step < self.policy['collectionWarmupBars']:
            probabilities, action = np.array([0., 1., 0.]), 0
        else:
            distributions = components(slope, deadband=self.policy['deadband'],
                                       exploration=self.policy['explorationProbability'])
            probabilities = posterior @ distributions
            action = draw(distributions[component], uniform(self.policy['seed'], f'{episode}:{step}')) - 1
            posterior = posterior * distributions[:, action+1] / probabilities[action+1]
            posterior /= posterior.sum()
        self.state[episode] = (posterior, component, step+1)
        return probabilities.tolist(), action, before.tolist()


def validate_episode_logging(rows, policy):
    if policy.get('policyId') != POLICY_ID:
        return
    logger = EpisodeMixtureLogger(policy)
    episodes = {}
    for row in rows:
        episodes.setdefault(row['episodeId'], []).append(row)
    for episode, items in episodes.items():
        for row in sorted(items, key=lambda r:r['step']):
            slope = row['observation']['features'][policy['trendFeatureIndex']]
            probabilities, action, posterior = logger.step(episode, row['step'], slope)
            if (row['behaviorAction'] != action
                    or not np.allclose(row.get('behaviorActionProbabilities', []), probabilities, atol=1e-12, rtol=0)
                    or not np.allclose(row.get('behaviorPolicyState', []), posterior, atol=1e-12, rtol=0)):
                raise ValueError('offline_rl_episode_mixture_history_or_propensity_mismatch')


FROZEN_POLICY_ID = 'FROZEN_CANDIDATE_EPISODE_MIXTURE_V1'


def candidate_fingerprint(candidate):
    import json
    # Identity includes normalization and all parameters, not a display name.
    return hashlib.sha256(json.dumps(candidate, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


class FrozenCandidateLogger:
    """Candidate fixed before collection, exact conditional mixture propensity."""
    def __init__(self, policy):
        self.policy = policy
        mass, delta = policy['candidateEpisodeMass'], policy['explorationProbability']
        if (any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                for v in (mass, delta)) or not 0 < mass < 1 or not 0 < delta < 1
                or not isinstance(policy['seed'], int) or isinstance(policy['seed'], bool)):
            raise ValueError('offline_rl_frozen_candidate_logger_configuration_invalid')
        self.prior = np.array([mass, 1-mass], dtype=np.float64)
        self.state = {}

    def step(self, episode, step, slope, target_action):
        if target_action not in (-1, 0, 1) or isinstance(target_action, bool):
            raise ValueError('offline_rl_frozen_candidate_action_invalid')
        if episode not in self.state:
            self.state[episode] = (self.prior.copy(),
                draw(self.prior, uniform(self.policy['seed'], episode+':component')), 0)
        posterior, component, expected_step = self.state[episode]
        if step != expected_step:
            raise ValueError('offline_rl_episode_mixture_step_discontinuity')
        before = posterior.copy()
        if step < self.policy['collectionWarmupBars']:
            probabilities, action = np.array([0., 1., 0.]), 0
        else:
            from .ml_offline_rl_evaluation import causal_trend_logging_distribution
            delta = self.policy['explorationProbability']
            target = np.full(3, delta/3.)
            target[target_action+1] += 1-delta
            distributions = np.vstack([target, causal_trend_logging_distribution(slope,
                deadband=self.policy['deadband'], exploration=delta)])
            probabilities = posterior @ distributions
            action = draw(distributions[component], uniform(self.policy['seed'], f'{episode}:{step}'))-1
            posterior = posterior * distributions[:, action+1] / probabilities[action+1]
            posterior /= posterior.sum()
        self.state[episode] = (posterior, component, step+1)
        return probabilities.tolist(), action, before.tolist()


def validate_candidate_logging(rows, policy, candidate, *, lookback):
    if (policy.get('policyId') != FROZEN_POLICY_ID
            or policy.get('candidateFingerprint') != candidate_fingerprint(candidate)
            or policy.get('collectionWarmupBars') != lookback-1):
        raise ValueError('offline_rl_frozen_candidate_binding_mismatch')
    from .ml_offline_rl_evaluation import deployed_policy_probabilities
    logger = FrozenCandidateLogger(policy)
    episodes = {}
    for row in rows:
        episodes.setdefault(row['episodeId'], []).append(row)
    for episode, items in episodes.items():
        ordered = sorted(items, key=lambda r:r['step'])
        for index, row in enumerate(ordered):
            if row['step'] != index:
                raise ValueError('offline_rl_frozen_candidate_episode_incomplete')
            target = 0
            if index >= lookback-1:
                state = [v for r in ordered[index-lookback+1:index+1]
                         for v in [*r['observation']['features'], r['observation']['currentPosition']]]
                target = int(np.argmax(deployed_policy_probabilities(candidate, np.asarray([state]))[0]))-1
            probabilities, action, posterior = logger.step(episode, index,
                row['observation']['features'][policy['trendFeatureIndex']], target)
            if (row.get('targetPolicyAction') != target or row['behaviorAction'] != action
                    or not np.allclose(row.get('behaviorActionProbabilities', []), probabilities, atol=1e-12, rtol=0)
                    or not np.allclose(row.get('behaviorPolicyState', []), posterior, atol=1e-12, rtol=0)):
                raise ValueError('offline_rl_frozen_candidate_history_or_propensity_mismatch')
