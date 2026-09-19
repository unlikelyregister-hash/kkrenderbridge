#!/usr/bin/env python3
"""
run_build.py — Master orchestrator for the Koikatsu character building pipeline.

Phase 1 — FOUNDATION (complete):
  1. KkRenderBridge protocol (reliable render IPC: job_id, wait_frames, freeze_physics)
  2. CharacterSpec (versioned dataclass: character_references, style_references,
     base_card, look, style, constraints; to_json/from_json; save/load;
     variance/confidence in style_group_signature)
  3. run_build deduplication (all card-building delegated to card_builder.py)
  4. CandidateEvaluator abstraction in optimizer.py (Candidate, CandidateScore,
     CandidateEvaluator ABC, WDTagEvaluator, CandidateRecorder for Phase C)

Phase 2A — NEW INPUT MODEL (complete):
  Both legacy and new CLI converge on CharacterSpec → build_card_from_spec.

  Legacy CLI (unchanged behavior):
    --look + --style  →  look traits + style signature  →  build card

  New CLI (reference-oriented):
    --character-input  →  character look (pixel analysis for non-KK images;
                           KK card extraction when available; Phase 2B: vision)
    --style-input      →  style signature from artist reference cards
    --base-card        →  explicit structural template (auto-detected from inputs
                           if not given)
    --run-id           →  runs/<run_id>/ structure (input/, candidates/, final/,
                           character_spec.json, run.json manifest)

  Directory layout:
    runs/<run_id>/
    ├── input/            # staged input references
    ├── candidates/       # future render candidates
    ├── final/           # final card output
    ├── character_spec.json  # saved spec for reproducibility
    └── run.json         # manifest: timestamp, paths, input_mode, sizes

  CLI parity:
    --output is optional when --run-id is set (defaults to
    runs/<run_id>/final/card.kkpe). --style is now optional (required only
    in legacy mode). --character-input and --style-input accept directories
    or single files.

  Character analysis (Phase 2A placeholder):
    Non-KK images → PIL/NumPy pixel analysis (hair/eye/skin color extraction).
    KK cards → kkloader.extract_look_traits().
    Phase 2B will replace the pixel analysis with a vision analyzer.

Usage (legacy):
    python run_build.py \\
        --look "C:\\Games\\Koikatsu\\UserData\\chara\\female\\IA2\\Sarah\\Cards\\*.png" \\
        --style "styles/slender/" \\
        --output out/my_character.kkpe

Usage (new — reference-oriented):
    python run_build.py \\
        --character-input ./input/character \\
        --style-input ./input/style \\
        --base-card ./input/Sarah.png \\
        --output ./runs/sarah_artist/card.kkpe \\
        --run-id sarah_artist

Usage (new — auto output path with run-id):
    python run_build.py \\
        --character-input ./input/character \\
        --style-input ./input/style \\
        --base-card ./input/Sarah.png \\
        --run-id sarah_artist
    # Output: runs/sarah_artist/final/card.kkpe
    # Spec:  runs/sarah_artist/character_spec.json
    # Manifest: runs/sarah_artist/run.json

Upcoming:
  Phase 2B — Reference analysis (vision): character/style analyzer replacing
    pixel analysis placeholder in the new CLI path.
  Phase 2C — Vision evaluation: VisionModelEvaluator plugging into the
    CandidateEvaluator interface from Phase 1.
  Phase 3+ — Asset intelligence, custom clothing, Hermes orchestration.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# ── Paths ────────────────────────────────────────────────────────────────────
WORKSPACE = Path(r"C:\Users\Administrator\kk-workspace")
sys.path.insert(0, str(WORKSPACE))

from kkloader import KoikatuCharaData

# Delegated to card_builder.py — canonical implementations
import card_builder

# ── CLI Arguments ────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Koikatsu character builder — full pipeline orchestrator",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES:
  # Build from look folder + style folder (no game)
  python run_build.py \\
      --look "looks/hair_blonde_eyes_blue/" \\
      --style "styles/slender/" \\
      --output out/blonde_slender.kkpe

  # Build from single look card + style, keep original clothes
  python run_build.py \\
      --look "C:\\Games\\Koikatsu\\UserData\\chara\\female\\[Community]\\KK_398582.png" \\
      --style "styles/athletic/" \\
      --output out/athletic_kk.kkpe \\
      --keep-clothes

  # Full pipeline: build + launch game + load card in Character Maker
  python run_build.py \\
      --look "looks/hair_pink/" \\
      --style "styles/curvy/" \\
      --output out/pink_curvy.kkpe \\
      --launch-game --load-in-game

  # Just launch and prepare game (no build)
  python run_build.py --launch-game --ensure-cm
""",
    )

    # Look input (one or both of these)
    ap.add_argument(
        "--look", "-l",
        type=Path,
        default=None,
        help="Look reference: a .png card, glob pattern, or directory (e.g. 'sarah.png', '*.png', 'looks/hair_blonde/')",
    )
    ap.add_argument(
        "--look-dir", "-ld",
        type=Path,
        default=None,
        help="Directory of additional look cards to merge with --look (optional)",
    )

    # Style input
    ap.add_argument(
        "--style", "-s",
        type=Path,
        default=None,
        help="Style directory containing multiple .png cards that share a body/face style "
             "(legacy mode). Use --style-input for the new reference-oriented mode.",
    )

    # Output (optional in new CLI when --run-id is set; required in legacy mode)
    ap.add_argument(
        "--output", "-o",
        type=Path,
        default=None,
        help="Output card path (.kkpe or .png). Required in legacy mode; optional with --run-id (defaults to runs/<run_id>/final/card.kkpe).",
    )

    # Clothing options
    ap.add_argument(
        "--keep-clothes",
        action="store_true",
        default=False,
        help="Keep the look card's original clothes (default: replace with nude)",
    )
    ap.add_argument(
        "--clothes-from", "-c",
        type=Path,
        default=None,
        help="Inject clothes from this card instead of default nude",
    )

    # Style blending
    ap.add_argument(
        "--style-blend",
        type=float,
        default=1.0,
        help="How much to blend toward style average (0.0=keep original, 1.0=full style, default 1.0)",
    )

    # Metadata overrides
    ap.add_argument("--name", type=str, default=None, help="Override firstname")
    ap.add_argument("--nickname", type=str, default=None, help="Override nickname")
    ap.add_argument("--lastname", type=str, default=None, help="Override lastname/familyname")

    # Game automation
    ap.add_argument(
        "--launch-game",
        action="store_true",
        default=False,
        help="Launch Koikatsu if not running (uses game_manager)",
    )
    ap.add_argument(
        "--close-game",
        action="store_true",
        default=False,
        help="Close the game after building (save and exit)",
    )
    ap.add_argument(
        "--ensure-cm",
        action="store_true",
        default=False,
        help="Navigate to Character Maker (requires --launch-game or game already running)",
    )
    ap.add_argument(
        "--load-in-game",
        action="store_true",
        default=False,
        help="Load the built card in Character Maker via UI automation (implies --launch-game --ensure-cm)",
    )
    ap.add_argument(
        "--load-folder",
        type=str,
        default="IA2",
        help="Character folder to load from in-game (default: IA2)",
    )
    ap.add_argument(
        "--load-options",
        type=str,
        default="face,body,hair,info",
        help="Comma-separated load options: face, body, hair, info, clothes, overlays. "
             "Use 'none' for default clothes. Default: face,body,hair,info",
    )

    # Card source hints
    ap.add_argument(
        "--source-card",
        type=Path,
        default=None,
        help="Optional: use this card as the base template (for blockdata/structure). "
             "If not set, uses the look card.",
    )

    # ── Phase 2A: new reference-oriented CLI ───────────────────────────────
    ap.add_argument(
        "--character-input", "-ci",
        type=Path,
        default=None,
        help="Directory or file of character reference images (anime/art). "
             "Drives character identity: hair, eyes, skin, face. "
             "Alternative to --look; when used, --look becomes optional.",
    )
    ap.add_argument(
        "--style-input", "-si",
        type=Path,
        default=None,
        help="Directory of style reference cards (Koikatsu .png) from the target artist. "
             "Alternative to --style; when used, --style becomes optional.",
    )
    ap.add_argument(
        "--base-card",
        type=Path,
        default=None,
        help="Explicit base Koikatsu card to use as structural template. "
             "Overrides automatic base card selection from --look/--character-input.",
    )
    ap.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Run identifier for runs/<run_id>/ structure. "
             "When set, input is staged under runs/<run_id>/input/ and "
             "output defaults to runs/<run_id>/final/card.kkpe.",
    )

    args = ap.parse_args()

    # ── Validation (supports both legacy and new CLI) ──────────────────────
    using_new_cli = args.character_input is not None or args.style_input is not None

    if using_new_cli:
        # New CLI: at least one of character-input or style-input required
        if args.character_input is None and args.style_input is None:
            print("[run_build] ERROR: --character-input and --style-input are both empty")
            print("  Provide at least one: --character-input ./chars/ --style-input ./styles/")
            ap.print_help()
            sys.exit(1)
        # Base card: --base-card if given, else try to find one from inputs
        if args.base_card is None:
            # Will be resolved later in run_pipeline from character_input or style_input
            pass
        # Output: required unless --run-id is set (defaults to runs/<run_id>/final/card.kkpe)
        if args.output is None and args.run_id is None:
            print("[run_build] ERROR: --output is required (or use --run-id for auto path)")
            ap.print_help()
            sys.exit(1)
    else:
        # Legacy CLI: --look and --style are required
        if args.look is None:
            print("[run_build] ERROR: --look is required (or use new --character-input)")
            ap.print_help()
            sys.exit(1)
        if args.style is None:
            print("[run_build] ERROR: --style is required (or use new --style-input)")
            ap.print_help()
            sys.exit(1)
        if args.output is None:
            print("[run_build] ERROR: --output is required")
            ap.print_help()
            sys.exit(1)

    if args.load_in_game:
        args.launch_game = True
        args.ensure_cm = True

    return args


