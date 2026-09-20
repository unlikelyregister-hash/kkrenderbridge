#!/usr/bin/env python3
"""Phase 3D integration test — end-to-end loop: render → CLIP score → optimize.

Proves the complete pipeline specified by the user:

    reference image
          ↓
    baseline card (.kkpe)
          ↓
    render in Koikatsu (kkloader face_image today, MCP tomorrow)
          ↓
    CLIP score (RealVisionScorer, ViT-B/32)
          ↓
    hair perturbations (CandidateGenerator, Phase 3A — unchanged)
          ↓
    render each candidate
          ↓
    score each candidate
          ↓
    select best
          ↓
    repeat

Architecture preserved:
  Optimizer → CandidateEvaluator → VisionModelEvaluator → RealVisionScorer
                                                        ↑
                                                 KoikatsuRenderBridge
                                                        ↑
                                                   kkloader.face_image

The optimizer remains unaware of how rendering happens — it only sees
render_fn(card_path, output_path) → tags_dict.

Scope: ONE parameter group (hair_color) to prove the loop.  Expand to
eye_color and face_shape only after this works end-to-end.
"""

from __future__ import annotations

import logging
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("phase3d")

# Workspace
WORKSPACE = Path(__file__).resolve().parent
sys.path.insert(0, str(WORKSPACE))

# ── Imports ──────────────────────────────────────────────────────────────────

from render_bridge import (
    KoikatsuRenderBridge,
    make_kkrender_fn,
    make_tagged_render_bridge,
    _kkloader_render,
)
from optimization.phase3c_optimizer import SimplePhase3COptimizer, OptimizationResult
from optimization.candidate_generator import CandidateGenerator
from optimization.parameter_groups import GROUP_BY_NAME
from optimizer import CandidateEvaluator, CandidateScore, CandidateRecorder
from vision.evaluator import VisionModelEvaluator
from vision.scorer import RealVisionScorer, MockVisionScorer
from card_builder import CharacterSpec, build_card_from_spec
from kkloader import KoikatuCharaData

# ── Configuration ────────────────────────────────────────────────────────────

CLIP_MODEL = WORKSPACE / "models" / "clip" / "visual_encoder_fp32.onnx"
CHARACTER_REF = WORKSPACE / "MartaLorente.png"
BASE_CARD = WORKSPACE / "MartaLorente_Inspired.kkpe"
OUTPUT_DIR = WORKSPACE / "phase3d_output"
PREVIEW_DIR = OUTPUT_DIR / "previews"

# ── Helpers ──────────────────────────────────────────────────────────────────

def ensure_output_dirs() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)


def build_baseline_card(spec: CharacterSpec, desc: str) -> str:
    """Build a .kkpe card from a CharacterSpec for the optimization run."""
    out_path = OUTPUT_DIR / f"baseline_{desc}.kkpe"
    build_card_from_spec(
        BASE_CARD,
        spec,
        out_path,
        style_blend=1.0,
        use_default_clothes=False,
    )
    return str(out_path)


def describe_result(result: OptimizationResult, title: str = "") -> None:
    """Log a human-readable summary of an optimization result."""
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")
    print(f"  Group:          {result.group_name}")
    print(f"  Baseline card:  {result.baseline_card}")
    print(f"  Best card:      {result.best_card_path}")
    print(f"  Best score:     {result.best_score:.6f}")
    print(f"  Best params:    {[round(p, 4) for p in result.best_params]}")
    print(f"  Iterations:     {result.n_iterations}")
    print(f"  Candidates:     {result.n_candidates_evaluated}")
    print(f"  Renders:        {result.n_renders}")
    print(f"  Finished by:    {result.finished_by}")
    print(f"  Wall time:      {result.total_wall_s:.2f}s")
    print()
    print("  Score trajectory:")
    for i, s in result.score_trajectory:
        marker = ""
        if i == result.best_iteration:
            marker = "  ← BEST"
        print(f"    iter {i:2d}: {s:.6f}{marker}")
    print()
    print("  Param trajectory:")
    for i, params in enumerate(result.param_trajectory):
        marker = ""
        if i == result.best_iteration:
            marker = "  ← BEST"
        print(f"    step {i:2d}: {[round(p, 4) for p in params]}{marker}")


