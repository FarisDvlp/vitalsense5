"""Shared stream-continuity classification for PPG processing and signal quality.

Provides a single source of truth for classifying incoming PPGSample packets
across StreamingPPGProcessingPipeline and SignalQualityChecker:
- Modular uint32 sequence rollover (0xFFFFFFFF -> 0 with seq_delta == 1)
- Modular uint32 timestamp rollover (delta_ms <= max_gap_ms)
- Valid FIFO bursts (seq_delta == 1 and delta_ms == 0)
- Forward sequence gaps (1 < seq_delta < 2^31)
- Exact duplicates vs conflicting duplicates (seq_delta == 0)
- Confirmed reboots (telemetry uptime_s decrease or seq/ts reset to start)
- Out-of-order late packets (seq_delta >= 2^31 without reboot evidence)
- Identified sensor source transitions ("clip" <-> "onboard", ignoring None)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from acquisition import PPGSample

logger = logging.getLogger(__name__)

UINT32_MASK = 0xFFFFFFFF
UINT32_HALF = 0x80000000


class ContinuityEvent(str, Enum):
    INITIAL = "initial"
    CONTIGUOUS = "contiguous"
    FORWARD_GAP = "forward_gap"
    TIMESTAMP_GAP = "timestamp_gap"
    SENSOR_SWITCH = "sensor_switch"
    REBOOT = "reboot"
    DUPLICATE = "duplicate"
    CONFLICTING_DUPLICATE = "conflicting_duplicate"
    OUT_OF_ORDER = "out_of_order"
    UNSYNCHRONIZED = "unsynchronized"


@dataclass(frozen=True)
class ContinuityDecision:
    event: ContinuityEvent
    reset_required: bool
    should_drop: bool
    seq_delta: Optional[int]
    timestamp_delta_ms: Optional[int]
    src_changed: bool
    seq: Optional[int]
    timestamp_ms: int
    src: Optional[str]


class ContinuityClassifier:
    """Stateful packet continuity classifier shared by pipeline and QC."""

    def __init__(self, max_gap_ms: int = 30) -> None:
        if isinstance(max_gap_ms, bool) or not isinstance(max_gap_ms, int) or max_gap_ms <= 0:
            raise ValueError("max_gap_ms must be a positive integer.")
        self.max_gap_ms = int(max_gap_ms)

        self._last_seq: Optional[int] = None
        self._last_ts: Optional[int] = None
        self._last_ir: Optional[float] = None
        self._last_red: Optional[float] = None
        self._last_finger_status: Optional[int] = None
        self._last_src: Optional[str] = None
        self._last_identified_src: Optional[str] = None
        self._last_telemetry_uptime_s: Optional[int] = None

        self.conflicting_duplicate_count: int = 0
        self.duplicate_count: int = 0
        self.out_of_order_count: int = 0
        self.unsynchronized: bool = False

    def reset(self) -> None:
        """Reset all continuity and anomaly tracking state."""
        self._last_seq = None
        self._last_ts = None
        self._last_ir = None
        self._last_red = None
        self._last_finger_status = None
        self._last_src = None
        self._last_identified_src = None
        self._last_telemetry_uptime_s = None
        self.conflicting_duplicate_count = 0
        self.duplicate_count = 0
        self.out_of_order_count = 0
        self.unsynchronized = False

    def reset_for_finger_off(self, telemetry_uptime_s: Optional[int] = None) -> None:
        """Clear packet-level continuity state on finger removal while keeping uptime/counters."""
        self._last_seq = None
        self._last_ts = None
        self._last_ir = None
        self._last_red = None
        self._last_finger_status = None
        self._last_src = None
        self._last_identified_src = None
        if telemetry_uptime_s is not None and not isinstance(telemetry_uptime_s, bool):
            self._last_telemetry_uptime_s = int(telemetry_uptime_s)

    def _update_last_state(
        self,
        *,
        seq: Optional[int],
        timestamp_ms: int,
        ir_value: float,
        red_value: float,
        finger_status: int,
        src: Optional[str],
        telemetry_uptime_s: Optional[int],
    ) -> None:
        self._last_seq = seq
        self._last_ts = timestamp_ms
        self._last_ir = ir_value
        self._last_red = red_value
        self._last_finger_status = finger_status
        self._last_src = src
        if src is not None:
            self._last_identified_src = src
        if telemetry_uptime_s is not None and not isinstance(telemetry_uptime_s, bool):
            self._last_telemetry_uptime_s = int(telemetry_uptime_s)

    def classify(
        self,
        sample: PPGSample,
        *,
        telemetry_uptime_s: Optional[int] = None,
    ) -> ContinuityDecision:
        """Classify an incoming PPGSample relative to the previous valid sample."""
        if not isinstance(sample, PPGSample):
            raise TypeError("sample must be a PPGSample from acquisition.py")

        timestamp_ms = int(sample.timestamp_ms) & UINT32_MASK
        seq_raw = getattr(sample, "seq", None)
        seq = (int(seq_raw) & UINT32_MASK) if seq_raw is not None else None
        src_raw = getattr(sample, "src", None)
        src = str(src_raw) if src_raw is not None else None
        ir_value = float(sample.ir_value)
        red_value = float(sample.red_value)
        finger_status = int(sample.finger_status)

        uptime_val: Optional[int] = None
        if telemetry_uptime_s is not None and not isinstance(telemetry_uptime_s, bool):
            uptime_val = int(telemetry_uptime_s)

        # Fail-safe latch: once a legacy stream without seq/uptime hits an ambiguous
        # timestamp rollback, drop all subsequent samples until explicit reset().
        if self.unsynchronized:
            return ContinuityDecision(
                event=ContinuityEvent.UNSYNCHRONIZED,
                reset_required=False,
                should_drop=True,
                seq_delta=None,
                timestamp_delta_ms=None,
                src_changed=False,
                seq=seq,
                timestamp_ms=timestamp_ms,
                src=src,
            )

        telemetry_reboot = (
            uptime_val is not None
            and self._last_telemetry_uptime_s is not None
            and uptime_val < self._last_telemetry_uptime_s
        )

        # First sample in this segment/session
        if self._last_ts is None:
            self._update_last_state(
                seq=seq,
                timestamp_ms=timestamp_ms,
                ir_value=ir_value,
                red_value=red_value,
                finger_status=finger_status,
                src=src,
                telemetry_uptime_s=uptime_val,
            )
            return ContinuityDecision(
                event=ContinuityEvent.INITIAL,
                reset_required=False,
                should_drop=False,
                seq_delta=None,
                timestamp_delta_ms=None,
                src_changed=False,
                seq=seq,
                timestamp_ms=timestamp_ms,
                src=src,
            )

        ts_delta = (timestamp_ms - self._last_ts) & UINT32_MASK
        seq_delta: Optional[int] = None
        if seq is not None and self._last_seq is not None:
            seq_delta = (seq - self._last_seq) & UINT32_MASK

        src_changed = (
            src is not None
            and self._last_identified_src is not None
            and src != self._last_identified_src
        )

        # 1. Confirmed reboot via telemetry uptime drop
        if telemetry_reboot:
            self._update_last_state(
                seq=seq,
                timestamp_ms=timestamp_ms,
                ir_value=ir_value,
                red_value=red_value,
                finger_status=finger_status,
                src=src,
                telemetry_uptime_s=uptime_val,
            )
            return ContinuityDecision(
                event=ContinuityEvent.REBOOT,
                reset_required=True,
                should_drop=False,
                seq_delta=seq_delta,
                timestamp_delta_ms=ts_delta,
                src_changed=src_changed,
                seq=seq,
                timestamp_ms=timestamp_ms,
                src=src,
            )

        # 2. Sequence-based classification when seq is available
        if seq_delta is not None and seq is not None and self._last_seq is not None:
            if seq_delta == 0:
                payload_identical = (
                    timestamp_ms == self._last_ts
                    and ir_value == self._last_ir
                    and red_value == self._last_red
                    and finger_status == self._last_finger_status
                    and src == self._last_src
                )
                if payload_identical:
                    self.duplicate_count += 1
                    return ContinuityDecision(
                        event=ContinuityEvent.DUPLICATE,
                        reset_required=False,
                        should_drop=True,
                        seq_delta=0,
                        timestamp_delta_ms=ts_delta,
                        src_changed=False,
                        seq=seq,
                        timestamp_ms=timestamp_ms,
                        src=src,
                    )
                self.conflicting_duplicate_count += 1
                logger.warning(
                    "Conflicting duplicate PPG sample dropped: seq=%d ts=%d (prev ts=%d)",
                    seq,
                    timestamp_ms,
                    self._last_ts,
                )
                return ContinuityDecision(
                    event=ContinuityEvent.CONFLICTING_DUPLICATE,
                    reset_required=False,
                    should_drop=True,
                    seq_delta=0,
                    timestamp_delta_ms=ts_delta,
                    src_changed=False,
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    src=src,
                )

            if seq_delta >= UINT32_HALF:
                # Backward jump in uint32 seq space: reboot if seq/ts clearly restarted at 0,
                # otherwise late/out-of-order packet -> drop.
                ts_jumped_back = ts_delta >= UINT32_HALF
                seq_back_diff = (self._last_seq - seq) & UINT32_MASK
                is_reboot_heuristic = ts_jumped_back and (
                    (seq == 0 and timestamp_ms <= 100 and self._last_ts > 100)
                    or (seq <= 50 and timestamp_ms <= 1000 and seq_back_diff > 50)
                )
                if is_reboot_heuristic:
                    self._update_last_state(
                        seq=seq,
                        timestamp_ms=timestamp_ms,
                        ir_value=ir_value,
                        red_value=red_value,
                        finger_status=finger_status,
                        src=src,
                        telemetry_uptime_s=uptime_val,
                    )
                    return ContinuityDecision(
                        event=ContinuityEvent.REBOOT,
                        reset_required=True,
                        should_drop=False,
                        seq_delta=seq_delta,
                        timestamp_delta_ms=ts_delta,
                        src_changed=src_changed,
                        seq=seq,
                        timestamp_ms=timestamp_ms,
                        src=src,
                    )

                self.out_of_order_count += 1
                return ContinuityDecision(
                    event=ContinuityEvent.OUT_OF_ORDER,
                    reset_required=False,
                    should_drop=True,
                    seq_delta=seq_delta,
                    timestamp_delta_ms=ts_delta,
                    src_changed=False,
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    src=src,
                )

            if ts_delta >= UINT32_HALF:
                self.out_of_order_count += 1
                return ContinuityDecision(
                    event=ContinuityEvent.OUT_OF_ORDER,
                    reset_required=False,
                    should_drop=True,
                    seq_delta=seq_delta,
                    timestamp_delta_ms=ts_delta,
                    src_changed=False,
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    src=src,
                )

            if seq_delta > 1:
                self._update_last_state(
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    ir_value=ir_value,
                    red_value=red_value,
                    finger_status=finger_status,
                    src=src,
                    telemetry_uptime_s=uptime_val,
                )
                return ContinuityDecision(
                    event=ContinuityEvent.FORWARD_GAP,
                    reset_required=True,
                    should_drop=False,
                    seq_delta=seq_delta,
                    timestamp_delta_ms=ts_delta,
                    src_changed=src_changed,
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    src=src,
                )

            # seq_delta == 1 (including uint32 rollover 0xFFFFFFFF -> 0)
            # delta_ms == 0 is allowed for valid FIFO bursts.
            if ts_delta > self.max_gap_ms:
                self._update_last_state(
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    ir_value=ir_value,
                    red_value=red_value,
                    finger_status=finger_status,
                    src=src,
                    telemetry_uptime_s=uptime_val,
                )
                return ContinuityDecision(
                    event=ContinuityEvent.TIMESTAMP_GAP,
                    reset_required=True,
                    should_drop=False,
                    seq_delta=seq_delta,
                    timestamp_delta_ms=ts_delta,
                    src_changed=src_changed,
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    src=src,
                )

            if src_changed:
                self._update_last_state(
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    ir_value=ir_value,
                    red_value=red_value,
                    finger_status=finger_status,
                    src=src,
                    telemetry_uptime_s=uptime_val,
                )
                return ContinuityDecision(
                    event=ContinuityEvent.SENSOR_SWITCH,
                    reset_required=True,
                    should_drop=False,
                    seq_delta=seq_delta,
                    timestamp_delta_ms=ts_delta,
                    src_changed=True,
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    src=src,
                )

            self._update_last_state(
                seq=seq,
                timestamp_ms=timestamp_ms,
                ir_value=ir_value,
                red_value=red_value,
                finger_status=finger_status,
                src=src,
                telemetry_uptime_s=uptime_val,
            )
            return ContinuityDecision(
                event=ContinuityEvent.CONTIGUOUS,
                reset_required=False,
                should_drop=False,
                seq_delta=seq_delta,
                timestamp_delta_ms=ts_delta,
                src_changed=False,
                seq=seq,
                timestamp_ms=timestamp_ms,
                src=src,
            )

        # 3. Legacy / seq-unavailable classification based on timestamp & src
        if ts_delta >= UINT32_HALF:
            has_telemetry_uptime = (
                uptime_val is not None and self._last_telemetry_uptime_s is not None
            )
            if not has_telemetry_uptime:
                self.unsynchronized = True
                self.out_of_order_count += 1
                logger.warning(
                    "Ambiguous timestamp rollback on legacy stream without seq/uptime "
                    "(ts=%d, prev_ts=%d); marking stream unsynchronized until reset.",
                    timestamp_ms,
                    self._last_ts,
                )
                return ContinuityDecision(
                    event=ContinuityEvent.UNSYNCHRONIZED,
                    reset_required=False,
                    should_drop=True,
                    seq_delta=seq_delta,
                    timestamp_delta_ms=ts_delta,
                    src_changed=False,
                    seq=seq,
                    timestamp_ms=timestamp_ms,
                    src=src,
                )

            self.out_of_order_count += 1
            return ContinuityDecision(
                event=ContinuityEvent.OUT_OF_ORDER,
                reset_required=False,
                should_drop=True,
                seq_delta=seq_delta,
                timestamp_delta_ms=ts_delta,
                src_changed=False,
                seq=seq,
                timestamp_ms=timestamp_ms,
                src=src,
            )

        if ts_delta > self.max_gap_ms:
            self._update_last_state(
                seq=seq,
                timestamp_ms=timestamp_ms,
                ir_value=ir_value,
                red_value=red_value,
                finger_status=finger_status,
                src=src,
                telemetry_uptime_s=uptime_val,
            )
            return ContinuityDecision(
                event=ContinuityEvent.TIMESTAMP_GAP,
                reset_required=True,
                should_drop=False,
                seq_delta=seq_delta,
                timestamp_delta_ms=ts_delta,
                src_changed=src_changed,
                seq=seq,
                timestamp_ms=timestamp_ms,
                src=src,
            )

        if src_changed:
            self._update_last_state(
                seq=seq,
                timestamp_ms=timestamp_ms,
                ir_value=ir_value,
                red_value=red_value,
                finger_status=finger_status,
                src=src,
                telemetry_uptime_s=uptime_val,
            )
            return ContinuityDecision(
                event=ContinuityEvent.SENSOR_SWITCH,
                reset_required=True,
                should_drop=False,
                seq_delta=seq_delta,
                timestamp_delta_ms=ts_delta,
                src_changed=True,
                seq=seq,
                timestamp_ms=timestamp_ms,
                src=src,
            )

        self._update_last_state(
            seq=seq,
            timestamp_ms=timestamp_ms,
            ir_value=ir_value,
            red_value=red_value,
            finger_status=finger_status,
            src=src,
            telemetry_uptime_s=uptime_val,
        )
        return ContinuityDecision(
            event=ContinuityEvent.CONTIGUOUS,
            reset_required=False,
            should_drop=False,
            seq_delta=seq_delta,
            timestamp_delta_ms=ts_delta,
            src_changed=False,
            seq=seq,
            timestamp_ms=timestamp_ms,
            src=src,
        )
