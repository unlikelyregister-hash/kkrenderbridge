"""Vision scorer interface — replaceable scoring backend for rendered candidates.

This is the evaluation-side counterpart to VisionProvider (analysis-side).
VisionProvider analyzes reference images → CharacterSpec. VisionScorer scores
a rendered candidate image against a CharacterSpec → structured scores.

The separation matters: the same vision model can be used on both sides but
the contracts are different.  Analysis is reference→spec; scoring is
render+spec→score.

Architecture:
  VisionModelEvaluator (CandidateEvaluator)
    ↓
  VisionScorer (ABC)
    ├── MockVisionScorer   — deterministic, no real model
    └── future providers   — local multimodal, remote API, etc.

Do NOT hard-code a particular model or inference runtime here.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


# ── Score input bundle ────────────────────────────────────────────────────────


class VisionScoreInput:
    """Everything the scorer needs to evaluate one rendered candidate.

    Bundles the render image path, the target spec (character + style), and
    optional per-call overrides.  The scorer must NOT reach into global state
    or manipulate card_builder internals.
    """

    def __init__(
        self,
        *,
        render_path: Path,
        character_spec: Optional[Dict[str, Any]] = None,
        character_analysis: Optional[Dict[str, Any]] = None,
        style_analysis: Optional[Dict[str, Any]] = None,
        target_character_name: Optional[str] = None,
        **extra: Any,
    ) -> None:
        self.render_path = Path(render_path)
        self.character_spec = character_spec or {}
        self.character_analysis = character_analysis or {}
        self.style_analysis = style_analysis or {}
        self.target_character_name = target_character_name
        self.extra = extra

    @property
    def has_character_target(self) -> bool:
        return bool(self.character_spec or self.character_analysis)

    @property
    def has_style_target(self) -> bool:
        return bool(self.style_analysis)


# ── Score output ──────────────────────────────────────────────────────────────


class VisionScoreOutput:
    """Structured score output from a vision scorer.

    Exposes separate character and style similarity so the optimizer can
    weight them differently in the future.  overall is the combined score
    the evaluator will return as CandidateScore.score.
    """

    def __init__(
        self,
        *,
        overall: float,
        character_similarity: Optional[float] = None,
        style_similarity: Optional[float] = None,
        confidence: float = 1.0,
        details: Optional[Dict[str, Any]] = None,
        is_mock: bool = False,
        is_real: bool = False,
    ) -> None:
        self.overall = float(overall)
        self.character_similarity = character_similarity
        self.style_similarity = style_similarity
        self.confidence = float(confidence)
        self.details = details or {}
        self.is_mock = is_mock
        self.is_real = is_real

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "overall": round(self.overall, 4),
            "confidence": round(self.confidence, 4),
            "is_mock": self.is_mock,
            "is_real": self.is_real,
        }
        if self.character_similarity is not None:
            d["character_similarity"] = round(self.character_similarity, 4)
        if self.style_similarity is not None:
            d["style_similarity"] = round(self.style_similarity, 4)
        if self.details:
            d["details"] = self.details
        return d


# ── VisionScorer ABC ──────────────────────────────────────────────────────────


class VisionScorer(ABC):
    """Abstract interface for scoring a rendered candidate against a spec.

    Implementations fill in score().  The VisionModelEvaluator calls this
    and converts the VisionScoreOutput into a CandidateScore.

    Swap the scorer without touching the optimizer loop.
    """

    @abstractmethod
    def score(self, input: VisionScoreInput) -> VisionScoreOutput:
        """Score *input.render_path* against the targets in *input*.

        Args:
            input: bundled render path, character/style targets, and overrides.

        Returns:
            A VisionScoreOutput with overall + optional per-dimension scores.
        """


# ── Mock scorer ───────────────────────────────────────────────────────────────


class MockVisionScorer(VisionScorer):
    """Deterministic mock scorer for tests and when no real vision backend exists.

    Produces plausible structured scores from the character/style analysis
    embedded in the VisionScoreInput.  The scores are derived from the
    confidence and richness of the analysis targets, not from actual image
    content — this is a PLACEHOLDER, not a vision model.

    Behavior:
      - character_similarity: proportional to character analysis confidence,
        damped by a fixed mock factor.  Returns 0.0 when no character target.
      - style_similarity: proportional to style analysis confidence, same damping.
      - overall: weighted combination (default 0.7 character + 0.3 style).
      - confidence: min of the two analysis confidences, clamped to [0.5, 1.0]
        when both targets present, lower when only one.
      - details: records which dimensions were computed and the mock factor.

    This is intentionally NOT a real vision evaluation.  It exists so the
    architecture is complete and testable before a real model is wired in.
    """

    def __init__(
        self,
        *,
        character_weight: float = 0.7,
        style_weight: float = 0.3,
        mock_factor: float = 0.5,
        name: str = "mock",
    ) -> None:
        """Configure the mock scorer.

        character_weight / style_weight: how to combine the two dimensions
            into overall (must sum to 1.0 for a clean weighted average, but
            any positive weights work — they're normalized internally).
        mock_factor: base similarity when a target is present (0.0-1.0).
            Higher = the mock "believes" the render matches.  This is a
            tunable placeholder, not a model prediction.
        name: label for the scorer (used in method strings).
        """
        self.character_weight = character_weight
        self.style_weight = style_weight
        self.mock_factor = mock_factor
        self.name = name

    def score(self, input: VisionScoreInput) -> VisionScoreOutput:
        char_conf = self._extract_confidence(input.character_analysis)
        style_conf = self._extract_confidence(input.style_analysis)

        char_sim = self.mock_factor * char_conf if char_conf > 0 else 0.0
        style_sim = self.mock_factor * style_conf if style_conf > 0 else 0.0

        # Normalize weights
        total_w = self.character_weight + self.style_weight
        cw = self.character_weight / total_w
        sw = self.style_weight / total_w

        # Overall only from dimensions that are present
        if char_sim > 0 and style_sim > 0:
            overall = cw * char_sim + sw * style_sim
        elif char_sim > 0:
            overall = char_sim
        elif style_sim > 0:
            overall = style_sim
        else:
            overall = 0.0

        # Confidence: high when both targets present, lower when only one
        if char_conf > 0 and style_conf > 0:
            confidence = min(char_conf, style_conf)
        elif char_conf > 0 or style_conf > 0:
            confidence = 0.5
        else:
            confidence = 0.0

        confidence = max(0.0, min(1.0, confidence))

        dimensions: Dict[str, float] = {}
        if char_sim > 0:
            dimensions["character_similarity"] = round(char_sim, 4)
        if style_sim > 0:
            dimensions["style_similarity"] = round(style_sim, 4)

        details = {
            "scorer": self.name,
            "mock_factor": self.mock_factor,
            "character_weight": cw,
            "style_weight": sw,
            "char_confidence_source": char_conf,
            "style_confidence_source": style_conf,
            "note": "Mock vision scoring — not a real vision model evaluation",
        }

        return VisionScoreOutput(
            overall=round(overall, 4),
            character_similarity=dimensions.get("character_similarity"),
            style_similarity=dimensions.get("style_similarity"),
            confidence=round(confidence, 4),
            details=details,
            is_mock=True,
            is_real=False,
        )

    @staticmethod
    def _extract_confidence(analysis: Dict[str, Any]) -> float:
        """Pull a confidence value from an analysis dict (character or style)."""
        if not analysis:
            return 0.0
        # Direct confidence field
        if "confidence" in analysis:
            try:
                return float(analysis["confidence"])
            except (TypeError, ValueError):
                pass
        # Nested in character analysis: look at hair/eyes/skin sub-confidence
        for key in ("hair", "eyes", "skin", "face", "proportions", "facial_rendering"):
            sub = analysis.get(key)
            if isinstance(sub, dict) and "confidence" in sub:
                try:
                    return float(sub["confidence"])
                except (TypeError, ValueError):
                    pass
        return 0.0