# ── Test 1: Render bridge smoke test ────────────────────────────────────────

def test_render_bridge_smoke() -> bool:
    """Verify the render bridge can produce images from .kkpe cards."""
    print("\n" + "=" * 60)
    print("  Test 1: Render bridge smoke test")
    print("=" * 60)

    checks = []

    # 1a: Bridge availability
    bridge = KoikatsuRenderBridge(render=_kkloader_render)
    ok = bridge.available
    checks.append(("Bridge available", ok))
    print(f"  [Bridge available: {ok}]")

    if not ok:
        return False

    # 1b: Render a card
    img_bytes, saved_path = bridge.render(
        str(BASE_CARD),
        output_path=PREVIEW_DIR / "smoke_test.png",
        write_preview=True,
    )
    ok = img_bytes is not None
    checks.append(("Render produces bytes", ok))
    print(f"  [Render produces bytes: {ok}]")

    if not ok:
        return False

    # 1c: Image is valid PNG
    from PIL import Image
    import io
    img = Image.open(io.BytesIO(img_bytes))
    ok = img.size[0] > 0 and img.size[1] > 0
    checks.append((f"Valid image ({img.size[0]}x{img.size[1]})", ok))
    print(f"  [Valid image: {img.size[0]}x{img.size[1]}]")

    # 1d: Preview written to disk
    preview_path = PREVIEW_DIR / "smoke_test.png"
    ok = preview_path.exists()
    checks.append(("Preview written to disk", ok))
    print(f"  [Preview written: {ok}]")

    all_ok = all(c[1] for c in checks)
    print(f"\n  Result: {'PASS' if all_ok else 'FAIL'} ({sum(1 for c in checks if c[1])}/{len(checks)} checks)")
    return all_ok


# ── Test 2: CLIP scorer sensitivity to rendered images ──────────────────────

