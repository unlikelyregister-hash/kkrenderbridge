#!/usr/bin/env python3
"""Phase 3C — Simple coordinate-search optimizer (initial version).

Operates against the CandidateEvaluator interface — never touches
RealVisionScorer directly.  Uses the Phase 3A CandidateGenerator for
candidate construction so the perturbation mechanism is reused, not
reimplemented.

Architecture:
    reference tags
         │
         ▼
    baseline card (.kkpe)
         │
         ▼
    CandidateGenerator  (Phase 3A — reuse, don't reimplement)
         │
         ▼
    candidates × deltas  (e.g. hair_color: -0.15, 0.0, +0.15)
         │
         ▼
    render_fn (optional — Koikatsu render + WD tagger, or None for test mode)
         │
         ▼
    CandidateEvaluator  (WDTagEvaluator / VisionModelEvaluator / MockVisionScorer)
         │
         ▼
    pick best  →  update baseline  →  shrink step  →  repeat

Design principles (v1 — deliberately simple and measurable):
  - ONE parameter group per run (coordinate search, not joint optimization).
  - Deterministic when evaluator is deterministic (MockVisionScorer path).
  - No rendering inside the optimizer — render_fn is a callback the caller
    supplies; in test mode it's a mock, in production it's Koikatsu + WD tagger.
  - Candidate budget enforced per iteration.
  - Step shrinks when no improvement found; that's the only adaptation in v1.
  - Checkpointing via CandidateRecorder (best-effort, non-fatal).

What v1 does NOT do (follow-up versions):
  - Multiple groups simultaneously
  - Exploration vs exploitation scheduling
  - Early stopping (beyond max_iterations / budget)
  - Rollback beyond best-so-far tracking
  - Character/style weighted objectives (the evaluator already handles that
    when it's a VisionModelEvaluator; for WDTagEvaluator the reference_tags
    are the objective)
"""

from __future__ import annotations

import json
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Workspace imports
# ---------------------------------------------------------------------------
WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

from optimization.candidate_generator import CandidateGenerator, GeneratedCandidate
from optimization.parameter_groups import GROUP_BY_NAME, ParameterGroup
from optimizer import (
    Candidate,
    CandidateEvaluator,
    CandidateScore,
    CandidateRecorder,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("phase3c")


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class OptimizationResult:
    """Outcome of a Phase 3C optimization run."""

    run_id: str
    group_name: str
    baseline_card: str
    best_card_path: str
    best_score: float
    best_params: List[float]
    best_iteration: int
    n_iterations: int
    n_candidates_evaluated: int
    n_renders: int
    score_trajectory: List[Tuple[int, float]]  # (iteration, best_score_so_far)
    param_trajectory: List[List[float]]         # best params per iteration
    best_render_tags: Optional[Dict[str, float]] = None
    finished_by: str = ""                        # "improvement_stagnation", "max_iterations", "budget_exhausted"
    total_wall_s: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "group_name": self.group_name,
            "baseline_card": self.baseline_card,
            "best_card_path": self.best_card_path,
            "best_score": round(float(self.best_score), 6),
            "best_params": [round(float(p), 6) for p in self.best_params],
            "best_iteration": self.best_iteration,
            "n_iterations": self.n_iterations,
            "n_candidates_evaluated": self.n_candidates_evaluated,
            "n_renders": self.n_renders,
            "score_trajectory": [(i, round(float(s), 6)) for i, s in self.score_trajectory],
            "param_trajectory": [[round(float(p), 6) for p in row] for row in self.param_trajectory],
            "best_render_tags": self.best_render_tags,
            "finished_by": self.finished_by,
            "total_wall_s": round(float(self.total_wall_s), 3),
            "metadata": self.metadata,
        }


# ---------------------------------------------------------------------------
# Render function protocol
# ---------------------------------------------------------------------------

# render_fn: (card_path: str, output_path: Path) -> Dict[str, float]
# Returns WD tags for the rendered image, or None if render failed.
# In test mode this is a mock; in production it's Koikatsu render + WD tagger.


# ---------------------------------------------------------------------------
# Simple coordinate-search optimizer
# ---------------------------------------------------------------------------

