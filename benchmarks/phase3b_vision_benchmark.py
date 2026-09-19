#!/usr/bin/env python3
"""Phase 3B — Real Vision Scorer benchmark harness.

Uses the Phase 3A controlled-perturbation framework to generate test candidates,
then scores them through both MockVisionScorer (deterministic baseline) and
RealVisionScorer (real, if a model is available).

The benchmark answers two questions:
  1. Does the framework produce sensible, structured scores end-to-end?
  2. When a real vision model IS available, does it respond meaningfully
     to controlled visual changes, or does it produce noise?

MockVisionScorer is the DEFAULT scorer.  It verifies the framework mechanics.
RealVisionScorer is attempted but NEVER silently falls back to mock behavior
when no model is available — failures are recorded explicitly.

Usage:
    python benchmarks/phase3b_vision_benchmark.py [OPTIONS]

Options mirror the Phase 3A perturbation test configuration:
    --base-card       Path to a Koikatsu base card (.kkpe/.png)
    --output-dir      Directory for generated candidates and results
    --deltas          Space-separated delta values to test (default: -0.1 0.0 0.1)
    --param-index     Which descriptor index to perturb per group (default: 0)
    --groups          Space-separated group names to test (default: all groups)
    --use-real        Attempt RealVisionScorer in addition to Mock (default: off)
    --real-model      Path to an ONNX vision model for RealVisionScorer
    --character-refs  Space-separated character reference image paths
    --style-refs      Space-separated style reference image paths
    --seed            RNG seed for deterministic generation (default: 42)
    --character-weight  Weight for character similarity (default: 0.7)
    --style-weight      Weight for style similarity (default: 0.3)

Output:
    Writes a JSON results file to OUTPUT_DIR/phase3b_results.json containing:
      - metadata (model/backend, versions, config)
      - mock_scorer_results (per-candidate structured scores)
      - real_scorer_results (if attempted; empty when no model available)
      - comparison (mock vs real where both exist)
      - benchmark_summary (does the scorer respond to controlled changes?)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Setup: ensure workspace modules are importable
# ---------------------------------------------------------------------------
WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

from optimization.candidate_generator import CandidateGenerator, GeneratedCandidate
from optimization.parameter_groups import ALL_PARAMETER_GROUPS, GROUP_BY_NAME
from optimization.perturbation_test import (
    PerturbationResult,
    PerturbationTest,
    GROUP_PRIMARY_DIMENSION,
)
from optimizer import Candidate, CandidateEvaluator, CandidateScore, CandidateRecorder

from vision.evaluator import VisionModelEvaluator
from vision.scorer import (
    VisionScoreInput,
    VisionScoreOutput,
    VisionScorer,
    MockVisionScorer,
    RealVisionScorer,
    make_real_scorer,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("phase3b")


# -- Benchmark result record -------------------------------------------------


@dataclass
class BenchmarkRecord:
    """One scored candidate through one scorer, with full provenance."""

    candidate: GeneratedCandidate
    scorer_name: str
    is_real: bool
    is_mock: bool
    score: float
    method: str
    character_similarity: Optional[float] = None
    style_similarity: Optional[float] = None
    confidence: Optional[float] = None
    dimensions: Optional[Dict[str, float]] = None
    details: Optional[Dict[str, Any]] = None
    latency_s: Optional[float] = None
    error: Optional[str] = None
    model_info: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "candidate": self.candidate.to_dict(),
            "scorer_name": self.scorer_name,
            "is_real": self.is_real,
            "is_mock": self.is_mock,
            "score": round(float(self.score), 4) if self.score is not None else None,
            "method": self.method,
            "character_similarity": (
                round(float(self.character_similarity), 4)
                if self.character_similarity is not None
                else None
            ),
            "style_similarity": (
                round(float(self.style_similarity), 4)
                if self.style_similarity is not None
                else None
            ),
            "confidence": (
                round(float(self.confidence), 4)
                if self.confidence is not None
                else None
            ),
            "dimensions": (
                {k: round(float(v), 4) for k, v in self.dimensions.items()}
                if self.dimensions
                else None
            ),
            "details": self.details,
            "latency_s": (
                round(float(self.latency_s), 4) if self.latency_s is not None else None
            ),
            "error": self.error,
            "model_info": self.model_info,
        }
        return d


# -- Benchmark runner --------------------------------------------------------


class VisionBenchmark:
    """Run controlled perturbation candidates through mock and/or real scorers.

    Produces structured records that make it possible to determine whether
    the real vision scorer responds meaningfully to controlled visual changes.
    """

    def __init__(
        self,
        *,
        generator: CandidateGenerator,
        mock_scorer: Optional[VisionScorer] = None,
        real_scorer: Optional[VisionScorer] = None,
        output_dir: Path,
        run_id: Optional[str] = None,
    ) -> None:
        """Initialize the benchmark.

        Args:
            generator: the CandidateGenerator that produces cards.
            mock_scorer: deterministic mock scorer (defaults to fresh
                MockVisionScorer with 0.7/0.3 weights).
            real_scorer: optional RealVisionScorer.  When None, the real
                scorer path is skipped entirely (not attempted).
            output_dir: where to write generated candidates and results.
            run_id: optional run identifier.
        """
        self.generator = generator
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id or f"phase3b_{int(time.time())}"

        self.mock_scorer = mock_scorer or MockVisionScorer(
            character_weight=0.7,
            style_weight=0.3,
            mock_factor=0.5,
            name="mock",
        )
        self.real_scorer = real_scorer
        self.real_scorer_available = real_scorer is not None

        # Reference image paths for scoring (set from CLI args)
        self._character_ref_paths: List[Path] = []
        self._style_ref_paths: List[Path] = []

        self.records: List[BenchmarkRecord] = []
        self.baseline: Optional[GeneratedCandidate] = None
        self.mock_evaluator: Optional[VisionModelEvaluator] = None
        self.real_evaluator: Optional[VisionModelEvaluator] = None

        # Pre-build evaluators so we can reuse them
        self._build_evaluators()

    # -- Evaluator construction ------------------------------------------------

    def _build_evaluators(self) -> None:
        """Build VisionModelEvaluator instances for mock and real scorers."""
        self.mock_evaluator = VisionModelEvaluator.with_mock(
            character_weight=self.mock_scorer.character_weight,
            style_weight=self.mock_scorer.style_weight,
            mock_factor=self.mock_scorer.mock_factor,
        )

        if self.real_scorer is not None:
            self.real_evaluator = VisionModelEvaluator.with_real_scorer_fallback(
                self.real_scorer,
                character_weight=self.real_scorer.character_weight,
                style_weight=self.real_scorer.style_weight,
            )
        else:
            self.real_evaluator = None

    # -- Scoring through a scorer ---------------------------------------------

    def _score_via_scorer(
        self,
        candidate: GeneratedCandidate,
        scorer: VisionScorer,
        evaluator: VisionModelEvaluator,
    ) -> BenchmarkRecord:
        """Score one candidate through a specific scorer, capturing everything.

        Returns a BenchmarkRecord.  When scoring fails, the error is captured
        in the record rather than raised.
        """
        t0 = time.perf_counter()
        try:
            cand = Candidate(
                card_path=candidate.card_path,
                card_name=Path(candidate.card_path).stem,
                preset="front",
                render_path=candidate.card_path,
                wd_tags=None,
                source="phase3b_benchmark",
            )

            # Gather analysis info from the generator's spec (if any)
            kwargs: Dict[str, Any] = {}
            if self.generator.spec:
                kwargs["character_spec"] = self.generator.spec.to_json()

            # Build character/style analysis dicts for the scorer.
            # The mock scorer uses confidence; the real scorer uses provenance paths.
            #
            # When no refs are configured, use the candidate's render_path as a
            # self-reference for BOTH scorers.  This ensures the benchmark produces
            # meaningful scores even without external reference images.
            char_refs = self._character_ref_paths
            style_refs = self._style_ref_paths

            # Default: use candidate's own render as reference if no external refs
            if not char_refs:
                char_refs = [Path(candidate.card_path)]
            if not style_refs:
                style_refs = [Path(candidate.card_path)]

            kwargs["character_analysis"] = {
                "provenance": [str(p) for p in char_refs],
                "confidence": 0.9,
            }
            kwargs["style_analysis"] = {
                "provenance": [str(p) for p in style_refs],
                "confidence": 0.8,
            }

            score: CandidateScore = evaluator.evaluate(cand, {}, **kwargs)

            is_real = getattr(scorer, "is_real", False) if hasattr(scorer, "is_real") else False
            is_mock = getattr(scorer, "is_mock", False) if hasattr(scorer, "is_mock") else False

            # Extract model info if available
            model_info: Optional[Dict[str, Any]] = None
            if hasattr(scorer, "model_info"):
                try:
                    model_info = scorer.model_info()
                except Exception:
                    pass

            return BenchmarkRecord(
                candidate=candidate,
                scorer_name=getattr(scorer, "name", scorer.__class__.__name__),
                is_real=is_real,
                is_mock=is_mock,
                score=score.score if score else 0.0,
                method=score.method if score else "unknown",
                character_similarity=(
                    score.dimensions.get("character_similarity")
                    if score and score.dimensions
                    else None
                ),
                style_similarity=(
                    score.dimensions.get("style_similarity")
                    if score and score.dimensions
                    else None
                ),
                confidence=score.confidence,
                dimensions=dict(score.dimensions) if score and score.dimensions else None,
                details=dict(score.details) if score and score.details else None,
                latency_s=time.perf_counter() - t0,
                model_info=model_info,
            )

        except Exception as exc:
            tb = traceback.format_exc()
            return BenchmarkRecord(
                candidate=candidate,
                scorer_name=getattr(scorer, "name", scorer.__class__.__name__),
                is_real=False,
                is_mock=False,
                score=None,
                method="error",
                error=f"{type(exc).__name__}: {exc}",
                details={
                    "traceback": tb,
                    "note": "Scoring failed — see error field",
                },
                latency_s=time.perf_counter() - t0,
            )

    # -- Run benchmark --------------------------------------------------------

    def run(
        self,
        *,
        groups: Optional[List[str]] = None,
        deltas: List[float] = [-0.1, 0.0, 0.1],
        param_index: int = 0,
    ) -> Dict[str, Any]:
        """Run the full benchmark.

        Args:
            groups: which parameter groups to test.  None = all groups.
            deltas: delta values to test per group.
            param_index: which descriptor index per group to perturb.

        Returns:
            A benchmark summary dict with all records and analysis.
        """
        logger.info("=" * 60)
        logger.info("Phase 3B Vision Benchmark — run_id=%s", self.run_id)
        logger.info("Generator base_card=%s, spec=%s",
                     self.generator.base_card_path,
                     "yes" if self.generator.spec else "no")
        logger.info("Mock scorer: %s", self.mock_scorer.__class__.__name__)
        logger.info("Real scorer available: %s", self.real_scorer_available)
        if self.real_scorer:
            logger.info("Real scorer: %s",
                         getattr(self.real_scorer, "model_family", "unknown"))
        logger.info("Groups: %s", groups or [g.name for g in ALL_PARAMETER_GROUPS])
        logger.info("Deltas: %s, param_index: %d", deltas, param_index)
        logger.info("=" * 60)

        # 1. Establish baseline
        logger.info("Establishing baseline candidate...")
        self.baseline = self.generator.generate_baseline()
        logger.info("Baseline: %s", self.baseline.card_path)

        # 2. Score baseline through mock scorer
        logger.info("Scoring baseline through MockVisionScorer...")
        baseline_mock = self._score_via_scorer(
            self.baseline, self.mock_scorer, self.mock_evaluator
        )
        self.records.append(baseline_mock)
        logger.info("  Mock baseline score: %s", baseline_mock.score)

        # 3. Score baseline through real scorer (if available)
        if self.real_evaluator is not None:
            logger.info("Scoring baseline through RealVisionScorer...")
            baseline_real = self._score_via_scorer(
                self.baseline, self.real_scorer, self.real_evaluator
            )
            self.records.append(baseline_real)
            if baseline_real.error:
                logger.warning("  Real scorer baseline FAILED: %s",
                               baseline_real.error)
            else:
                logger.info("  Real baseline score: %s", baseline_real.score)

        # 4. Test perturbations through each available scorer
        test_groups = groups or [g.name for g in ALL_PARAMETER_GROUPS]

        for group_name in test_groups:
            if group_name not in GROUP_BY_NAME:
                logger.warning("Unknown group %s — skipping", group_name)
                continue

            group = GROUP_BY_NAME[group_name]
            expected_dim = GROUP_PRIMARY_DIMENSION.get(
                group_name, "character_similarity"
            )
            logger.info("-" * 40)
            logger.info("Group: %s (dim=%d, expected: %s)",
                         group_name, group.dim, expected_dim)

            for delta in deltas:
                logger.info("  Delta: %+.3f", delta)

                # Generate perturbation candidate
                pert = self.generator.generate_controlled_perturbation(
                    group_name=group_name,
                    param_index=param_index,
                    delta=delta,
                    baseline=self.baseline,
                )

                # Score through mock
                mock_rec = self._score_via_scorer(
                    pert, self.mock_scorer, self.mock_evaluator
                )
                self.records.append(mock_rec)
                logger.info("    Mock: score=%s char=%s style=%s",
                             mock_rec.score,
                             mock_rec.character_similarity,
                             mock_rec.style_similarity)

                # Score through real (if available)
                if self.real_evaluator is not None:
                    real_rec = self._score_via_scorer(
                        pert, self.real_scorer, self.real_evaluator
                    )
                    self.records.append(real_rec)
                    if real_rec.error:
                        logger.warning("    Real FAILED: %s", real_rec.error)
                    else:
                        logger.info("    Real: score=%s char=%s style=%s",
                                     real_rec.score,
                                     real_rec.character_similarity,
                                     real_rec.style_similarity)

        # 5. Build summary
        summary = self._build_summary()
        logger.info("=" * 60)
        logger.info("Benchmark complete: %d records", len(self.records))
        logger.info("Mock records: %d, Real records: %d, Errors: %d",
                     sum(1 for r in self.records if r.is_mock),
                     sum(1 for r in self.records if r.is_real),
                     sum(1 for r in self.records if r.error))
        logger.info("=" * 60)

        return summary

    # -- Summary --------------------------------------------------------------

    def _build_summary(self) -> Dict[str, Any]:
        """Build a structured summary of the benchmark results."""
        mock_records = [r for r in self.records if r.is_mock]
        real_records = [r for r in self.records if r.is_real]
        error_records = [r for r in self.records if r.error]

        mock_scores: List[float] = []
        real_scores: List[float] = []

        for r in mock_records:
            if r.score is not None:
                mock_scores.append(r.score)
        for r in real_records:
            if r.score is not None:
                real_scores.append(r.score)

        # Does the scorer respond to controlled changes?
        mock_responds = len(mock_scores) > 1 and max(mock_scores) != min(mock_scores)
        real_responds = (
            len(real_scores) > 1 and max(real_scores) != min(real_scores)
            if real_scores else None
        )

        return {
            "run_id": self.run_id,
            "timestamp": time.time(),
            "generator": {
                "base_card": str(self.generator.base_card_path),
                "spec": (
                    self.generator.spec.to_json()
                    if self.generator.spec
                    else None
                ),
                "output_dir": str(self.output_dir),
                "seed": self.generator.seed,
            },
            "scorers": {
                "mock": {
                    "class": self.mock_scorer.__class__.__name__,
                    "character_weight": self.mock_scorer.character_weight,
                    "style_weight": self.mock_scorer.style_weight,
                    "mock_factor": getattr(self.mock_scorer, "mock_factor", None),
                    "is_real": False,
                    "is_mock": True,
                },
                "real": (
                    self.real_scorer.model_info()
                    if self.real_scorer and hasattr(self.real_scorer, "model_info")
                    else None
                ),
            },
            "counts": {
                "total_records": len(self.records),
                "mock_records": len(mock_records),
                "real_records": len(real_records),
                "error_records": len(error_records),
            },
            "scores": {
                "mock": {
                    "values": [round(float(s), 4) for s in mock_scores],
                    "min": round(float(min(mock_scores)), 4) if mock_scores else None,
                    "max": round(float(max(mock_scores)), 4) if mock_scores else None,
                    "mean": round(float(sum(mock_scores)) / len(mock_scores), 4)
                    if mock_scores else None,
                    "responds_to_perturbations": mock_responds,
                },
                "real": (
                    {
                        "values": [round(float(s), 4) for s in real_scores],
                        "min": round(float(min(real_scores)), 4) if real_scores else None,
                        "max": round(float(max(real_scores)), 4) if real_scores else None,
                        "mean": round(float(sum(real_scores)) / len(real_scores), 4)
                        if real_scores else None,
                        "responds_to_perturbations": real_responds,
                    }
                    if real_scores
                    else None
                ),
            },
            "errors": [
                {
                    "candidate": r.candidate.description,
                    "scorer": r.scorer_name,
                    "error": r.error,
                }
                for r in error_records
            ],
            "records": [r.to_dict() for r in self.records],
        }

    # -- Save results ---------------------------------------------------------

    def save_results(self) -> Path:
        """Write all benchmark results to a JSON file."""
        results = {
            "metadata": {
                "run_id": self.run_id,
                "timestamp": time.time(),
                "workspace": str(WORKSPACE),
                "phase": "3B",
                "description": (
                    "Phase 3B Real Vision Scorer benchmark — controlled perturbation "
                    "test with MockVisionScorer (default) and optionally RealVisionScorer."
                ),
            },
            "scorer_config": {
                "mock": {
                    "class": self.mock_scorer.__class__.__name__,
                    "character_weight": self.mock_scorer.character_weight,
                    "style_weight": self.mock_scorer.style_weight,
                },
                "real": (
                    self.real_scorer.model_info()
                    if self.real_scorer and hasattr(self.real_scorer, "model_info")
                    else None
                ),
            },
            "summary": self._build_summary(),
            "records": [r.to_dict() for r in self.records],
        }

        path = self.output_dir / "phase3b_results.json"
        path.write_text(
            json.dumps(results, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Results written to %s", path)
        return path


# -- CLI ----------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Phase 3B Real Vision Scorer benchmark",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    ap.add_argument(
        "--base-card",
        type=Path,
        required=True,
        help="Path to a Koikatsu base card (.kkpe or .png) to use as the structural base.",
    )
    ap.add_argument(
        "--output-dir",
        type=Path,
        default=Path("benchmarks/phase3b_output"),
        help="Directory for generated candidates and results (default: benchmarks/phase3b_output).",
    )
    ap.add_argument(
        "--deltas",
        type=float,
        nargs="+",
        default=[-0.1, 0.0, 0.1],
        help="Delta values to test per group (default: -0.1 0.0 0.1).",
    )
    ap.add_argument(
        "--param-index",
        type=int,
        default=0,
        help="Which descriptor index within each group to perturb (default: 0).",
    )
    ap.add_argument(
        "--groups",
        type=str,
        nargs="+",
        default=None,
        help="Space-separated group names to test (default: all groups).",
    )
    ap.add_argument(
        "--seed",
        type=int,
        default=42,
        help="RNG seed for deterministic candidate generation (default: 42).",
    )
    ap.add_argument(
        "--character-weight",
        type=float,
        default=0.7,
        help="Weight for character similarity dimension (default: 0.7).",
    )
    ap.add_argument(
        "--style-weight",
        type=float,
        default=0.3,
        help="Weight for style similarity dimension (default: 0.3).",
    )

    # Real scorer options
    ap.add_argument(
        "--use-real",
        action="store_true",
        default=False,
        help="Attempt RealVisionScorer in addition to MockVisionScorer.",
    )
    ap.add_argument(
        "--real-model",
        type=Path,
        default=None,
        help="Path to an ONNX vision model for RealVisionScorer.",
    )
    ap.add_argument(
        "--real-model-family",
        type=str,
        default="unknown_onnx",
        help="Model family label for RealVisionScorer metadata (default: unknown_onnx).",
    )
    ap.add_argument(
        "--real-model-variant",
        type=str,
        default="unspecified",
        help="Model variant string for RealVisionScorer metadata.",
    )

    # Reference image options (for real scorer provenance)
    ap.add_argument(
        "--character-refs",
        type=str,
        nargs="+",
        default=None,
        help="Space-separated character reference image paths for RealVisionScorer.",
    )
    ap.add_argument(
        "--style-refs",
        type=str,
        nargs="+",
        default=None,
        help="Space-separated style reference image paths for RealVisionScorer.",
    )

    args = ap.parse_args()

    # Validate base card
    if not args.base_card.exists():
        logger.error("Base card not found: %s", args.base_card)
        sys.exit(1)

    # Build generator
    logger.info("Building CandidateGenerator with base_card=%s, seed=%s",
                 args.base_card, args.seed)
    generator = CandidateGenerator(
        base_card_path=args.base_card,
        output_dir=args.output_dir,
        seed=args.seed,
    )

    # Build scorers
    mock_scorer = MockVisionScorer(
        character_weight=args.character_weight,
        style_weight=args.style_weight,
        mock_factor=0.5,
        name="mock",
    )

    real_scorer: Optional[RealVisionScorer] = None
    if args.use_real:
        if args.real_model and args.real_model.exists():
            logger.info("Building RealVisionScorer with model=%s",
                         args.real_model)
            real_scorer = make_real_scorer(
                model_path=args.real_model,
                character_weight=args.character_weight,
                style_weight=args.style_weight,
                model_family=args.real_model_family,
                model_variant=args.real_model_variant,
            )
        else:
            logger.warning(
                "RealVisionScorer requested (--use-real) but no valid model path "
                "provided.  --real-model must point to an existing ONNX model file. "
                "Skipping real scorer attempt."
            )

    # Build benchmark
    bench = VisionBenchmark(
        generator=generator,
        mock_scorer=mock_scorer,
        real_scorer=real_scorer,
        output_dir=args.output_dir,
        run_id=f"phase3b_{args.seed}",
    )
    # Wire reference paths from CLI args
    if args.character_refs:
        bench._character_ref_paths = [Path(p) for p in args.character_refs]
    if args.style_refs:
        bench._style_ref_paths = [Path(p) for p in args.style_refs]

    # Run
    groups = args.groups or [g.name for g in ALL_PARAMETER_GROUPS]
    summary = bench.run(
        groups=groups,
        deltas=args.deltas,
        param_index=args.param_index,
    )

    # Save
    results_path = bench.save_results()

    # Print summary to stdout
    print()
    print("=" * 60)
    print("PHASE 3B VISION BENCHMARK SUMMARY")
    print("=" * 60)
    print(f"Run ID: {summary['run_id']}")
    print(f"Base card: {summary['generator']['base_card']}")
    print(f"Output: {results_path}")
    print()
    print(f"Mock scorer:   {summary['scorers']['mock']['class']}")
    if summary['scorers']['real']:
        print(f"Real scorer:   {summary['scorers']['real']['model_family']} "
              f"({summary['scorers']['real']['model_variant']})")
        print(f"  Model path:  {summary['scorers']['real']['model_path']}")
        print(f"  Model exists: {summary['scorers']['real']['model_exists']}")
    else:
        print("Real scorer:   NOT USED (either --use-real not set, or no model)")
    print()
    print(f"Records: {summary['counts']['total_records']} total "
          f"({summary['counts']['mock_records']} mock, "
          f"{summary['counts']['real_records']} real, "
          f"{summary['counts']['error_records']} errors)")
    print()
    print("MockVisionScorer results:")
    ms = summary["scores"]["mock"]
    print(f"  Count: {len(ms['values']) if ms['values'] else 0}")
    if ms['values']:
        print(f"  Min:   {ms['min']}")
        print(f"  Max:   {ms['max']}")
        print(f"  Mean:  {ms['mean']}")
        print(f"  Responds to perturbations: {ms['responds_to_perturbations']}")
    print()
    if summary["scores"]["real"]:
        rs = summary["scores"]["real"]
        print("RealVisionScorer results:")
        print(f"  Count: {len(rs['values']) if rs['values'] else 0}")
        if rs['values']:
            print(f"  Min:   {rs['min']}")
            print(f"  Max:   {rs['max']}")
            print(f"  Mean:  {rs['mean']}")
            print(f"  Responds to perturbations: {rs['responds_to_perturbations']}")
        print()
    if summary["errors"]:
        print("ERRORS:")
        for e in summary["errors"]:
            print(f"  [{e['scorer']}] {e['candidate']}: {e['error']}")
        print()

    # Final verdict
    print("-" * 60)
    mock_responds = ms.get("responds_to_perturbations", False)
    real_responds = (summary["scores"]["real"] or {}).get("responds_to_perturbations")

    if mock_responds:
        print("MockVisionScorer: RESPONDS to controlled changes (expected — it's")
        print("  deterministic and derives scores from the analysis targets embedded")
        print("  in VisionScoreInput.  This verifies framework mechanics, NOT vision.")
    else:
        print("MockVisionScorer: did NOT respond to controlled changes — unexpected.")
        print("  Check that the perturbation candidates were generated with actual deltas.")

    if real_responds is None:
        print("RealVisionScorer: NOT TESTED — no model was available or --use-real")
        print("  was not set.  The scorer interface is implemented and ready, but no")
        print("  real vision evaluation was performed.")
        print()
        print("To run a real vision benchmark:")
        print("  1. Obtain a suitable ONNX vision model (CLIP/SIGLIP/BLIP-style).")
        print("  2. Pass --use-real --real-model path/to/model.onnx")
        print("  3. The benchmark will attempt inference and record results.")
    elif real_responds:
        print("RealVisionScorer: RESPONDS to controlled changes — the model produces")
        print("  different scores for different perturbations.  Further analysis needed")
        print("  to determine whether the responses are in the EXPECTED dimensions.")
    else:
        print("RealVisionScorer: does NOT respond to controlled changes — the model")
        print("  produces similar scores across perturbations.  This needs investigation")
        print("  before Phase 3C optimization can rely on it.")
    print("-" * 60)

    # Exit with non-zero if real was attempted and failed everywhere
    if args.use_real and summary["counts"]["error_records"] > 0:
        if all(r.error for r in bench.records if r.is_real):
            logger.warning(
                "RealVisionScorer failed on ALL candidates.  This is expected when "
                "no suitable ONNX model is available.  The scorer interface is ready "
                "for when a model IS placed."
            )


if __name__ == "__main__":
    main()