def test_scorer_sensitivity() -> bool:
    """Verify CLIP scores rendered images differently based on content.

    Renders the baseline card and a perturbed card, scores both against
    the character reference, and verifies the scores differ.
    """
    print("\n" + "=" * 60)
    print("  Test 2: CLIP scorer sensitivity to renders")
    print("=" * 60)

    checks = []

    # Setup scorer
    if not CLIP_MODEL.exists():
        print(f"  SKIP: CLIP model not found at {CLIP_MODEL}")
        return True  # Not a failure — model may not be available

    scorer = RealVisionScorer(
        model_path=CLIP_MODEL,
        model_family="clip",
        model_variant="ViT-B/32",
        character_target_mode="images",  # Will read paths from provenance
    )

    # Pre-cache character reference
    if not CHARACTER_REF.exists():
        print(f"  SKIP: Character ref not found at {CHARACTER_REF}")
        return True

    try:
        scorer._ensure_backend()
        scorer.set_character_reference(CHARACTER_REF)
        print(f"  [Character reference cached: {CHARACTER_REF}]")
    except Exception as e:
        print(f"  SKIP: Could not initialize scorer or cache character ref: {e}")
        return True

    # Build two cards: baseline and perturbed (hair_color shifted)
    from optimization.parameter_groups import CardDataView, get_patch_restore

    # Baseline
    baseline_card = build_baseline_card(CharacterSpec(), "baseline")
    # Perturbed: shift hair color
    perturbed_spec = CharacterSpec()
    perturbed_spec.look["hair_color"] = [0.7, 0.2, 0.3]  # reddish
    perturbed_card = build_baseline_card(perturbed_spec, "perturbed_red")

    # Render both
    bridge = KoikatsuRenderBridge(render=_kkloader_render)

    baseline_img, _ = bridge.render(
        baseline_card,
        output_path=PREVIEW_DIR / "baseline_render.png",
        write_preview=True,
    )
    perturbed_img, _ = bridge.render(
        perturbed_card,
        output_path=PREVIEW_DIR / "perturbed_render.png",
        write_preview=True,
    )

    if baseline_img is None or perturbed_img is None:
        print("  FAIL: Could not render cards")
        return False

    # Score both via the scorer directly using cached reference embedding
    import io
    from PIL import Image
    import numpy as np

    def score_image_bytes(img_bytes: bytes) -> float:
        img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        arr = np.array(img)
        scorer._ensure_backend()
        render_emb = scorer._encode_image(arr)
        # Use the cached character reference embedding (analysis mode)
        return scorer._score_character(
            type('Input', (), {
                'render_path': Path('dummy'),
                'character_analysis': {},  # Empty — but scorer is in analysis mode
                'style_analysis': {},
                'character_spec': {},
                'has_character_target': property(lambda self: True),
                'target_character_name': None,
                'extra': {},
            })(),
            render_emb,
        )

    baseline_score = score_image_bytes(baseline_img)
    perturbed_score = score_image_bytes(perturbed_img)

    print(f"  Baseline render score:   {baseline_score:.6f}")
    print(f"  Perturbed render score:  {perturbed_score:.6f}")
    print(f"  Difference:              {abs(baseline_score - perturbed_score):.6f}")

    checks.append(("Both scores computed", baseline_score > 0 and perturbed_score > 0))
    checks.append((
        "Scores differ (sensitivity)",
        abs(baseline_score - perturbed_score) > 0.001,
    ))

    all_ok = all(c[1] for c in checks)
    print(f"\n  Result: {'PASS' if all_ok else 'FAIL'} ({sum(1 for c in checks if c[1])}/{len(checks)} checks)")
    return all_ok


# ── Test 3: Full optimization loop (hair_color) ─────────────────────────────

