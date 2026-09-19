"""Vision reference analysis package.

Provides a replaceable provider abstraction for analyzing character and style
reference images, and converting the results into a card_builder.CharacterSpec.

Architecture:
  - models.py     — pure dataclasses (no imports from this package)
  - provider.py   — VisionProvider ABC + CreateCharacterSpecRequest
  - local_provider.py — default provider using card_builder pixel analysis
  - mock_provider.py  — lightweight provider for unit tests
  - analyzer.py   — ReferenceAnalyzer orchestrator (lazy-imports card_builder)
"""

from .models import (
    AnalysisResult,
    CharacterAnalysis,
    EyeAnalysis,
    FaceAnalysis,
    HairAnalysis,
    MaterialRendering,
    SkinAnalysis,
    StyleAnalysis,
    StyleProportions,
    FacialRendering,
    HairRendering,
)
from .analyzer import ReferenceAnalyzer, VisionProvider
from .local_provider import LocalCharacterProvider
from .scorer import (
    VisionScoreInput,
    VisionScoreOutput,
    VisionScorer,
    MockVisionScorer,
    RealVisionScorer,
    make_real_scorer,
)
from .evaluator import VisionModelEvaluator

__all__ = [
    "ReferenceAnalyzer",
    "VisionProvider",
    "LocalCharacterProvider",
    "AnalysisResult",
    "CharacterAnalysis",
    "StyleAnalysis",
    "HairAnalysis",
    "EyeAnalysis",
    "SkinAnalysis",
    "FaceAnalysis",
    "StyleProportions",
    "FacialRendering",
    "HairRendering",
    "MaterialRendering",
    "VisionScoreInput",
    "VisionScoreOutput",
    "VisionScorer",
    "MockVisionScorer",
    "VisionModelEvaluator",
]
