#!/usr/bin/env python3
"""Phase 3A — Optimization parameter framework for Koikatsu character iteration.

Provides:
  - Parameter groups with explicit bounds, steps, and categories
  - Candidate generation from controlled perturbations
  - Perturbation testing framework for benchmarking evaluators
  - Integration with existing CandidateEvaluator / CandidateRecorder

Phase 3A does NOT use the MockVisionScorer as a real vision model.
It establishes the optimization infrastructure only.
"""

from .parameter_groups import (
    ALL_PARAMETER_GROUPS,
    CardDataView,
    DISCRETE_FACE_GROUP,
    FACE_SHAPE_GROUP,
    GROUP_BY_NAME,
    GROUP_PATCH_FACTORIES,
    HAIR_COLOR_GROUP,
    ParameterGroup,
    ParamDescriptor,
    SKIN_TONE_GROUP,
    BODY_SHAPE_GROUP,
    EYE_OPENNESS_GROUP,
    EYE_COLOR_GROUP,
    deserialize_groups,
    get_group,
    get_patch_restore,
    list_groups_by_category,
    list_group_names,
    serialize_groups,
)
from .candidate_generator import (
    CandidateGenerator,
    GeneratedCandidate,
)
from .perturbation_test import (
    GROUP_PRIMARY_DIMENSION,
    PerturbationResult,
    PerturbationTest,
)

__all__ = [
    # parameter_groups
    "ALL_PARAMETER_GROUPS",
    "CardDataView",
    "DISCRETE_FACE_GROUP",
    "FACE_SHAPE_GROUP",
    "GROUP_BY_NAME",
    "GROUP_PATCH_FACTORIES",
    "HAIR_COLOR_GROUP",
    "ParameterGroup",
    "ParamDescriptor",
    "SKIN_TONE_GROUP",
    "BODY_SHAPE_GROUP",
    "EYE_OPENNESS_GROUP",
    "EYE_COLOR_GROUP",
    "deserialize_groups",
    "get_group",
    "get_patch_restore",
    "list_groups_by_category",
    "list_group_names",
    "serialize_groups",
    # candidate_generator
    "CandidateGenerator",
    "GeneratedCandidate",
    # perturbation_test
    "GROUP_PRIMARY_DIMENSION",
    "PerturbationResult",
    "PerturbationTest",
]