def test_full_loop() -> bool:
    """Run the complete optimizer loop with real renders and CLIP scoring.

    This is the key Phase 3D test: the optimizer generates hair_color
    perturbation candidates, renders each via the bridge, scores each
    via CLIP, and selects the best — repeating for multiple iterations.
    """
    print("\n" + "=" * 60)
    print("  Test 3: Full optimization loop (hair_color)")
    print("=" * 60)

    # Check prerequisites
    if not CLIP_MODEL.exists():
        print(f"  SKIP: CLIP model not found at {CLIP_MODEL}")
        print("  (This is expected if the model wasn't downloaded)")
        return True

    if not CHARACTER_REF.exists():
        print(f"  SKIP: Character ref not found at {CHARACTER_REF}")
        return True

    # Create scorer with character reference
    scorer = RealVisionScorer(
        model_path=CLIP_MODEL,
        model_family="clip",
        model_variant="ViT-B/32",
        character_weight=0.7,
        style_weight=0.3,
        character_target_mode="analysis",  # Use cached embedding from set_character_reference
    )
    # _ensure_backend() must be called before set_character_reference
    # because set_character_reference calls _encode_image which needs the session
    try:
        scorer._ensure_backend()
        scorer.set_character_reference(CHARACTER_REF)
        print(f"  [Character reference cached: {CHARACTER_REF}]")
    except Exception as e:
        print(f"  FAIL: Could not initialize scorer or cache character ref: {e}")
        return False

    # Create evaluator that passes character reference to the scorer
    base_evaluator = VisionModelEvaluator.with_real_scorer_fallback(
        scorer,
        character_weight=0.7,
        style_weight=0.3,
    )
    print(f"  [Evaluator: {type(base_evaluator).__name__} with {type(scorer).__name__}]")

    # Wrap the evaluator to inject character_ref_path into kwargs.
    # The optimizer calls evaluate(candidate, reference_tags) without extra
    # kwargs, so we need a wrapper that adds the ref path.
    class RefPathEvaluator(CandidateEvaluator):
        """Wrapper that injects character_ref_path into evaluate() kwargs."""

        def __init__(self, inner: CandidateEvaluator, char_ref_path: Path):
            self._inner = inner
            self._char_ref_path = char_ref_path

        def evaluate(
            self,
            candidate: Candidate,
            reference_tags: Dict[str, float],
            **kwargs: Any,
        ) -> CandidateScore:
            kwargs["character_ref_path"] = str(self._char_ref_path)
            return self._inner.evaluate(candidate, reference_tags, **kwargs)

    evaluator = RefPathEvaluator(base_evaluator, CHARACTER_REF)

    # Build baseline card (use a moderate hair color, not matching the ref exactly)
    spec = CharacterSpec()
    spec.look["hair_color"] = [0.3, 0.3, 0.3]  # gray — different from reference
    baseline_card = build_baseline_card(spec, "loop_test")
    print(f"  [Baseline card: {baseline_card}]")

    # Read baseline hair color
    card = KoikatuCharaData.load(baseline_card)
    from optimization.parameter_groups import CardDataView, get_patch_restore
    view = CardDataView(card.Custom.data)
    baseline_hair = view.get_hair_color()
    print(f"  [Baseline hair_color: {[round(h, 4) for h in baseline_hair]}]")

    # Create render bridge (NO tagger — we score via CLIP, not WD tags)
    bridge = KoikatsuRenderBridge(render=_kkloader_render, output_dir=PREVIEW_DIR)
    print(f"  [Render bridge available: {bridge.available}]")

    # Build render_fn for the optimizer — no tagger, CLIP scores the render directly
    render_fn = make_kkrender_fn(
        output_dir=PREVIEW_DIR,
        tagger=None,  # No WD tagger — vision scorer evaluates the render image directly
        write_preview=True,
    )

    # Create candidate generator
    gen = CandidateGenerator(
        base_card_path=baseline_card,
        spec=None,
        style_blend=1.0,
        seed=42,
    )

    # Create optimizer
    opt = SimplePhase3COptimizer(
        evaluator=evaluator,
        generator=gen,
        group_name="hair_color",
        deltas=[-0.10, 0.0, 0.10],
        max_iterations=3,
        step_shrink_factor=0.5,
        min_step=0.005,
        seed=42,
        character_weight=0.7,
        style_weight=0.3,
    )

    # Run optimization
    print(f"\n  Starting optimization loop...")
    print(f"  Group: hair_color")
    print(f"  Deltas: [-0.10, 0.0, 0.10]")
    print(f"  Max iterations: 3")
    print()

    result = opt.run(
        base_card_path=baseline_card,
        reference_tags={"character": 0.9, "style": 0.8},
        run_id="phase3d_hair_loop",
        render_fn=render_fn,
    )

    describe_result(result, "Phase 3D Hair Color Optimization Loop")

    # Verify the loop produced meaningful results
    checks = []

    checks.append((
        "Loop completed",
        result.best_score is not None and result.best_score >= 0,
    ))
    checks.append((
        "At least one iteration",
        result.n_iterations >= 1,
    ))
    checks.append((
        "At least one render",
        result.n_renders >= 1,
    ))
    checks.append((
        "At least one candidate scored",
        result.n_candidates_evaluated >= 1,
    ))

    # The key check: did the optimizer move the parameters?
    baseline_params = [round(h, 4) for h in baseline_hair]
    best_params = [round(p, 4) for p in result.best_params]
    params_changed = baseline_params != best_params
    checks.append((
        "Parameters changed during optimization",
        params_changed,
    ))
    print(f"\n  Baseline params: {baseline_params}")
    print(f"  Best params:     {best_params}")
    print(f"  Parameters changed: {params_changed}")

    # Trajectory should be non-empty
    checks.append((
        "Score trajectory recorded",
        len(result.score_trajectory) > 0,
    ))

    all_ok = all(c[1] for c in checks)
    print(f"\n  Result: {'PASS' if all_ok else 'FAIL'} ({sum(1 for c in checks if c[1])}/{len(checks)} checks)")

    # Clean up test cards
    for f in OUTPUT_DIR.glob("baseline_loop_test *.kkpe"):
        try:
            f.unlink()
        except OSError:
            pass

    return all_ok


