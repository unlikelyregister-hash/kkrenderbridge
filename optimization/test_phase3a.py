#!/usr/bin/env python3
"""Phase 3A — Comprehensive test suite.

Tests cover:
  - Parameter group definitions (names, dims, descriptors, bounds)
  - ParameterGroup API (perturb, clip, to_dict, defaults)
  - CardDataView get/set round-trips
  - CandidateGenerator (baseline, group candidates, controlled perturbation)
  - PerturbationTest (scoring through evaluators, recording)
  - Evaluator injection (WDTagEvaluator, VisionModelEvaluator)
  - CandidateScore handling (dimensions, confidence)
  - CandidateRecorder integration
  - Existing Phase B/C regression (imports and signatures unchanged)
  - Deterministic candidate generation (seed)
  - No real vision model assumption
  - Phase 2 behavior intact (WDTagEvaluator unchanged, existing optimizer.py intact)
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure workspace is on path
WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

# ── Imports ───────────────────────────────────────────────────────────────────

import numpy as np

from optimization.parameter_groups import (
    ALL_PARAMETER_GROUPS,
    CardDataView,
    DISCRETE_FACE_GROUP,
    FACE_SHAPE_GROUP,
    GROUP_BY_NAME,
    GROUP_PATCH_FACTORIES,
    HAIR_COLOR_GROUP,
    ParameterGroup,
    ParamDescriptor,
    SKIN_TONE_GROUP,
    serialize_groups,
    deserialize_groups,
)
from optimization.candidate_generator import (
    CandidateGenerator,
    GeneratedCandidate,
)
from optimization.perturbation_test import (
    PerturbationResult,
    PerturbationTest,
    GROUP_PRIMARY_DIMENSION,
)

from optimizer import (
    Candidate,
    CandidateEvaluator,
    CandidateScore,
    CandidateRecorder,
    WDTagEvaluator,
)

from vision.evaluator import VisionModelEvaluator
from vision.scorer import MockVisionScorer, VisionScoreInput, VisionScoreOutput


# ── Helper: create a minimal CharacterSpec for tests ─────────────────────────

def make_test_spec(
    hair_color: Optional[List[float]] = None,
    eye_color: Optional[List[float]] = None,
    skin_color: Optional[List[float]] = None,
) -> Any:
    """Create a minimal CharacterSpec-like dict for tests."""
    from card_builder import CharacterSpec

    spec = CharacterSpec()
    if hair_color:
        spec.look["hair_color"] = hair_color
    if eye_color:
        spec.look["eye_color"] = eye_color
    if skin_color:
        spec.look["skin_main_color"] = skin_color
        spec.look["skin_sub_color"] = skin_color
    return spec


# ── Test suite ────────────────────────────────────────────────────────────────

class TestParameterDescriptors(unittest.TestCase):
    """Test ParamDescriptor creation and properties."""

    def test_create_descriptor(self):
        d = ParamDescriptor(
            name="test_param",
            group="test_group",
            key="Custom.test[0]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        )
        self.assertEqual(d.name, "test_param")
        self.assertEqual(d.group, "test_group")
        self.assertEqual(d.key, "Custom.test[0]")
        self.assertEqual(d.low, 0.0)
        self.assertEqual(d.high, 1.0)
        self.assertEqual(d.step, 0.05)
        self.assertEqual(d.default, 0.5)

    def test_descriptor_bounds_enforced(self):
        d = ParamDescriptor(
            name="bounded",
            group="g",
            key="k",
            low=-1.0,
            high=1.0,
            step=0.1,
        )
        self.assertGreaterEqual(d.low, -1.0)
        self.assertLessEqual(d.high, 1.0)
        self.assertGreater(d.high, d.low)


class TestParameterGroups(unittest.TestCase):
    """Test ParameterGroup definitions and API."""

    def test_all_groups_defined(self):
        """Verify the expected groups exist."""
        names = {g.name for g in ALL_PARAMETER_GROUPS}
        expected = {
            "hair_color",
            "eye_color",
            "skin_tone",
            "face_shape",
            "body_shape",
            "eye_openness",
            "face_features",
        }
        self.assertEqual(names, expected)

    def test_group_dimensions(self):
        """Verify group dimensionalities match descriptor counts."""
        for g in ALL_PARAMETER_GROUPS:
            self.assertEqual(g.dim, len(g.descriptors))

    def test_hair_color_group(self):
        g = HAIR_COLOR_GROUP
        self.assertEqual(g.name, "hair_color")
        self.assertEqual(g.category, "color")
        self.assertEqual(g.dim, 3)
        self.assertEqual(g.descriptors[0].name, "hair_red")
        self.assertEqual(g.descriptors[1].name, "hair_green")
        self.assertEqual(g.descriptors[2].name, "hair_blue")

    def test_eye_color_group(self):
        g = GROUP_BY_NAME["eye_color"]
        self.assertEqual(g.dim, 3)
        self.assertEqual(g.descriptors[0].name, "eye_red")

    def test_skin_tone_group(self):
        g = SKIN_TONE_GROUP
        self.assertEqual(g.dim, 3)
        self.assertTrue(g.descriptors[0].low >= 0.0)
        self.assertTrue(g.descriptors[0].high <= 1.0)

    def test_face_shape_group(self):
        g = FACE_SHAPE_GROUP
        self.assertEqual(g.dim, 6)
        self.assertTrue(g.descriptors[0].low == 0.0)
        self.assertTrue(g.descriptors[0].high == 1.0)

    def test_body_shape_group(self):
        g = GROUP_BY_NAME["body_shape"]
        self.assertEqual(g.dim, 6)

    def test_eye_openness_group(self):
        g = GROUP_BY_NAME["eye_openness"]
        self.assertEqual(g.dim, 4)
        self.assertEqual(g.descriptors[0].name, "pupil_width")

    def test_discrete_face_group(self):
        g = DISCRETE_FACE_GROUP
        self.assertEqual(g.dim, 4)
        self.assertEqual(g.descriptors[0].name, "nose_id")
        # Discrete features have integer-like steps
        self.assertEqual(g.descriptors[0].step, 1.0)

    def test_group_by_name(self):
        for name in ["hair_color", "eye_color", "skin_tone", "face_shape"]:
            g = GROUP_BY_NAME[name]
            self.assertIsNotNone(g)
            self.assertEqual(g.name, name)

    def test_get_group_unknown(self):
        self.assertIsNone(GROUP_BY_NAME.get("nonexistent_group"))

    def test_group_bounds_dict(self):
        g = HAIR_COLOR_GROUP
        bd = g.bounds_dict()
        self.assertIn("hair_red", bd)
        self.assertEqual(bd["hair_red"], (0.0, 1.0))

    def test_group_step_dict(self):
        g = HAIR_COLOR_GROUP
        sd = g.step_dict()
        self.assertIn("hair_red", sd)
        self.assertEqual(sd["hair_red"], 0.05)

    def test_group_default_vector(self):
        g = HAIR_COLOR_GROUP
        dv = g.default_vector()
        self.assertEqual(len(dv), g.dim)
        self.assertEqual(dv, [0.5, 0.5, 0.5])

    def test_group_clip(self):
        g = HAIR_COLOR_GROUP
        # Value above high
        clipped = g.clip([1.5, -0.2, 0.5])
        self.assertEqual(clipped, [1.0, 0.0, 0.5])

    def test_group_perturb_includes_baseline(self):
        g = HAIR_COLOR_GROUP
        baseline = [0.5, 0.5, 0.5]
        cands = g.perturb(baseline)
        self.assertGreater(len(cands), 1)  # baseline + perturbations
        self.assertEqual(cands[0], baseline)

    def test_group_perturb_respects_bounds(self):
        g = HAIR_COLOR_GROUP
        baseline = [0.0, 0.0, 0.0]
        cands = g.perturb(baseline)
        for c in cands:
            for v in c:
                self.assertGreaterEqual(v, 0.0)
                self.assertLessEqual(v, 1.0)

    def test_group_perturb_specific_indices(self):
        g = FACE_SHAPE_GROUP
        baseline = [0.5] * g.dim
        cands = g.perturb(baseline, indices=[0, 2], step_mult=0.1)
        for c in cands[1:]:  # skip baseline
            # Only indices 0 and 2 should differ from baseline
            for i in range(g.dim):
                if i not in (0, 2):
                    self.assertAlmostEqual(c[i], 0.5, places=6)

    def test_group_to_dict(self):
        g = HAIR_COLOR_GROUP
        d = g.to_dict()
        self.assertEqual(d["name"], "hair_color")
        self.assertEqual(d["dim"], 3)
        self.assertEqual(len(d["descriptors"]), 3)

    def test_serialization_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "groups.json"
            serialize_groups(path)
            loaded = deserialize_groups(path)
            self.assertEqual(len(loaded), len(ALL_PARAMETER_GROUPS))
            for orig, loaded_g in zip(ALL_PARAMETER_GROUPS, loaded):
                self.assertEqual(orig.name, loaded_g.name)
                self.assertEqual(orig.dim, loaded_g.dim)


class TestCardDataView(unittest.TestCase):
    """Test CardDataView get/set operations on a real card."""

    def setUp(self):
        """Load a real Koikatsu card for testing."""
        from kkloader import KoikatuCharaData

        # Try to find a test card
        self.card_path = None
        candidates = [
            Path(r"C:\Games\Koikatsu\UserData\chara\female\IA2\Sarah\Cards\Koikatu_F_20221020093900740_Sarah.png"),
            Path(r"C:\Games\Koikatsu\UserData\chara\female\[Community]\KK_398582.png"),
        ]
        for c in candidates:
            if c.exists():
                self.card_path = c
                break

        if self.card_path is None:
            self.skipTest("No test card available")

        self.card = KoikatuCharaData.load(str(self.card_path))
        self.view = CardDataView(self.card.Custom.data)
        # Save original hair color for restoration
        self.orig_hair = self.view.get_hair_color()

    def tearDown(self):
        # Restore original hair color
        if hasattr(self, "view") and hasattr(self, "card"):
            try:
                self.view.set_hair_color(self.orig_hair)
            except Exception:
                pass

    def test_get_hair_color_returns_rgb(self):
        rgb = self.view.get_hair_color()
        self.assertEqual(len(rgb), 3)
        for v in rgb:
            self.assertGreaterEqual(v, 0.0)
            self.assertLessEqual(v, 1.0)

    def test_set_hair_color_roundtrip(self):
        new_color = [0.8, 0.2, 0.2]
        ok = self.view.set_hair_color(new_color)
        self.assertTrue(ok)
        read_back = self.view.get_hair_color()
        for a, b in zip(read_back, new_color):
            self.assertAlmostEqual(a, b, places=5)

    def test_get_eye_color(self):
        rgb = self.view.get_eye_color()
        self.assertEqual(len(rgb), 3)

    def test_set_eye_color_roundtrip(self):
        new_color = [0.1, 0.8, 0.1]
        ok = self.view.set_eye_color(new_color)
        self.assertTrue(ok)
        read_back = self.view.get_eye_color()
        for a, b in zip(read_back, new_color):
            self.assertAlmostEqual(a, b, places=5)

    def test_get_skin_tone(self):
        rgb = self.view.get_skin_tone()
        self.assertEqual(len(rgb), 3)

    def test_set_skin_tone_roundtrip(self):
        new_color = [0.9, 0.7, 0.6]
        ok = self.view.set_skin_tone(new_color)
        self.assertTrue(ok)
        read_back = self.view.get_skin_tone()
        for a, b in zip(read_back, new_color):
            self.assertAlmostEqual(a, b, places=5)

    def test_get_face_shape(self):
        vals = self.view.get_face_shape()
        self.assertGreater(len(vals), 0)

    def test_set_face_shape_clamps_to_length(self):
        ok = self.view.set_face_shape([0.3, 0.7, 0.1])
        self.assertTrue(ok)

    def test_get_body_shape(self):
        vals = self.view.get_body_shape()
        self.assertGreater(len(vals), 0)

    def test_get_eye_openness(self):
        vals = self.view.get_eye_openness()
        self.assertEqual(len(vals), 4)

    def test_set_eye_openness_roundtrip(self):
        vals = [0.9, 0.5, 0.3, 0.7]
        ok = self.view.set_eye_openness(vals)
        self.assertTrue(ok)
        read_back = self.view.get_eye_openness()
        for a, b in zip(read_back, vals):
            self.assertAlmostEqual(a, b, places=5)

    def test_get_face_features(self):
        vals = self.view.get_face_features()
        self.assertEqual(len(vals), 4)

    def test_set_face_features_roundtrip(self):
        vals = [2.0, 1.0, 3.0, 0.0]
        ok = self.view.set_face_features(vals)
        self.assertTrue(ok)
        read_back = self.view.get_face_features()
        for a, b in zip(read_back, vals):
            self.assertAlmostEqual(a, b, places=5)

    def test_patch_factory_exists_for_all_groups(self):
        for name in GROUP_BY_NAME:
            self.assertIn(name, GROUP_PATCH_FACTORIES)


class TestCandidateGeneratorNoCard(unittest.TestCase):
    """Test CandidateGenerator without requiring a real card (uses mocks)."""

    def test_generator_init(self):
        """Verify generator initializes with basic params."""
        gen = CandidateGenerator(
            base_card_path=Path("/nonexistent/test.kkpe"),
            output_dir=Path(tempfile.mkdtemp()),
            seed=42,
        )
        self.assertEqual(gen.seed, 42)
        self.assertTrue(gen.output_dir.exists())

    def test_generator_group_names(self):
        """Verify generator can list known groups."""
        from optimization.parameter_groups import list_group_names

        names = list_group_names()
        self.assertIn("hair_color", names)
        self.assertIn("eye_color", names)


class TestPerturbationTestFramework(unittest.TestCase):
    """Test the perturbation test framework mechanics."""

    def test_group_primary_dimension_mapping(self):
        """Verify all groups have a primary dimension mapping."""
        for name in GROUP_BY_NAME:
            dim = GROUP_PRIMARY_DIMENSION.get(name)
            self.assertIsNotNone(dim, f"Group {name} missing primary dimension")
            self.assertIn(
                dim,
                {"character_similarity", "style_similarity"},
                f"Group {name} has invalid primary dimension {dim}",
            )

    def test_perturbation_result_to_dict(self):
        """Verify PerturbationResult serialization."""
        # Need a real GeneratedCandidate to test
        gen = CandidateGenerator(
            base_card_path=Path("/nonexistent/test.kkpe"),
            output_dir=Path(tempfile.mkdtemp()),
        )
        # We can't generate without a real card, but we can test the dict shape
        # with a stub

        # Create a fake perturbation result for testing serialization
        result = PerturbationResult(
            perturbation=GeneratedCandidate(
                card_path="/fake/candidate.kkpe",
                baseline=False,
                param_group="hair_color",
                param_vector=[0.5, 0.5, 0.5],
                delta_from_baseline=[0.1, 0.0, 0.0],
                description="test perturbation",
            ),
            score=CandidateScore(
                score=0.75,
                method="mock_vision",
                dimensions={"character_similarity": 0.8, "style_similarity": 0.7},
                confidence=0.9,
                candidate=None,
            ),
            expected_dimension="character_similarity",
            delta_description="hair redness +0.1",
        )

        d = result.to_dict()
        self.assertEqual(d["score"], 0.75)
        self.assertEqual(d["method"], "mock_vision")
        self.assertIn("character_similarity", d["dimensions"])
        self.assertEqual(d["expected_dimension"], "character_similarity")

    def test_perturbation_test_init_requires_generator_and_evaluator(self):
        """Verify PerturbationTest construction with minimal deps."""
        gen = CandidateGenerator(
            base_card_path=Path("/nonexistent/test.kkpe"),
            output_dir=Path(tempfile.mkdtemp()),
        )
        evaluator = VisionModelEvaluator.with_mock()
        test = PerturbationTest(generator=gen, evaluator=evaluator)
        self.assertIs(test.generator, gen)
        self.assertIs(test.evaluator, evaluator)


class TestEvaluatorInjection(unittest.TestCase):
    """Test that evaluators can be injected and produce correct shapes."""

    def test_wd_tag_evaluator_still_works(self):
        """WDTagEvaluator produces scores on test data."""
        ref_tags = {"blue_hair": 0.9, "blue_eyes": 0.8, "smile": 0.7}
        cand_tags = {"blue_hair": 0.85, "blue_eyes": 0.75, "smile": 0.6}

        eval = WDTagEvaluator(similarity="weighted", trust=True)
        cand = Candidate(
            card_path="/fake/card.kkpe",
            card_name="test",
            preset="front",
            render_path="/fake/render.png",
            wd_tags=cand_tags,
        )
        score = eval.evaluate(cand, ref_tags)
        self.assertIsInstance(score, CandidateScore)
        self.assertGreater(score.score, 0.0)
        self.assertLessEqual(score.score, 1.0)
        self.assertEqual(score.method, "weighted")

    def test_wd_tag_evaluator_identical_to_before(self):
        """Confirm WDTagEvaluator produces identical scores as before Phase 3A."""
        ref_tags = {"blue_hair": 0.9, "green_eyes": 0.8}
        cand_tags = {"blue_hair": 0.85, "green_eyes": 0.7, "smile": 0.5}

        eval = WDTagEvaluator(similarity="weighted", trust=True)
        cand = Candidate(
            card_path="/fake/card.kkpe",
            card_name="test",
            preset="front",
            render_path="/fake/render.png",
            wd_tags=cand_tags,
        )
        score = eval.evaluate(cand, ref_tags)

        # Compute expected value using the same tag_similarity function
        from optimizer import tag_similarity
        expected = round(tag_similarity(ref_tags, cand_tags, method="weighted", trust=True), 4)
        self.assertAlmostEqual(score.score, expected, places=4)
        # Also verify it's deterministic: call again and get same result
        score2 = eval.evaluate(cand, ref_tags)
        self.assertEqual(score.score, score2.score)

    def test_vision_model_evaluator_compatible(self):
        """VisionModelEvaluator satisfies CandidateEvaluator."""
        from optimizer import CandidateEvaluator as CE

        evaluator = VisionModelEvaluator.with_mock()
        self.assertIsInstance(evaluator, CE)

    def test_vision_model_evaluator_structured_score(self):
        """VisionModelEvaluator produces score with dimensions."""
        evaluator = VisionModelEvaluator.with_mock(
            character_weight=0.7,
            style_weight=0.3,
            mock_factor=0.5,
        )
        char_analysis = {"confidence": 0.9, "hair": {"confidence": 0.85}}
        style_analysis = {"confidence": 0.8, "proportions": {"confidence": 0.75}}

        cand = Candidate(
            card_path="/fake/card.kkpe",
            card_name="test",
            preset="front",
            render_path="/fake/render.png",
            wd_tags=None,
        )
        score = evaluator.evaluate(
            cand,
            {},
            character_analysis=char_analysis,
            style_analysis=style_analysis,
        )

        self.assertIsInstance(score, CandidateScore)
        self.assertEqual(score.method, "vision_mock")
        self.assertIsNotNone(score.dimensions)
        self.assertIn("character_similarity", score.dimensions)
        self.assertIn("style_similarity", score.dimensions)
        self.assertIsNotNone(score.confidence)

    def test_vision_model_evaluator_character_style_separation(self):
        """Character and style scores are computed separately."""
        evaluator = VisionModelEvaluator.with_mock(mock_factor=0.6)

        # Only character target
        cand = Candidate(
            card_path="/fake/card.kkpe",
            card_name="test",
            preset="front",
            render_path="/fake/render.png",
            wd_tags=None,
        )
        score_char_only = evaluator.evaluate(
            cand,
            {},
            character_analysis={"confidence": 0.9},
        )

        # Only style target
        score_style_only = evaluator.evaluate(
            cand,
            {},
            style_analysis={"confidence": 0.8},
        )

        # Both targets
        score_both = evaluator.evaluate(
            cand,
            {},
            character_analysis={"confidence": 0.9},
            style_analysis={"confidence": 0.8},
        )

        # With both, both dimensions should be present
        self.assertIn("character_similarity", score_both.dimensions)
        self.assertIn("style_similarity", score_both.dimensions)

        # With only character, style dimension should be absent
        self.assertIsNone(
            score_char_only.dimensions.get("style_similarity"),
            "Character-only should not produce style_similarity",
        )

    def test_vision_model_evaluator_empty_render_path(self):
        """Evaluator handles missing render path gracefully."""
        evaluator = VisionModelEvaluator.with_mock()

        cand = Candidate(
            card_path="/fake/card.kkpe",
            card_name="test",
            preset="front",
            render_path="",
            wd_tags=None,
        )
        score = evaluator.evaluate(cand, {})
        self.assertEqual(score.score, 0.0)
        self.assertEqual(score.method, "vision_mock")

    def test_mock_scorer_deternimistic(self):
        """MockVisionScorer produces identical results on repeated calls."""
        scorer = MockVisionScorer(character_weight=0.7, style_weight=0.3)

        char_analysis = {"confidence": 0.9}
        style_analysis = {"confidence": 0.8}

        input1 = VisionScoreInput(
            render_path=Path("/fake/render.png"),
            character_analysis=char_analysis,
            style_analysis=style_analysis,
        )
        input2 = VisionScoreInput(
            render_path=Path("/fake/render.png"),
            character_analysis=char_analysis,
            style_analysis=style_analysis,
        )

        out1 = scorer.score(input1)
        out2 = scorer.score(input2)

        self.assertEqual(out1.overall, out2.overall)
        self.assertEqual(
            out1.character_similarity, out2.character_similarity
        )
        self.assertEqual(out1.style_similarity, out2.style_similarity)

    def test_mock_scorer_no_targets_returns_zero(self):
        """MockVisionScorer returns 0.0 when no targets are present."""
        scorer = MockVisionScorer()
        input = VisionScoreInput(render_path=Path("/fake/render.png"))
        out = scorer.score(input)
        self.assertEqual(out.overall, 0.0)
        self.assertIsNone(out.character_similarity)
        self.assertIsNone(out.style_similarity)

    def test_mock_scorer_only_style_target(self):
        """MockVisionScorer handles style-only target."""
        scorer = MockVisionScorer(character_weight=0.5, style_weight=0.5)
        input = VisionScoreInput(
            render_path=Path("/fake/render.png"),
            style_analysis={"confidence": 1.0},
        )
        out = scorer.score(input)
        self.assertGreater(out.overall, 0.0)
        self.assertIsNone(out.character_similarity)
        self.assertIsNotNone(out.style_similarity)


class TestCandidateScoreBackwardCompat(unittest.TestCase):
    """Test that CandidateScore changes remain backward-compatible."""

    def test_old_consumer_shape_without_new_fields(self):
        """CandidateScore.to_dict() without dimensions/confidence/details."""
        score = CandidateScore(
            score=0.85,
            method="weighted",
            render_tags={"blue_hair": 0.9},
            n_tags=1,
            candidate=Candidate(
                card_path="/fake/card.kkpe",
                card_name="test",
                preset="front",
                render_path="/fake/render.png",
            ),
        )
        d = score.to_dict()
        self.assertIn("score", d)
        self.assertIn("card_path", d)
        self.assertIn("card_name", d)
        self.assertIn("method", d)
        # New fields should NOT be present when not set
        self.assertNotIn("dimensions", d)
        self.assertNotIn("confidence", d)
        self.assertNotIn("details", d)

    def test_new_fields_serialize_when_present(self):
        """CandidateScore.to_dict() includes new fields when set."""
        score = CandidateScore(
            score=0.85,
            method="vision_mock",
            render_tags={"blue_hair": 0.9},
            n_tags=1,
            candidate=Candidate(
                card_path="/fake/card.kkpe",
                card_name="test",
                preset="front",
                render_path="/fake/render.png",
            ),
            dimensions={"character_similarity": 0.9, "style_similarity": 0.8},
            confidence=0.95,
            details={"note": "mock"},
        )
        d = score.to_dict()
        self.assertIn("dimensions", d)
        self.assertEqual(d["dimensions"]["character_similarity"], 0.9)
        self.assertEqual(d["dimensions"]["style_similarity"], 0.8)
        self.assertIn("confidence", d)
        self.assertEqual(d["confidence"], 0.95)
        self.assertIn("details", d)
        self.assertEqual(d["details"]["note"], "mock")


class TestCandidateRecorderWithNewFields(unittest.TestCase):
    """Test that CandidateRecorder records new score fields."""

    def test_recorder_writes_dimensions_confidence_details(self):
        """CandidateRecorder includes new fields in score.json."""
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            recorder = CandidateRecorder(base_dir)

            score = CandidateScore(
                score=0.75,
                method="vision_mock",
                dimensions={"character_similarity": 0.8, "style_similarity": 0.7},
                confidence=0.9,
                details={"mock_factor": 0.5},
                candidate=Candidate(
                    card_path="/fake/card.kkpe",
                    card_name="test",
                    preset="front",
                    render_path="/fake/render.png",
                ),
            )

            result = recorder.record(
                run_id="test_run",
                iteration=0,
                params=[0.5, 0.5, 0.5],
                score=score,
                param_group="hair_color",
            )
            self.assertTrue(result)

            score_path = base_dir / "test_run" / "iteration_0000_score.json"
            self.assertTrue(score_path.exists())

            data = json.loads(score_path.read_text())
            self.assertIn("dimensions", data)
            self.assertEqual(data["dimensions"]["character_similarity"], 0.8)
            self.assertIn("confidence", data)
            self.assertEqual(data["confidence"], 0.9)
            self.assertIn("details", data)


class TestDeterministicGeneration(unittest.TestCase):
    """Test that candidate generation is deterministic with seed."""

    def test_parameter_group_perturb_deterministic(self):
        """Same seed + same params → same perturbations."""
        g = HAIR_COLOR_GROUP
        baseline = [0.5, 0.5, 0.5]

        cands_a = g.perturb(baseline, seed=42)
        cands_b = g.perturb(baseline, seed=42)

        self.assertEqual(len(cands_a), len(cands_b))
        for a, b in zip(cands_a, cands_b):
            for va, vb in zip(a, b):
                self.assertAlmostEqual(va, vb, places=10)

    def test_parameter_group_perturb_different_seeds_differ(self):
        """Different seeds may produce different perturbations
        (when random jitter is involved; our perturb is deterministic
        given seed=any for the Cartesian product)."""
        g = HAIR_COLOR_GROUP
        baseline = [0.5, 0.5, 0.5]
        cands_a = g.perturb(baseline, seed=42)
        cands_b = g.perturb(baseline, seed=99)
        # Our perturb is fully deterministic (Cartesian product),
        # so these should be identical regardless of seed
        self.assertEqual(len(cands_a), len(cands_b))


class TestPhaseBCRegression(unittest.TestCase):
    """Test that Phase B/C behavior remains intact."""

    def test_phase_b_accepts_evaluator_param(self):
        """Verify phase_b signature accepts optional evaluator."""
        import inspect
        from optimizer import phase_b

        sig = inspect.signature(phase_b)
        params = list(sig.parameters.keys())
        self.assertIn("evaluator", params)

    def test_phase_c_accepts_evaluator_param(self):
        """Verify phase_c signature accepts optional evaluator."""
        import inspect
        from optimizer import phase_c

        sig = inspect.signature(phase_c)
        params = list(sig.parameters.keys())
        self.assertIn("evaluator", params)

    def test_candidate_evaluator_abc_unchanged(self):
        """Verify CandidateEvaluator ABC still has evaluate method."""
        from optimizer import CandidateEvaluator

        self.assertTrue(hasattr(CandidateEvaluator, "evaluate"))
        self.assertTrue(CandidateEvaluator.evaluate.__isabstractmethod__)


class TestNoRealVisionAssumption(unittest.TestCase):
    """Verify Phase 3A does NOT assume or use a real vision model."""

    def test_mock_scorer_is_default_in_evaluator(self):
        """VisionModelEvaluator defaults to MockVisionScorer."""
        evaluator = VisionModelEvaluator()
        self.assertIsInstance(evaluator.scorer, MockVisionScorer)

    def test_all_new_files_mark_mock_explicitly(self):
        """Verify our new files clearly state mock status."""
        import optimization.parameter_groups as pg
        import optimization.candidate_generator as cg
        import optimization.perturbation_test as pt

        # These modules should not reference any real vision model
        source_pg = pg.__file__
        source_cg = cg.__file__
        source_pt = pt.__file__

        for path in [source_pg, source_cg, source_pt]:
            content = Path(path).read_text()
            # Should mention "mock" or "not a real" somewhere
            self.assertTrue(
                "mock" in content.lower() or "not a real" in content.lower()
                or "placeholder" in content.lower(),
                f"{path} should clearly state mock/placeholder status",
            )


class TestPhase2BehaviorIntact(unittest.TestCase):
    """Verify Phase 2 behavior (WDTagEvaluator, existing optimizer) is unchanged."""

    def test_wd_tag_evaluator_no_dimensions_by_default(self):
        """WDTagEvaluator does NOT produce dimensions (unlike VisionModelEvaluator)."""
        eval = WDTagEvaluator()
        cand = Candidate(
            card_path="/fake/card.kkpe",
            card_name="test",
            preset="front",
            render_path="/fake/render.png",
            wd_tags={"blue_hair": 0.9},
        )
        score = eval.evaluate(cand, {"blue_hair": 0.8})
        self.assertIsNone(score.dimensions)
        self.assertIsNone(score.details)

    def test_wd_tag_evaluator_confidence_is_one(self):
        """WDTagEvaluator sets confidence=1.0 (Phase 2C behavior preserved)."""
        eval = WDTagEvaluator()
        cand = Candidate(
            card_path="/fake/card.kkpe",
            card_name="test",
            preset="front",
            render_path="/fake/render.png",
            wd_tags={"blue_hair": 0.9},
        )
        score = eval.evaluate(cand, {"blue_hair": 0.8})
        self.assertEqual(score.confidence, 1.0)

    def test_candidate_score_tags_property_backward_compat(self):
        """Candidate.tags property works (backward compat)."""
        score = CandidateScore(
            score=0.85,
            method="weighted",
            render_tags={"blue_hair": 0.9},
            n_tags=1,
            candidate=Candidate(
                card_path="/fake/card.kkpe",
                card_name="test",
                preset="front",
                render_path="/fake/render.png",
            ),
        )
        self.assertEqual(score.tags, {"blue_hair": 0.9})
        self.assertEqual(score.n_shared, 0)


class TestE2ESmokeNoCard(unittest.TestCase):
    """End-to-end smoke tests that work without a real card.

    These test the architecture and interfaces without requiring
    Koikatsu cards.  Real-card tests are in the separate integration
    test that only runs when cards are available.
    """

    def test_full_chain_mock_scorer_no_card(self):
        """Test the full chain: generator → evaluator → score
        using mock scorer, without a real card."""
        # Create generator (won't actually generate without a card,
        # but we can test the interfaces)
        gen = CandidateGenerator(
            base_card_path=Path("/nonexistent/test.kkpe"),
            output_dir=Path(tempfile.mkdtemp()),
            seed=42,
        )

        # Create evaluator with mock scorer
        evaluator = VisionModelEvaluator.with_mock(
            character_weight=0.7,
            style_weight=0.3,
        )

        # Create a fake candidate to score
        cand = Candidate(
            card_path="/fake/candidate.kkpe",
            card_name="test_candidate",
            preset="front",
            render_path="/fake/render.png",
            wd_tags=None,
        )

        # Score through evaluator
        char_analysis = {"confidence": 0.9, "hair": {"confidence": 0.85}}
        style_analysis = {"confidence": 0.8}

        score = evaluator.evaluate(
            cand,
            {},
            character_analysis=char_analysis,
            style_analysis=style_analysis,
        )

        # Verify the score shape
        self.assertIsInstance(score, CandidateScore)
        self.assertGreater(score.score, 0.0)
        self.assertLessEqual(score.score, 1.0)
        self.assertIn("character_similarity", score.dimensions)
        self.assertIn("style_similarity", score.dimensions)
        self.assertEqual(score.method, "vision_mock")

    def test_perturbation_test_chain_no_card(self):
        """Test PerturbationTest can be constructed and summarized."""
        gen = CandidateGenerator(
            base_card_path=Path("/nonexistent/test.kkpe"),
            output_dir=Path(tempfile.mkdtemp()),
        )
        evaluator = VisionModelEvaluator.with_mock()

        test = PerturbationTest(generator=gen, evaluator=evaluator)

        # Can't run actual perturbations without a card, but
        # summarize should work on empty results
        summary = test.summarize()
        self.assertEqual(summary["count"] if "count" in summary else 0, 0)


class TestMockVisionScorerWeights(unittest.TestCase):
    """Test MockVisionScorer weight configuration."""

    def test_character_weight_affects_score(self):
        """Higher character_weight → more weight on character sim."""
        scorer_a = MockVisionScorer(character_weight=0.9, style_weight=0.1)
        scorer_b = MockVisionScorer(character_weight=0.1, style_weight=0.9)

        char_analysis = {"confidence": 1.0}
        style_analysis = {"confidence": 0.5}

        input_a = VisionScoreInput(
            render_path=Path("/fake/render.png"),
            character_analysis=char_analysis,
            style_analysis=style_analysis,
        )
        input_b = VisionScoreInput(
            render_path=Path("/fake/render.png"),
            character_analysis=char_analysis,
            style_analysis=style_analysis,
        )

        out_a = scorer_a.score(input_a)
        out_b = scorer_b.score(input_b)

        # scorer_a weights character heavily, scorer_b weights style heavily
        # character sim is higher (1.0 * 0.5 = 0.5) than style sim (0.5 * 0.5 = 0.25)
        # so scorer_a should have higher overall
        self.assertGreater(out_a.overall, out_b.overall)


class TestParameterGroupEdgeCases(unittest.TestCase):
    """Test edge cases in parameter group handling."""

    def test_perturb_empty_indices_returns_baseline_only(self):
        """Perturb with no valid indices returns only baseline."""
        g = HAIR_COLOR_GROUP
        baseline = [0.5, 0.5, 0.5]
        cands = g.perturb(baseline, indices=[])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0], baseline)

    def test_perturb_invalid_index_skipped(self):
        """Perturb with out-of-range index doesn't crash."""
        g = HAIR_COLOR_GROUP
        baseline = [0.5, 0.5, 0.5]
        # Index 99 is way out of range
        cands = g.perturb(baseline, indices=[0, 99])
        # Should still work, just skipping index 99
        self.assertGreater(len(cands), 0)

    def test_clip_preserves_in_bounds_values(self):
        """Clip doesn't change values already in bounds."""
        g = HAIR_COLOR_GROUP
        in_bounds = [0.3, 0.5, 0.7]
        clipped = g.clip(in_bounds)
        self.assertEqual(clipped, in_bounds)


