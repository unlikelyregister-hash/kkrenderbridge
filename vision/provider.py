"""Vision provider interface and reference analyzer.

Defines:
  - VisionProvider (ABC): the contract for any vision backend.
  - CreateCharacterSpecRequest: input bundle for building a CharacterSpec.
  - ReferenceAnalyzer: orchestrator that converts provider output → CharacterSpec.

Import order (no circular deps):
  models.py (pure dataclasses, no imports from this package)
  provider.py (ABC + request model, imports only models)
  local_provider.py / mock_provider.py (implementations, import card_builder lazily)
  analyzer.py (orchestrator, imports provider + models, lazy-imports card_builder)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import AnalysisResult, CharacterAnalysis, StyleAnalysis


# ── Provider interface ───────────────────────────────────────────────────────


class VisionProvider(ABC):
    """Abstract interface for a vision model that analyzes reference images.

    Implementations fill in ``analyze_character()`` and ``analyze_style()``.
    The ``ReferenceAnalyzer`` calls these and converts the structured results
    into a ``card_builder.CharacterSpec``.
    """

    @abstractmethod
    def analyze_character(self, images: List[Path]) -> CharacterAnalysis:
        """Analyze one or more character reference images.

        Args:
            images: Paths to character reference images (anime/art/
                    screenshots).  May be empty; return a minimal empty
                    analysis in that case.

        Returns:
            A CharacterAnalysis describing identity traits (hair, eyes,
            skin, face) with confidence and provenance.
        """
        ...

    @abstractmethod
    def analyze_style(self, images: List[Path]) -> StyleAnalysis:
        """Analyze one or more style reference images/cards.

        Args:
            images: Paths to style reference images or Koikatsu cards that
                    define the target artist/style aesthetic.

        Returns:
            A StyleAnalysis describing aesthetic traits (proportions,
            facial rendering, hair rendering, material) with confidence
            and provenance.
        """
        ...


# ── Request model ────────────────────────────────────────────────────────────


class CreateCharacterSpecRequest:
    """Input to ``ReferenceAnalyzer.build_character_spec_from_request()``.

    Bundles all information needed to produce a ``CharacterSpec`` from
    reference images, with optional user overrides for specific fields.
    """

    def __init__(
        self,
        *,
        character_refs: List[str],
        style_refs: List[str],
        base_card: str,
        style_overrides: Optional[Dict[str, Any]] = None,
        look_overrides: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.character_refs = character_refs
        self.style_refs = style_refs
        self.base_card = base_card
        self.style_overrides = style_overrides
        self.look_overrides = look_overrides
