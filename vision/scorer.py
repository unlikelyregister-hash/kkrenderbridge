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
import time
import numpy as np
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

    is_real / is_mock are instance-level flags set from the constructor
    arguments so that callers (benchmark, evaluator) can inspect them
    without going through model_info().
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

    # Class-level flags for benchmark/test compatibility
    is_real = False
    is_mock = True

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


# ── Real vision scorer (ONNX Runtime CPU) ────────────────────────────────────


class RealVisionScorer(VisionScorer):
    """Vision scorer backed by an ONNX Runtime model.

    Intended backend: a CLIP-style or BLIP-style model exported to ONNX that
    can produce an image-text similarity score (or a direct similarity score
    between two image regions) from pixel inputs.

    This is a structured skeleton that is ready to run once a suitable ONNX
    model is placed at ``model_path``.  It does NOT claim to be a real
    vision evaluation until a model is wired in and benchmarked.

    Character and style scoring remain separate: character similarity is
    computed against the character reference images (or their analysis), and
    style similarity is computed against the style reference images (or their
    analysis).  They do not leak into each other.

    When no model is available the scorer raises ``RuntimeError`` rather than
    silently falling back to the mock scorer.

    Design:
      - model_path: path to an ONNX model that accepts image tensors and
        returns a similarity/score vector.
      - character references and style references are passed separately so
        the scorer can use different comparison logic per dimension.
      - If the model supports image→embedding, character_similarity can
        compare the render embedding against character reference embeddings
        and style_similarity against style reference embeddings.
      - confidence is derived from the spread/strength of the similarity
        scores where the model provides them.
      - latency is recorded per call when practical.
      - The scorer is deterministic given a fixed model and fixed inputs
        (no sampling temperature in this skeleton; the model itself may be
        stochastic — that is captured in the model config record).
    """

    def __init__(
        self,
        *,
        model_path: Optional[Path] = None,
        character_weight: float = 0.7,
        style_weight: float = 0.3,
        # Model/method metadata for benchmarking and provenance
        model_family: str = "unknown_onnx",
        model_variant: str = "unspecified",
        provider: str = "CPUExecutionProvider",
        session_options: Optional[Dict[str, Any]] = None,
        # Inference-time knobs (recorded, may be honored by subclass/backend)
        temperature: float = 1.0,
        top_p: float = 1.0,
        seed: Optional[int] = None,
        # Character vs style target sources ("images" or "analysis")
        character_target_mode: str = "images",
        style_target_mode: str = "images",
    ) -> None:
        """Initialize the real vision scorer.

        Args:
            model_path: path to an ONNX vision model.  When None the scorer
                will raise RuntimeError on score() — this is intentional so
                we never silently fall back to a mock.
            character_weight / style_weight: weights for combining the two
                dimensions into overall (normalized internally).
            model_family: human label for the model family (e.g. "clip",
                "blip", "siglip", "custom").  Recorded in output metadata.
            model_variant: specific model variant string (e.g. "ViT-B/32").
            provider: ONNX Runtime execution provider string.
            session_options: optional dict of session option name→value.
            temperature: inference temperature (recorded; honored if backend
                supports sampling).
            top_p: inference top-p (recorded; honored if backend supports it).
            seed: optional RNG seed for deterministic behavior where possible.
            character_target_mode: "images" or "analysis" — whether character
                similarity is computed from raw reference images or from the
                already-extracted character analysis dict.
            style_target_mode: "images" or "analysis" — same for style.
        """
        self.model_path = Path(model_path) if model_path else None
        self.character_weight = character_weight
        self.style_weight = style_weight
        self.model_family = model_family
        self.model_variant = model_variant
        self.provider = provider
        self.session_options = session_options or {}
        self.temperature = temperature
        self.top_p = top_p
        self.seed = seed
        self.character_target_mode = character_target_mode
        self.style_target_mode = style_target_mode

        # Class-level flags for benchmark/test compatibility
        self.is_real = True
        self.is_mock = False

        # Backend state (populated lazily on first score call)
        self._session: Any = None
        self._input_details: Any = None
        self._output_details: Any = None

    # ── Backend lazy init ───────────────────────────────────────────────────

    def _ensure_backend(self) -> None:
        """Initialize the ONNX Runtime session if a model path is configured.

        Raises RuntimeError when no model_path is configured.  This is the
        gate that prevents silent fallback to mock behavior.
        """
        if self._session is not None:
            return
        if self.model_path is None or not self.model_path.exists():
            raise RuntimeError(
                f"RealVisionScorer: no ONNX model available at {self.model_path}. "
                "A real vision model is required for RealVisionScorer.score() — "
                "this is not a mock and does not fall back to MockVisionScorer. "
                "Place a suitable ONNX model at the configured model_path, or use "
                "MockVisionScorer for deterministic placeholder scoring."
            )
        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError(
                "RealVisionScorer: onnxruntime is not installed. "
                "pip install onnxruntime (or onnxruntime-gpu if CUDA is available)."
            ) from exc

        opts = ort.SessionOptions()
        for key, value in self.session_options.items():
            setattr(opts, key, value)

        try:
            self._session = ort.InferenceSession(
                str(self.model_path),
                sess_options=opts,
                providers=[self.provider],
            )
        except Exception as exc:
            raise RuntimeError(
                f"RealVisionScorer: failed to load ONNX model {self.model_path}: {exc}"
            ) from exc

        self._input_details = self._session.get_inputs()
        self._output_details = self._session.get_outputs()

    # ── Image → tensor helper (backend-agnostic surface) ───────────────────

    @staticmethod
    def _load_image_as_array(path: Path, size: Optional[tuple[int, int]] = None) -> np.ndarray:
        """Load an image from *path* and return a numpy array ready for the model.

        This is a minimal surface that a real backend can override.  The
        default implementation loads via PIL and optionally resizes.

        Args:
            path: image file path.
            size: optional (width, height) resize target.

        Returns:
            numpy array of shape suited to the model (default: HxWx3 uint8).
        """
        from PIL import Image

        img = Image.open(path).convert("RGB")
        if size is not None:
            img = img.resize(size, Image.LANCZOS)
        return np.array(img)

    # ── CLIP encoding ──────────────────────────────────────────────────────

    def _encode_image(self, array: np.ndarray) -> np.ndarray:
        """Encode an image array to a CLIP visual embedding.

        Expects *array* as a numpy array of shape (H, W, 3) in uint8 [0,255]
        or float32.  Returns a normalized 512-dim embedding as float32.

        The CLIP visual encoder used here (ViT-B/32, laion400m_e31) expects
        float32 input of shape (1, 3, 224, 224) in [0,1] range.
        """
        if self._session is None:
            raise RuntimeError("Backend not initialized — call _ensure_backend() first")

        # Normalize to float32 [0, 1]
        if array.dtype == np.uint8:
            arr = array.astype(np.float32) / 255.0
        else:
            arr = array.astype(np.float32)
            if arr.max() > 1.0:
                arr = arr / 255.0

        # Ensure 3 channels
        if arr.ndim == 2:
            arr = arr[:, :, np.newaxis]
            arr = np.repeat(arr, 3, axis=2)
        elif arr.shape[2] != 3:
            raise ValueError(f"Expected 3-channel image, got shape {arr.shape}")

        # Resize to 224x224 using CLIP's expected preprocessing
        from PIL import Image
        pil = Image.fromarray((arr * 255).clip(0, 255).astype(np.uint8))
        pil = pil.resize((224, 224), Image.LANCZOS)
        arr = np.array(pil, dtype=np.float32) / 255.0

        # HWC → CHW → add batch dim
        arr = arr.transpose(2, 0, 1)  # (3, 224, 224)
        arr = arr[np.newaxis, ...]      # (1, 3, 224, 224)

        # CLIP ViT-B/32 preprocessing: normalize with ImageNet stats
        mean = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32).reshape(1, 3, 1, 1)
        std = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32).reshape(1, 3, 1, 1)
        arr = (arr - mean) / std

        input_name = self._input_details[0].name
        result = self._session.run(None, {input_name: arr})

        # Get the embedding (first output)
        emb = result[0]  # (1, 512)

        # L2 normalize
        norm = np.linalg.norm(emb, axis=1, keepdims=True)
        emb = emb / (norm + 1e-8)

        return emb[0]  # (512,)

    # ── Scoring ─────────────────────────────────────────────────────────────

    def score(self, input: VisionScoreInput) -> VisionScoreOutput:
        """Score *input.render_path* against the targets in *input*.

        This is the method the VisionModelEvaluator calls.  It:
          1. Ensures the backend is initialized.
          2. Loads and encodes the render image.
          3. Computes character_similarity from character targets.
          4. Computes style_similarity from style targets.
          5. Combines into overall with the configured weights.
          6. Returns a VisionScoreOutput with provenance and latency.

        When the model is not available this raises RuntimeError (never
        silently falls back to mock behavior).
        """
        t0 = time.perf_counter()

        self._ensure_backend()

        # --- Load and encode the render ---
        render_array = self._load_image_as_array(input.render_path)
        try:
            render_emb = self._encode_image(render_array)
        except Exception as exc:
            raise RuntimeError(
                f"RealVisionScorer: failed to encode render image {input.render_path}: {exc}"
            ) from exc

        render_info = {
            "path": str(input.render_path),
            "shape": list(render_array.shape),
            "mode": "rgb_uint8",
            "embedding_shape": list(render_emb.shape),
        }

        # --- Character similarity ---
        char_sim = self._score_character(input, render_emb)

        # --- Style similarity ---
        style_sim = self._score_style(input, render_emb)

        # --- Combine ---
        total_w = self.character_weight + self.style_weight
        cw = self.character_weight / total_w
        sw = self.style_weight / total_w

        if char_sim > 0 and style_sim > 0:
            overall = cw * char_sim + sw * style_sim
        elif char_sim > 0:
            overall = char_sim
        elif style_sim > 0:
            overall = style_sim
        else:
            overall = 0.0

        latency_s = time.perf_counter() - t0

        # Confidence heuristic: when we have both dimensions with reasonable
        # magnitude, confidence is higher.
        if char_sim > 0 and style_sim > 0:
            confidence = min(char_sim, style_sim)
        elif char_sim > 0 or style_sim > 0:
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
            "scorer": "real_clip_onnx",
            "model_path": str(self.model_path) if self.model_path else None,
            "model_family": self.model_family,
            "model_variant": self.model_variant,
            "provider": self.provider,
            "character_target_mode": self.character_target_mode,
            "style_target_mode": self.style_target_mode,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "seed": self.seed,
            "render_info": render_info,
            "latency_s": round(latency_s, 4),
            "note": "Real vision scorer — scores derived from CLIP ViT-B/32 cosine similarity",
        }

        return VisionScoreOutput(
            overall=round(overall, 4),
            character_similarity=dimensions.get("character_similarity"),
            style_similarity=dimensions.get("style_similarity"),
            confidence=round(confidence, 4),
            details=details,
            is_mock=False,
            is_real=True,
        )

    # ── Cosine similarity helper ────────────────────────────────────────────

    @staticmethod
    def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
        """Compute cosine similarity between two normalized or unnormalized vectors."""
        a_norm = a / (np.linalg.norm(a) + 1e-8)
        b_norm = b / (np.linalg.norm(b) + 1e-8)
        return float(np.dot(a_norm, b_norm))

    # ── Per-dimension scoring hooks (CLIP-based implementation) ────────────

    def _score_character(
        self, input: VisionScoreInput, render_emb: np.ndarray
    ) -> float:
        """Compute character similarity via CLIP cosine similarity.

        Compares the render embedding against character reference embeddings.
        The character references may be:
          - Paths in character_analysis["provenance"] (when mode="images")
          - A precomputed embedding stored on self._character_ref_emb
        """
        if not input.has_character_target:
            return 0.0

        mode = getattr(self, "character_target_mode", "images")

        if mode == "images":
            # Character refs come as image paths in the analysis provenance
            char_paths = input.character_analysis.get("provenance", [])
            if not char_paths:
                # Fallback: try character_spec path if available
                char_paths = []
            if not char_paths:
                return 0.0

            # Encode all character reference images
            ref_embs: list[np.ndarray] = []
            for p in char_paths:
                try:
                    path = Path(p)
                    if not path.exists():
                        continue
                    arr = self._load_image_as_array(path)
                    emb = self._encode_image(arr)
                    ref_embs.append(emb)
                except Exception:
                    continue

            if not ref_embs:
                return 0.0

            # Average the reference embeddings
            ref_avg = np.mean(np.stack(ref_embs), axis=0)
            ref_avg = ref_avg / (np.linalg.norm(ref_avg) + 1e-8)

            # Cosine similarity
            return self._cosine_similarity(render_emb, ref_avg)

        elif mode == "analysis":
            # Use a precomputed embedding stored on the scorer
            ref_emb = getattr(self, "_character_ref_emb", None)
            if ref_emb is None:
                return 0.0
            return self._cosine_similarity(render_emb, ref_emb)

        return 0.0

    def _score_style(
        self, input: VisionScoreInput, render_emb: np.ndarray
    ) -> float:
        """Compute style similarity via CLIP cosine similarity.

        Compares the render embedding against style reference embeddings.
        Style refs come from style_analysis["provenance"] (image paths).
        """
        if not input.has_style_target:
            return 0.0

        style_paths = input.style_analysis.get("provenance", [])
        if not style_paths:
            return 0.0

        # Encode all style reference images
        ref_embs: list[np.ndarray] = []
        for p in style_paths:
            try:
                path = Path(p)
                if not path.exists():
                    continue
                arr = self._load_image_as_array(path)
                emb = self._encode_image(arr)
                ref_embs.append(emb)
            except Exception:
                continue

        if not ref_embs:
            return 0.0

        # Average the style reference embeddings
        ref_avg = np.mean(np.stack(ref_embs), axis=0)
        ref_avg = ref_avg / (np.linalg.norm(ref_avg) + 1e-8)

        # Cosine similarity
        return self._cosine_similarity(render_emb, ref_avg)

    # ── Reference embedding caching ─────────────────────────────────────────

    def set_character_reference(self, image_path: Path | str) -> None:
        """Pre-compute and cache a character reference embedding.

        When character_target_mode="analysis" this embedding is used directly
        for character similarity instead of encoding reference images each time.
        """
        path = Path(image_path)
        if not path.exists():
            raise FileNotFoundError(f"Character reference not found: {path}")
        self.character_target_mode = "analysis"
        arr = self._load_image_as_array(path)
        self._character_ref_emb = self._encode_image(arr)

    def set_style_reference(self, image_path: Path | str) -> None:
        """Pre-compute and cache a style reference embedding."""
        path = Path(image_path)
        if not path.exists():
            raise FileNotFoundError(f"Style reference not found: {path}")
        self.style_target_mode = "analysis"
        arr = self._load_image_as_array(path)
        self._style_ref_emb = self._encode_image(arr)

    # ── Metadata for benchmarking ───────────────────────────────────────────

    def model_info(self) -> Dict[str, Any]:
        """Return a dict describing the configured model backend.

        Used by the benchmark harness to record what was actually run.
        Includes input/output shapes and preprocessing info when the backend
        session is available.
        """
        try:
            import onnxruntime as ort
            available_providers = ort.get_available_providers()
        except Exception:
            available_providers = []

        info: Dict[str, Any] = {
            "scorer_class": self.__class__.__name__,
            "model_path": str(self.model_path) if self.model_path else None,
            "model_exists": bool(self.model_path and self.model_path.exists()),
            "model_family": self.model_family,
            "model_variant": self.model_variant,
            "provider": self.provider,
            "providers_available": available_providers,
            "character_weight": self.character_weight,
            "style_weight": self.style_weight,
            "character_target_mode": getattr(self, "character_target_mode", "images"),
            "style_target_mode": getattr(self, "style_target_mode", "images"),
            "temperature": self.temperature,
            "top_p": self.top_p,
            "seed": self.seed,
            "onnxruntime_version": getattr(__import__("onnxruntime"), "__version__", "unknown"),
            "is_real": True,
            "is_mock": False,
        }

        # Add session-derived metadata when backend is initialized.
        # Eagerly load session if model exists but session hasn't been created yet,
        # so model_info() reports input/output shapes even without a prior score() call.
        if self.model_path and self.model_path.exists() and getattr(self, "_session", None) is None:
            try:
                self._ensure_backend()
            except RuntimeError:
                pass  # Model exists on disk but couldn't be loaded — report what we have

        if getattr(self, "_session", None) is not None:
            try:
                inputs = self._input_details
                outputs = self._output_details
                if inputs:
                    info["input_name"] = inputs[0].name
                    info["input_shape"] = list(inputs[0].shape)
                    info["input_type"] = str(inputs[0].type)
                if outputs:
                    info["output_name"] = outputs[0].name
                    info["output_shape"] = list(outputs[0].shape)
                    info["output_type"] = str(outputs[0].type)
            except Exception:
                pass

        # Preprocessing pipeline description (CLIP ViT-B/32 standard)
        if self.model_family == "clip":
            info["preprocessing"] = "clip_vit_b32_standard"
        else:
            info["preprocessing"] = getattr(self, "_preprocessing_desc", "unknown")

        return info


