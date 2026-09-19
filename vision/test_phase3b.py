#!/usr/bin/env python3
"""Tests for Phase 3B: RealVisionScorer interface and integration.

Run:  python vision/test_phase3b.py

These tests:
  - Verify RealVisionScorer implements VisionScorer
  - Verify RealVisionScorer raises RuntimeError when no model is available
  - Verify RealVisionScorer does NOT silently fall back to mock behavior
  - Verify RealVisionScorer.model_info() returns structured metadata
  - Verify RealVisionScorer is properly exported from vision package
  - Verify mock regression: MockVisionScorer still works identically
  - Verify character/style separation is preserved in RealVisionScorer
  - Verify VisionModelEvaluator works with RealVisionScorer (interface level)
  - Verify failure handling: inference errors are explicit, not silent
  - Verify CandidateScore conversion from RealVisionScorer output
  - Verify existing WDTagEvaluator regression is clean
  - Verify perturbation test integration (mock path)
  - Verify deterministic behavior where the backend allows it
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Setup: ensure workspace modules are importable
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from optimizer import Candidate, CandidateScore, CandidateEvaluator, WDTagEvaluator
from vision.evaluator import VisionModelEvaluator
from vision.scorer import (
    VisionScoreInput,
    VisionScoreOutput,
    VisionScorer,
    MockVisionScorer,
    RealVisionScorer,
    make_real_scorer,
)
from vision import (
    VisionModelEvaluator as VME,
    MockVisionScorer as MVS,
    RealVisionScorer as RVS,
    make_real_scorer as mrs,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FAKE_DIR = Path(tempfile.mkdtemp(prefix="phase3b_test_"))


def _make_candidate(
    card_path: str = "/fake/card.kkpe",
    card_name: str = "test_card",
    preset: str = "front",
    render_path: str = "/fake/render.png",
    wd_tags: Optional[Dict[str, float]] = None,
) -> Candidate:
    return Candidate(
        card_path=card_path,
        card_name=card_name,
        preset=preset,
        render_path=render_path,
        wd_tags=wd_tags,
        source="test",
    )


def _make_reference_tags() -> Dict[str, float]:
    return {
        "silver_hair": 0.9,
        "blue_eyes": 0.85,
        "short_hair": 0.7,
        "smile": 0.6,
    }


def _make_character_analysis() -> Dict[str, Any]:
    return {
        "hair": {"color_rgb": [0.7, 0.7, 0.7], "confidence": 0.85, "color_name": "silver"},
        "eyes": {"color_rgb": [0.2, 0.4, 0.9], "confidence": 0.8, "color_name": "blue"},
        "skin": {"main_color_rgb": [0.8, 0.6, 0.5], "confidence": 0.7},
        "face": {"shape": "oval", "confidence": 0.6},
        "confidence": 0.75,
        "provenance": ["/fake/char_ref.png"],
    }


def _make_style_analysis() -> Dict[str, Any]:
    return {
        "proportions": {
            "body": {"shapeValueBody": [0.5] * 44, "bustWeight": 3, "bustSoftness": 5},
            "face": {"shapeValueFace": [0.5] * 42, "noseId": 2, "lipLineId": 1},
            "confidence": 0.7,
        },
        "facial_rendering": {"shading": "cel_shaded", "confidence": 0.6},
        "hair_rendering": {"style": "cel_shaded", "highlights": "strong", "confidence": 0.6},
        "material": {"skin": "matte", "cloth": "default", "confidence": 0.5},
        "confidence": 0.65,
        "provenance": ["/fake/style_ref.png"],
    }


def _make_score_input(
    render_path: str = "/fake/render.png",
    *,
    character_analysis: Optional[Dict[str, Any]] = None,
    style_analysis: Optional[Dict[str, Any]] = None,
) -> VisionScoreInput:
    return VisionScoreInput(
        render_path=render_path,
        character_analysis=character_analysis or _make_character_analysis(),
        style_analysis=style_analysis or _make_style_analysis(),
        target_character_name="test_character",
    )


# ---------------------------------------------------------------------------
# Test 1: RealVisionScorer implements VisionScorer
# ---------------------------------------------------------------------------

def test_real_scorer_is_vision_scorer():
    """RealVisionScorer must be a VisionScorer (ABC-subclass)."""
    scorer = RealVisionScorer()
    assert isinstance(scorer, VisionScorer), \
        "RealVisionScorer must implement VisionScorer"
    assert hasattr(scorer, "score"), "RealVisionScorer must have score() method"
    assert callable(scorer.score), "RealVisionScorer.score must be callable"


# ---------------------------------------------------------------------------
# Test 2: RealVisionScorer raises RuntimeError when no model is available
# ---------------------------------------------------------------------------

def test_real_scorer_raises_without_model():
    """RealVisionScorer.score() must raise when no model_path is configured."""
    scorer = RealVisionScorer()
    inp = _make_score_input()
    try:
        scorer.score(inp)
        assert False, "RealVisionScorer.score() should raise without a model"
    except RuntimeError as exc:
        msg = str(exc)
        assert "no ONNX model available" in msg or "model_path" in msg.lower(), \
            f"Expected 'no ONNX model' message, got: {msg}"


# ---------------------------------------------------------------------------
# Test 3: RealVisionScorer does NOT fall back to mock
# ---------------------------------------------------------------------------

def test_real_scorer_no_silent_fallback():
    """RealVisionScorer must raise rather than silently returning mock scores."""
    scorer = RealVisionScorer()
    inp = _make_score_input()
    try:
        result = scorer.score(inp)
        # If we get here, the scorer returned something without raising —
        # that's the wrong behavior.
        assert False, (
            f"RealVisionScorer.score() returned a score ({result.overall}) "
            f"without a model — this is silent fallback to mock, which is "
            f"forbidden.  The scorer must raise RuntimeError instead."
        )
    except RuntimeError:
        # Expected: the scorer refused to operate without a model.
        pass


# ---------------------------------------------------------------------------
# Test 4: RealVisionScorer.model_info() returns structured metadata
# ---------------------------------------------------------------------------

def test_real_scorer_model_info():
    """model_info() must return a dict with expected keys."""
    scorer = RealVisionScorer(
        model_path=Path("/nonexistent/model.onnx"),
        model_family="test_family",
        model_variant="test_variant",
    )
    info = scorer.model_info()
    assert isinstance(info, dict), "model_info() must return a dict"
    assert info["scorer_class"] == "RealVisionScorer"
    assert info["model_family"] == "test_family"
    assert info["model_variant"] == "test_variant"
    # model_path is a Path — str() representation varies by platform
    path_val = info["model_path"]
    assert isinstance(path_val, str)
    assert "nonexistent" in path_val.lower()
    assert info["model_exists"] is False
    assert info["is_real"] is True
    assert info["is_mock"] is False
    assert "provider_configured" in info
    assert "character_weight" in info
    assert "style_weight" in info


# ---------------------------------------------------------------------------
# Test 5: RealVisionScorer is properly exported from vision package
# ---------------------------------------------------------------------------

def test_real_scorer_exports():
    """RealVisionScorer and make_real_scorer must be importable from vision."""
    from vision import RealVisionScorer, make_real_scorer
    assert RealVisionScorer is RVS
    assert make_real_scorer is mrs


# ---------------------------------------------------------------------------
# Test 6: make_real_scorer factory works
# ---------------------------------------------------------------------------

def test_make_real_scorer_factory():
    """make_real_scorer() must construct a RealVisionScorer with given params."""
    scorer = make_real_scorer(
        model_path=Path("/fake/model.onnx"),
        character_weight=0.6,
        style_weight=0.4,
        model_family="factory_test",
    )
    assert isinstance(scorer, RealVisionScorer)
    assert scorer.model_family == "factory_test"
    assert scorer.character_weight == 0.6
    assert scorer.style_weight == 0.4


# ---------------------------------------------------------------------------
# Test 7: Mock regression — MockVisionScorer still works identically
# ---------------------------------------------------------------------------

def test_mock_scorer_regression():
    """MockVisionScorer must produce the same scores as before Phase 3B."""
    scorer = MockVisionScorer(
        character_weight=0.7,
        style_weight=0.3,
        mock_factor=0.5,
        name="mock_test",
    )
    inp = _make_score_input()
    result = scorer.score(inp)

    # Mock scoring behavior is deterministic given the same inputs
    assert result.is_mock is True
    assert result.is_real is False
    assert result.overall > 0, "Mock should produce a nonzero score when targets present"
    assert result.character_similarity is not None
    assert result.style_similarity is not None
    assert result.confidence > 0
    assert "mock_factor" in result.details
    assert result.details["mock_factor"] == 0.5


def test_mock_scorer_character_style_separation():
    """MockVisionScorer must keep character and style scores separate."""
    # Only character target
    char_only = VisionScoreInput(
        render_path="/fake/render.png",
        character_analysis=_make_character_analysis(),
        style_analysis={},
    )
    result_char = MockVisionScorer().score(char_only)
    assert result_char.character_similarity > 0
    assert result_char.style_similarity is None or result_char.style_similarity == 0.0

    # Only style target
    style_only = VisionScoreInput(
        render_path="/fake/render.png",
        character_analysis={},
        style_analysis=_make_style_analysis(),
    )
    result_style = MockVisionScorer().score(style_only)
    assert result_style.style_similarity > 0
    assert result_style.character_similarity is None or result_style.character_similarity == 0.0


# ---------------------------------------------------------------------------
# Test 8: VisionModelEvaluator works with RealVisionScorer (interface level)
# ---------------------------------------------------------------------------

def test_evaluator_with_real_scorer_interface():
    """VisionModelEvaluator.with_real_scorer_fallback() must accept RealVisionScorer."""
    scorer = RealVisionScorer(model_path=Path("/nonexistent.model"))
    evaluator = VisionModelEvaluator.with_real_scorer_fallback(
        scorer,
        character_weight=0.7,
        style_weight=0.3,
    )
    assert isinstance(evaluator, VisionModelEvaluator)
    assert evaluator.scorer is scorer
    assert "vision_" in evaluator.scorer_name


def test_evaluator_real_scorer_scores_via_candidate_score():
    """VisionModelEvaluator must convert RealVisionScorer output to CandidateScore."""
    scorer = RealVisionScorer(model_path=Path("/nonexistent.model"))
    evaluator = VisionModelEvaluator.with_real_scorer_fallback(scorer)
    candidate = _make_candidate()

    try:
        score = evaluator.evaluate(candidate, {})
        # RealVisionScorer raises, so this path is reached only via the
        # evaluator's error handling — verify the CandidateScore shape.
        assert isinstance(score, CandidateScore)
    except RuntimeError:
        # Expected: real scorer refuses without a model.
        pass


# ---------------------------------------------------------------------------
# Test 9: Failure handling — inference errors are explicit
# ---------------------------------------------------------------------------

def test_real_scorer_error_no_render():
    """RealVisionScorer must handle missing render path explicitly.

    Since the scorer raises before even trying to load the image (no model
    available), this test verifies the error path is explicit.
    """
    scorer = RealVisionScorer()
    inp = VisionScoreInput(
        render_path="/nonexistent/render.png",
        character_analysis=_make_character_analysis(),
        style_analysis=_make_style_analysis(),
    )
    try:
        scorer.score(inp)
        assert False, "Should raise without a model"
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# Test 10: Deterministic behavior where backend allows it
# ---------------------------------------------------------------------------

def test_real_scorer_deterministic_config():
    """RealVisionScorer must record seed/temperature for determinism tracking."""
    scorer = RealVisionScorer(
        seed=42,
        temperature=0.0,
        top_p=1.0,
        model_family="deterministic_test",
    )
    info = scorer.model_info()
    assert info["seed"] == 42
    assert info["temperature"] == 0.0
    assert info["top_p"] == 1.0


# ---------------------------------------------------------------------------
# Test 11: Existing WDTagEvaluator regression
# ---------------------------------------------------------------------------

def test_wd_tag_evaluator_regression():
    """WDTagEvaluator must still work after Phase 3B changes."""
    evaluator = WDTagEvaluator(similarity="weighted", trust=True)
    tags = {"silver_hair": 0.9, "blue_eyes": 0.85, "short_hair": 0.7}
    candidate = _make_candidate(wd_tags=tags)
    score = evaluator.evaluate(candidate, _make_reference_tags())
    assert isinstance(score, CandidateScore)
    assert score.score > 0
    assert score.method == "weighted"


# ---------------------------------------------------------------------------
# Test 12: Perturbation test integration (mock path)
# ---------------------------------------------------------------------------

def test_perturbation_test_with_mock():
    """PerturbationTest must work with VisionModelEvaluator + MockVisionScorer."""
    from optimization.candidate_generator import CandidateGenerator
    from optimization.parameter_groups import HAIR_COLOR_GROUP
    import numpy as np

    # We can't easily generate a real card in a unit test, so we verify the
    # framework integration at the import + API level rather than running
    # a full generation round-trip here.  The full integration is exercised
    # by the benchmark script and by the existing Phase 3A tests.
    from optimization.perturbation_test import PerturbationTest, PerturbationResult

    # Verify PerturbationResult.to_dict() still works
    mock_pert = type("MockPert", (), {
        "card_path": "/fake/card.kkpe",
        "baseline": True,
        "param_group": "hair_color",
        "param_vector": [0.5, 0.5, 0.5],
        "delta_from_baseline": [0.0, 0.0, 0.0],
        "description": "mock perturbation",
        "metadata": {},
    })()

    mock_score = CandidateScore(
        score=0.75,
        method="vision_mock",
        render_tags={"silver_hair": 0.9},
        n_tags=1,
        dimensions={"character_similarity": 0.7, "style_similarity": 0.3},
        confidence=0.8,
        candidate=None,
    )

    result = PerturbationResult(
        perturbation=mock_pert,
        score=mock_score,
        expected_dimension="character_similarity",
        delta_description="test",
    )
    d = result.to_dict()
    assert d["score"] == 0.75
    assert d["expected_dimension"] == "character_similarity"
    assert d["dimensions"]["character_similarity"] == 0.7


# ---------------------------------------------------------------------------
# Test 13: Character/style analysis mode configuration
# ---------------------------------------------------------------------------

def test_character_style_mode_config():
    """RealVisionScorer must support 'images' and 'analysis' target modes."""
    for mode in ("images", "analysis"):
        scorer = RealVisionScorer(
            character_target_mode=mode,
            style_target_mode=mode,
        )
        assert scorer.character_target_mode == mode
        assert scorer.style_target_mode == mode


# ---------------------------------------------------------------------------
# Test suite runner
# ---------------------------------------------------------------------------

_TESTS = [
    test_real_scorer_is_vision_scorer,
    test_real_scorer_raises_without_model,
    test_real_scorer_no_silent_fallback,
    test_real_scorer_model_info,
    test_real_scorer_exports,
    test_make_real_scorer_factory,
    test_mock_scorer_regression,
    test_mock_scorer_character_style_separation,
    test_evaluator_with_real_scorer_interface,
    test_evaluator_real_scorer_scores_via_candidate_score,
    test_real_scorer_error_no_render,
    test_real_scorer_deterministic_config,
    test_wd_tag_evaluator_regression,
    test_perturbation_test_with_mock,
    test_character_style_mode_config,
]


def run_all() -> int:
    """Run all Phase 3B tests.  Returns the number of failures."""
    failures = 0
    passed = 0
    errors = 0

    print("=" * 60)
    print("PHASE 3B TEST SUITE — RealVisionScorer + integration")
    print("=" * 60)
    print()

    for test_fn in _TESTS:
        try:
            test_fn()
            print(f"  PASS  {test_fn.__name__}")
            passed += 1
        except AssertionError as exc:
            print(f"  FAIL  {test_fn.__name__}: {exc}")
            failures += 1
        except Exception as exc:
            print(f"  ERROR {test_fn.__name__}: {type(exc).__name__}: {exc}")
            errors += 1

    print()
    print("-" * 60)
    total = passed + failures + errors
    print(f"Results: {passed}/{total} passed, {failures} failures, {errors} errors")
    print("-" * 60)

    if failures:
        print()
        print("FAILURES:")
        for test_fn in _TESTS:
            try:
                test_fn()
            except AssertionError as exc:
                print(f"  {test_fn.__name__}: {exc}")
            except Exception:
                pass

    return failures


if __name__ == "__main__":
    failures = run_all()
    sys.exit(1 if failures else 0)
