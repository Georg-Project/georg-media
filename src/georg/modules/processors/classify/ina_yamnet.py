# SPDX-License-Identifier: AGPL-3.0-only
"""inaSpeechSegmenter classifier with YAMNet-rescued music.

Runs inaSpeechSegmenter as usual, then rechecks each `noise` segment with YAMNet:
if at least `music_fraction` of the YAMNet frames inside it are labeled music, the
segment becomes `music`. ina calls organ postludes `noise` while YAMNet calls them
music, which is exactly the rescue wanted for service ends; ina's other labels
(including its `noise` for pre-service congregation talk, which YAMNet hears as
speech) are left untouched, and noise is never created.

A quiet prelude is the exception to whole-segment relabeling: ina often calls its
soft opening `noise`, joined to the pre-service chatter before it, so the segment as
a whole stays noise. Where a `noise` segment runs straight into music, the music
start moves back over the unbroken YAMNet music at the end of that noise segment.
"""

import gc
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from georg.core.errors import ConfigError
from georg.core.types import AudioSegment, SegmentLabel
from georg.media import probe
from georg.modules.processors.classify import yamnet
from georg.modules.processors.classify.ina import (
    InaOptions,
    InaSpeechSegmenterClassifier,
    Segmenter,
    _load_segmenter,
)
from georg.modules.processors.classify.segments import normalize_segments
from georg.modules.processors.classify.yamnet import YamnetModel, YamnetOptions

log = logging.getLogger(__name__)

TYPE_NAME = "ina_yamnet"
_REVISION = 2


class InaYamnetOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    music_fraction: float = Field(default=0.5, ge=0.0, le=1.0)
    """Relabel an ina `noise` segment `music` when this fraction of the YAMNet
    frames inside it are music."""
    lead_in_gap_frames: int = Field(default=2, ge=0)
    """Non-music YAMNet frames tolerated inside a music lead-in before it ends."""
    lead_in_min_frames: int = Field(default=4, ge=1)
    """Music frames a lead-in needs; fewer is a patch straddling the boundary, not a prelude."""
    lead_in_quiet_frames: int = Field(default=8, ge=0)
    """YAMNet noise/silence frames just before a lead-in that join it (soft first notes)."""
    ina: InaOptions = Field(default_factory=InaOptions)
    """Options passed through to the inaSpeechSegmenter classifier."""
    yamnet: YamnetOptions = Field(default_factory=YamnetOptions)
    """Options passed through to the YAMNet frame scorer."""


class InaYamnetClassifier:
    """`AudioClassifier` (type "ina_yamnet"): ina plus YAMNet noise-to-music rescue."""

    type_name = TYPE_NAME

    def __init__(
        self,
        options: dict[str, Any] | None = None,
        *,
        segmenter_factory: Callable[[InaOptions], Segmenter] = _load_segmenter,
        model_factory: Callable[[YamnetOptions], YamnetModel] = yamnet.load_model,
    ) -> None:
        try:
            self.options = InaYamnetOptions.model_validate(options or {})
        except ValidationError as exc:
            raise ConfigError(f"{TYPE_NAME}: {exc}") from exc
        self._factory = model_factory
        self._model: YamnetModel | None = None
        self._ina = InaSpeechSegmenterClassifier(
            self.options.ina.model_dump(), segmenter_factory=segmenter_factory
        )
        o = self.options
        y = o.yamnet
        self.version = (
            f"{TYPE_NAME}-r{_REVISION}-f{o.music_fraction}"
            f"-lg{o.lead_in_gap_frames}-lm{o.lead_in_min_frames}-lq{o.lead_in_quiet_frames}-{self._ina.version}"
            f"-yu{y.url_key()}-c{y.chunk_s}-o{y.overlap_s}"
            f"-n{y.noise_score}-m{y.majority_frames}"
        )

    def classify(self, audio: Path) -> list[AudioSegment]:
        duration_ms = probe(audio).duration_ms
        segments = self._ina.classify(audio)
        if not any(s.label == "noise" for s in segments):
            return segments
        if self._model is None:
            self._model = self._factory(self.options.yamnet)
        frames = yamnet.frame_labels(audio, duration_ms, self._model, self.options.yamnet)
        raw: list[tuple[SegmentLabel, int, int]] = []
        for s in segments:
            if s.label != "noise":
                raw.append((s.label, s.range.start_ms, s.range.end_ms))
                continue
            lo = s.range.start_ms // yamnet.HOP_MS
            hi = -(-s.range.end_ms // yamnet.HOP_MS)
            inside = frames[lo:hi]
            music = sum(1 for f in inside if f == "music")
            fraction = music / len(inside) if inside else 0.0
            label: SegmentLabel = (
                "music" if inside and fraction >= self.options.music_fraction else s.label
            )
            if label == "music":
                log.info(
                    "ina noise %d-%d relabeled music (%.0f%% of %d YAMNet frames)",
                    s.range.start_ms,
                    s.range.end_ms,
                    100 * music / len(inside),
                    len(inside),
                )
            raw.append((label, s.range.start_ms, s.range.end_ms))
        o = self.options
        raw = extend_music_lead_ins(
            raw, frames, o.lead_in_gap_frames, o.lead_in_quiet_frames, o.lead_in_min_frames
        )
        return normalize_segments(raw, duration_ms)

    def release(self) -> None:
        """Free both the ina segmenter and the YAMNet model."""
        self._ina.release()
        if self._model is None:
            return
        self._model = None
        yamnet.release_model()
        gc.collect()


def _lead_in_start(
    frames: list[SegmentLabel], start_ms: int, end_ms: int, gap: int, quiet: int, min_frames: int
) -> int:
    lo = start_ms // yamnet.HOP_MS
    first: int | None = None
    found = misses = 0
    for k in range(min((end_ms - 1) // yamnet.HOP_MS, len(frames) - 1), lo - 1, -1):
        if frames[k] == "music":
            first, misses = k, 0
            found += 1
            continue
        misses += 1
        if misses > gap:
            break
    if first is None or found < min_frames:
        return end_ms
    joined = 0
    while joined < quiet and first - 1 >= lo and frames[first - 1] in ("noise", "silence"):
        first -= 1
        joined += 1
    return max(first * yamnet.HOP_MS, start_ms)


def extend_music_lead_ins(
    raw: list[tuple[SegmentLabel, int, int]],
    frames: list[SegmentLabel],
    gap: int,
    quiet: int,
    min_frames: int = 1,
) -> list[tuple[SegmentLabel, int, int]]:
    """Move each music start back over YAMNet music at the end of the noise before it."""
    out: list[tuple[SegmentLabel, int, int]] = []
    for i, (label, start, end) in enumerate(raw):
        following = raw[i + 1] if i + 1 < len(raw) else None
        if label == "noise" and following and following[0] == "music" and following[1] == end:
            cut = _lead_in_start(frames, start, end, gap, quiet, min_frames)
            if cut < end:
                if cut > start:
                    out.append(("noise", start, cut))
                log.info("music lead-in moved music start from %d to %d", end, cut)
                out.append(("music", cut, end))
                continue
        out.append((label, start, end))
    return out
