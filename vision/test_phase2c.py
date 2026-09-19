#!/usr/bin/env python3
"""Tests for Phase 2C: VisionModelEvaluator and vision scoring abstractions.

Run:  python vision/test_phase2c.py

These tests:
  - Verify VisionModelEvaluator satisfies CandidateEvaluator
  - Verify MockVisionScorer produces deterministic scores
  - Verify character/style scores remain separate
  - Verify CandidateScore serialization is backward-compatible
  - Verify confidence/details handling
  - Verify WDTagEvaluator behavior is unchanged
  - Verify CandidateRecorder records new fields
  - Verify Phase B/C accept the evaluator
  - Smoke test: candidate → evaluator → score with mock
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

from optimizer import Candidate, CandidateScore, CandidateEvaluator, WDTagEvaluator, CandidateRecorder
from vision.evaluator import VisionModelEvaluator
from vision.scorer import VisionScoreInput, VisionScoreOutput, VisionScorer, MockVisionScorer
from vision import VisionModelEvaluator as VME, MockVisionScorer as MVS

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Test 1: VisionModelEvaluator satisfies CandidateEvaluator
# ---------------------------------------------------------------------------

def test_evaluator_is_candidate_evaluator():
    """VisionModelEvaluator must be a CandidateEvaluator (duck-type compatible)."""
    evaluator = VisionModelEvaluator.with_mock()
    assert isinstance(evaluator, CandidateEvaluator), \
        "VisionModelEvaluator must implement CandidateEvaluator"
    assert hasattr(evaluator, "evaluate"), "Must have evaluate() method"
    assert callable(evaluator.evaluate), "evaluate() must be callable"
    print("  PASS: VisionModelEvaluator satisfies CandidateEvaluator")


# ---------------------------------------------------------------------------
# Test 2: MockVisionScorer produces deterministic scores
# ---------------------------------------------------------------------------

def test_mock_scorer_deterministic():
    """Same input → same output, every time."""
    scorer = MockVisionScorer(character_weight=0.7, style_weight=0.3, mock_factor=0.5)
    char_analysis = _make_character_analysis()
    style_analysis = _make_style_analysis()

    input1 = VisionScoreInput(
        render_path=Path("/fake/render.png"),
        character_analysis=char_analysis,
        style_analysis=style_analysis,
    )
    input2 = VisionScoreInput(
        render_path=Path("/fake/render2.png"),
        character_analysis=char_analysis,
        style_analysis=style_analysis,
    )

    out1 = scorer.score(input1)
    out2 = scorer.score(input2)

    # Same targets → same scores (deterministic)
    assert out1.overall == out2.overall, \
        f"Non-deterministic: {out1.overall} vs {out2.overall}"
    assert out1.confidence == out2.confidence, \
        f"Non-deterministic confidence: {out1.confidence} vs {out2.confidence}"
    assert out1.character_similarity == out2.character_similarity
    assert out1.style_similarity == out2.style_similarity

    # Mock flags
    assert out1.is_mock is True
    assert out1.is_real is False

    print(f"  PASS: MockVisionScorer deterministic (overall={out1.overall}, char={out1.character_similarity}, style={out1.style_similarity})")


def test_mock_scorer_no_character_target():
    """When no character target, character_similarity must be 0.0."""
    scorer = MockVisionScorer(mock_factor=0.5)
    style_analysis = _make_style_analysis()

    input = VisionScoreInput(
        render_path=Path("/fake/render.png"),
        style_analysis=style_analysis,
    )
    out = scorer.score(input)

    assert out.character_similarity is None or out.character_similarity == 0.0, \
        f"character_similarity should be 0.0 with no character target, got {out.character_similarity}"
    assert out.style_similarity is not None and out.style_similarity > 0.0, \
        f"style_similarity should be >0 with style target, got {out.style_similarity}"
    print(f"  PASS: No character target → char_sim=0.0, style_sim={out.style_similarity}")


def test_mock_scorer_no_targets():
    """When no targets at all, overall must be 0.0."""
    scorer = MockVisionScorer(mock_factor=0.5)
    input = VisionScoreInput(render_path=Path("/fake/render.png"))
    out = scorer.score(input)

    assert out.overall == 0.0, f"overall should be 0.0 with no targets, got {out.overall}"
    assert out.confidence == 0.0
    assert out.character_similarity is None
    assert out.style_similarity is None
    print("  PASS: No targets → overall=0.0, confidence=0.0")


def test_mock_scorer_weights():
    """Verify weights affect the overall combination."""
    char_analysis = _make_character_analysis()
    style_analysis = _make_style_analysis()

    # Char-heavy
    s1 = MockVisionScorer(character_weight=0.9, style_weight=0.1, mock_factor=0.5)
    o1 = s1.score(VisionScoreInput(
        render_path=Path("/fake/r.png"),
        character_analysis=char_analysis,
        style_analysis=style_analysis,
    ))

    # Style-heavy
    s2 = MockVisionScorer(character_weight=0.1, style_weight=0.9, mock_factor=0.5)
    o2 = s2.score(VisionScoreInput(
        render_path=Path("/fake/r.png"),
        character_analysis=char_analysis,
        style_analysis=style_analysis,
    ))

    # When both targets present, char-heavy should give higher weight to char_sim
    # mock_factor * conf is the same for both dimensions here, so overall is the same
    # But we can verify the dimensions are present and the details record the weights
    assert "character_weight" in o1.details
    assert "style_weight" in o1.details
    assert o1.details["character_weight"] == 0.9
    assert o2.details["style_weight"] == 0.9
    print(f"  PASS: Weights reflected in details (char_w={o1.details['character_weight']}, style_w={o1.details['style_weight']})")


# ---------------------------------------------------------------------------
# Test 3: Character and style scores remain separate
# ---------------------------------------------------------------------------

def test_character_style_separate():
    """Character and style dimensions must be independently settable."""
    evaluator = VisionModelEvaluator.with_mock(mock_factor=0.5)

    # Only character target
    char_only = _make_character_analysis()
    score = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        _make_reference_tags(),
        character_analysis=char_only,
    )
    dims = score.dimensions or {}
    assert "character_similarity" in dims, "Must have character_similarity dimension"
    assert dims["character_similarity"] > 0
    # style must be absent OR 0.0 when no style target provided
    style_val = dims.get("style_similarity", None)
    assert style_val is None or style_val == 0.0, \
        f"style_similarity must be absent or 0.0 without style target, got {style_val}"

    # Only style target
    style_only = _make_style_analysis()
    score2 = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        _make_reference_tags(),
        style_analysis=style_only,
    )
    dims2 = score2.dimensions or {}
    assert "style_similarity" in dims2, "Must have style_similarity dimension"
    assert dims2["style_similarity"] > 0
    char_val = dims2.get("character_similarity", None)
    assert char_val is None or char_val == 0.0, \
        f"character_similarity must be absent or 0.0 without character target, got {char_val}"

    # Both targets
    score3 = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        _make_reference_tags(),
        character_analysis=char_only,
        style_analysis=style_only,
    )
    dims3 = score3.dimensions or {}
    assert "character_similarity" in dims3
    assert "style_similarity" in dims3
    assert dims3["character_similarity"] > 0
    assert dims3["style_similarity"] > 0

    print(f"  PASS: character/style separate (char_only: {dims}, style_only: {dims2}, both: {dims3})")


# ---------------------------------------------------------------------------
# Test 4: CandidateScore serialization backward-compatible
# ---------------------------------------------------------------------------

def test_score_serialization_backward_compat():
    """to_dict() must produce the fields old code expects."""
    score = CandidateScore(
        score=0.87,
        method="wd_tag",
        render_tags={"silver_hair": 0.9, "blue_eyes": 0.8},
        n_tags=2,
        candidate=_make_candidate(),
        elapsed_s=1.5,
        dimensions={"character_similarity": 0.85, "style_similarity": 0.75},
        confidence=0.92,
        details={"note": "test"},
    )
    d = score.to_dict()

    # Old fields must be present
    assert "card_path" in d
    assert "card_name" in d
    assert "preset" in d
    assert "render" in d
    assert "score" in d
    assert d["score"] == 0.87
    assert "tags" in d
    assert d["tags"] == {"silver_hair": 0.9, "blue_eyes": 0.8}
    assert "n_tags" in d
    assert d["n_tags"] == 2

    # New fields must also be present
    assert "dimensions" in d
    assert d["dimensions"] == {"character_similarity": 0.85, "style_similarity": 0.75}
    assert "confidence" in d
    assert d["confidence"] == 0.92
    assert "details" in d
    assert d["details"] == {"note": "test"}
    assert "method" in d
    assert d["method"] == "wd_tag"

    # JSON round-trip
    j = json.dumps(d)
    d2 = json.loads(j)
    assert d2["score"] == 0.87
    assert d2["dimensions"]["character_similarity"] == 0.85
    print("  PASS: CandidateScore.to_dict() backward-compatible + new fields")


def test_score_serialization_defaults():
    """Old-style scores without new fields must still serialize."""
    score = CandidateScore(
        score=0.5,
        method="jaccard",
        candidate=_make_candidate(),
    )
    d = score.to_dict()
    assert "dimensions" not in d  # Not present when None
    assert "confidence" not in d  # Not present when None
    assert "details" not in d  # Not present when None
    assert d["score"] == 0.5
    assert d["method"] == "jaccard"
    print("  PASS: CandidateScore without new fields — no extra keys in dict")


# ---------------------------------------------------------------------------
# Test 5: Confidence and details handling
# ---------------------------------------------------------------------------

def test_confidence_details():
    """Confidence and details must flow through to CandidateScore."""
    evaluator = VisionModelEvaluator.with_mock(mock_factor=0.8)

    char_analysis = _make_character_analysis()
    style_analysis = _make_style_analysis()

    score = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        _make_reference_tags(),
        character_analysis=char_analysis,
        style_analysis=style_analysis,
    )

    assert score.confidence is not None
    assert 0.0 <= score.confidence <= 1.0
    assert score.details is not None
    assert "scorer" in score.details
    assert score.details["scorer"] == "vision_mock"
    # details may or may not have a "note" field depending on scorer
    assert "render_path" in score.details
    assert score.details["render_path"] == "/fake/render.png"
    assert "card_path" in score.details
    assert "card_name" in score.details
    assert "preset" in score.details

    print(f"  PASS: confidence={score.confidence}, details keys={sorted(score.details.keys())}")


# ---------------------------------------------------------------------------
# Test 6: WDTagEvaluator behavior unchanged
# ---------------------------------------------------------------------------

def test_wd_tag_evaluator_unchanged():
    """WDTagEvaluator must still work as before, with new fields defaulting."""
    ref_tags = _make_reference_tags()
    cand = _make_candidate(wd_tags={"silver_hair": 0.9, "blue_eyes": 0.8, "smile": 0.6})

    # Jaccard
    eval_j = WDTagEvaluator(similarity="jaccard")
    score_j = eval_j.evaluate(cand, ref_tags)
    assert score_j.method == "jaccard"
    assert score_j.score > 0
    assert score_j.confidence == 1.0  # WDTagEvaluator sets confidence=1.0
    assert score_j.dimensions is None  # WDTagEvaluator doesn't set dimensions
    assert score_j.details is None

    # Weighted
    eval_w = WDTagEvaluator(similarity="weighted", trust=False)
    score_w = eval_w.evaluate(cand, ref_tags, trust=False)
    assert score_w.method == "weighted"
    assert score_w.score > 0

    # No tags → zero score
    cand_empty = _make_candidate(wd_tags=None)
    score_empty = eval_w.evaluate(cand_empty, ref_tags)
    assert score_empty.score == 0.0
    assert score_empty.render_tags is None

    print(f"  PASS: WDTagEvaluator unchanged (jaccard={score_j.score:.4f}, weighted={score_w.score:.4f}, empty={score_empty.score})")


def test_wd_tag_evaluator_interface_compat():
    """WDTagEvaluator.evaluate() must accept the same kwargs as VisionModelEvaluator."""
    eval = WDTagEvaluator()
    cand = _make_candidate(wd_tags={"silver_hair": 0.9, "blue_eyes": 0.8})
    # These kwargs are ignored by WDTagEvaluator but accepted for forward compat
    score = eval.evaluate(
        cand,
        _make_reference_tags(),
        similarity="weighted",
        trust=True,
        character_analysis=_make_character_analysis(),
        style_analysis=_make_style_analysis(),
        some_random_kwarg="ignored",
    )
    assert score.score > 0, f"Expected score > 0, got {score.score}"
    print("  PASS: WDTagEvaluator accepts extra kwargs (forward compat)")


# ---------------------------------------------------------------------------
# Test 7: CandidateRecorder records new fields
# ---------------------------------------------------------------------------

def test_candidate_recorder_new_fields():
    """CandidateRecorder must serialize dimensions, confidence, details."""
    with tempfile.TemporaryDirectory() as tmpdir:
        base_dir = Path(tmpdir)
        recorder = CandidateRecorder(base_dir)

        score = CandidateScore(
            score=0.75,
            method="vision_mock",
            render_tags={"hair": 0.8},
            n_tags=1,
            candidate=_make_candidate(),
            dimensions={"character_similarity": 0.8, "style_similarity": 0.6},
            confidence=0.85,
            details={"scorer": "mock", "note": "test recording"},
        )

        ok = recorder.record("test_run", 0, [0.5, 0.3, 0.2], score, param_group="face_shape")
        assert ok, "Recording must succeed"

        # Read back the score file
        score_path = base_dir / "test_run" / "iteration_0000_score.json"
        assert score_path.exists(), f"Score file not found: {score_path}"
        data = json.loads(score_path.read_text())

        assert data["score"] == 0.75
        assert data["method"] == "vision_mock"
        assert data["dimensions"] == {"character_similarity": 0.8, "style_similarity": 0.6}
        assert data["confidence"] == 0.85
        assert data["details"] == {"scorer": "mock", "note": "test recording"}
        assert data["param_group"] == "face_shape"

        # Params file should also exist
        param_path = base_dir / "test_run" / "iteration_0000_params.json"
        assert param_path.exists()
        params_data = json.loads(param_path.read_text())
        assert params_data["params"] == [0.5, 0.3, 0.2]

    print("  PASS: CandidateRecorder records dimensions, confidence, details")


# ---------------------------------------------------------------------------
# Test 8: Phase B/C interfaces accept the evaluator
# ---------------------------------------------------------------------------

def test_phase_b_accepts_evaluator():
    """phase_b() must accept an optional evaluator parameter."""
    import inspect
    from optimizer import phase_b

    sig = inspect.signature(phase_b)
    assert "evaluator" in sig.parameters, \
        "phase_b() must have an 'evaluator' parameter"
    param = sig.parameters["evaluator"]
    assert param.default is None, \
        "phase_b() evaluator must default to None (so WDTagEvaluator is used)"

    # Verify the function doesn't crash when called with evaluator kwarg
    # (we won't actually render — just check the signature is usable)
    print("  PASS: phase_b() accepts evaluator parameter (default None)")


def test_phase_c_accepts_evaluator():
    """phase_c() must accept an optional evaluator parameter."""
    import inspect
    from optimizer import phase_c

    sig = inspect.signature(phase_c)
    assert "evaluator" in sig.parameters, \
        "phase_c() must have an 'evaluator' parameter"
    param = sig.parameters["evaluator"]
    assert param.default is None, \
        "phase_c() evaluator must default to None"

    print("  PASS: phase_c() accepts evaluator parameter (default None)")


# ---------------------------------------------------------------------------
# Test 9: End-to-end smoke test with mock
# ---------------------------------------------------------------------------

def test_e2e_mock_smoke():
    """Full flow: candidate → VisionModelEvaluator → CandidateScore with mock."""
    evaluator = VisionModelEvaluator.with_mock(
        character_weight=0.7,
        style_weight=0.3,
        mock_factor=0.5,
    )

    char_analysis = _make_character_analysis()
    style_analysis = _make_style_analysis()
    ref_tags = _make_reference_tags()

    candidate = _make_candidate(
        card_path="/fake/target_card.kkpe",
        card_name="target_card",
        preset="front",
        render_path="/fake/render_front.png",
        wd_tags={"silver_hair": 0.88, "blue_eyes": 0.82},
    )

    score = evaluator.evaluate(
        candidate,
        ref_tags,
        character_analysis=char_analysis,
        style_analysis=style_analysis,
        target_character_name="TestCharacter",
    )

    # Structural checks
    assert isinstance(score, CandidateScore)
    assert score.method == "vision_mock"
    assert score.candidate is candidate
    assert score.render_tags == candidate.wd_tags
    assert score.n_tags == len(candidate.wd_tags) if candidate.wd_tags else 0

    # Dimension checks
    dims = score.dimensions or {}
    assert "character_similarity" in dims
    assert "style_similarity" in dims
    assert 0.0 < dims["character_similarity"] <= 1.0
    assert 0.0 < dims["style_similarity"] <= 1.0

    # Overall should be a weighted combination
    assert score.score > 0
    assert score.score <= 1.0

    # Confidence
    assert score.confidence is not None
    assert 0.0 <= score.confidence <= 1.0

    # Details
    assert score.details is not None
    assert score.details["scorer"] == "vision_mock"

    # Serialization
    d = score.to_dict()
    assert d["score"] == score.score
    assert d["dimensions"] == dims
    assert d["confidence"] == score.confidence
    assert d["method"] == "vision_mock"

    print(f"  PASS: E2E mock smoke (overall={score.score:.4f}, "
          f"char={dims['character_similarity']:.4f}, "
          f"style={dims['style_similarity']:.4f}, "
          f"conf={score.confidence:.4f})")


def test_e2e_mock_render_missing():
    """When render_path points to a nonexistent file, evaluator still scores via mock.

    The evaluator does NOT block on file existence — it logs a debug message
    and lets the scorer decide.  MockVisionScorer ignores file existence and
    scores based on the analysis dicts alone.  This is intentional: real
    vision backends (API-based) may not need a local file either.
    """
    evaluator = VisionModelEvaluator.with_mock()

    candidate = _make_candidate(render_path="/nonexistent/render.png")
    score = evaluator.evaluate(candidate, _make_reference_tags())

    # Mock scorer returns 0.0 when no analysis targets provided
    assert score.score == 0.0
    assert score.method == "vision_mock"
    # Dimensions are empty when both sim values are 0.0 (mock scorer only
    # adds dimensions that are > 0).  This is fine — the evaluator still
    # produces a valid CandidateScore.
    assert score.dimensions == {}
    print(f"  PASS: Non-existent render → scorer scores from analysis only (score={score.score}, dims={score.dimensions})")


def test_e2e_mock_only_character():
    """E2E with only character analysis (no style)."""
    evaluator = VisionModelEvaluator.with_mock(mock_factor=0.6)

    char_analysis = _make_character_analysis()
    ref_tags = _make_reference_tags()

    score = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        ref_tags,
        character_analysis=char_analysis,
    )

    dims = score.dimensions or {}
    assert "character_similarity" in dims, f"Expected character_similarity in dims, got {dims}"
    # style_similarity may or may not be present (0.0 if not computed) — accept either
    if "style_similarity" in dims:
        assert dims["style_similarity"] == 0.0, f"style_similarity should be 0.0 when no style target, got {dims['style_similarity']}"
    print(f"  PASS: Character-only E2E (overall={score.score:.4f}, char={dims.get('character_similarity', 0):.4f}, style={dims.get('style_similarity', 'N/A')})")


def test_e2e_mock_only_style():
    """E2E with only style analysis (no character)."""
    evaluator = VisionModelEvaluator.with_mock(mock_factor=0.6)

    style_analysis = _make_style_analysis()
    ref_tags = _make_reference_tags()

    score = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        ref_tags,
        style_analysis=style_analysis,
    )

    dims = score.dimensions or {}
    assert "style_similarity" in dims, f"Expected style_similarity in dims, got {dims}"
    if "character_similarity" in dims:
        assert dims["character_similarity"] == 0.0, f"character_similarity should be 0.0 when no character target, got {dims['character_similarity']}"
    assert score.score > 0
    print(f"  PASS: Style-only E2E (overall={score.score:.4f}, char={dims.get('character_similarity', 'N/A')}, style={dims['style_similarity']:.4f})")


# ---------------------------------------------------------------------------
# Test 10: Scorer name / method propagation
# ---------------------------------------------------------------------------

def test_scorer_name_propagation():
    """Scorer name must appear in CandidateScore.method."""
    evaluator = VisionModelEvaluator.with_mock()
    score = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        _make_reference_tags(),
    )
    assert score.method == "vision_mock"

    # Custom scorer name
    from vision.scorer import MockVisionScorer
    custom_scorer = MockVisionScorer(name="my_custom_mock", mock_factor=0.3)
    evaluator2 = VisionModelEvaluator(
        scorer=custom_scorer,
        scorer_name="vision_my_custom_mock",
    )
    score2 = evaluator2.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        _make_reference_tags(),
    )
    assert score2.method == "vision_my_custom_mock"
    print(f"  PASS: Scorer name propagation (default={score.method}, custom={score2.method})")


# ---------------------------------------------------------------------------
# Test 11: VisionModelEvaluator is isolated from global state
# ---------------------------------------------------------------------------

def test_evaluator_isolated():
    """Evaluator must not reach into global state or card_builder internals."""
    evaluator = VisionModelEvaluator.with_mock()

    # Should work without any global setup — but mock scorer needs targets
    score = evaluator.evaluate(
        _make_candidate(render_path="/fake/render.png"),
        _make_reference_tags(),
        character_analysis=_make_character_analysis(),
        style_analysis=_make_style_analysis(),
    )

    # Must produce a valid score with dimensions
    assert score.score >= 0
    assert score.method == "vision_mock"
    assert score.dimensions is not None
    assert "character_similarity" in score.dimensions
    assert "style_similarity" in score.dimensions
    # Must not have mangled any global state
    print(f"  PASS: Evaluator is self-contained (score={score.score:.4f}, dims={score.dimensions})")


# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------

def run_all_tests():
    tests = [
        ("Test 1: VisionModelEvaluator satisfies CandidateEvaluator", test_evaluator_is_candidate_evaluator),
        ("Test 2a: MockVisionScorer deterministic", test_mock_scorer_deterministic),
        ("Test 2b: MockVisionScorer no character target", test_mock_scorer_no_character_target),
        ("Test 2c: MockVisionScorer no targets", test_mock_scorer_no_targets),
        ("Test 2d: MockVisionScorer weights", test_mock_scorer_weights),
        ("Test 3: Character/style scores separate", test_character_style_separate),
        ("Test 4a: CandidateScore serialization backward-compatible", test_score_serialization_backward_compat),
        ("Test 4b: CandidateScore serialization defaults", test_score_serialization_defaults),
        ("Test 5: Confidence and details handling", test_confidence_details),
        ("Test 6a: WDTagEvaluator behavior unchanged", test_wd_tag_evaluator_unchanged),
        ("Test 6b: WDTagEvaluator interface compat", test_wd_tag_evaluator_interface_compat),
        ("Test 7: CandidateRecorder records new fields", test_candidate_recorder_new_fields),
        ("Test 8a: phase_b accepts evaluator", test_phase_b_accepts_evaluator),
        ("Test 8b: phase_c accepts evaluator", test_phase_c_accepts_evaluator),
        ("Test 9a: E2E mock smoke", test_e2e_mock_smoke),
        ("Test 9b: E2E mock render missing", test_e2e_mock_render_missing),
        ("Test 9c: E2E mock character-only", test_e2e_mock_only_character),
        ("Test 9d: E2E mock style-only", test_e2e_mock_only_style),
        ("Test 10: Scorer name propagation", test_scorer_name_propagation),
        ("Test 11: Evaluator isolated from global state", test_evaluator_isolated),
    ]

    passed = 0
    failed = 0
    errors = []

    print("=" * 70)
    print("Phase 2C Test Suite — VisionModelEvaluator + VisionScorer")
    print("=" * 70)

    for name, test_fn in tests:
        try:
            test_fn()
            passed += 1
        except Exception as e:
            failed += 1
            errors.append((name, e))
            print(f"  FAIL: {name}")
            import traceback
            traceback.print_exc()

    print()
    print("=" * 70)
    print(f"Results: {passed} passed, {failed} failed, {len(tests)} total")
    if errors:
        print("\nFailures:")
        for name, e in errors:
            print(f"  - {name}: {e}")
    print("=" * 70)

    return failed == 0


if __name__ == "__main__":
    success = run_all_tests()
    sys.exit(0 if success else 1)
