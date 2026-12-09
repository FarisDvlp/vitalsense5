"""Streaming PPG preprocessing pipeline for live IR/RED visualization.

Current signal path:
    Raw IR/RED
      -> Butterworth LPF (8 Hz, order 2)
      -> DC baseline LPF (0.3 Hz, order 2)
      -> AC = primary-filtered PPG - estimated DC

This module only preprocesses and separates AC/DC. It does not estimate
SpO2, PI, or blood pressure. Numerical parameter estimates are intentionally
not displayed until AC/DC definitions and calibration are validated.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable, List, Optional

import numpy as np

from acquisition import PPGSample
from processing.ac_dc_extraction import StreamingACDCExtractor
from processing.continuity import ContinuityClassifier
from processing.lowpass_filter import StreamingPPGLowPass


UINT32_MASK = 0xFFFFFFFF


def _validate_sample_values(sample: PPGSample) -> tuple[float, float]:
    if isinstance(sample.ir_value, bool) or isinstance(sample.red_value, bool):
        raise ValueError("Sample IR/RED values must be finite numbers, not bool.")
    ir_val = float(sample.ir_value)
    red_val = float(sample.red_value)
    if not (math.isfinite(ir_val) and math.isfinite(red_val)):
        raise ValueError("Input samples contain NaN or infinite values.")
    return ir_val, red_val


@dataclass(frozen=True)
class ProcessedPPGSample:
    timestamp_ms: int
    ir_filtered: float
    ir_dc: float
    ir_ac: float
    red_filtered: float
    red_dc: float
    red_ac: float
    valid: bool = True
    seq: Optional[int] = None
    src: Optional[str] = None
    segment_id: int = 0
    reset_occurred: bool = False


class StreamingPPGProcessingPipeline:
    """Keep stateful LPF and AC/DC filters across incoming PPG samples."""

    def __init__(
        self,
        sample_rate_hz: float = 200.0,
        lpf_cutoff_hz: float = 8.0,
        dc_cutoff_hz: float = 0.3,
        filter_order: int = 2,
        max_gap_ms: int = 30,
    ) -> None:
        if max_gap_ms <= 0:
            raise ValueError("max_gap_ms must be positive.")
        self.sample_rate_hz = float(sample_rate_hz)
        self.lpf_cutoff_hz = float(lpf_cutoff_hz)
        self.dc_cutoff_hz = float(dc_cutoff_hz)
        self.max_gap_ms = int(max_gap_ms)
        self.max_seq_gap = 1
        self._continuity = ContinuityClassifier(max_gap_ms=self.max_gap_ms)
        self._segment_id: int = 0
        self._has_started_segment: bool = False
        self._pending_segment_reset: bool = False
        self._create_filters(filter_order)

    def _create_filters(self, filter_order: int) -> None:
        self.lpf = StreamingPPGLowPass(
            sample_rate_hz=self.sample_rate_hz,
            cutoff_hz=self.lpf_cutoff_hz,
            order=filter_order,
        )
        self.acdc = StreamingACDCExtractor(
            sample_rate_hz=self.sample_rate_hz,
            dc_cutoff_hz=self.dc_cutoff_hz,
            order=filter_order,
        )

    def reset(self) -> None:
        """Reset filter state after finger removal, data gap, or reconnect."""
        self.lpf.reset()
        self.acdc.reset()
        self._continuity.reset()
        self._segment_id = 0
        self._has_started_segment = False
        self._pending_segment_reset = False

    def _reset_filter_states_only(self) -> None:
        self.lpf.reset()
        self.acdc.reset()

    def process_sample(
        self,
        sample: PPGSample,
        telemetry_uptime_s: Optional[int] = None,
    ) -> Optional[ProcessedPPGSample]:
        """Process one PPG sample; return None if finger is not detected or packet is dropped."""
        if not isinstance(sample, PPGSample):
            raise TypeError("sample must be a PPGSample from acquisition.py")
        ir_val, red_val = _validate_sample_values(sample)

        finger_status = int(sample.finger_status)
        if finger_status != 1:
            self._reset_filter_states_only()
            self._continuity.reset_for_finger_off(telemetry_uptime_s=telemetry_uptime_s)
            if self._has_started_segment:
                self._pending_segment_reset = True
            return None

        decision = self._continuity.classify(sample, telemetry_uptime_s=telemetry_uptime_s)
        if decision.should_drop:
            return None

        if not self._has_started_segment:
            self._has_started_segment = True
            self._pending_segment_reset = False
            reset_occurred = False
            if decision.reset_required:
                self._reset_filter_states_only()
        elif decision.reset_required or self._pending_segment_reset:
            self._segment_id += 1
            self._pending_segment_reset = False
            reset_occurred = True
            self._reset_filter_states_only()
        else:
            reset_occurred = False

        ir_filtered, red_filtered = self.lpf.process(
            np.asarray([ir_val], dtype=np.float64),
            np.asarray([red_val], dtype=np.float64),
        )
        result = self.acdc.process(ir_filtered, red_filtered, finger_present=True)

        if not result.valid:
            return None

        return ProcessedPPGSample(
            timestamp_ms=decision.timestamp_ms,
            ir_filtered=float(ir_filtered[0]),
            ir_dc=float(result.ir_dc[0]),
            ir_ac=float(result.ir_ac[0]),
            red_filtered=float(red_filtered[0]),
            red_dc=float(result.red_dc[0]),
            red_ac=float(result.red_ac[0]),
            valid=True,
            seq=decision.seq,
            src=decision.src,
            segment_id=self._segment_id,
            reset_occurred=reset_occurred,
        )

    def _process_contiguous_segment(
        self,
        segment: List[tuple[int, Optional[int], Optional[str], int, bool, float, float]],
    ) -> List[Optional[ProcessedPPGSample]]:
        if not segment:
            return []

        ir_arr = np.fromiter((row[5] for row in segment), dtype=np.float64, count=len(segment))
        red_arr = np.fromiter((row[6] for row in segment), dtype=np.float64, count=len(segment))
        ir_filtered, red_filtered = self.lpf.process(ir_arr, red_arr)
        result = self.acdc.process(ir_filtered, red_filtered, finger_present=True)
        if not result.valid:
            return [None] * len(segment)

        ir_dc = result.ir_dc
        ir_ac = result.ir_ac
        red_dc = result.red_dc
        red_ac = result.red_ac
        return [
            ProcessedPPGSample(
                timestamp_ms=ts_ms,
                ir_filtered=float(ir_filtered[i]),
                ir_dc=float(ir_dc[i]),
                ir_ac=float(ir_ac[i]),
                red_filtered=float(red_filtered[i]),
                red_dc=float(red_dc[i]),
                red_ac=float(red_ac[i]),
                valid=True,
                seq=seq,
                src=src,
                segment_id=seg_id,
                reset_occurred=rst_occ,
            )
            for i, (ts_ms, seq, src, seg_id, rst_occ, _ir, _red) in enumerate(segment)
        ]

    def process_batch(
        self,
        samples: Iterable[PPGSample],
        telemetry_uptime_s: Optional[int] = None,
    ) -> List[Optional[ProcessedPPGSample]]:
        """Process a batch of PPG samples while preserving exact per-sample filter semantics."""
        results: List[Optional[ProcessedPPGSample]] = []
        segment: List[tuple[int, Optional[int], Optional[str], int, bool, float, float]] = []
        segment_indices: List[int] = []

        def _flush_segment() -> None:
            if not segment:
                return
            processed = self._process_contiguous_segment(segment)
            for idx, item in zip(segment_indices, processed):
                results[idx] = item
            segment.clear()
            segment_indices.clear()

        for sample in samples:
            if not isinstance(sample, PPGSample):
                _flush_segment()
                raise TypeError("sample must be a PPGSample from acquisition.py")
            try:
                ir_val, red_val = _validate_sample_values(sample)
            except (TypeError, ValueError):
                _flush_segment()
                raise

            finger_status = int(sample.finger_status)
            if finger_status != 1:
                _flush_segment()
                self._reset_filter_states_only()
                self._continuity.reset_for_finger_off(telemetry_uptime_s=telemetry_uptime_s)
                if self._has_started_segment:
                    self._pending_segment_reset = True
                results.append(None)
                continue

            decision = self._continuity.classify(sample, telemetry_uptime_s=telemetry_uptime_s)
            if decision.should_drop:
                results.append(None)
                continue

            if not self._has_started_segment:
                self._has_started_segment = True
                self._pending_segment_reset = False
                reset_occurred = False
                if decision.reset_required:
                    _flush_segment()
                    self._reset_filter_states_only()
            elif decision.reset_required or self._pending_segment_reset:
                _flush_segment()
                self._reset_filter_states_only()
                self._segment_id += 1
                self._pending_segment_reset = False
                reset_occurred = True
            else:
                reset_occurred = False

            segment_indices.append(len(results))
            results.append(None)
            segment.append(
                (
                    decision.timestamp_ms,
                    decision.seq,
                    decision.src,
                    self._segment_id,
                    reset_occurred,
                    ir_val,
                    red_val,
                )
            )

        _flush_segment()

        return results
