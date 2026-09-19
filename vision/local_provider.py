"""Local vision provider — uses card_builder's existing extraction logic.

Implements VisionProvider using the existing pixel-analysis and KK-card
extraction in card_builder.py.  Character references go through
_extract_look_from_image_files(); style references use style_group_signature()
when they're Koikatsu cards in a directory.

This is the default provider for the new CLI path in run_build.py.
Swap it for a real vision model by passing a different VisionProvider
to ReferenceAnalyzer.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

from card_builder import KoikatuCharaData, _extract_look_from_image_files, style_group_signature

from .analyzer import VisionProvider
from .models import (
    CharacterAnalysis,
    EyeAnalysis,
    FaceAnalysis,
    HairAnalysis,
    SkinAnalysis,
    StyleAnalysis,
    StyleProportions,
    FacialRendering,
    HairRendering,
    MaterialRendering,
)


class LocalCharacterProvider(VisionProvider):
    """Vision provider backed by card_builder's existing image analysis.

    Character refs → _extract_look_from_image_files → structured analysis.
    Style refs → style_group_signature (for KK card dirs) → structured analysis.
    """

    def analyze_character(self, images: List[Path]) -> CharacterAnalysis:
        if not images:
            return CharacterAnalysis()

        look = _extract_look_from_image_files(images)

        hair = HairAnalysis()
        eyes = EyeAnalysis()
        skin = SkinAnalysis()
        face = FaceAnalysis()

        # Hair color
        if look.get("hair_color"):
            hair.color_rgb = list(look["hair_color"])
            hair.confidence = 0.85 if look.get("meta", {}).get("source_type") == "koikatsu_card" else 0.6
            hair.note = look.get("meta", {}).get("note", "")

        # Eye color
        if look.get("eye_color"):
            eyes.color_rgb = list(look["eye_color"])
            eyes.confidence = hair.confidence
            eyes.note = "from KK card or pixel analysis"

        # Skin
        if look.get("skin_main_color"):
            skin.main_color_rgb = list(look["skin_main_color"])
            if look.get("skin_sub_color"):
                skin.sub_color_rgb = list(look["skin_sub_color"])
            skin.confidence = hair.confidence
            skin.note = "from KK card or pixel analysis"

        # Hair parts (only from KK cards)
        if look.get("hair_part_ids"):
            hair.part_ids = list(look["hair_part_ids"])
            hair.confidence = max(hair.confidence, 0.85)

        # These need a real vision model
        hair.length = None
        hair.style = None
        eyes.shape = None
        face.shape = None

        overall = self._avg_conf([hair.color_rgb, eyes.color_rgb, skin.main_color_rgb])
        prov = [str(p) for p in images]

        return CharacterAnalysis(
            hair=hair, eyes=eyes, skin=skin, face=face,
            confidence=overall, provenance=prov,
        )

    def analyze_style(self, images: List[Path]) -> StyleAnalysis:
        if not images:
            return StyleAnalysis()

        prov = [str(p) for p in images]

        # Try KK card loading
        cards = []
        for p in images:
            try:
                card = KoikatuCharaData.load(str(p))
                cards.append((p, card))
            except Exception:
                pass

        if cards:
            first_path = images[0]
            style_dir = first_path.parent if first_path.is_file() else first_path
            if style_dir.is_dir():
                sig = style_group_signature(style_dir)
                if sig.get("member_count", 0) > 0:
                    return self._sig_to_style(sig, prov)

            # Single card fallback
            _, card = cards[0]
            from card_builder import extract_style_traits
            traits = extract_style_traits(card)
            return self._card_to_style(traits, prov)

        return StyleAnalysis(
            confidence=0.0,
            provenance=prov,
            note="No Koikatsu cards found — real vision model needed for style analysis",
        )

    # ── Internal helpers ──────────────────────────────────────────────────

    @staticmethod
    def _avg_conf(values: List) -> float:
        """Compute average confidence from a list of values that may be None.

        Each non-None value contributes 1.0 to the average.  This is used
        to compute an overall confidence from the presence of observed traits.
        """
        vals = [v for v in values if v is not None]
        return len(vals) / len(values) if values else 0.0

    @staticmethod
    def _sig_to_style(sig: dict, provenance: List[str]) -> StyleAnalysis:
        avg = sig.get("average_traits", {})
        consensus = sig.get("consensus_features", {})
        n = sig.get("member_count", 0)

        proportions = StyleProportions(
            body={
                "shapeValueBody": avg.get("shapeValueBody", []),
                "bustWeight": consensus.get("bustWeight"),
                "bustSoftness": consensus.get("bustSoftness"),
            },
            face={
                "shapeValueFace": avg.get("shapeValueFace", []),
                "noseId": consensus.get("noseId"),
                "lipLineId": consensus.get("lipLineId"),
                "eyebrowId": consensus.get("eyebrowId"),
                "headId": consensus.get("headId"),
            },
            confidence=min(1.0, n / 3),
            note=f"Derived from {n} Koikatsu style cards",
        )
        return StyleAnalysis(
            proportions=proportions,
            confidence=proportions.confidence,
            provenance=provenance,
        )

    @staticmethod
    def _card_to_style(traits: dict, provenance: List[str]) -> StyleAnalysis:
        proportions = StyleProportions(
            body={
                "shapeValueBody": traits.get("shapeValueBody", []),
                "bustWeight": traits.get("bustWeight"),
                "bustSoftness": traits.get("bustSoftness"),
            },
            face={
                "shapeValueFace": traits.get("shapeValueFace", []),
                "noseId": traits.get("noseId"),
                "lipLineId": traits.get("lipLineId"),
                "eyebrowId": traits.get("eyebrowId"),
                "headId": traits.get("headId"),
            },
            confidence=0.7,
            note="Derived from a single Koikatsu card (not a style group)",
        )
        return StyleAnalysis(
            proportions=proportions,
            facial_rendering=FacialRendering(
                shading="default", confidence=0.5,
                note="Single-card fallback — no rendering style detected",
            ),
            confidence=0.7,
            provenance=provenance,
        )
