"""
Experimental SpO2 estimator for streaming MAX30102 RED/IR PPG.

Upstream signal path:
    raw RED/IR
      -> StreamingPPGProcessingPipeline
         (Butterworth LPF 8 Hz + DC baseline LPF 0.3 Hz)
      -> StreamingSpO2Estimator
      -> R (ratio of ratios)
      -> provisional Maxim polynomial
      -> SpO2 (%)

Published calculation used as the provisional curve:
    R = (AC_RED / DC_RED) / (AC_IR / DC_IR)
    SpO2 = -45.06 * R**2 + 30.354 * R + 94.845

The polynomial and an R acceptance range of 0 < R < 1.2 are reported by:
Chen et al., "A comparative study of accuracy in major adaptive filters
for motion artifact removal in sleep apnea tests", Medical and Biological
Engineering and Computing, 62, 829-842 (2024),
doi: 10.1007/s11517-023-02979-9.

That study reports a MAX30102 with nominal 660 nm RED and 880 nm IR LEDs,
but acquired at 25 samples/s. The present project uses the same sensor
family/nominal wavelengths but a different sampling configuration (100 Hz),
signal processing chain, breakout/mechanical arrangement, and potentially
different LED settings. Therefore this is a provisional research curve,
NOT a calibration validated for this particular device or a medical reading.

AC amplitude and DC are obtained using the project's existing
calculate_window_ac_dc() helper. That helper currently defines AC as the
median per-cycle peak-to-trough amplitude and DC as the median baseline
over accepted cycles. This is the project's present operational definition;
it is not claimed to reproduce every detail of Chen et al.'s peak/valley
averaging procedure.

Keep one StreamingSpO2Estimator instance alive during acquisition.
The estimator uses a rolling window, resets on finger-off/gaps, and does
not clip invalid values into a plausible-looking percentage.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import math
from numbers import Real
from typing import Deque, Optional

logger = logging.getLogger(__name__)

import numpy as np

from processing.ac_dc_extraction import calculate_window_ac_dc


UINT32_MASK = 0xFFFFFFFF
UINT32_HALF = 0x80000000

# Provisional coefficients reported for the Maxim customized polynomial
# in Chen et al. (2024), Equation (3).
MAXIM_POLYNOMIAL_C1 = -45.06
MAXIM_POLYNOMIAL_C2 = 30.354
MAXIM_POLYNOMIAL_C3 = 94.845

# Validated M2_MonoQuad calibration curve (100%-data fit on V0 + S0:
# 186 paired recordings / 93 subjects across Cirebon + Garut, SQI Good + Marginal,
# strictly monotonically decreasing across R in [0.1, 1.2]).
MONOQUAD_C2 = -15.8143
MONOQUAD_C1 = 3.1629
MONOQUAD_C0 = 99.2254

MONOQUAD_R_MIN_INCLUSIVE = 0.1
MONOQUAD_R_MAX_INCLUSIVE = 1.2

DEFAULT_SPO2_CURVE_MODE = "monoquad"
SUPPORTED_SPO2_CURVE_MODES = ("monoquad", "maxim")

# R validity gate reported in the same study. This is a signal/algorithm
# screening range, not a universal physiological calibration range.
DEFAULT_R_MIN_EXCLUSIVE = 0.0
DEFAULT_R_MAX_EXCLUSIVE = 1.2


@dataclass(frozen=True)
class SpO2Estimate:
    timestamp_ms: int
    window_start_ms: int
    window_end_ms: int
    spo2_percent: float
    ratio_of_ratios: float
    red_ac_counts: float
    red_dc_counts: float
    ir_ac_counts: float
    ir_dc_counts: float
    red_ac_dc_ratio: float
    ir_ac_dc_ratio: float
    beats_used: int
    valid: bool
    reason: str = ""


def maxim_polynomial_spo2(ratio_of_ratios: float) -> float:
    """
    Convert R to a provisional SpO2 estimate using the published polynomial.

    Raises ValueError for non-finite or out-of-range R. No clipping is done.
    """
    r = float(ratio_of_ratios)
    if not np.isfinite(r):
        raise ValueError("Ratio of ratios is not finite.")
    if not (DEFAULT_R_MIN_EXCLUSIVE < r < DEFAULT_R_MAX_EXCLUSIVE):
        raise ValueError(
            f"R={r:.4f} is outside the study's accepted range "
            f"(0, {DEFAULT_R_MAX_EXCLUSIVE})."
        )

    spo2 = (
        MAXIM_POLYNOMIAL_C1 * r * r
        + MAXIM_POLYNOMIAL_C2 * r
        + MAXIM_POLYNOMIAL_C3
    )
    if not np.isfinite(spo2) or not (0.0 < spo2 <= 100.0):
        raise ValueError(
            f"Polynomial returned a non-physical output ({spo2!r}%)."
        )
    return float(spo2)


def monoquad_polynomial_spo2(ratio_of_ratios: float) -> float:
    """
    Convert R to SpO2 (%) using the validated M2_MonoQuad (V0+S0) polynomial
    over monotonic domain 0.1 <= R <= 1.2, clipped to [0.0, 100.0].
    """
    if isinstance(ratio_of_ratios, (bool, np.bool_)) or not isinstance(ratio_of_ratios, Real):
        raise ValueError(f"Ratio of ratios must be a finite real number, not {type(ratio_of_ratios).__name__}.")
    r = float(ratio_of_ratios)
    if not math.isfinite(r):
        raise ValueError("Ratio of ratios is not finite.")
    if not (MONOQUAD_R_MIN_INCLUSIVE <= r <= MONOQUAD_R_MAX_INCLUSIVE):
        raise ValueError(
            f"R={r:.4f} is outside the accepted MonoQuad range "
            f"[{MONOQUAD_R_MIN_INCLUSIVE}, {MONOQUAD_R_MAX_INCLUSIVE}]."
        )

    spo2 = MONOQUAD_C2 * r * r + MONOQUAD_C1 * r + MONOQUAD_C0
    if not math.isfinite(spo2):
        raise ValueError(
            f"MonoQuad polynomial returned a non-finite output ({spo2!r}%)."
        )
    return float(max(0.0, min(100.0, spo2)))


def estimate_spo2_monoquad(
    ratio_of_ratios: object,
    sqi_class: Optional[str] = None,
) -> Optional[float]:
    """
    Safe functional SpO2 estimator using M2_MonoQuad (V0+S0).

    Returns None when sqi_class is "Poor", or when R is non-numeric, non-finite,
    or outside [0.1, 1.2]. Otherwise returns SpO2 (%) clipped to [0.0, 100.0].
    """
    if sqi_class is not None and str(sqi_class).strip().lower() == "poor":
        return None
    if isinstance(ratio_of_ratios, (bool, np.bool_)) or not isinstance(ratio_of_ratios, Real):
        return None
    r = float(ratio_of_ratios)
    if not math.isfinite(r):
        return None
    if not (MONOQUAD_R_MIN_INCLUSIVE <= r <= MONOQUAD_R_MAX_INCLUSIVE):
        return None
    spo2 = MONOQUAD_C2 * r * r + MONOQUAD_C1 * r + MONOQUAD_C0
    return float(max(0.0, min(100.0, spo2)))


@dataclass(frozen=True)
class SpO2DisplayResult:
    """Result separating raw SpO2 estimation from GUI display-hold state."""

    spo2_raw: Optional[float]
    spo2_display: Optional[float]
    is_held: bool
    hold_remaining_s: float
    quality_status: str
    valid_raw: bool


class SpO2DisplayHold:
    """
    Stateful GUI display-hold wrapper for momentary Poor/invalid windows.

    Keeps raw SpO2 (`spo2_raw`) auditable and separate from `spo2_display`,
    holding the last valid reading for up to `hold_seconds` (default 4.0 s).
    """

    def __init__(self, hold_seconds: float = 4.0) -> None:
        if isinstance(hold_seconds, (bool, np.bool_)) or not isinstance(hold_seconds, Real):
            raise ValueError("hold_seconds must be a finite real number >= 0.")
        hold_val = float(hold_seconds)
        if not math.isfinite(hold_val) or hold_val < 0.0:
            raise ValueError("hold_seconds must be finite and >= 0.")
        self.hold_seconds = hold_val
        self._last_valid_spo2: Optional[float] = None
        self._last_valid_ts: Optional[float] = None

    def reset(self) -> None:
        """Clear held display state (e.g. on finger removal or session reset)."""
        self._last_valid_spo2 = None
        self._last_valid_ts = None

    def update(
        self,
        timestamp_s: float,
        ratio_of_ratios: object,
        sqi_class: str = "Good",
    ) -> SpO2DisplayResult:
        """Evaluate raw SpO2 and return held display output if within hold window."""
        ts = float(timestamp_s)
        quality = str(sqi_class).strip() if sqi_class is not None else "Unknown"
        spo2_raw = estimate_spo2_monoquad(ratio_of_ratios, sqi_class=quality)

        if spo2_raw is not None:
            self._last_valid_spo2 = spo2_raw
            self._last_valid_ts = ts
            return SpO2DisplayResult(
                spo2_raw=spo2_raw,
                spo2_display=spo2_raw,
                is_held=False,
                hold_remaining_s=self.hold_seconds,
                quality_status=quality,
                valid_raw=True,
            )

        if self._last_valid_spo2 is not None and self._last_valid_ts is not None:
            elapsed = ts - self._last_valid_ts
            if 0.0 <= elapsed <= self.hold_seconds:
                return SpO2DisplayResult(
                    spo2_raw=None,
                    spo2_display=self._last_valid_spo2,
                    is_held=True,
                    hold_remaining_s=max(0.0, self.hold_seconds - elapsed),
                    quality_status=quality,
                    valid_raw=False,
                )

        self.reset()
        return SpO2DisplayResult(
            spo2_raw=None,
            spo2_display=None,
            is_held=False,
            hold_remaining_s=0.0,
            quality_status=quality,
            valid_raw=False,
        )


class StreamingSpO2Estimator:
    """
    Rolling-window SpO2 estimator using paired RED/IR AC/DC values.

    Defaults:
      - 10-second analysis window
      - first result after 10 seconds of continuous finger-present samples
      - update every 1 second
      - at least 3 valid pulse intervals
      - R accepted only within the study's 0 < R < 1.2 range

    Call update_processed_sample() once per ProcessedPPGSample produced by
    StreamingPPGProcessingPipeline.
    """

    def __init__(
        self,
        sample_rate_hz: float = 200.0,
        window_seconds: float = 10.0,
        update_interval_seconds: float = 1.0,
        warmup_seconds: float = 10.0,
        min_beats: int = 3,
        min_window_fill: float = 0.85,
        max_gap_ms: int = 30,
        min_hr_bpm: float = 40.0,
        max_hr_bpm: float = 180.0,
        prominence_fraction: float = 0.10,
        r_min_exclusive: float = DEFAULT_R_MIN_EXCLUSIVE,
        r_max_exclusive: float = DEFAULT_R_MAX_EXCLUSIVE,
        curve_mode: str = DEFAULT_SPO2_CURVE_MODE,
    ) -> None:
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be greater than 0.")
        if window_seconds <= 0 or update_interval_seconds <= 0:
            raise ValueError("Window and update interval must be positive.")
        if warmup_seconds < window_seconds:
            raise ValueError("warmup_seconds must be >= window_seconds.")
        if min_beats < 1:
            raise ValueError("min_beats must be at least 1.")
        if not 0 < min_window_fill <= 1:
            raise ValueError("min_window_fill must be in (0, 1].")
        if max_gap_ms <= 0:
            raise ValueError("max_gap_ms must be positive.")
        if not 0 < min_hr_bpm < max_hr_bpm:
            raise ValueError("Require 0 < min_hr_bpm < max_hr_bpm.")
        if not r_min_exclusive < r_max_exclusive:
            raise ValueError("R minimum must be below R maximum.")
        if curve_mode not in SUPPORTED_SPO2_CURVE_MODES:
            raise ValueError(
                f"curve_mode must be one of {SUPPORTED_SPO2_CURVE_MODES}, got {curve_mode!r}."
            )

        self.sample_rate_hz = float(sample_rate_hz)
        self.window_seconds = float(window_seconds)
        self.update_interval_seconds = float(update_interval_seconds)
        self.warmup_seconds = float(warmup_seconds)
        self.min_beats = int(min_beats)
        self.min_window_fill = float(min_window_fill)
        self.max_gap_ms = int(max_gap_ms)
        self.max_seq_gap = max(1, int(round(self.max_gap_ms * self.sample_rate_hz / 1000.0)))
        self.min_hr_bpm = float(min_hr_bpm)
        self.max_hr_bpm = float(max_hr_bpm)
        self.prominence_fraction = float(prominence_fraction)
        self.r_min_exclusive = float(r_min_exclusive)
        self.r_max_exclusive = float(r_max_exclusive)
        self.curve_mode = str(curve_mode)

        # timestamp, IR AC, IR DC, RED AC, RED DC
        self._buffer: Deque[tuple[int, float, float, float, float]] = deque()
        self._last_raw_timestamp: Optional[int] = None
        self._unwrapped_timestamp: Optional[int] = None
        self._first_timestamp: Optional[int] = None
        self._last_estimate_timestamp: Optional[int] = None
        self._last_seq: Optional[int] = None
        self._status = "Waiting for finger-present PPG samples."

    @property
    def status_text(self) -> str:
        if self._first_timestamp is None or self._unwrapped_timestamp is None:
            return self._status

        elapsed = max(0, self._unwrapped_timestamp - self._first_timestamp) / 1000.0
        if elapsed < self.warmup_seconds:
            return f"SpO2 warming up: {self.warmup_seconds - elapsed:.1f} s remaining."

        return (
            f"SpO2 window ready: {self.window_seconds:.0f} s rolling window; "
            f"{len(self._buffer)} samples buffered."
        )

    def reset(self, reason: str = "SpO2 estimator reset.") -> None:
        self._buffer.clear()
        self._last_raw_timestamp = None
        self._unwrapped_timestamp = None
        self._first_timestamp = None
        self._last_estimate_timestamp = None
        self._last_seq = None
        self._status = reason

    def _unwrap_timestamp(self, raw_timestamp_ms: int) -> tuple[int, bool]:
        raw = int(raw_timestamp_ms) & UINT32_MASK
        if self._last_raw_timestamp is None or self._unwrapped_timestamp is None:
            return raw, False

        delta = (raw - self._last_raw_timestamp) & UINT32_MASK
        if delta >= UINT32_HALF:
            return raw, True

        return self._unwrapped_timestamp + delta, False

    def update(
        self,
        timestamp_ms: int,
        ir_ac: float,
        ir_dc: float,
        red_ac: float,
        red_dc: float,
        finger_present: bool = True,
        seq: Optional[int] = None,
    ) -> Optional[SpO2Estimate]:
        if not finger_present:
            self.reset("Finger not detected. SpO2 estimate paused.")
            return None

        values = np.asarray([ir_ac, ir_dc, red_ac, red_dc], dtype=np.float64)
        if not np.all(np.isfinite(values)):
            self.reset("Non-finite AC/DC sample. Waiting for a clean SpO2 window.")
            return None

        raw_timestamp = int(timestamp_ms) & UINT32_MASK
        unwrapped, timestamp_reset = self._unwrap_timestamp(raw_timestamp)

        if timestamp_reset:
            self.reset("Device timestamp reset. SpO2 window restarted.")
            unwrapped = raw_timestamp

        if self._unwrapped_timestamp is not None:
            delta_ms = unwrapped - self._unwrapped_timestamp
            if delta_ms > self.max_gap_ms:
                self.reset("Timestamp gap detected. SpO2 window restarted.")
                unwrapped = raw_timestamp

        seq_norm = (int(seq) & UINT32_MASK) if seq is not None else None
        if seq_norm is not None and self._last_seq is not None:
            seq_delta = (seq_norm - self._last_seq) & UINT32_MASK
            if seq_delta == 0 or seq_delta >= UINT32_HALF or seq_delta > self.max_seq_gap:
                self.reset("Sequence gap/reset detected. SpO2 window restarted.")
                unwrapped = raw_timestamp

        self._last_raw_timestamp = raw_timestamp
        self._unwrapped_timestamp = unwrapped
        self._last_seq = seq_norm

        if self._first_timestamp is None:
            self._first_timestamp = unwrapped

        self._buffer.append(
            (unwrapped, float(ir_ac), float(ir_dc), float(red_ac), float(red_dc))
        )

        cutoff_ms = unwrapped - int(round(self.window_seconds * 1000.0))
        while self._buffer and self._buffer[0][0] < cutoff_ms:
            self._buffer.popleft()

        elapsed_ms = unwrapped - self._first_timestamp
        if elapsed_ms < int(round(self.warmup_seconds * 1000.0)):
            return None

        interval_ms = int(round(self.update_interval_seconds * 1000.0))
        if (
            self._last_estimate_timestamp is not None
            and unwrapped - self._last_estimate_timestamp < interval_ms
        ):
            return None

        self._last_estimate_timestamp = unwrapped
        rows = list(self._buffer)
        expected_samples = int(round(self.sample_rate_hz * self.window_seconds))
        minimum_samples = int(np.ceil(expected_samples * self.min_window_fill))
        window_start = rows[0][0] if rows else unwrapped

        if len(rows) < minimum_samples:
            return self._invalid_result(
                unwrapped,
                window_start,
                "Insufficient samples in the SpO2 analysis window.",
            )

        data = np.asarray(rows, dtype=np.float64)
        metrics = calculate_window_ac_dc(
            ir_ac=data[:, 1],
            ir_dc=data[:, 2],
            red_ac=data[:, 3],
            red_dc=data[:, 4],
            sample_rate_hz=self.sample_rate_hz,
            min_hr_bpm=self.min_hr_bpm,
            max_hr_bpm=self.max_hr_bpm,
            min_beats=self.min_beats,
            prominence_fraction=self.prominence_fraction,
        )

        if not metrics.valid:
            return self._invalid_result(
                unwrapped,
                window_start,
                metrics.reason or "AC/DC extraction was not valid.",
                beats_used=metrics.beats_used,
            )

        r_value = float(metrics.ratio_of_ratios)
        if not np.isfinite(r_value):
            return self._invalid_result(
                unwrapped, window_start, "Ratio of ratios is not finite.",
                metrics=metrics,
            )

        if self.curve_mode == "monoquad":
            if not (MONOQUAD_R_MIN_INCLUSIVE <= r_value <= MONOQUAD_R_MAX_INCLUSIVE):
                return self._invalid_result(
                    unwrapped,
                    window_start,
                    (
                        f"R={r_value:.4f} is outside the accepted MonoQuad range "
                        f"[{MONOQUAD_R_MIN_INCLUSIVE}, {MONOQUAD_R_MAX_INCLUSIVE}]."
                    ),
                    metrics=metrics,
                )
            spo2 = monoquad_polynomial_spo2(r_value)
        else:
            if not (self.r_min_exclusive < r_value < self.r_max_exclusive):
                return self._invalid_result(
                    unwrapped,
                    window_start,
                    (
                        f"R={r_value:.4f} is outside the configured acceptance range "
                        f"({self.r_min_exclusive}, {self.r_max_exclusive})."
                    ),
                    metrics=metrics,
                )
            spo2 = (
                MAXIM_POLYNOMIAL_C1 * r_value * r_value
                + MAXIM_POLYNOMIAL_C2 * r_value
                + MAXIM_POLYNOMIAL_C3
            )
            if not np.isfinite(spo2) or not (0.0 < spo2 <= 100.0):
                return self._invalid_result(
                    unwrapped,
                    window_start,
                    f"Calibration polynomial returned invalid output ({spo2!r}%).",
                    metrics=metrics,
                )

        return SpO2Estimate(
            timestamp_ms=unwrapped,
            window_start_ms=window_start,
            window_end_ms=unwrapped,
            spo2_percent=float(spo2),
            ratio_of_ratios=r_value,
            red_ac_counts=float(metrics.red_ac_counts),
            red_dc_counts=float(metrics.red_dc_counts),
            ir_ac_counts=float(metrics.ir_ac_counts),
            ir_dc_counts=float(metrics.ir_dc_counts),
            red_ac_dc_ratio=float(metrics.red_ac_dc_ratio),
            ir_ac_dc_ratio=float(metrics.ir_ac_dc_ratio),
            beats_used=int(metrics.beats_used),
            valid=True,
            reason="",
        )

    def _invalid_result(
        self,
        timestamp_ms: int,
        window_start_ms: int,
        reason: str,
        beats_used: int = 0,
        metrics: object | None = None,
    ) -> SpO2Estimate:
        nan = float("nan")
        return SpO2Estimate(
            timestamp_ms=timestamp_ms,
            window_start_ms=window_start_ms,
            window_end_ms=timestamp_ms,
            spo2_percent=nan,
            ratio_of_ratios=(
                float(getattr(metrics, "ratio_of_ratios", nan))
                if metrics is not None else nan
            ),
            red_ac_counts=(
                float(getattr(metrics, "red_ac_counts", nan))
                if metrics is not None else nan
            ),
            red_dc_counts=(
                float(getattr(metrics, "red_dc_counts", nan))
                if metrics is not None else nan
            ),
            ir_ac_counts=(
                float(getattr(metrics, "ir_ac_counts", nan))
                if metrics is not None else nan
            ),
            ir_dc_counts=(
                float(getattr(metrics, "ir_dc_counts", nan))
                if metrics is not None else nan
            ),
            red_ac_dc_ratio=(
                float(getattr(metrics, "red_ac_dc_ratio", nan))
                if metrics is not None else nan
            ),
            ir_ac_dc_ratio=(
                float(getattr(metrics, "ir_ac_dc_ratio", nan))
                if metrics is not None else nan
            ),
            beats_used=int(getattr(metrics, "beats_used", beats_used)),
            valid=False,
            reason=reason,
        )

    def update_processed_sample(
        self, sample: object, finger_present: bool = True
    ) -> Optional[SpO2Estimate]:
        required = ("timestamp_ms", "ir_ac", "ir_dc", "red_ac", "red_dc")
        missing = [name for name in required if not hasattr(sample, name)]
        if missing:
            raise TypeError(
                "Processed sample is missing required attributes: "
                + ", ".join(missing)
            )

        is_finger_present = finger_present and bool(getattr(sample, "valid", True))
        if is_finger_present and bool(getattr(sample, "reset_occurred", False)):
            self.reset("Segment reset detected. SpO2 window restarted.")

        return self.update(
            timestamp_ms=int(sample.timestamp_ms),
            ir_ac=float(sample.ir_ac),
            ir_dc=float(sample.ir_dc),
            red_ac=float(sample.red_ac),
            red_dc=float(sample.red_dc),
            finger_present=is_finger_present,
            seq=getattr(sample, "seq", None),
        )


def create_spo2_c3_estimator(
    sample_rate_hz: float = 200.0,
    window_seconds: float = 5.0,
    warmup_seconds: float = 5.0,
    min_beats: int = 3,
    curve_mode: str = "monoquad",
    **kwargs,
) -> StreamingSpO2Estimator:
    """
    Create a StreamingSpO2Estimator configured for the Stage 6/7 C3 SpO2/PI branch.

    Uses a 5.0-s rolling window with M2_MonoQuad calibration while leaving the
    10.0-s default StreamingSpO2Estimator untouched for RR/PRV paths.
    """
    return StreamingSpO2Estimator(
        sample_rate_hz=sample_rate_hz,
        window_seconds=window_seconds,
        warmup_seconds=warmup_seconds,
        min_beats=min_beats,
        curve_mode=curve_mode,
        **kwargs,
    )


def _format_reasons_field(raw_reasons: object) -> list[str]:
    """Normalize string or sequence reason fields without splitting chars of a str."""
    if raw_reasons is None:
        return []
    if isinstance(raw_reasons, str):
        return [s.strip() for s in raw_reasons.split(";") if s.strip()]
    return [str(s) for s in raw_reasons if str(s).strip()]


def log_sqi_poor_event(
    sqi_result: object,
    gate_decision: Optional[object] = None,
    *,
    log: Optional[logging.Logger] = None,
) -> Optional[str]:
    """
    Emit and return a concise 1-line debug log when a window is classified as Poor.

    Returns the formatted log string when `sqi_class == "Poor"`, or None otherwise.
    """
    sqi_class = getattr(sqi_result, "sqi_class", None)
    if sqi_class != "Poor":
        return None

    pi_ir_pct = float(getattr(sqi_result, "pi_ir_pct", 0.0))
    beats_used = int(getattr(sqi_result, "beats_used", 0))
    fail_reasons = _format_reasons_field(getattr(sqi_result, "fail_reasons", None))
    g2_reasons = (
        _format_reasons_field(getattr(gate_decision, "g2_reasons", None))
        if gate_decision is not None
        else []
    )
    msg = (
        f"[SQI] sqi_class={sqi_class} pi_ir_pct={pi_ir_pct:.3f} "
        f"beats_used={beats_used} fail_reasons={fail_reasons} "
        f"g2_reasons={g2_reasons}"
    )
    target_log = log if log is not None else logger
    target_log.debug(msg)
    return msg