class SimplePhase3COptimizer:
    """One-group coordinate search with shrinking step.

    Deterministic when the evaluator is deterministic.  The render step is
    supplied by the caller via render_fn; when render_fn is None the optimizer
    scores candidates without rendering (useful for MockVisionScorer tests).
    """

    def __init__(
        self,
        evaluator: CandidateEvaluator,
        generator: CandidateGenerator,
        group_name: str = "hair_color",
        *,
        deltas: Optional[List[float]] = None,
        max_iterations: int = 3,
        max_candidates_per_iter: Optional[int] = None,
        step_shrink_factor: float = 0.5,
        min_step: float = 0.01,
        recorder: Optional[CandidateRecorder] = None,
        seed: int = 42,
        character_weight: float = 0.7,
        style_weight: float = 0.3,
    ) -> None:
        """Initialize the optimizer.

        Args:
            evaluator: CandidateEvaluator to score candidates (never touches
                       RealVisionScorer directly).
            generator: Phase 3A CandidateGenerator for candidate construction.
            group_name: parameter group to optimize (one at a time).
            deltas: perturbation deltas to try around the current value.
                    Default: [-0.15, 0.0, +0.15].
            max_iterations: maximum iterations (each iteration = generate +
                            score + pick best + move baseline).
            max_candidates_per_iter: cap on candidates scored per iteration.
            step_shrink_factor: multiply deltas by this when no improvement.
            min_step: stop when deltas are all below this magnitude.
            recorder: optional CandidateRecorder for checkpointing.
            seed: RNG seed for deterministic candidate generation.
            character_weight: forwarded to generator spec if needed.
            style_weight: forwarded to generator spec if needed.
        """
        if group_name not in GROUP_BY_NAME:
            raise ValueError(f"Unknown parameter group: {group_name}")

        self.evaluator = evaluator
        self.generator = generator
        self.group_name = group_name
        self.deltas = deltas if deltas is not None else [-0.15, 0.0, 0.15]
        self.max_iterations = max_iterations
        self.max_candidates_per_iter = max_candidates_per_iter
        self.step_shrink_factor = step_shrink_factor
        self.min_step = min_step
        self.recorder = recorder
        self.seed = seed
        self.character_weight = character_weight
        self.style_weight = style_weight

        # Runtime state (set during run)
        self._current_card_path: Optional[str] = None
        self._current_params: Optional[List[float]] = None
        self._current_spec = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(
        self,
        base_card_path: str,
        reference_tags: Dict[str, float],
        *,
        run_id: Optional[str] = None,
        render_fn: Optional[Callable[[str, Path], Optional[Dict[str, float]]]] = None,
        initial_params: Optional[List[float]] = None,
        progress_callback: Optional[Callable[["SimplePhase3COptimizer", dict], None]] = None,
    ) -> OptimizationResult:
        """Run the coordinate-search optimization.

        Args:
            base_card_path: path to the baseline .kkpe card.
            reference_tags: reference tag dict for scoring.
            run_id: unique run identifier (for checkpointing).  Auto-generated
                    if not provided.
            render_fn: optional callback to render + tag a candidate card.
                       Signature: (card_path: str, output_path: Path) -> tags_dict
                       Return None if the render fails (candidate is skipped).
                       When None, candidates are scored without rendering
                       (test mode — requires evaluator that doesn't need renders,
                       e.g. MockVisionScorer).
            initial_params: starting parameter vector.  If None, reads from the
                            card via the group's getter.
            progress_callback: optional callback called after each iteration
                               with a dict of iteration state.

        Returns:
            OptimizationResult with the best candidate found.
        """
        t0 = time.perf_counter()
        run_id = run_id or f"phase3c_{self.group_name}_{int(time.time())}"

        logger.info("=" * 60)
        logger.info("Phase 3C simple optimizer — run_id=%s", run_id)
        logger.info("Group: %s  deltas: %s  max_iter: %d  evaluator: %s",
                     self.group_name, self.deltas, self.max_iterations,
                     type(self.evaluator).__name__)

        # Load baseline card and get current params
        self._current_card_path = base_card_path
        self._current_spec = self.generator.spec

        if initial_params is not None:
            self._current_params = list(initial_params)
        else:
            params = self._read_params_from_card(base_card_path)
            if params is None:
                raise RuntimeError(
                    f"Cannot read {self.group_name} params from {base_card_path}"
                )
            self._current_params = params

        logger.info("Starting params: %s", [round(p, 4) for p in self._current_params])

        # State tracking
        best_score = -float("inf")
        best_card_path = base_card_path
        best_params = list(self._current_params)
        best_iteration = 0
        best_tags: Optional[Dict[str, float]] = None

        score_trajectory: List[Tuple[int, float]] = []
        param_trajectory: List[List[float]] = [list(self._current_params)]

        current_deltas = list(self.deltas)
        finished_by = "max_iterations"
        n_iterations = 0
        total_candidates = 0
        total_renders = 0

        for iteration in range(1, self.max_iterations + 1):
            logger.info("-" * 40)
            logger.info("Iteration %d — deltas: %s", iteration, current_deltas)

            # 1. Generate candidates around current params
            candidates = self._generate_candidates(self._current_card_path,
                                                    self._current_params,
                                                    current_deltas)
            logger.info("Generated %d candidates", len(candidates))

            # 2. Score each candidate
            scored: List[Tuple[GeneratedCandidate, CandidateScore, Optional[Dict[str, float]]]] = []
            for cand in candidates:
                # Render if render_fn provided
                tags: Optional[Dict[str, float]] = None
                if render_fn is not None:
                    total_renders += 1
                    render_path = Path(cand.card_path).with_suffix(".png")
                    tags = render_fn(cand.card_path, render_path)
                    if tags is None:
                        logger.warning("  Render failed for %s — skipping", cand.description)
                        continue

                # Build Candidate for evaluator
                candidate = Candidate(
                    card_path=cand.card_path,
                    card_name=Path(cand.card_path).stem,
                    preset="front",
                    render_path=cand.card_path,
                    wd_tags=tags,
                    source="phase3c",
                )

                # Score
                score = self.evaluator.evaluate(candidate, reference_tags)
                scored.append((cand, score, tags))
                total_candidates += 1

                logger.info("  %-40s score=%s", cand.description[:40],
                             f"{score.score:.4f}" if score.score is not None else "ERR")

            if not scored:
                logger.warning("No candidates scored in iteration %d — stopping", iteration)
                finished_by = "budget_exhausted"
                break

            # 3. Pick best
            scored.sort(key=lambda x: x[1].score if x[1].score is not None else -float("inf"),
                       reverse=True)
            best_cand, best_score_iter, best_tags_iter = scored[0]

            logger.info("Best this iteration: %s  score=%s",
                        best_cand.description,
                        f"{best_score_iter.score:.4f}" if best_score_iter.score is not None else "ERR")

            # Record
            if self.recorder is not None:
                self.recorder.record(
                    run_id=run_id,
                    iteration=iteration,
                    params=np.array(best_cand.param_vector),
                    score=best_score_iter,
                    param_group=self.group_name,
                )

            # 4. Update best-if-improved
            if best_score_iter.score is not None and best_score_iter.score > best_score:
                improved = True
                best_score = best_score_iter.score
                best_card_path = best_cand.card_path
                best_params = list(best_cand.param_vector)
                best_iteration = iteration
                best_tags = best_tags_iter
                logger.info("  → IMPROVED: new best score=%.4f", best_score)
            else:
                improved = False
                logger.info("  → no improvement (best remains %.4f)", best_score)

            score_trajectory.append((iteration, best_score))
            param_trajectory.append(list(best_params))

            # 5. Move baseline to best for next iteration
            self._current_params = list(best_params)
            self._current_card_path = best_card_path

            # 6. Adaptive step
            if not improved:
                current_deltas = [d * self.step_shrink_factor for d in current_deltas]
                logger.info("No improvement — shrinking deltas to %s", current_deltas)
                if all(abs(d) < self.min_step for d in current_deltas):
                    logger.info("Deltas below min_step (%.4f) — stopping", self.min_step)
                    finished_by = "improvement_stagnation"
                    break

            # Notification
            if progress_callback is not None:
                progress_callback(self, {
                    "iteration": iteration,
                    "best_score": best_score,
                    "best_card_path": best_card_path,
                    "best_params": best_params,
                    "improved": improved,
                    "deltas": current_deltas,
                })

            n_iterations = iteration

        # Handle max_iterations exit without improvements
        if n_iterations == self.max_iterations and finished_by == "max_iterations":
            if best_iteration == 0:
                finished_by = "no_improvement"

        wall_s = time.perf_counter() - t0
        logger.info("=" * 60)
        logger.info("DONE — run_id=%s  best_score=%.4f  iterations=%d  "
                     "renders=%d  candidates=%d  wall=%.1fs",
                     run_id, best_score, n_iterations, total_renders,
                     total_candidates, wall_s)

        return OptimizationResult(
            run_id=run_id,
            group_name=self.group_name,
            baseline_card=base_card_path,
            best_card_path=best_card_path,
            best_score=best_score if best_score > -float("inf") else 0.0,
            best_params=best_params,
            best_iteration=best_iteration,
            n_iterations=n_iterations,
            n_candidates_evaluated=total_candidates,
            n_renders=total_renders,
            score_trajectory=score_trajectory,
            param_trajectory=param_trajectory,
            best_render_tags=best_tags,
            finished_by=finished_by,
            total_wall_s=wall_s,
            metadata={
                "evaluator_type": type(self.evaluator).__name__,
                "deltas_initial": list(self.deltas),
                "min_step": self.min_step,
                "step_shrink_factor": self.step_shrink_factor,
            },
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _read_params_from_card(self, card_path: str) -> Optional[List[float]]:
        """Read current parameter values from a card file."""
        from kkloader import KoikatuCharaData
        from optimization.parameter_groups import CardDataView, get_patch_restore

        card = KoikatuCharaData.load(card_path)
        view = CardDataView(card.Custom.data)
        patch, _ = get_patch_restore(self.group_name)

        if self.group_name == "hair_color":
            vec = view.get_hair_color()
        elif self.group_name == "eye_color":
            vec = view.get_eye_color()
        elif self.group_name == "body_shape":
            vec = view.get_body_shape()
        elif self.group_name == "face_shape":
            vec = view.get_face_shape()
        elif self.group_name == "skin_tone":
            vec = view.get_skin_tone()
        else:
            vec = GROUP_BY_NAME[self.group_name].default_vector()

        if vec is None:
            return None
        return [float(v) for v in vec]

    def _generate_candidates(
        self,
        card_path: str,
        current_params: List[float],
        deltas: List[float],
    ) -> List[GeneratedCandidate]:
        """Generate perturbation candidates around current params.

        Coordinate-wise perturbation: for each dimension, try each non-zero
        delta.  Produces dim * (|deltas|-1) + 1 candidates (baseline + one
        perturbation per dimension per delta).

        Uses a temporary directory for generated .kkpe files so the workspace
        is not polluted during testing.  In production (when render_fn is
        supplied), the render step handles card creation and rendering.
        """
        import tempfile
        from kkloader import KoikatuCharaData
        from optimization.parameter_groups import CardDataView, get_patch_restore

        group = GROUP_BY_NAME[self.group_name]
        dim = group.dim
        bounds = group.bounds_dict()   # {index: (low, high)}
        steps = group.step_dict()      # {index: step_size}

        # Temporary directory for generated candidate cards
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"phase3c_{self.group_name}_"))
        base_card = Path(card_path)

        candidates: List[GeneratedCandidate] = []

        def _make_candidate(params: List[float], desc: str, is_baseline: bool = False) -> Optional[GeneratedCandidate]:
            """Create a .kkpe card with the given params and return a GeneratedCandidate."""
            card = KoikatuCharaData.load(str(base_card))
            patch, _ = get_patch_restore(self.group_name)
            view = CardDataView(card.Custom.data)

            success = patch(view, params)
            if not success:
                logger.warning("Failed to apply params for %s", desc)
                return None

            out_path = tmp_dir / f"{self.group_name}_{desc}.kkpe"
            card.save(str(out_path))

            return GeneratedCandidate(
                card_path=str(out_path),
                baseline=is_baseline,
                param_group=self.group_name,
                param_vector=[round(float(v), 6) for v in params],
                delta_from_baseline=[round(float(v - cv), 6) for v, cv in zip(params, current_params)],
                description=desc,
                metadata={"group": self.group_name, "is_baseline": is_baseline, "tmp_dir": str(tmp_dir)},
            )

        # Baseline
        baseline = _make_candidate(list(current_params), "baseline", is_baseline=True)
        if baseline:
            candidates.append(baseline)

        # Coordinate-wise perturbations
        for d_idx in range(dim):
            bd = bounds.get(d_idx, (0.0, 1.0))
            lo, hi = bd[0], bd[1]
            for delta in deltas:
                if abs(delta) < 1e-9:
                    continue
                new_params = list(current_params)
                new_val = float(np.clip(new_params[d_idx] + delta, lo, hi))
                if abs(new_val - new_params[d_idx]) < 1e-9:
                    continue  # no effective change
                new_params[d_idx] = new_val
                desc = f"d{d_idx}_d={delta:+.3f}"
                cand = _make_candidate(new_params, desc)
                if cand:
                    candidates.append(cand)

        # Enforce per-iteration budget
        if self.max_candidates_per_iter is not None:
            candidates = candidates[:self.max_candidates_per_iter]

        return candidates