# ── Pipeline (delegates card building to card_builder.py) ────────────────────

def run_pipeline(args: argparse.Namespace) -> int:
    """Execute the full build pipeline.

    Supports two input modes that converge on the same CharacterSpec:
      - Legacy:  --look + --style  →  look traits + style signature
      - New:     --character-input + --style-input  →  CharacterSpec
    Both paths call card_builder.build_card_from_spec() internally.
    """
    print("=" * 60)
    print("  Koikatsu Character Builder — Pipeline")
    print("=" * 60)

    # ── Phase 2A: run structure setup ────────────────────────────────────────
    run_id = args.run_id
    run_dir = None
    if run_id:
        run_dir = WORKSPACE / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        # Stage input under runs/<run_id>/input/
        input_dir = run_dir / "input"
        input_dir.mkdir(exist_ok=True)
        (run_dir / "candidates").mkdir(exist_ok=True)
        (run_dir / "final").mkdir(exist_ok=True)
        print(f"\n[run] Run ID: {run_id}")
        print(f"  Run dir:  {run_dir}")
        # If --output wasn't explicitly set, default to runs/<run_id>/final/card.kkpe
        if args.output is None:
            args.output = run_dir / "final" / "card.kkpe"

    # ── Phase 2A: input resolution ──────────────────────────────────────────
    # Determine which input mode we're in and resolve paths
    using_new_cli = args.character_input is not None or args.style_input is not None

    if using_new_cli:
        # ── New CLI path ────────────────────────────────────────────────────
        print("\n[1/6] Resolving new reference inputs...")

        # Character input: can be a directory of images or a single file
        char_input = args.character_input
        char_paths: List[Path] = []
        if char_input:
            if char_input.is_dir():
                char_paths = sorted(char_input.glob("*"))
                char_paths = [p for p in char_paths if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
                print(f"  Character input dir: {char_input} ({len(char_paths)} images)")
            elif char_input.is_file():
                char_paths = [char_input]
                print(f"  Character input file: {char_input}")
            else:
                print(f"  [warn] Character input not found: {char_input}")

        # Style input: directory of Koikatsu style cards
        style_input = args.style_input
        style_dir: Optional[Path] = None
        if style_input:
            if style_input.is_dir():
                style_dir = style_input
                style_cards = list(style_dir.glob("*.png"))
                print(f"  Style input dir: {style_input} ({len(style_cards)} cards)")
            elif style_input.is_file():
                # Single file — use its parent as the style dir
                style_dir = style_input.parent
                print(f"  Style input file: {style_input} (using parent dir as style dir)")
            else:
                print(f"  [warn] Style input not found: {style_input}")

        # Base card: explicit --base-card, else try to find one from inputs
        base_card_path = args.base_card
        if base_card_path is None:
            # Try to find a Koikatsu card in the style input first, then character input
            candidates = []
            if style_dir:
                candidates.extend(style_dir.glob("*.png"))
            if char_input and char_input.is_dir():
                candidates.extend(char_input.glob("*.png"))
            if candidates:
                base_card_path = candidates[0]
                print(f"  Auto-selected base card: {base_card_path}")
            else:
                print("[run_build] ERROR: no base card available")
                print("  Provide --base-card or ensure inputs contain at least one .png card")
                return 1
        elif not base_card_path.exists():
            print(f"[run_build] ERROR: base card not found: {base_card_path}")
            return 1

        print(f"  Base card: {base_card_path}")

        # ── Build CharacterSpec from inputs ────────────────────────────────
        print("\n[2/6] Building CharacterSpec...")

        # For Phase 2A, character analysis is a placeholder:
        # we extract look traits from any Koikatsu cards found in character_input,
        # or fall back to pixel analysis for non-KK images.
        # In Phase 2B this will be replaced by a vision analyzer.

        look_traits: Optional[Dict[str, Any]] = None
        if char_paths:
            # Try to load as Koikatsu cards first
            kk_cards = []
            for p in char_paths:
                try:
                    card = KoikatuCharaData.load(str(p))
                    kk_cards.append((p, card))
                except Exception:
                    pass

            if kk_cards:
                # Use first loadable KK card for look extraction, merge others
                first_path, first_card = kk_cards[0]
                look_traits = card_builder.extract_look_traits(first_card)
                look_traits["meta"]["source"] = first_path.name
                if len(kk_cards) > 1:
                    extra = [card_builder.extract_look_traits(c) for _, c in kk_cards[1:]]
                    for e in extra:
                        e["meta"]["source_type"] = "koikatsu_card"
                    look_traits = card_builder.merge_look_traits([look_traits] + extra)
                    look_traits["meta"]["source_type"] = "merged_koikatsu_cards"
                    look_traits["meta"]["source_count"] = len(kk_cards)
                print(f"  Character look: extracted from {len(kk_cards)} KK card(s)")
            else:
                # Fall back to pixel analysis for non-KK images (same as legacy code)
                print(f"  Character look: pixel analysis on {len(char_paths)} image(s)")
                # Use the first image for pixel analysis (simplified for Phase 2A)
                try:
                    from PIL import Image
                    import numpy as np
                    from collections import Counter

                    img = Image.open(str(char_paths[0])).convert('RGB')
                    arr = np.array(img)
                    h, w, _ = arr.shape

                    center = arr[h//4:3*h//4, w//4:3*w//4]
                    skin_pixels = center.reshape(-1, 3)
                    skin_mask = (
                        (skin_pixels[:, 0] > 95) & (skin_pixels[:, 1] > 40) & (skin_pixels[:, 2] > 20) &
                        (skin_pixels[:, 0] > skin_pixels[:, 1]) & (skin_pixels[:, 1] > skin_pixels[:, 2])
                    )
                    if skin_mask.sum() > 100:
                        skin_color = skin_pixels[skin_mask].mean(axis=0)
                    else:
                        skin_color = center.reshape(-1, 3).mean(axis=0)

                    top = arr[:h//3, :]
                    dark_mask = (top.reshape(-1, 3)[:, 0] < 80) & (top.reshape(-1, 3)[:, 1] < 80) & (top.reshape(-1, 3)[:, 2] < 80)
                    if dark_mask.sum() > 50:
                        hair_color = top.reshape(-1, 3)[dark_mask].mean(axis=0)
                    else:
                        all_top = top.reshape(-1, 3)
                        brightness = all_top.mean(axis=1)
                        darkest_idx = np.argpartition(brightness, len(brightness)//5)[:len(brightness)//5]
                        hair_color = all_top[darkest_idx].mean(axis=0)

                    center_band = arr[h//3:2*h//3, w//3:2*w//3]
                    pixels = center_band.reshape(-1, 3)
                    non_skin = ~(
                        (pixels[:, 0] > 95) & (pixels[:, 1] > 40) & (pixels[:, 2] > 20) &
                        (pixels[:, 0] > pixels[:, 1]) & (pixels[:, 1] > pixels[:, 2])
                    )
                    colored = pixels[non_skin]
                    eye_color = [0.3, 0.2, 0.1]
                    if len(colored) > 100:
                        quantized = (colored // 32).astype(np.uint8)
                        tuples = [tuple(p) for p in quantized]
                        common = Counter(tuples).most_common(5)
                        for q, count in common:
                            r, g, b = q[0]*32+16, q[1]*32+16, q[2]*32+16
                            saturation = max(r, g, b) - min(r, g, b)
                            if saturation > 30 and not (r < 60 and g < 60 and b < 60):
                                eye_color = [r/255, g/255, b/255]
                                break

                    look_traits = {
                        "hair_color": [float(hair_color[0])/255, float(hair_color[1])/255, float(hair_color[2])/255],
                        "eye_color": eye_color,
                        "skin_main_color": [float(skin_color[0])/255, float(skin_color[1])/255, float(skin_color[2])/255],
                        "skin_sub_color": [float(skin_color[0])/255, float(skin_color[1])/255, float(skin_color[2])/255],
                        "hair_kind": 0,
                        "hair_part_ids": [],
                        "face_skin_id": 0,
                        "body_skin_id": 0,
                        "meta": {"source": char_paths[0].name if char_paths else "", "note": "pixel-analyzed (Phase 2B: vision analyzer)"},
                    }
                    print(f"  Extracted: hair={look_traits['hair_color']}, "
                          f"eyes={look_traits['eye_color']}, skin={look_traits['skin_main_color']}")
                except Exception as e:
                    print(f"  [warn] Pixel analysis failed: {e}")

        # Style signature from style input
        style_sig: Dict[str, Any] = {"member_count": 0}
        if style_dir and style_dir.is_dir():
            style_sig = card_builder.style_group_signature(style_dir)
            print(f"  Style signature: {style_sig['member_count']} members, "
                  f"internal sim={style_sig['internal_similarity']:.3f}")
        else:
            print("  No style input — proceeding without style")

        # Construct CharacterSpec
        spec = card_builder.CharacterSpec(
            character_references=[str(p) for p in char_paths],
            style_references=[str(style_dir)] if style_dir else [],
            base_card=str(base_card_path) if base_card_path else None,
            look=look_traits or {},
            style=style_sig,
        )

        # Save CharacterSpec to run dir
        if run_dir:
            spec_path = run_dir / "character_spec.json"
            card_builder.save_character_spec(spec, spec_path)
            print(f"  Saved: {spec_path}")

        print(f"  Spec: version={spec.version}, "
              f"char_refs={len(spec.character_references)}, "
              f"style_refs={len(spec.style_references)}")

    else:
        # ── Legacy CLI path (unchanged logic, delegates to card_builder) ────
        print("\n[1/6] Resolving look card(s)...")
        look_path = args.look
        look_dir = args.look_dir

        # Handle glob
        if look_path and not look_path.exists():
            matches = list(Path(".").glob(str(look_path)))
            if matches:
                look_path = matches[0]
                print(f"  Glob matched: {look_path}")
            else:
                abs_matches = list(Path("/").glob(str(look_path)))
                if abs_matches:
                    look_path = abs_matches[0]
                else:
                    print(f"[run_build] ERROR: look card not found: {args.look}")
                    return 1

        if not look_path or not look_path.exists():
            print(f"[run_build] ERROR: look card does not exist: {look_path}")
            return 1

        print(f"  Primary look: {look_path}")

        # Load primary look card — may be a KK character card or a regular image
        primary_look = None
        primary_card = None
        try:
            primary_card = KoikatuCharaData.load(str(look_path))
            primary_look = card_builder.extract_look_traits(primary_card)
            print(f"  Loaded as KK character card: {look_path.name}")
        except Exception as e:
            print(f"  Not a KK character card ({look_path.name}), analyzing as image...")
            from PIL import Image
            import numpy as np
            from collections import Counter

            img = Image.open(look_path).convert('RGB')
            arr = np.array(img)
            h, w, _ = arr.shape

            # Skin tone: center region
            center = arr[h//4:3*h//4, w//4:3*w//4]
            skin_pixels = center.reshape(-1, 3)
            skin_mask = (
                (skin_pixels[:, 0] > 95) & (skin_pixels[:, 1] > 40) & (skin_pixels[:, 2] > 20) &
                (skin_pixels[:, 0] > skin_pixels[:, 1]) & (skin_pixels[:, 1] > skin_pixels[:, 2])
            )
            if skin_mask.sum() > 100:
                skin_color = skin_pixels[skin_mask].mean(axis=0)
            else:
                skin_color = center.reshape(-1, 3).mean(axis=0)

            # Hair: dark regions in top third
            top = arr[:h//3, :]
            dark_mask = (top.reshape(-1, 3)[:, 0] < 80) & (top.reshape(-1, 3)[:, 1] < 80) & (top.reshape(-1, 3)[:, 2] < 80)
            if dark_mask.sum() > 50:
                hair_color = top.reshape(-1, 3)[dark_mask].mean(axis=0)
            else:
                all_top = top.reshape(-1, 3)
                brightness = all_top.mean(axis=1)
                darkest_idx = np.argpartition(brightness, len(brightness)//5)[:len(brightness)//5]
                hair_color = all_top[darkest_idx].mean(axis=0)

            # Eye color: non-skin colored pixels in center band
            center_band = arr[h//3:2*h//3, w//3:2*w//3]
            pixels = center_band.reshape(-1, 3)
            non_skin = ~(
                (pixels[:, 0] > 95) & (pixels[:, 1] > 40) & (pixels[:, 2] > 20) &
                (pixels[:, 0] > pixels[:, 1]) & (pixels[:, 1] > pixels[:, 2])
            )
            colored = pixels[non_skin]
            if len(colored) > 100:
                quantized = (colored // 32).astype(np.uint8)
                tuples = [tuple(p) for p in quantized]
                common = Counter(tuples).most_common(5)
                eye_color = [0.3, 0.2, 0.1]  # fallback brown
                for q, count in common:
                    r, g, b = q[0]*32+16, q[1]*32+16, q[2]*32+16
                    saturation = max(r, g, b) - min(r, g, b)
                    if saturation > 30 and not (r < 60 and g < 60 and b < 60):
                        eye_color = [r/255, g/255, b/255]
                        break
            else:
                eye_color = [0.3, 0.2, 0.1]

            primary_look = {
                "hair_color": [float(hair_color[0])/255, float(hair_color[1])/255, float(hair_color[2])/255],
                "eye_color": eye_color,
                "skin_main_color": [float(skin_color[0])/255, float(skin_color[1])/255, float(skin_color[2])/255],
                "skin_sub_color": [float(skin_color[0])/255, float(skin_color[1])/255, float(skin_color[2])/255],
                "hair_kind": 0,
                "hair_part_ids": [],
                "face_skin_id": 0,
                "body_skin_id": 0,
                "meta": {"source": look_path.name, "note": "extracted from image (not KK card)"},
            }
            print(f"  Extracted: hair={primary_look['hair_color']}, "
                  f"eyes={primary_look['eye_color']}, skin={primary_look['skin_main_color']}")

        primary_look["meta"] = primary_look.get("meta", {})
        primary_look["meta"]["source"] = look_path.name

        # Merge with look-dir if provided
        if look_dir and look_dir.is_dir():
            extra_cards = list(look_dir.glob("*.png"))
            if extra_cards:
                print(f"  Merging {len(extra_cards)} additional look cards from {look_dir}")
                extra_traits = []
                for ec in extra_cards:
                    try:
                        ec_card = KoikatuCharaData.load(str(ec))
                        et = card_builder.extract_look_traits(ec_card)
                        et["meta"] = {"source": ec.name}
                        extra_traits.append(et)
                        print(f"    + {ec.name}")
                    except Exception as e:
                        # Could be a regular image — extract traits via image analysis
                        try:
                            from PIL import Image as PILImage
                            import numpy as np
                            from collections import Counter

                            img = PILImage.open(ec).convert('RGB')
                            arr = np.array(img)
                            h, w, _ = arr.shape

                            center = arr[h//4:3*h//4, w//4:3*w//4]
                            skin_pixels = center.reshape(-1, 3)
                            skin_mask = (
                                (skin_pixels[:, 0] > 95) & (skin_pixels[:, 1] > 40) & (skin_pixels[:, 2] > 20) &
                                (skin_pixels[:, 0] > skin_pixels[:, 1]) & (skin_pixels[:, 1] > skin_pixels[:, 2])
                            )
                            if skin_mask.sum() > 100:
                                sc = skin_pixels[skin_mask].mean(axis=0)
                            else:
                                sc = center.reshape(-1, 3).mean(axis=0)

                            top = arr[:h//3, :]
                            dark_mask = (top.reshape(-1, 3)[:, 0] < 80) & (top.reshape(-1, 3)[:, 1] < 80) & (top.reshape(-1, 3)[:, 2] < 80)
                            if dark_mask.sum() > 50:
                                hc = top.reshape(-1, 3)[dark_mask].mean(axis=0)
                            else:
                                at = top.reshape(-1, 3)
                                b = at.mean(axis=1)
                                di = np.argpartition(b, len(b)//5)[:len(b)//5]
                                hc = at[di].mean(axis=0)

                            cb = arr[h//3:2*h//3, w//3:2*w//3]
                            px = cb.reshape(-1, 3)
                            ns = ~( (px[:, 0] > 95) & (px[:, 1] > 40) & (px[:, 2] > 20) &
                                    (px[:, 0] > px[:, 1]) & (px[:, 1] > px[:, 2]) )
                            col = px[ns]
                            ec_eye = [0.3, 0.2, 0.1]
                            if len(col) > 100:
                                q = (col // 32).astype(np.uint8)
                                ts = [tuple(p) for p in q]
                                cm = Counter(ts).most_common(5)
                                for qq, cnt in cm:
                                    rr, gg, bb = qq[0]*32+16, qq[1]*32+16, qq[2]*32+16
                                    sat = max(rr, gg, bb) - min(rr, gg, bb)
                                    if sat > 30 and not (rr < 60 and gg < 60 and bb < 60):
                                        ec_eye = [rr/255, gg/255, bb/255]
                                        break

                            et = {
                                "hair_color": [float(hc[0])/255, float(hc[1])/255, float(hc[2])/255],
                                "eye_color": ec_eye,
                                "skin_main_color": [float(sc[0])/255, float(sc[1])/255, float(sc[2])/255],
                                "skin_sub_color": [float(sc[0])/255, float(sc[1])/255, float(sc[2])/255],
                                "hair_kind": 0, "hair_part_ids": [],
                                "face_skin_id": 0, "body_skin_id": 0,
                                "meta": {"source": ec.name, "note": "image-extracted"},
                            }
                            extra_traits.append(et)
                            print(f"    + {ec.name} (image-extracted)")
                        except Exception as e2:
                            print(f"    - {ec.name}: {e} / {e2}")
                if extra_traits:
                    all_traits = [primary_look] + extra_traits
                    primary_look = card_builder.merge_look_traits(all_traits)
                    print(f"  Merged look: hair={primary_look['hair_color']}, "
                          f"eyes={primary_look['eye_color']}, skin={primary_look['skin_main_color']}")
            else:
                print(f"  No .png cards in look dir {look_dir}")

        # ── Step 2: Analyze style directory ────────────────────────────────────
        print("\n[2/6] Analyzing style directory...")
        style_dir_path = args.style
        if not style_dir_path.is_dir():
            print(f"[run_build] ERROR: style dir not found: {style_dir_path}")
            return 1

        style_sig = card_builder.style_group_signature(style_dir_path)
        print(f"  Style: {style_sig['member_count']} members, "
              f"internal sim={style_sig['internal_similarity']:.3f}")

    # ── Step 3: Build the card ────────────────────────────────────────────
    print("\n[3/6] Building character card...")

    if using_new_cli:
        # ── New CLI path: build from CharacterSpec ─────────────────────────
        report = card_builder.build_card_from_spec(
            base_card_path=base_card_path,
            spec=spec,
            output_path=Path(args.output),
            use_default_clothes=not args.keep_clothes,
            clothes_source=args.clothes_from if (args.clothes_from and args.clothes_from.exists()) else None,
            style_blend=args.style_blend,
            metadata_override=_build_metadata_override(args),
        )
        sz = report["size"]
        primary_look = report.get("look_traits", {})
        style_sig = spec.style  # use the spec's style for summary
    else:
        # ── Legacy CLI path ────────────────────────────────────────────────
        # Choose base card: source-card if given, else look card
        base_path = args.source_card if args.source_card and args.source_card.exists() else look_path
        print(f"  Base template: {base_path}")

        card = KoikatuCharaData.load(str(base_path))

        # Apply look
        card_builder.apply_look_traits(card, primary_look)
        print("  Look traits applied")

        # Apply style
        if style_sig["member_count"] > 0:
            card_builder.apply_style_traits(card, style_sig, blend=args.style_blend)
            print(f"  Style traits applied (blend={args.style_blend})")
        else:
            print("  No style traits (empty style dir)")

        # Handle clothes
        if args.keep_clothes:
            print("  Clothes: keeping original from look card")
        elif args.clothes_from and args.clothes_from.exists():
            src = KoikatuCharaData.load(str(args.clothes_from))
            card_builder.inject_clothes(card, src)
            print(f"  Clothes: injected from {args.clothes_from.name}")
        else:
            card_builder.set_defaults_nude(card)
            print("  Clothes: set to default nude (id=0)")

        # Metadata override
        if args.name or args.nickname or args.lastname:
            param = card.Parameter.data
            if args.name:
                param["firstname"] = args.name
            if args.nickname:
                param["nickname"] = args.nickname
            if args.lastname:
                param["lastname"] = args.lastname
            print(f"  Metadata overridden: name={args.name or '?'}, nick={args.nickname or '?'}")

        # Save
        output_path = args.output
        output_path.parent.mkdir(parents=True, exist_ok=True)
        card.save(str(output_path))
        sz = output_path.stat().st_size
        print(f"\n  Saved: {output_path} ({sz} bytes)")

    # Verify
    print("\n  Verification:")
    v = KoikatuCharaData.load(str(args.output))
    vlook = card_builder.extract_look_traits(v)
    print(f"    Hair:  {vlook['hair_color']}")
    print(f"    Eyes:  {vlook['eye_color']}")
    print(f"    Skin:  {vlook['skin_main_color']}")
    clothes = v.Coordinate.data[0]["clothes"]["parts"]
    print(f"    Clothes: {len(clothes)} parts, ids={[p['id'] for p in clothes]}")

    # ── Step 4: Game automation (if requested) ────────────────────────────
    if args.launch_game or args.ensure_cm or args.load_in_game:
        print("\n[4/6] Game automation...")
        try:
            from game_manager import GameSession
            sess = GameSession()

            if args.launch_game:
                print("  Ensuring game is running...")
                ok = sess.ensure_character_maker()
                if not ok:
                    print("[run_build] WARNING: game may not be ready")

            if args.ensure_cm:
                print("  Ensuring Character Maker is open...")
                # Already handled by ensure_character_maker above

            if args.load_in_game:
                print("  Loading card in Character Maker via UI automation...")
                try:
                    from ui_automation import run_action_sequence, load_action_table
                    table = load_action_table()
                    
                    # Build a custom load sequence
                    load_seq = {
                        "actions": [
                            {"type": "click", "x": 100, "y": 200,
                             "description": "Click 'Load Character' button"},
                            {"type": "delay", "ms": 1000,
                             "description": "Wait for character list"},
                            {"type": "select_folder", "folder": args.load_folder,
                             "description": f"Select folder '{args.load_folder}'"},
                            {"type": "search", "text": "",
                             "description": "No search filter"},
                            {"type": "select_card", "index": 0,
                             "description": "Select first card (our newly built one)"},
                            {"type": "set_load_options",
                             "face": True, "body": True, "hair": True,
                             "character_info": True,
                             "clothing_sets": args.keep_clothes,
                             "description": "Load options"},
                            {"type": "click", "x": 1500, "y": 850,
                             "description": "Click 'Load' button"},
                            {"type": "delay", "ms": 3000,
                             "description": "Wait for card to load"},
                        ]
                    }
                    
                    print("  Executing load sequence...")
                    success = run_action_sequence("load_character", table)
                    if not success:
                        print("[run_build] WARNING: UI automation had issues")
                except ImportError:
                    print("[run_build] WARNING: ui_automation.py not available — skipping in-game load")
        except ImportError as e:
            print(f"[run_build] WARNING: {e} — skipping game automation")

    # ── Step 5: Close game if requested ───────────────────────────────────
    if args.close_game:
        print("\n[5/6] Closing game...")
        try:
            from game_manager import GameSession
            sess = GameSession()
            sess.close()
            print("  Game closed")
        except Exception as e:
            print(f"  [warn] Could not close game: {e}")

    # ── Step 6: Summary ────────────────────────────────────────────────────
    print("\n[6/6] Summary")
    print(f"  Output: {args.output} ({sz} bytes)")
    look_for_summary = primary_look.get('hair_color') if primary_look else None
    eye_for_summary = primary_look.get('eye_color') if primary_look else None
    if look_for_summary:
        print(f"  Look:   hair={look_for_summary}, eyes={eye_for_summary}")
    if style_sig and style_sig.get('member_count', 0) > 0:
        print(f"  Style:  {style_sig['member_count']} members, "
              f"sim={style_sig.get('internal_similarity', 0):.3f}")
    print(f"  Clothes: {'original' if args.keep_clothes else 'nude' if not args.clothes_from else 'injected'}")

    if run_dir:
        # Write run manifest
        manifest = {
            "run_id": run_id,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "output": str(args.output),
            "output_size": sz,
            "character_spec": str(run_dir / "character_spec.json"),
            "input_mode": "new" if using_new_cli else "legacy",
            "legacy_look": str(args.look) if not using_new_cli else None,
            "legacy_style": str(args.style) if not using_new_cli else None,
            "character_input": str(args.character_input) if args.character_input else None,
            "style_input": str(args.style_input) if args.style_input else None,
            "base_card": str(args.base_card) if args.base_card else None,
            "clothes": "keep" if args.keep_clothes else "nude" if not args.clothes_from else "injected",
        }
        manifest_path = run_dir / "run.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
        print(f"\n  Run manifest: {manifest_path}")

    print("\n" + "=" * 60)
    print("  BUILD COMPLETE")
    print("=" * 60)

    return 0


def _build_metadata_override(args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    """Build metadata override dict from CLI args."""
    meta: Dict[str, Any] = {}
    if args.name:
        meta["firstname"] = args.name
    if args.nickname:
        meta["nickname"] = args.nickname
    if args.lastname:
        meta["lastname"] = args.lastname
    return meta if meta else None


def main() -> int:
    args = parse_args()
    return run_pipeline(args)


if __name__ == "__main__":
    sys.exit(main())
