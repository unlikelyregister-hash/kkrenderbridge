"""VisionModelEvaluator — CandidateEvaluator that scores renders visually.

Phase 2C evaluator implementing the CandidateEvaluator contract so it can be
dropped into the existing optimizer loop (Phase B / Phase C) without changing
the optimization algorithm.

Architecture:
  VisionModelEvaluator (CandidateEvaluator)
    |  owns
  VisionScorer (ABC)
    +-- MockVisionScorer          — deterministic, no real model
    +-- future providers          — local multimodal, remote API, etc.

The evaluator receives all information it needs explicitly:
  - the rendered candidate (Candidate.render_path)
  - character references / character analysis (for identity comparison)
  - style references / style analysis (for aesthetic comparison)
  - optionally a CharacterSpec

It does NOT reach into global state or manipulate card_builder internals.
The scorer owns the actual vision-model interaction.

Character evaluation compares the rendered candidate primarily against
character references / character analysis:
  - hair color, style, length
  - eye color, shape
  - face shape, features
  - skin tone
  - proportions
  - visible identity-defining features

Style evaluation compares against style references / style analysis:
  - proportions (shapeValueFace, shapeValueBody)
  - facial rendering (shading, eye/nose/mouth style)
  - hair rendering (highlights, shadows, style)
  - material rendering (skin, cloth)
  - overall stylization

Do NOT allow the evaluator to confuse the identity of a character appearing
in a style reference with the requested target character.  Character and style
scores are computed from separate information sources.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

from optimizer import Candidate, CandidateEvaluator, CandidateScore

from .scorer import (
    VisionScoreInput,
    VisionScoreOutput,
    VisionScorer,
    MockVisionScorer,
)

logger = logging.getLogger(__name__)


class VisionModelEvaluator(CandidateEvaluator):
    """Evaluate candidates by visual similarity against character/style targets.

    Implements CandidateEvaluator.  Owns a VisionScorer (default: MockVisionScorer)
    that performs the actual image scoring.  Swap the scorer to use a real vision
    model without changing this class or the optimizer loop.

    The evaluate() method:
      1. Builds a VisionScoreInput from the candidate + reference info.
      2. Calls the scorer.
      3. Converts VisionScoreOutput into a CandidateScore with structured
         dimensions (character_similarity, style_similarity, confidence, details).

    Character and style scores are computed from separate sources.  A character
    appearing in a style reference does NOT leak into the character similarity
    score — only the explicitly provided character target is used for identity.
    """

    def __init__(
        self,
        *,
        scorer: Optional[VisionScorer] = None,
        character_weight: float = 0.7,
        style_weight: float = 0.3,
        mock_factor: float = 0.5,
        scorer_name: str = "vision_mock",
    ) -> None:
        """Initialize the evaluator.

        scorer: VisionScorer implementation.  Defaults to MockVisionScorer
            so the evaluator works without a real vision model.
        character_weight / style_weight: passed to the scorer for combining
            the two dimensions into overall (default 0.7 / 0.3).
        mock_factor: passed to the mock scorer (ignored by real scorers).
        scorer_name: label used in CandidateScore.method (e.g. "vision_mock",
            "vision_clipsep", "vision_remote").
        """
        self.scorer = scorer or MockVisionScorer(
            character_weight=character_weight,
            style_weight=style_weight,
            mock_factor=mock_factor,
            name=scorer_name,
        )
        self.scorer_name = scorer_name
        self.character_weight = character_weight
        self.style_weight = style_weight

    def evaluate(
        self,
        candidate: Candidate,
        reference_tags: Dict[str, float],
        **kwargs: Any,
    ) -> CandidateScore:
        """Score *candidate* by visual similarity against the targets.

        Args:
            candidate: the Candidate to score (must have render_path).
            reference_tags: WD tags from the reference image (unused by this
                evaluator directly — kept for CandidateEvaluator interface
                compatibility; the real evaluation uses character/style targets
                passed via kwargs).
            **kwargs: method-specific options:
                - character_analysis: dict from a CharacterAnalysis.to_dict()
                - style_analysis: dict from a StyleAnalysis.to_dict()
                - character_spec: card_builder CharacterSpec dict (optional)
                - target_character_name: optional name for the target character
                - character_ref_path: path to character reference image (optional;
                  when provided, the scorer uses it for comparison if it supports
                  image-based character scoring)
                - style_ref_path: path to style reference image (optional)
                - similarity, trust: ignored (accepted for forward compat)

        Returns:
            A CandidateScore with overall + dimension scores.  The method
            field is set to self.scorer_name.  When the scorer is a mock,
            is_mock=True is embedded in details.
        """
        # Extract optional targets from kwargs
        char_analysis = kwargs.get("character_analysis")
        style_analysis = kwargs.get("style_analysis")
        char_spec = kwargs.get("character_spec")
        target_name = kwargs.get("target_character_name")
        char_ref_path = kwargs.get("character_ref_path")
        style_ref_path = kwargs.get("style_ref_path")

        render_path = candidate.render_path

        # No render path at all — return zero score with details
        if not render_path:
            return CandidateScore(
                score=0.0,
                method=self.scorer_name,
                render_tags=candidate.wd_tags,
                n_tags=len(candidate.wd_tags) if candidate.wd_tags else 0,
                candidate=candidate,
                dimensions={"character_similarity": 0.0, "style_similarity": 0.0},
                confidence=0.0,
                details={
                    "render_missing": True,
                    "render_path": render_path,
                    "scorer": self.scorer_name,
                    "note": "VisionModelEvaluator: no render path",
                },
            )

        # Best-effort file existence check — log but don't block.  Mock
        # scorers and API-based scorers don't need a real file on disk.
        if not Path(render_path).exists():
            logger.debug(
                "VisionModelEvaluator: render path not found on disk (%s) "
                "— scorer may still return a score (mock, API, etc.)",
                render_path,
            )

        # If the scorer has cached reference embeddings (via set_character_reference
        # / set_style_reference), tell the scorer to use them by passing a non-empty
        # analysis dict so has_character_target / has_style_target return True.
        if not char_analysis and char_ref_path:
            char_analysis = {"provenance": [str(char_ref_path)]}
        if not style_analysis and style_ref_path:
            style_analysis = {"provenance": [str(style_ref_path)]}

        # Build the score input
        score_input = VisionScoreInput(
            render_path=Path(render_path),
            character_analysis=char_analysis or {},
            style_analysis=style_analysis or {},
            character_spec=char_spec or {},
            target_character_name=target_name,
        )

        # Score via the scorer
        output: VisionScoreOutput = self.scorer.score(score_input)

        # Convert to CandidateScore
        dimensions: Dict[str, float] = {}
        if output.character_similarity is not None:
            dimensions["character_similarity"] = output.character_similarity
        if output.style_similarity is not None:
            dimensions["style_similarity"] = output.style_similarity

        details = dict(output.details)
        details["render_path"] = render_path
        details["card_path"] = candidate.card_path
        details["card_name"] = candidate.card_name
        details["preset"] = candidate.preset
        if candidate.wd_tags:
            details["wd_tags_count"] = len(candidate.wd_tags)

        n_tags = len(candidate.wd_tags) if candidate.wd_tags else 0

        return CandidateScore(
            score=output.overall,
            method=self.scorer_name,
            render_tags=candidate.wd_tags,
            n_tags=n_tags,
            candidate=candidate,
            dimensions=dimensions,
            confidence=output.confidence,
            details=details,
        )

    # ── Convenience constructors for tests ──────────────────────────────────

    @classmethod
    def with_mock(
        cls,
        *,
        character_weight: float = 0.7,
        style_weight: float = 0.3,
        mock_factor: float = 0.5,
    ) -> "VisionModelEvaluator":
        """Create an evaluator with a fresh MockVisionScorer."""
        return cls(
            scorer=MockVisionScorer(
                character_weight=character_weight,
                style_weight=style_weight,
                mock_factor=mock_factor,
                name="vision_mock",
            ),
            scorer_name="vision_mock",
            character_weight=character_weight,
            style_weight=style_weight,
        )

    @classmethod
    def with_real_scorer_fallback(
        cls,
        scorer: VisionScorer,
        *,
        character_weight: float = 0.7,
        style_weight: float = 0.3,
    ) -> "VisionModelEvaluator":
        """Create an evaluator with a specific (possibly real) scorer."""
        name = getattr(scorer, "__class__", type(scorer)).__name__.lower()
        return cls(
            scorer=scorer,
            scorer_name=f"vision_{name}",
            character_weight=character_weight,
            style_weight=style_weight,
        )
