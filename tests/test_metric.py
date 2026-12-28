"""Pooled AACR counts through Harbor's actual custom-metric subprocess."""
from pathlib import Path

import pytest

from harbor.metrics.uv_script import UvScript

from benchmarks.aacr.metric import compute


SCRIPT = Path(__file__).resolve().parents[1] / 'benchmarks/aacr/metric.py'


def reward(expected, generated, matched_generated, matched_references):
    return {
        'expected_notes': expected,
        'generated_notes': generated,
        'matched_generated_notes': matched_generated,
        'matched_file_semantic_notes': matched_references,
    }


def test_harbor_metric_pools_unequal_denominators(tmp_path, monkeypatch):
    # A different cwd exercises script imports, not an installed copy of this repo.
    monkeypatch.chdir(tmp_path)
    result = UvScript(SCRIPT).compute([
        dict(reward(2, 1, 1, 2), balanced_score=1),
        dict(reward(5, 9, 1, 1), balanced_score=1),
        reward(3, 0, 0, 0),  # A complete review with no findings is scored,
        None,                # and a trial without a score is missing.
    ])

    assert result == {
        'total_instances': 4,
        'candidate_instances': 3,
        'evaluated_instances': 3,
        'missing_instances': 1,
        'expected_notes': 10,
        'generated_notes': 10,
        'matched_generated_notes': 2,
        'matched_file_semantic_notes': 3,
        'file_semantic_match_rate': .2,
        'file_semantic_recall_rate': .3,
        'balanced_score': .24,
    }


def test_no_scored_reviews_has_zero_counts():
    assert compute([None, None]) == {
        'total_instances': 2, 'candidate_instances': 0, 'evaluated_instances': 0, 'missing_instances': 2,
        **reward(0, 0, 0, 0), 'file_semantic_match_rate': 0, 'file_semantic_recall_rate': 0, 'balanced_score': 0}


def test_balanced_score_preserves_upstream_rounding_of_rates():
    result = compute([reward(1, 12, 1, 1)])

    assert result['file_semantic_match_rate'] == .083
    assert result['file_semantic_recall_rate'] == 1
    assert result['balanced_score'] == .153  # Unrounded input rates give .154.


@pytest.mark.parametrize('invalid', [None, True, -1, 1.0])
def test_count_values_must_be_nonnegative_integers(invalid):
    with pytest.raises(ValueError, match='expected_notes must be a nonnegative integer'):
        compute([dict(reward(2, 1, 1, 2), expected_notes=invalid)])


def test_an_empty_list_is_not_a_missing_reward():
    with pytest.raises(ValueError, match='must be an object or null'):
        compute([[]])


@pytest.mark.parametrize('counts', [
    (3, 1, 2, 3),  # more new generated hits than generated findings
    (2, 2, 1, 3),  # more covered references than reference findings
    (3, 3, 2, 1),  # each new generated hit must cover a new reference
    (3, 3, 0, 1),  # covered references require a generated hit
])
def test_impossible_match_counts_are_rejected(counts):
    with pytest.raises(ValueError, match='impossible AACR match counts'):
        compute([reward(*counts)])