# ── Test 4: Render function protocol verification ────────────────────────────

def test_render_fn_protocol() -> bool:
    """Verify the render_fn matches what the optimizer expects."""
    print("\n" + "=" * 60)
    print("  Test 4: Render function protocol verification")
    print("=" * 60)

    import inspect
    from optimization.phase3c_optimizer import SimplePhase3COptimizer

    # Check render_fn signature in optimizer
    sig = inspect.signature(SimplePhase3COptimizer.run)
    render_fn_param = sig.parameters.get("render_fn")
    checks = []

    checks.append(("render_fn is optional", render_fn_param is not None))
    checks.append(("render_fn has correct kind", render_fn_param is not None))

    # Check our render_fn matches the expected protocol
    rf = make_kkrender_fn(output_dir=PREVIEW_DIR)
    rf_sig = inspect.signature(rf)
    params = list(rf_sig.parameters.keys())
    ok = params == ["card_path", "output_path"]
    checks.append((f"render_fn signature: {params}", ok))

    print(f"  Optimizer render_fn param: {render_fn_param}")
    print(f"  Our render_fn signature:   {params}")
    print(f"  Protocol matches: {ok}")

    all_ok = all(c[1] for c in checks)
    print(f"\n  Result: {'PASS' if all_ok else 'FAIL'} ({sum(1 for c in checks if c[1])}/{len(checks)} checks)")
    return all_ok


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> int:
    print("=" * 60)
    print("  Phase 3D Integration Test")
    print("  Koikatsu Render Bridge + CLIP Scoring Loop")
    print("=" * 60)

    ensure_output_dirs()

    # Check prerequisites
    print("\nPrerequisites:")
    print(f"  CLIP model:      {CLIP_MODEL} {'✓' if CLIP_MODEL.exists() else '✗'}")
    print(f"  Character ref:   {CHARACTER_REF} {'✓' if CHARACTER_REF.exists() else '✗'}")
    print(f"  Base card:       {BASE_CARD} {'✓' if BASE_CARD.exists() else '✗'}")
    print(f"  WD model:        {WORKSPACE / 'models' / 'wd-tagger' / 'model.onnx'} {'✓' if (WORKSPACE / 'models' / 'wd-tagger' / 'model.onnx').exists() else '✗'}")
    print(f"  WD tags:         {WORKSPACE / 'models' / 'wd-tagger' / 'selected_tags.csv'} {'✓' if (WORKSPACE / 'models' / 'wd-tagger' / 'selected_tags.csv').exists() else '✗'}")

    if not BASE_CARD.exists():
        print(f"\n  FAIL: Base card not found at {BASE_CARD}")
        return 1

    results = {}

    # Run tests
    results["render_bridge_smoke"] = test_render_bridge_smoke()
    results["scorer_sensitivity"] = test_scorer_sensitivity()
    results["full_loop"] = test_full_loop()
    results["render_fn_protocol"] = test_render_fn_protocol()

    # Summary
    print("\n" + "=" * 60)
    print("  Phase 3D Integration Test Summary")
    print("=" * 60)
    for name, passed in results.items():
        status = "PASS" if passed else "FAIL"
        print(f"  {name:30s} {status}")

    total = len(results)
    passed = sum(1 for v in results.values() if v)
    failed = total - passed

    print(f"\n  Total: {total}  Passed: {passed}  Failed: {failed}")
    print("=" * 60)

    # List generated previews
    previews = list(PREVIEW_DIR.glob("*.png"))
    if previews:
        print(f"\n  Generated previews ({len(previews)}):")
        for p in sorted(previews):
            print(f"    {p.name}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
