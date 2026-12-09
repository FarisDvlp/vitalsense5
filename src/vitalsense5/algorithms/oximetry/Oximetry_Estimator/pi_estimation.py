"""
Rolling-window Perfusion Index (PI) estimator for streaming RED/IR PPG.

Signal path:
    raw RED/IR
      -> StreamingPPGProcessingPipeline (8 Hz LPF + 0.3 Hz DC baseline)
      -> StreamingPIEstimator
      -> PI (%) displayed by the laptop GUI

PI definition:
    PI (%) = (IR_AC_amplitude / IR_DC) * 100

AC amplitude in this implementation:
    Median peak-to-trough amplitude across accepted IR pulse intervals
    inside the current rolling analysis window.

DC:
    Median IR baseline over those same accepted pulse intervals.

Defaults are experimental engineering settings, not clinically validated.
The PI output must be checked against the study protocol and an appropriate
reference before it is treated as a physiological measurement.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional

import numpy as np

from processing.ac_dc_extraction import calculate_window_ac_dc


UINT32_MASK = 0xFFFFFFFF
UINT32_HALF = 0x80000000


@dataclass(frozen=True)
class PIEstimate:
    timestamp_ms: int
    window_start_ms: int
    window_end_ms: int
    pi_percent: float
    ir_ac_counts: float
    ir_dc_counts: float
    beats_used: int
    valid: bool
    reason: str = ""


class StreamingPIEstimator:
    """
    Calculate PI from the latest 10-second window, refreshing every second.

    Call update_processed_sample() for each ProcessedPPGSample returned by
    StreamingPPGProcessingPipeline.process_sample().

    Finger-off or timestamp discontinuity clears the PI window. A new result
    is emitted only after a complete warm-up window has accumulated.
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

        self._buffer: Deque[tuple[int, float, float, float, float]] = deque()
        self._last_raw_timestamp: Optional[int] = None
        self._unwrapped_timestamp: Optional[int] = None
        self._first_timestamp: Optional[int] = None
        self._last_estimate_timestamp: Optional[int] = None
        self._last_seq: Optional[int] = None
        self._status = "Waiting for finger-present PPG samples."

    @property
    def status_text(self) -> str:
        """Return the estimator's current readiness state for GUI display."""
        if self._first_timestamp is None or self._unwrapped_timestamp is None:
            return self._status

        elapsed = max(0, self._unwrapped_timestamp - self._first_timestamp) / 1000.0
        if elapsed < self.warmup_seconds:
            return f"PI warming up: {self.warmup_seconds - elapsed:.1f} s remaining."

        return (
            f"PI window ready: {self.window_seconds:.0f} s rolling window; "
            f"{len(self._buffer)} samples buffered."
        )

    def reset(self, reason: str = "Estimator reset.") -> None:
        """Clear the rolling window and restart warm-up."""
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
    ) -> Optional[PIEstimate]:
        """Add one synchronized AC/DC sample; return a PI estimate when due."""
        if not finger_present:
            self.reset("Finger not detected. PI estimate paused.")
            return None

        values = np.asarray([ir_ac, ir_dc, red_ac, red_dc], dtype=np.float64)
        if not np.all(np.isfinite(values)):
            self.reset("Non-finite AC/DC sample. Waiting for a clean window.")
            return None

        raw_timestamp = int(timestamp_ms) & UINT32_MASK
        unwrapped, timestamp_reset = self._unwrap_timestamp(raw_timestamp)

        if timestamp_reset:
            self.reset("Device timestamp reset. PI window restarted.")
            unwrapped = raw_timestamp

        if self._unwrapped_timestamp is not None:
            delta_ms = unwrapped - self._unwrapped_timestamp
            if delta_ms > self.max_gap_ms:
                self.reset("Timestamp gap detected. PI window restarted.")
                unwrapped = raw_timestamp

        seq_norm = (int(seq) & UINT32_MASK) if seq is not None else None
        if seq_norm is not None and self._last_seq is not None:
            seq_delta = (seq_norm - self._last_seq) & UINT32_MASK
            if seq_delta == 0 or seq_delta >= UINT32_HALF or seq_delta > self.max_seq_gap:
                self.reset("Sequence gap/reset detected. PI window restarted.")
                unwrapped = raw_timestamp

        self._last_raw_timestamp = raw_timestamp
        self._unwrapped_timestamp = unwrapped
        self._last_seq = seq_norm

        if self._first_timestamp is None:
            self._first_timestamp = unwrapped

        self._buffer.append(
            (unwrapped, float(ir_ac), float(ir_dc), float(red_ac), float(red_dc))
        )

        window_ms = int(round(self.window_seconds * 1000))
        cutoff = unwrapped - window_ms
        while self._buffer and self._buffer[0][0] < cutoff:
            self._buffer.popleft()

        elapsed_ms = unwrapped - self._first_timestamp
        if elapsed_ms < int(round(self.warmup_seconds * 1000)):
            return None

        interval_ms = int(round(self.update_interval_seconds * 1000))
        if (
            self._last_estimate_timestamp is not None
            and unwrapped - self._last_estimate_timestamp < interval_ms
        ):
            return None

        self._last_estimate_timestamp = unwrapped
        rows = list(self._buffer)

        expected = int(round(self.sample_rate_hz * self.window_seconds))
        minimum = int(np.ceil(expected * self.min_window_fill))
        window_start = rows[0][0] if rows else unwrapped

        if len(rows) < minimum:
            return PIEstimate(
                timestamp_ms=unwrapped,
                window_start_ms=window_start,
                window_end_ms=unwrapped,
                pi_percent=float("nan"),
                ir_ac_counts=float("nan"),
                ir_dc_counts=float("nan"),
                beats_used=0,
                valid=False,
                reason=f"Insufficient data: {len(rows)}/{minimum} samples in the PI window.",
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

        return PIEstimate(
            timestamp_ms=unwrapped,
            window_start_ms=window_start,
            window_end_ms=unwrapped,
            pi_percent=float(metrics.pi_percent),
            ir_ac_counts=float(metrics.ir_ac_counts),
            ir_dc_counts=float(metrics.ir_dc_counts),
            beats_used=int(metrics.beats_used),
            valid=bool(metrics.valid),
            reason=metrics.reason,
        )

    def update_processed_sample(
        self, sample: object, finger_present: bool = True
    ) -> Optional[PIEstimate]:
        """
        Adapter for ProcessedPPGSample from processing.pipeline.

        Required attributes: timestamp_ms, ir_ac, ir_dc, red_ac, red_dc.
        """
        required = ("timestamp_ms", "ir_ac", "ir_dc", "red_ac", "red_dc")
        missing = [name for name in required if not hasattr(sample, name)]
        if missing:
            raise TypeError("Processed sample is missing: " + ", ".join(missing))

        is_finger_present = finger_present and bool(getattr(sample, "valid", True))
        if is_finger_present and bool(getattr(sample, "reset_occurred", False)):
            self.reset("Segment reset detected. PI window restarted.")

        return self.update(
            timestamp_ms=int(sample.timestamp_ms),
            ir_ac=float(sample.ir_ac),
            ir_dc=float(sample.ir_dc),
            red_ac=float(sample.red_ac),
            red_dc=float(sample.red_dc),
            finger_present=is_finger_present,
            seq=getattr(sample, "seq", None),
        )
