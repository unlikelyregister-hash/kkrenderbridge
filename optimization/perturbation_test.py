#!/usr/bin/env python3
"""Phase 3A — Controlled perturbation test framework.

Creates test candidates where exactly one known attribute changes, to
establish a benchmark for the real VisionScorer.

The purpose is NOT to claim visual optimization quality.  It is to
establish whether a vision scorer can distinguish controlled changes
in the expected dimensions:

  Controlled perturbation      Expected dimension impact
  -----------------------      ------------------------
  Hair color change           character_similarity
  Eye color change            character_similarity
  Eye openness change         character_similarity (and style)
  Face shape change           character_similarity + style_similarity
  Body shape change           style_similarity
  Skin tone change            character_similarity

The test framework generates these candidates, scores them through the
provided CandidateEvaluator (often MockVisionScorer), and records the
results for later comparison against a real vision model.

Architecture:
  Base card + CharacterSpec
       │
       ▼
  CandidateGenerator → controlled candidates
       │
       ▼
  CandidateEvaluator (VisionModelEvaluator / WDTagEvaluator)
       │
       ▼
  PerturbationResult (per-attribute scores)
       │
       ▼
  Comparison against expected dimension impact

Design:
  - MockVisionScorer is the DEFAULT scorer.  It is used to test the
    framework mechanics, NOT to claim real vision capability.
  - The framework is evaluator-agnostic — any CandidateEvaluator works.
  - Results are recorded for later comparison when a real vision model
    is plugged in (Phase 3B).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from optimizer import Candidate, CandidateEvaluator, CandidateScore
from optimizer import CandidateRecorder as OptimizerRecorder

from optimization.candidate_generator import (
    CandidateGenerator,
    GeneratedCandidate,
)
from optimization.parameter_groups import (
    ALL_PARAMETER_GROUPS,
    GROUP_BY_NAME,
    ParameterGroup,
)

logger = logging.getLogger(__name__)

# ── Perturbation test result ──────────────────────────────────────────────────

@dataclass
class PerturbationResult:
    """Result of scoring one controlled perturbation through an evaluator.

    perturbation: the generated candidate with the controlled delta
    score: the CandidateScore from the evaluator
    expected_dimension: which dimension the evaluator SHOULD primarily affect
                        (for mock: "character_similarity" or "style_similarity")
    delta_description: human-readable description of the change
    """

    perturbation: GeneratedCandidate
    score: CandidateScore
    expected_dimension: str = "character_similarity"
    delta_description: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "card_path": self.perturbation.card_path,
            "baseline": self.perturbation.baseline,
            "param_group": self.perturbation.param_group,
            "param_vector": self.perturbation.param_vector,
            "delta_from_baseline": self.perturbation.delta_from_baseline,
            "description": self.perturbation.description,
            "score": round(float(self.score.score), 4),
            "method": self.score.method,
            "dimensions": (
                {k: round(v, 4) for k, v in self.score.dimensions.items()}
                if self.score.dimensions
                else None
            ),
            "confidence": (
                round(float(self.score.confidence), 4)
                if self.score.confidence is not None
                else None
            ),
            "expected_dimension": self.expected_dimension,
            "delta_description": self.delta_description,
            "metadata": self.perturbation.metadata,
        }


# ── Which dimension each group primarily affects ──────────────────────────────

# This mapping is used to set expected_dimension for each perturbation.
# It is a design hint for the test framework, not a claim about any
# particular vision model's behavior.

GROUP_PRIMARY_DIMENSION: Dict[str, str] = {
    "hair_color": "character_similarity",
    "eye_color": "character_similarity",
    "skin_tone": "character_similarity",
    "eye_openness": "character_similarity",
    "face_shape": "character_similarity",
    "body_shape": "style_similarity",
    "face_features": "character_similarity",
}

# ── Perturbation test runner ──────────────────────────────────────────────────

class PerturbationTest:
    """Run controlled perturbation tests through a CandidateEvaluator.

    Creates candidates where one parameter changes at a time, scores them,
    and collects results for later analysis.

    The test is evaluator-agnostic.  By default it uses MockVisionScorer
    via VisionModelEvaluator to test the framework mechanics.  A real
    vision scorer can be plugged in later (Phase 3B).
    """

    def __init__(
        self,
        *,
        generator: CandidateGenerator,
        evaluator: CandidateEvaluator,
        recorder: Optional[OptimizerRecorder] = None,
        run_id: Optional[str] = None,
    ) -> None:
        """Initialize the test runner.

        generator: the CandidateGenerator that produces cards.
        evaluator: the CandidateEvaluator to score through.
        recorder: optional CandidateRecorder for disk recording.
        run_id: optional run identifier for the recorder.
        """
        self.generator = generator
        self.evaluator = evaluator
        self.recorder = recorder
        self.run_id = run_id

        self.results: List[PerturbationResult] = []
        self.baseline: Optional[GeneratedCandidate] = None

    # ── Single perturbation test ────────────────────────────────────────────

    def test_perturbation(
        self,
        *,
        group_name: str,
        param_index: int,
        delta: float,
        expected_dimension: Optional[str] = None,
        baseline: Optional[GeneratedCandidate] = None,
    ) -> PerturbationResult:
        """Generate and score one controlled perturbation.

        Args:
            group_name: which parameter group to modify.
            param_index: which descriptor index within the group.
            delta: amount to add to baseline (clamped to bounds).
            expected_dimension: which dimension should be primarily affected.
            baseline: baseline candidate (auto-generated if None).

        Returns:
            PerturbationResult with the score and metadata.
        """
        group = GROUP_BY_NAME.get(group_name)
        if group is None:
            raise ValueError(f"Unknown group: {group_name}")
        if param_index >= group.dim:
            raise ValueError(
                f"param_index {param_index} >= group dim {group.dim}"
            )

        if expected_dimension is None:
            expected_dimension = GROUP_PRIMARY_DIMENSION.get(
                group_name, "character_similarity"
            )

        # Generate the perturbation candidate
        pert = self.generator.generate_controlled_perturbation(
            group_name=group_name,
            param_index=param_index,
            delta=delta,
            baseline=baseline,
        )

        # Score through the evaluator
        score = self._score_candidate(pert)

        result = PerturbationResult(
            perturbation=pert,
            score=score,
            expected_dimension=expected_dimension,
            delta_description=pert.description,
        )

        self.results.append(result)

        # Record via optimizer recorder if available
        if self.recorder and self.run_id:
            # Record the parameter vector used
            self.recorder.record(
                run_id=self.run_id,
                iteration=len(self.results) - 1,
                params=pert.param_vector,
                score=score,
                param_group=group_name,
            )

        logger.info(
            "Perturbation %s[%d] delta=%+.3f → score=%.4f dims=%s",
            group_name,
            param_index,
            delta,
            score.score,
            score.dimensions,
        )

        return result

    # ── Batch tests ─────────────────────────────────────────────────────────

    def test_group_perturbations(
        self,
        *,
        group_name: str,
        deltas: List[float],
        param_index: int = 0,
        baseline: Optional[GeneratedCandidate] = None,
    ) -> List[PerturbationResult]:
        """Test multiple delta values for one parameter.

        Args:
            group_name: which parameter group.
            deltas: list of delta values to test.
            param_index: which descriptor index (default 0).
            baseline: baseline candidate.

        Returns:
            List of PerturbationResult, one per delta.
        """
        results: List[PerturbationResult] = []
        for delta in deltas:
            r = self.test_perturbation(
                group_name=group_name,
                param_index=param_index,
                delta=delta,
                baseline=baseline,
            )
            results.append(r)
        return results

    def test_all_groups_single_param(
        self,
        *,
        deltas: List[float] = [-0.1, 0.0, 0.1],
        param_index: int = 0,
    ) -> List[PerturbationResult]:
        """Test one parameter from each group at multiple deltas.

        Args:
            deltas: delta values to test for each group.
            param_index: which descriptor index per group (default 0).

        Returns:
            All PerturbationResults across all groups.
        """
        all_results: List[PerturbationResult] = []
        for group in ALL_PARAMETER_GROUPS:
            if param_index < group.dim:
                results = self.test_group_perturbations(
                    group_name=group.name,
                    deltas=deltas,
                    param_index=param_index,
                )
                all_results.extend(results)
        return all_results

    # ── Scoring helper ──────────────────────────────────────────────────────

    def _score_candidate(self, candidate: GeneratedCandidate) -> CandidateScore:
        """Score a generated candidate through the evaluator.

        Builds a Candidate from the GeneratedCandidate and passes it to
        the evaluator with the character/style analysis from the spec
        (if available).
        """
        # Build a Candidate for the evaluator
        cand = Candidate(
            card_path=candidate.card_path,
            card_name=Path(candidate.card_path).stem,
            preset="front",
            render_path=candidate.card_path,  # points to .kkpe for mock scorer
            wd_tags=None,
            source="perturbation_test",
        )

        # Gather analysis info from the generator's spec (if any)
        kwargs: Dict[str, Any] = {}
        if self.generator.spec:
            kwargs["character_spec"] = self.generator.spec.to_json()

        # Score through the evaluator
        score = self.evaluator.evaluate(cand, {}, **kwargs)
        return score

    # ── Baseline ────────────────────────────────────────────────────────────

    def establish_baseline(self) -> GeneratedCandidate:
        """Generate the baseline candidate and return it."""
        self.baseline = self.generator.generate_baseline()
        # Score the baseline too
        score = self._score_candidate(self.baseline)
        logger.info("Baseline score: %.4f (method=%s)", score.score, score.method)
        return self.baseline

    # ── Summary ─────────────────────────────────────────────────────────────

    def summarize(self) -> Dict[str, Any]:
        """Return a summary dict of all perturbation results."""
        if not self.results:
            return {"count": 0, "note": "no results yet"}

        by_group: Dict[str, List[Dict[str, Any]]] = {}
        for r in self.results:
            gname = r.perturbation.param_group
            if gname not in by_group:
                by_group[gname] = []
            by_group[gname].append(
                {
                    "delta": r.perturbation.delta_from_baseline,
                    "score": round(float(r.score.score), 4),
                    "dimensions": r.score.dimensions,
                    "expected_dimension": r.expected_dimension,
                }
            )

        return {
            "total_results": len(self.results),
            "baseline_score": (
                round(float(self.results[0].score.score), 4)
                if self.results
                else None
            ),
            "evaluator_method": self.results[0].score.method
            if self.results
            else None,
            "by_group": by_group,
        }

    def save_results(self, path: Path) -> Path:
        """Write all perturbation results to a JSON file."""
        data = {
            "evaluator_method": (
                self.results[0].score.method if self.results else None
            ),
            "baseline": (
                self.baseline.to_dict() if self.baseline else None
            ),
            "results": [r.to_dict() for r in self.results],
            "summary": self.summarize(),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        return path

    def load_results(self, path: Path) -> List[PerturbationResult]:
        """Load perturbation results from a JSON file (for analysis)."""
        data = json.loads(path.read_text(encoding="utf-8"))
        results: List[PerturbationResult] = []
        for rd in data.get("results", []):
            pert = GeneratedCandidate(
                card_path=rd["card_path"],
                baseline=rd["baseline"],
                param_group=rd["param_group"],
                param_vector=rd["param_vector"],
                delta_from_baseline=rd["delta_from_baseline"],
                description=rd["description"],
                metadata=rd.get("metadata", {}),
            )
            # Reconstruct a CandidateScore stub (scores are already computed)
            score = CandidateScore(
                score=rd["score"],
                method=rd["method"],
                dimensions=rd.get("dimensions"),
                confidence=rd.get("confidence"),
                candidate=None,
            )
            results.append(
                PerturbationResult(
                    perturbation=pert,
                    score=score,
                    expected_dimension=rd.get("expected_dimension", ""),
                    delta_description=rd.get("delta_description", ""),
                )
            )
        self.results = results
        return results