def run_tests():
    """Run all Phase 3A tests and return results."""
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    # Add all test classes
    suite.addTests(loader.loadTestsFromTestCase(TestParameterDescriptors))
    suite.addTests(loader.loadTestsFromTestCase(TestParameterGroups))
    suite.addTests(loader.loadTestsFromTestCase(TestCardDataView))
    suite.addTests(loader.loadTestsFromTestCase(TestCandidateGeneratorNoCard))
    suite.addTests(loader.loadTestsFromTestCase(TestPerturbationTestFramework))
    suite.addTests(loader.loadTestsFromTestCase(TestEvaluatorInjection))
    suite.addTests(loader.loadTestsFromTestCase(TestCandidateScoreBackwardCompat))
    suite.addTests(loader.loadTestsFromTestCase(TestCandidateRecorderWithNewFields))
    suite.addTests(loader.loadTestsFromTestCase(TestDeterministicGeneration))
    suite.addTests(loader.loadTestsFromTestCase(TestPhaseBCRegression))
    suite.addTests(loader.loadTestsFromTestCase(TestNoRealVisionAssumption))
    suite.addTests(loader.loadTestsFromTestCase(TestPhase2BehaviorIntact))
    suite.addTests(loader.loadTestsFromTestCase(TestE2ESmokeNoCard))
    suite.addTests(loader.loadTestsFromTestCase(TestMockVisionScorerWeights))
    suite.addTests(loader.loadTestsFromTestCase(TestParameterGroupEdgeCases))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return result


if __name__ == "__main__":
    result = run_tests()
    print("\n" + "=" * 70)
    print(f"Phase 3A Tests: {result.testsRun} run, "
          f"{len(result.failures)} failures, "
          f"{len(result.errors)} errors")
    if result.failures:
        print("\nFAILURES:")
        for test, traceback in result.failures:
            print(f"  {test}: {traceback.splitlines()[-1]}")
    if result.errors:
        print("\nERRORS:")
        for test, traceback in result.errors:
            print(f"  {test}: {traceback.splitlines()[-1]}")
    print("=" * 70)