# ---------------------------------------------------------------------------
# Convenience: deterministic mock render function for tests
# ---------------------------------------------------------------------------

def make_mock_render_fn(
    score_fn: Callable[[GeneratedCandidate], float],
) -> Callable[[str, Path], Optional[Dict[str, float]]]:
    """Create a mock render_fn that returns synthetic tags based on score.

    The returned tags are designed so that the evaluator produces the
    requested score.  Useful for deterministic tests of the optimizer loop
    without rendering.

    Args:
        score_fn: (GeneratedCandidate) -> float — returns the mock score
                  for a candidate.  The mock render_fn will produce tags
                  that cause the evaluator to return approximately this score.
    """
    def mock_render(card_path: str, output_path: Path) -> Optional[Dict[str, float]]:
        # In real usage, the evaluator would be a VisionModelEvaluator that
        # scores from the image.  For MockVisionScorer, we can't control the
        # score via tags (it uses confidence, not tags).  So this mock is
        # primarily useful with WDTagEvaluator or when testing the selection
        # logic with pre-scored candidates.
        from optimization.candidate_generator import GeneratedCandidate
        cand = GeneratedCandidate(
            card_path=card_path,
            baseline=False,
            param_group="",
            param_vector=[],
            delta_from_baseline=[],
            description=Path(card_path).stem,
        )
        target_score = score_fn(cand)
        # Produce synthetic tags that give approximately this score against
        # a generic reference.  This is a heuristic — exact score matching
        # depends on the evaluator.
        tags = {
            "character": round(max(0.0, min(1.0, target_score)), 4),
            "style": round(max(0.0, min(1.0, target_score * 0.8)), 4),
        }
        return tags
    return mock_render


