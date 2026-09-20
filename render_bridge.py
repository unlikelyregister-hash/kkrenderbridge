#!/usr/bin/env python3
"""Phase 3D — Koikatsu render bridge.

Abstracts the render step so the optimizer never knows *how* a card becomes
an image.  Today the bridge uses kkloader.face_image (the embedded preview
render in every .kkpe).  Tomorrow it can be swapped for the BepInEx/MCP
live-render path without touching the optimizer.

Architecture (as the user specified):

    reference → CharacterSpec → .kkpe
                                  ↓
                             CandidateGenerator
                                  ↓
                               Optimizer
                                  ↓
                         CandidateEvaluator
                                  ↓
                         RealVisionScorer
                                  ↑
                         rendered image
                                  ↑
                        KoikatsuRenderBridge  ← this module

The optimizer calls render_fn(card_path, output_path) → tags_dict.
The bridge owns: load card → produce image → (optionally) tag image →
return tags.  The optimizer only sees tags; it never reaches into Koikatsu.

Phase 3D scope (per user instruction):
  - ONE parameter group first (hair_color) to prove the full loop.
  - Do NOT optimize all seven groups simultaneously.
  - The bridge must be replaceable — today kkloader, tomorrow MCP.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Render bridge protocol
# ---------------------------------------------------------------------------

# render_fn protocol (matches what SimplePhase3COptimizer expects):
#   (card_path: str, output_path: Path) -> Optional[Dict[str, float]]
# Returns WD-style tags for the rendered image, or None if render failed.
#
# The optimizer passes render_fn into run().  This module provides
# make_kkrender_fn() which builds a render_fn backed by kkloader today.


class KoikatsuRenderBridge:
    """Abstract the Koikatsu render step.

    The optimizer should never import kkloader or touch rendering directly.
    This bridge is the seam where the rendering implementation lives.

    Swap the backing implementation by passing a different ``render``
    callable to the constructor — the rest of the bridge API stays the same.
    """

    def __init__(
        self,
        *,
        render: Callable[[str], Optional[bytes]] = None,
        tagger: Callable[[bytes], Dict[str, float]] = None,
        output_dir: Optional[Path] = None,
    ) -> None:
        """Initialize the bridge.

        Args:
            render: callable(card_path: str) -> image_bytes or None.
                Loads a .kkpe and produces a render.  When None, renders
                are not available and the bridge reports that.
            tagger: optional callable(image_bytes: bytes) -> tags_dict.
                When provided, images are tagged after rendering so the
                optimizer can score via WDTagEvaluator or VisionModelEvaluator.
            output_dir: optional directory to write rendered PNGs for inspection.
        """
        self._render = render
        self._tagger = tagger
        self.output_dir = output_dir

    @property
    def available(self) -> bool:
        """Whether this bridge can currently produce renders."""
        return self._render is not None

    def render(
        self,
        card_path: str,
        *,
        output_path: Optional[Path] = None,
        write_preview: bool = False,
    ) -> Tuple[Optional[bytes], Optional[Path]]:
        """Render a card and return image bytes (+ optional saved path).

        Args:
            card_path: path to the .kkpe card.
            output_path: if provided and write_preview=True, write the PNG here.
            write_preview: when True, save the render to output_path.

        Returns:
            (image_bytes, saved_path) — image_bytes is None if render failed.
        """
        if not self._render:
            logger.warning("KoikatsuRenderBridge: no render backend available")
            return (None, None)

        img_bytes = self._render(card_path)
        if img_bytes is None:
            logger.warning("KoikatsuRenderBridge: render returned None for %s", card_path)
            return (None, None)

        saved: Optional[Path] = None
        if write_preview and output_path:
            output_path = Path(output_path)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(img_bytes)
            saved = output_path

        return (img_bytes, saved)

    def render_and_tag(
        self,
        card_path: str,
        *,
        output_path: Optional[Path] = None,
        write_preview: bool = False,
    ) -> Optional[Dict[str, float]]:
        """Render a card, optionally tag it, return tags (or None on failure).

        This is the method the optimizer's render_fn wrapper calls.  It
        produces an image from the card, tags it if a tagger is configured,
        and returns WD-style tags.

        When no tagger is configured, returns an empty dict (caller decides
        how to score an untagged render).
        """
        img_bytes, saved = self.render(
            card_path,
            output_path=output_path,
            write_preview=write_preview,
        )
        if img_bytes is None:
            return None

        if self._tagger:
            try:
                tags = self._tagger(img_bytes)
                if tags:
                    return tags
            except Exception as e:
                logger.warning("KoikatsuRenderBridge: tagging failed: %s", e)

        # No tagger, or tagger returned empty — return minimal tags
        return {}


# ---------------------------------------------------------------------------
# kkloader-backed render implementation (available now)
# ---------------------------------------------------------------------------

def _kkloader_render(card_path: str) -> Optional[bytes]:
    """Render a .kkpe via kkloader.face_image (embedded preview).

    This is the render backend available right now.  It produces the
    character's face image embedded in the card file — not a full
    in-game screenshot, but a real rendered image the CLIP scorer can
    evaluate.

    Returns PNG bytes on success, None on failure.
    """
    try:
        from kkloader import KoikatuCharaData
        from PIL import Image
        import io

        card = KoikatuCharaData.load(card_path)
        face = card.face_image
        if not face:
            logger.warning("_kkloader_render: no face_image in %s", card_path)
            return None

        # face_image is RGBA bytes — convert to PNG
        img = Image.open(io.BytesIO(face)).convert("RGBA")
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception as e:
        logger.error("_kkloader_render failed for %s: %s", card_path, e)
        return None


# ---------------------------------------------------------------------------
# WD-tagger backing (available now)
# ---------------------------------------------------------------------------

def _make_wd_tagger(
    model_path: Path,
    tags_path: Path,
    *,
    top_k: int = 5,
) -> Callable[[bytes], Dict[str, float]]:
    """Build a tagger callable backed by the WD-Tagger ONNX model.

    Returns a callable(image_bytes: bytes) -> tags_dict.
    Writes image to a temp file because WDTagger.tag_image expects a path.
    """
    from wd_tagger import WDTagger
    from PIL import Image
    import io
    import tempfile

    tagger = WDTagger(
        model_path=model_path,
        tags_csv_path=tags_path,
    )

    def tag_image_bytes(image_bytes: bytes) -> Dict[str, float]:
        # WDTagger.tag_image expects a file path, not bytes
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp.write(image_bytes)
            tmp_path = tmp.name
        try:
            result = tagger.tag_image(tmp_path)
            return result if result else {}
        finally:
            import os
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return tag_image_bytes


# ---------------------------------------------------------------------------
# Convenience: build a render_fn for the optimizer
# ---------------------------------------------------------------------------

def make_kkrender_fn(
    *,
    output_dir: Optional[Path] = None,
    tagger: Optional[Callable[[bytes], Dict[str, float]]] = None,
    write_preview: bool = True,
) -> Callable[[str, Path], Optional[Dict[str, float]]]:
    """Build a render_fn compatible with SimplePhase3COptimizer.run().

    The returned callable has the signature:
        (card_path: str, output_path: Path) -> Optional[Dict[str, float]]

    It renders the card via kkloader, optionally tags it, and writes a
    preview PNG to output_dir if configured.

    Args:
        output_dir: directory to write preview PNGs (named after the card).
        tagger: optional image→tags callable.
        write_preview: whether to save PNG previews.

    Returns:
        A render_fn ready to pass to optimizer.run(render_fn=...).
    """
    bridge = KoikatsuRenderBridge(
        render=_kkloader_render,
        tagger=tagger,
        output_dir=output_dir,
    )

    def render_fn(card_path: str, output_path: Path) -> Optional[Dict[str, float]]:
        # Derive a readable preview name from the card path
        card_stem = Path(card_path).stem
        preview_name = f"{card_stem}.png"
        preview_path = None
        if write_preview and output_dir:
            preview_path = output_dir / preview_name

        return bridge.render_and_tag(
            card_path,
            output_path=preview_path,
            write_preview=bool(preview_path),
        )

    return render_fn


def make_tagged_render_bridge(
    output_dir: Path,
    *,
    wd_model_path: Optional[Path] = None,
    wd_tags_path: Optional[Path] = None,
    wd_top_k: int = 5,
) -> KoikatsuRenderBridge:
    """Build a KoikatsuRenderBridge with optional WD tagging.

    Args:
        output_dir: directory for preview PNGs.
        wd_model_path: path to WD-Tagger ONNX model (optional).
        wd_tags_path: path to WD-Tagger selected_tags.csv (optional).
        wd_top_k: number of tags to extract (default 5).

    Returns:
        A KoikatsuRenderBridge that renders via kkloader and optionally tags.
    """
    tagger = None
    if wd_model_path and wd_model_path.exists() and wd_tags_path and wd_tags_path.exists():
        tagger = _make_wd_tagger(wd_model_path, wd_tags_path, top_k=wd_top_k)
        logger.info(
            "KoikatsuRenderBridge: WD tagger enabled (%s, top_k=%d)",
            wd_model_path, wd_top_k,
        )
    else:
        logger.info("KoikatsuRenderBridge: no WD tagger — renders untagged")

    return KoikatsuRenderBridge(
        render=_kkloader_render,
        tagger=tagger,
        output_dir=output_dir,
    )


# ---------------------------------------------------------------------------
# MCP / BepInEx live-render path (stub for future)
# ---------------------------------------------------------------------------

class McpRenderBridge(KoikatsuRenderBridge):
    """Render bridge backed by the Koikatsu MCP / BepInEx plugin.

    This is the FUTURE path when the game is running and the
    KkRenderBridge plugin is deployed.  It submits render jobs to
    render_requests/ and polls for completed renders.

    NOT YET IMPLEMENTED — scaffold only, preserves the seam.
    """

    def __init__(
        self,
        *,
        request_dir: Path = Path("render_requests"),
        render_dir: Path = Path("renders"),
        poll_interval_s: float = 1.0,
        timeout_s: float = 120.0,
    ) -> None:
        """Initialize the MCP bridge (scaffold).

        Args:
            request_dir: directory the BepInEx plugin watches for job JSON.
            render_dir: directory the plugin writes completed renders to.
            poll_interval_s: seconds between polls for a completed render.
            timeout_s: max seconds to wait for a render to complete.
        """
        super().__init__(render=None, output_dir=render_dir)
        self.request_dir = Path(request_dir)
        self.render_dir = Path(render_dir)
        self.poll_interval_s = poll_interval_s
        self.timeout_s = timeout_s
        self._queued_jobs: Dict[str, Path] = {}

    def render(self, card_path: str, *, output_path: Optional[Path] = None) -> Optional[bytes]:
        """Submit a render job via the MCP protocol and wait for the result.

        NOT YET IMPLEMENTED.  When implemented this will:
          1. Write a render_requests/<jobid>.json with character_path + output_path
          2. Poll renders/<jobid>.png until it appears or timeout
          3. Return the PNG bytes
        """
        raise NotImplementedError(
            "McpRenderBridge.render() is not yet implemented. "
            "Deploy KkRenderBridge.dll to BepInEx/plugins/ and start Koikatsu "
            "to enable live rendering."
        )


# ---------------------------------------------------------------------------
# CLI smoke test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    ap = argparse.ArgumentParser(description="Phase 3D Koikatsu render bridge smoke test")
    ap.add_argument("card", nargs="?", help="Path to a .kkpe card to render")
    ap.add_argument("--output-dir", "-o", type=Path, help="Directory to write preview PNGs")
    ap.add_argument("--wd-model", type=Path, help="WD-Tagger ONNX model path")
    ap.add_argument("--wd-tags", type=Path, help="WD-Tagger selected_tags.csv path")
    args = ap.parse_args()

    if args.card:
        bridge = make_tagged_render_bridge(
            output_dir=args.output_dir or Path("phase3d_previews"),
            wd_model_path=args.wd_model,
            wd_tags_path=args.wd_tags,
        )
        if not bridge.available:
            print("ERROR: render bridge not available")
            sys.exit(1)

        tags = bridge.render_and_tag(
            args.card,
            output_path=args.output_dir / Path(args.card).name.replace(".kkpe", ".png")
            if args.output_dir else None,
            write_preview=bool(args.output_dir),
        )
        print(f"Rendered: {args.card}")
        print(f"Tags: {tags}")
        sys.exit(0)
    else:
        # Just test availability
        bridge = KoikatsuRenderBridge(render=_kkloader_render)
        print(f"Render bridge available: {bridge.available}")
        print(f"kkloader face_image render: {_kkloader_render}")
        sys.exit(0)
