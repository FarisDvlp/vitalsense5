"""Unit tests for Oximetry (PI & SpO2) integration in SerialVitalAdapter."""

from __future__ import annotations

import json
import math
import time

import numpy as np

from vitalsense5.backend import SerialVitalAdapter
from vitalsense5.contracts import ConnectionState, SensorState


def _feed_coupled_ppg(
    adapter: SerialVitalAdapter,
    *,
    duration_sec: float,
    fs: float = 200.0,
    ir_dc: float = 100000.0,
    ir_ac_pp: float = 3000.0,
    red_dc: float = 90000.0,
    red_ac_pp: float = 1500.0,
    start_seq: int = 0,
) -> int:
    """Feed realistic phase-locked Red & IR PPG NDJSON packets at 200 Hz."""
    n_samples = int(round(duration_sec * fs))
    beat_period_s = 0.8  # 75 BPM

    def _unit_pulse(phase: float) -> float:
        p = phase % 1.0
        val = math.exp(-0.5 * ((p - 0.20) / 0.05) ** 2) + 0.35 * math.exp(
            -0.5 * ((p - 0.45) / 0.08) ** 2
        )
        return val

    step_ms = int(round(1000.0 / fs))
    for i in range(n_samples):
        seq = start_seq + i
        t_sec = seq / fs
        phase = t_sec / beat_period_s
        resp = 0.05 * math.sin(2.0 * math.pi * 0.25 * t_sec)
        wave = _unit_pulse(phase) - 0.3 + resp
        ir_val = ir_dc + wave * ir_ac_pp
        red_val = red_dc + wave * red_ac_pp
        adapter.ingest_ndjson_line(
            json.dumps(
                {
                    "type": "s",
                    "seq": seq,
                    "ts": seq * step_ms,
                    "r": int(round(red_val)),
                    "ir": int(round(ir_val)),
                    "src": "clip",
                    "f": 1,
                }
            )
        )
    return start_seq + n_samples


def test_serial_adapter_computes_pi_and_spo2_from_oximetry() -> None:
    adapter = SerialVitalAdapter(
        sample_rate_hz=200.0,
        window_seconds=60.0,
        heartbeat_timeout_s=2.0,
    )

    # < 10s buffered -> PI & SpO2 remain None
    next_seq = _feed_coupled_ppg(adapter, duration_sec=6.0, start_seq=0)
    adapter.run_inference_once()
    early_vitals = adapter.latest_vitals()
    assert early_vitals.pi_percent is None
    assert early_vitals.spo2_percent is None

    # Reach >= 10s (warm-up oximetry window) -> PI & SpO2 populate cleanly
    next_seq = _feed_coupled_ppg(adapter, duration_sec=6.0, start_seq=next_seq)
    adapter.run_inference_once()
    warmup_vitals = adapter.latest_vitals()
    assert warmup_vitals.pi_percent is not None
    assert 2.0 <= warmup_vitals.pi_percent <= 4.0
    assert warmup_vitals.spo2_percent is not None
    assert 90.0 <= warmup_vitals.spo2_percent <= 100.0

    # Reach full 60s window -> all 5 vital categories populated
    _feed_coupled_ppg(adapter, duration_sec=49.0, start_seq=next_seq)
    assert adapter.run_inference_once() is True
    full_vitals = adapter.latest_vitals()
    assert full_vitals.pi_percent is not None
    assert full_vitals.spo2_percent is not None
    assert 90.0 <= full_vitals.spo2_percent <= 100.0
    assert full_vitals.rr_brpm is not None
    assert full_vitals.prv_rmssd_ms is not None
    assert full_vitals.bp_sys_mmhg is not None


def test_oximetry_resets_to_none_on_finger_off_and_disconnect() -> None:
    adapter = SerialVitalAdapter(
        sample_rate_hz=200.0,
        window_seconds=10.0,
        heartbeat_timeout_s=0.4,
    )
    next_seq = _feed_coupled_ppg(adapter, duration_sec=11.0, start_seq=0)
    assert adapter.run_inference_once() is True
    v1 = adapter.latest_vitals()
    assert v1.pi_percent is not None
    assert v1.spo2_percent is not None

    # 250ms (50 samples @ 200 Hz) of f=0 -> FINGER_OFF resets PI & SpO2 to None
    for i in range(55):
        seq = next_seq + i
        adapter.ingest_ndjson_line(
            json.dumps(
                {
                    "type": "s",
                    "seq": seq,
                    "ts": seq * 5,
                    "r": 1000,
                    "ir": 1000,
                    "src": "clip",
                    "f": 0,
                }
            )
        )
    assert adapter.device_status().sensor_state == SensorState.FINGER_OFF
    v_off = adapter.latest_vitals()
    assert v_off.pi_percent is None
    assert v_off.spo2_percent is None

    # Re-place finger and re-accumulate 11s, then trigger heartbeat disconnect
    _feed_coupled_ppg(adapter, duration_sec=11.0, start_seq=next_seq + 60)
    assert adapter.run_inference_once() is True
    assert adapter.latest_vitals().spo2_percent is not None

    time.sleep(0.5)
    assert adapter.device_status().uart_state == ConnectionState.DISCONNECTED
    v_disc = adapter.latest_vitals()
    assert v_disc.pi_percent is None
    assert v_disc.spo2_percent is None