# ---------------------------------------------------------------------------
# Serialize / deserialize run state (for resume)
# ---------------------------------------------------------------------------

def save_run_state(result: OptimizationResult, path: Path) -> None:
    """Save an optimization result to disk for potential resume."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))


def load_run_state(path: Path) -> OptimizationResult:
    """Load a previously-saved optimization result."""
    data = json.loads(path.read_text())
    # Rebuild the dataclass from dict
    return OptimizationResult(**data)


# ---------------------------------------------------------------------------
# CLI (minimal — for ad-hoc runs)
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Phase 3C — simple coordinate-search optimizer")
    parser.add_argument("--base-card", required=True,
                        help="Path to baseline .kkpe card")
    parser.add_argument("--group", default="hair_color",
                        help="Parameter group to optimize")
    parser.add_argument("--iterations", type=int, default=3,
                        help="Maximum iterations")
    parser.add_argument("--deltas", type=float, nargs="+",
                        default=[-0.15, 0.0, 0.15],
                        help="Perturbation deltas to try")
    parser.add_argument("--step-shrink", type=float, default=0.5,
                        help="Factor to shrink deltas when no improvement")
    parser.add_argument("--min-step", type=float, default=0.01,
                        help="Stop when deltas below this")
    parser.add_argument("--output", type=Path, default=Path("runs/phase3c_result.json"),
                        help="Where to save the result JSON")
    parser.add_argument("--evaluator", choices=["mock", "wd_tag"],
                        default="mock",
                        help="Which evaluator to use")
    parser.add_argument("--character-weight", type=float, default=0.7)
    parser.add_argument("--style-weight", type=float, default=0.3)
    parser.add_argument("--seed", type=int, default=42)

    args = parser.parse_args()

    # Build evaluator
    if args.evaluator == "mock":
        from vision.scorer import MockVisionScorer
        from vision.evaluator import VisionModelEvaluator
        scorer = MockVisionScorer(
            character_weight=args.character_weight,
            style_weight=args.style_weight,
            mock_factor=0.5,
            name="phase3c_mock",
        )
        evaluator = VisionModelEvaluator.with_mock(
            character_weight=args.character_weight,
            style_weight=args.style_weight,
            mock_factor=0.5,
        )
        logger.info("Using MockVisionScorer evaluator (no rendering needed)")
    else:
        from optimizer import WDTagEvaluator
        evaluator = WDTagEvaluator(similarity="weighted", trust=True)
        logger.info("Using WDTagEvaluator (requires render_fn for real scoring)")

    # Build candidate generator
    gen = CandidateGenerator(
        base_card_path=args.base_card,
        spec=None,
        style_blend=1.0,
        seed=args.seed,
    )

    # Build optimizer
    optimizer = SimplePhase3COptimizer(
        evaluator=evaluator,
        generator=gen,
        group_name=args.group,
        deltas=args.deltas,
        max_iterations=args.iterations,
        step_shrink_factor=args.step_shrink,
        min_step=args.min_step,
        seed=args.seed,
        character_weight=args.character_weight,
        style_weight=args.style_weight,
    )

    # Run (no render_fn — test mode with mock evaluator)
    result = optimizer.run(
        base_card_path=args.base_card,
        reference_tags={"character": 0.9, "style": 0.8},
        run_id=f"cli_{args.group}",
    )

    # Save
    args.output.parent.mkdir(parents=True, exist_ok=True)
    save_run_state(result, args.output)
    logger.info("Result saved to %s", args.output)
    print(json.dumps(result.to_dict(), indent=2))


if __name__ == "__main__":
    main()