# Cosine similarity helper (used by RealVisionScorer._score_* methods)
def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Compute cosine similarity between two normalized or unnormalized vectors."""
    a_norm = a / (np.linalg.norm(a) + 1e-8)
    b_norm = b / (np.linalg.norm(b) + 1e-8)
    return float(np.dot(a_norm, b_norm))


def aggregate_embeddings(embeddings: list[np.ndarray]) -> float:
    """Aggregate multiple reference embeddings via max-pool in embedding space,
    then return cosine similarity against the first embedding."""
    if not embeddings:
        return 0.0
    if len(embeddings) == 1:
        return 1.0
    # Max-pool across references
    stacked = np.stack(embeddings, axis=0)
    pooled = np.max(stacked, axis=0)
    pooled = pooled / (np.linalg.norm(pooled) + 1e-8)
    # Compare against the first embedding (the render)
    return cosine_similarity(embeddings[0], pooled)


# ── Factory helper ────────────────────────────────────────────────────────────


def make_real_scorer(
    model_path: Optional[Path] = None,
    *,
    character_weight: float = 0.7,
    style_weight: float = 0.3,
    **kwargs: Any,
) -> RealVisionScorer:
    """Convenience constructor for RealVisionScorer.

    Positional model_path is accepted for backward compatibility with code
    that expects a path-first constructor.
    """
    return RealVisionScorer(
        model_path=model_path,
        character_weight=character_weight,
        style_weight=style_weight,
        **kwargs,
    )