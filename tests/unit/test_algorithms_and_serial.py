"""Unit tests for vitalsense5.algorithms, SerialVitalAdapter, and main.py serial/mock wiring."""

from __future__ import annotations

import json
import math
import time

import numpy as np
import pytest

from vitalsense5.adapters import (
    InMemoryPatientStore,
    MockVitalDataAdapter,
)
from vitalsense5.backend import (
    SerialVitalAdapter,
    patient_record_to_demographics,
)
from pathlib import Path
import sys
import zipfile

from vitalsense5.algorithms import (
    BPDeployEstimator,
    BPEstimator,
    EdgeDevicePipeline,
    EdgePPGMonitor,
    PPGEdgePipeline,
    PRVEstimator,
    RREstimator,
)
from vitalsense5.algorithms.core.preprocessing import estimate_fast_warmup_bpm
from vitalsense5.contracts import (
    ConnectionState,
    Gender,
    PatientRecord,
    SensorState,
    VitalDataPort,
)
from vitalsense5.main import _resolve_vital_adapter


def _synthetic_ppg(duration_sec: float = 60.0, fs: float = 200.0) -> np.ndarray:
    n_samples = int(round(duration_sec * fs))
    period = int(round(fs * 0.8))  # 75 bpm
    t_beat = np.linspace(0.0, 1.0, period, endpoint=False)
    beat = np.exp(-0.5 * ((t_beat - 0.20) / 0.05) ** 2) + 0.35 * np.exp(
        -0.5 * ((t_beat - 0.45) / 0.08) ** 2
    )
    beat = (beat - beat.min()) / (beat.max() - beat.min())
    raw = np.tile(beat, n_samples // period + 2)[:n_samples]
    t = np.linspace(0.0, duration_sec, n_samples, endpoint=False)
    resp = 0.08 * np.sin(2.0 * math.pi * 0.25 * t)
    return (raw + resp) * 250.0 + 10000.0


def test_algorithms_package_imports_and_pipeline_demographics() -> None:
    assert EdgePPGMonitor is PPGEdgePipeline
    assert EdgeDevicePipeline is PPGEdgePipeline
    assert BPEstimator is BPDeployEstimator
    pipeline = PPGEdgePipeline(fs=200.0, use_pure_python=True)
    assert isinstance(pipeline.rr_estimator, RREstimator)
    assert isinstance(pipeline.prv_estimator, PRVEstimator)
    assert isinstance(pipeline.bp_estimator, BPEstimator)
    assert pipeline.bp_algorithm == "blend"

    ppg = _synthetic_ppg(duration_sec=60.0, fs=200.0)
    res_no_demo = pipeline.process_window(ppg, fs=200.0)
    assert res_no_demo["is_valid"] is True
    assert res_no_demo["status"] == "VALID"
    assert res_no_demo["rr"]["is_valid"] is True
    assert res_no_demo["prv"]["is_valid"] is True
    assert res_no_demo["prv"]["hr_bpm"] > 0.0
    assert res_no_demo["bp"]["is_valid"] is True
    assert res_no_demo["bp"]["algorithm"] == "blend"

    res_demo = pipeline.process_window(
        ppg,
        fs=200.0,
        demographics={"age": 62.0, "height": 175.0, "weight": 82.0, "gender": 1.0},
    )
    assert res_demo["is_valid"] is True
    assert res_demo["bp"]["is_valid"] is True
    assert 70.0 <= res_demo["bp"]["sbp_mmHg"] <= 195.0
    assert 45.0 <= res_demo["bp"]["dbp_mmHg"] <= 125.0

    for algo in ("ridge", "xgboost", "blend"):
        pipeline.set_bp_algorithm(algo)
        res_algo = pipeline.process_window(ppg, fs=200.0)
        assert res_algo["bp"]["is_valid"] is True
        assert res_algo["bp"]["algorithm"] == algo


def test_pipeline_reset_and_fast_warmup_bpm() -> None:
    pipeline = PPGEdgePipeline(fs=200.0, rr_enable_smoothing=True)
    ppg = _synthetic_ppg(duration_sec=60.0, fs=200.0)
    res = pipeline.process_window(ppg, fs=200.0)
    assert res["rr"]["is_valid"] is True
    assert pipeline.rr_estimator.previous_rr is not None
    pipeline.reset()
    assert pipeline.rr_estimator.previous_rr is None

    bpm_up = estimate_fast_warmup_bpm(ppg[:1600], fs=200.0)
    assert bpm_up is not None and 70 <= bpm_up <= 80
    ppg_inv = 2.0 * float(np.median(ppg)) - ppg
    bpm_inv = estimate_fast_warmup_bpm(ppg_inv[:1600], fs=200.0)
    assert bpm_inv is not None and 70 <= bpm_inv <= 80


def test_parity_with_edge_deployment_bundle(tmp_path: Path) -> None:
    bundle_zip = Path(__file__).resolve().parents[2] / "edge_deployment_bundle.zip"
    assert bundle_zip.is_file()
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        zf.extractall(tmp_path)

    bundle_dir = str(tmp_path / "edge_deployment_bundle")
    sys.path.insert(0, bundle_dir)
    try:
        from edge_device_pipeline import EdgeDevicePipeline as BundlePipeline  # type: ignore[import-not-found]
        from example_device_integration import generate_synthetic_max30102_ppg  # type: ignore[import-not-found]

        for inverted in (False, True):
            sig = generate_synthetic_max30102_ppg(
                duration_sec=60.0, fs=200.0, hr_bpm=72.0, rr_bpm=15.0, inverted_reflection=inverted
            )
            demo = {"age": 35, "gender": "M", "bmi": 23.5} if inverted else None
            for algo in ("blend", "ridge", "xgboost"):
                ref = BundlePipeline(fs=200.0, bp_algorithm=algo).process_window(sig, demographics=demo)
                opt = PPGEdgePipeline(fs=200.0, bp_algorithm=algo).process_window(sig, demographics=demo)
                for k in ("sbp_mmHg", "dbp_mmHg", "map_mmHg", "pp_mmHg"):
                    assert opt["bp"][k] == pytest.approx(ref["bp"][k], abs=1e-9)
                for k in ("hr_bpm", "mean_ppi", "sdppi", "rmssd", "pppi50", "lf", "hf", "lf_hf_ratio"):
                    assert opt["prv"][k] == pytest.approx(ref["prv"][k], abs=1e-6)
                assert opt["rr"]["is_valid"] == ref["rr"]["is_valid"]
                assert opt["rr"]["rr_bpm"] == pytest.approx(ref["rr"]["rr_bpm"], abs=0.5)
                assert opt["rr"]["confidence"] >= 0.5
    finally:
        if bundle_dir in sys.path:
            sys.path.remove(bundle_dir)
        for mod_name in list(sys.modules):
            if mod_name == "Models_v2" or mod_name.startswith("Models_v2.") or mod_name in (
                "edge_device_pipeline",
                "example_device_integration",
            ):
                sys.modules.pop(mod_name, None)


def test_pipeline_rejects_edge_cases() -> None:
    pipeline = PPGEdgePipeline(fs=200.0, use_pure_python=True)
    assert pipeline.process_window(None)["is_valid"] is False  # type: ignore[arg-type]
    assert pipeline.process_window(np.array([], dtype=np.float64))["is_valid"] is False
    assert pipeline.process_window(np.full(12000, 1000.0))["status"] == "INVALID_FLATLINE"
    short_non_flat = np.sin(np.linspace(0.0, 10.0, 100))
    assert pipeline.process_window(short_non_flat)["status"].startswith("INVALID_SHORT_BUFFER")
    bad = _synthetic_ppg(10.0, 200.0)
    bad[10] = float("nan")
    assert pipeline.process_window(bad)["status"].startswith("INVALID_NON_FINITE")


def test_patient_record_to_demographics_mapping() -> None:
    assert patient_record_to_demographics(None) is None
    male = PatientRecord(
        patient_id="p1",
        name="Budi",
        age=52,
        height_cm=172,
        weight_kg=74,
        gender=Gender.MALE,
    )
    female = PatientRecord(
        patient_id="p2",
        name="Siti",
        age=41,
        height_cm=160,
        weight_kg=56,
        gender=Gender.FEMALE,
    )
    assert patient_record_to_demographics(male) == {
        "age": 52.0,
        "height": 172.0,
        "weight": 74.0,
        "gender": 1.0,
    }
    assert patient_record_to_demographics(female) == {
        "age": 41.0,
        "height": 160.0,
        "weight": 56.0,
        "gender": 0.0,
    }


def test_serial_adapter_ndjson_channels_spo2_pi_and_demographics() -> None:
    store = InMemoryPatientStore()
    active = store.get_active_patient()
    assert active is not None

    captured_demographics: list[dict[str, float] | None] = []

    class _SpyPipeline(PPGEdgePipeline):
        def process_window(self, ppg_buffer, fs=None, demographics=None):
            captured_demographics.append(demographics)
            return super().process_window(ppg_buffer, fs=fs, demographics=demographics)

    adapter = SerialVitalAdapter(
        port="/dev/ttyAMA0",
        baudrate=460800,
        sample_rate_hz=200.0,
        window_seconds=60.0,
        patient_store=store,
        pipeline=_SpyPipeline(fs=200.0, use_pure_python=True),
    )
    assert isinstance(adapter, VitalDataPort)

    # Telemetry packet updates battery and connection status
    adapter.ingest_ndjson_line(
        json.dumps(
            {
                "type": "t",
                "up": 10,
                "src": "clip",
                "clip": 1,
                "ob": 1,
                "f": 1,
                "v": 8.12,
                "i": 320.0,
                "soc": 86,
                "chg": 1,
                "drp": 0,
            }
        )
    )
    status = adapter.device_status()
    assert status.uart_state == ConnectionState.CONNECTED
    assert status.esp32_state == ConnectionState.CONNECTED
    assert status.battery_percent == 86
    assert status.battery_voltage == pytest.approx(8.12)
    assert status.is_charging is True
    assert "clip" in status.status_message

    # Feed 60s @ 200 Hz (12000 samples): IR is pulsatile, Red is distinct so we verify Red drives display
    ir_sig = _synthetic_ppg(duration_sec=60.0, fs=200.0)
    for idx, ir_val in enumerate(ir_sig):
        r_val = 90000.0 + 400.0 * math.sin(2.0 * math.pi * 1.2 * (idx / 200.0))
        adapter.ingest_ndjson_line(
            json.dumps(
                {
                    "type": "s",
                    "seq": idx,
                    "ts": idx * 5,
                    "r": int(round(r_val)),
                    "ir": int(round(ir_val)),
                    "src": "clip",
                    "f": 1,
                }
            )
        )

    batch = adapter.pop_waveform_samples()
    assert batch.sample_rate_hz == 200.0
    assert len(batch.samples) == 2000  # 10s display queue maxlen @ 200 Hz
    assert all(-1.0 <= s <= 1.0 for s in batch.samples)
    assert max(batch.samples) > 0.2
    assert min(batch.samples) < -0.2

    # Run inference and verify demographics forwarded & SpO2/PI remain None
    assert adapter.run_inference_once() is True
    assert len(captured_demographics) == 1
    assert captured_demographics[0] == patient_record_to_demographics(active)

    vitals = adapter.latest_vitals()
    assert vitals.spo2_percent is None
    assert vitals.pi_percent is not None and vitals.pi_percent > 0.0
    assert vitals.rr_brpm is not None
    assert vitals.prv_rmssd_ms is not None
    assert vitals.prv_mean_ms is not None and vitals.prv_mean_ms > 0.0
    assert vitals.prv_sdnn_ms is not None
    assert vitals.prv_pnn50_pct is not None
    assert vitals.prv_lf_ms2 is not None
    assert vitals.prv_hf_ms2 is not None
    assert vitals.prv_lf_hf_ratio is not None
    assert vitals.bp_sys_mmhg is not None
    assert vitals.bp_dia_mmhg is not None
    assert vitals.bpm is not None


def test_serial_adapter_finger_off_and_heartbeat_timeout() -> None:
    adapter = SerialVitalAdapter(
        sample_rate_hz=200.0,
        window_seconds=10.0,
        heartbeat_timeout_s=0.5,
    )
    adapter.ingest_ndjson_line('{"type":"s","seq":1,"ts":5,"r":90000,"ir":120000,"src":"onboard","f":1}')
    assert adapter.device_status().uart_state == ConnectionState.CONNECTED

    # A single 1 Hz telemetry f=0 while sample packets are streaming must NOT bypass 250ms debounce
    adapter.ingest_ndjson_line('{"type":"t","up":12,"src":"onboard","f":0,"v":7.9,"soc":75,"chg":0}')
    assert adapter.device_status().sensor_state != SensorState.FINGER_OFF

    # 250ms (50 samples @ 200 Hz) of f=0 sample packets triggers FINGER_OFF and clears waveform queue
    for seq in range(2, 52):
        adapter.ingest_ndjson_line(
            f'{{"type":"s","seq":{seq},"ts":{seq * 5},"r":1000,"ir":1000,"src":"onboard","f":0}}'
        )
    assert adapter.device_status().sensor_state == SensorState.FINGER_OFF
    assert adapter.pop_waveform_samples().samples == []
    assert adapter.latest_vitals().bp_sys_mmhg is None

    # Malformed JSON is ignored safely
    adapter.ingest_ndjson_line("{not-valid-json")

    # Wait past heartbeat timeout -> DISCONNECTED
    time.sleep(0.6)
    status = adapter.device_status()
    assert status.uart_state == ConnectionState.DISCONNECTED
    assert status.esp32_state == ConnectionState.DISCONNECTED


def test_resolve_vital_adapter_never_falls_back_to_mock_when_serial_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryPatientStore()
    monkeypatch.delenv("VITALSENSE5_SERIAL", raising=False)
    adapter = _resolve_vital_adapter(
        patient_store=store,
        use_serial=True,
        serial_port="/nonexistent/ttyAMA0_missing",
    )
    assert isinstance(adapter, SerialVitalAdapter)

    adapter_default = _resolve_vital_adapter(
        patient_store=store,
        use_serial=None,
        serial_port="/nonexistent/ttyAMA0_missing",
    )
    assert isinstance(adapter_default, MockVitalDataAdapter)


def test_serial_adapter_background_threads_and_malformed_finger_field() -> None:
    ir_sig = _synthetic_ppg(duration_sec=60.0, fs=200.0)
    lines: list[bytes] = [
        b'{"type":"t","up":1,"src":"clip","f":1,"v":8.1,"soc":90,"chg":0}\n',
        b'{"type":"s","seq":0,"ts":0,"r":90000,"ir":10000,"src":"clip","f":null}\n',
        b'{"type":"s","seq":1,"ts":5,"r":90010,"ir":10010,"src":"clip","f":"bad"}\n',
    ]
    for idx, ir_val in enumerate(ir_sig, start=2):
        r_val = 90000.0 + 400.0 * math.sin(2.0 * math.pi * 1.2 * (idx / 200.0))
        lines.append(
            (
                json.dumps(
                    {
                        "type": "s",
                        "seq": idx,
                        "ts": idx * 5,
                        "r": int(round(r_val)),
                        "ir": int(round(ir_val)),
                        "src": "clip",
                        "f": 1,
                    }
                )
                + "\n"
            ).encode("utf-8")
        )

    class _FakeSerial:
        def __init__(self) -> None:
            self._idx = 0
            self.closed = False

        def reset_input_buffer(self) -> None:
            return None

        def readline(self) -> bytes:
            if self.closed:
                return b""
            if self._idx < len(lines):
                line = lines[self._idx]
                self._idx += 1
                return line
            time.sleep(0.1)
            return b'{"type":"t","up":2,"src":"clip","f":1,"v":8.1,"soc":90,"chg":0}\n'

        def close(self) -> None:
            self.closed = True

    created: list[_FakeSerial] = []

    def _factory(port: str, baudrate: int, timeout: float = 0.5) -> _FakeSerial:
        conn = _FakeSerial()
        created.append(conn)
        return conn

    adapter = SerialVitalAdapter(
        sample_rate_hz=200.0,
        window_seconds=60.0,
        inference_interval_s=0.5,
        heartbeat_timeout_s=2.0,
        serial_factory=_factory,
    )
    adapter.start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            vitals = adapter.latest_vitals()
            if vitals.rr_brpm is not None and vitals.bp_sys_mmhg is not None:
                break
            time.sleep(0.05)
        status = adapter.device_status()
        assert status.uart_state == ConnectionState.CONNECTED
        assert status.battery_percent == 90
        vitals = adapter.latest_vitals()
        assert vitals.rr_brpm is not None
        assert vitals.bp_sys_mmhg is not None
        assert vitals.spo2_percent is None
        assert vitals.pi_percent is not None and vitals.pi_percent > 0.0
        batch = adapter.pop_waveform_samples()
        assert len(batch.samples) > 0
    finally:
        adapter.stop()

    assert len(created) == 1
    assert created[0].closed is True


def test_serial_vital_adapter_tracks_sensor_source_and_finger_status() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, heartbeat_timeout_s=0.5)
    assert adapter.device_status().sensor_source == "none"

    adapter.ingest_ndjson_line(
        '{"type":"s","seq":1,"ts":10,"r":100000,"ir":120000,"src":"onboard","f":1}'
    )
    st = adapter.device_status()
    assert st.sensor_source == "onboard"
    assert st.sensor_state != SensorState.FINGER_OFF

    # Telemetry f=0 triggers FINGER_OFF once sample stream is idle (>0.5s since last "s")
    adapter._last_sample_packet_time = time.monotonic() - 1.0  # noqa: SLF001
    adapter.ingest_ndjson_line(
        '{"type":"t","up":5,"src":"clip","clip":1,"ob":1,"f":0,"v":8.1,"i":100,"soc":90,"chg":0,"drp":0}'
    )
    st = adapter.device_status()
    assert st.sensor_source == "clip"
    assert st.sensor_state == SensorState.FINGER_OFF

    adapter._last_packet_time = time.monotonic() - 1.0  # noqa: SLF001
    st = adapter.device_status()
    assert st.uart_state == ConnectionState.DISCONNECTED
    assert st.sensor_source == "none"


def test_serial_adapter_auto_detects_actual_fs_from_timestamps() -> None:
    """A 100 Hz stream (10 ms/sample) fed into a nominal 200 Hz adapter reports 80 bpm (not 160) & ~16 brpm."""
    from vitalsense5.algorithms.core.preprocessing import estimate_effective_sample_rate

    assert estimate_effective_sample_rate(np.arange(0, 1000, 10, dtype=np.int64), nominal_fs=200.0) == pytest.approx(100.0)
    assert estimate_effective_sample_rate(np.zeros(50, dtype=np.int64), nominal_fs=200.0) == 200.0

    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=60.0, calibration_seconds=20.0)
    fs_true = 100.0
    duration_sec = 60.0
    n_samples = int(duration_sec * fs_true)
    t = np.arange(n_samples, dtype=np.float64) / fs_true
    period_s = 60.0 / 80.0  # 80 BPM
    phase = (t / period_s) % 1.0
    pulse = np.exp(-0.5 * ((phase - 0.20) / 0.05) ** 2) + 0.35 * np.exp(-0.5 * ((phase - 0.45) / 0.08) ** 2)
    pulse = (pulse - pulse.min()) / (pulse.max() - pulse.min())
    resp = 0.08 * np.sin(2.0 * math.pi * (16.0 / 60.0) * t)  # 16 brpm
    ir_sig = 100000.0 - (pulse + resp) * 2000.0  # inverted reflected IR

    # 1. During calibration (10s < 20s), ALL vitals remain blank
    for i in range(1000):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": i, "ts": i * 10, "r": 90000, "ir": int(round(ir_sig[i])), "src": "clip", "f": 1})
        )
    assert adapter.run_inference_once() is False
    warm_vitals = adapter.latest_vitals()
    assert warm_vitals.bpm is None
    assert warm_vitals.spo2_percent is None
    assert warm_vitals.pi_percent is None
    assert warm_vitals.rr_brpm is None
    assert warm_vitals.prv_rmssd_ms is None
    assert warm_vitals.bp_sys_mmhg is None
    assert warm_vitals.bp_dia_mmhg is None

    # 2. Full 60s window (6000 samples @ 100 Hz)
    for i in range(1000, n_samples):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": i, "ts": i * 10, "r": 90000, "ir": int(round(ir_sig[i])), "src": "clip", "f": 1})
        )
    assert adapter.run_inference_once() is True
    full_vitals = adapter.latest_vitals()
    assert full_vitals.bpm is not None and 75 <= full_vitals.bpm <= 85
    assert full_vitals.rr_brpm is not None and 14.0 <= full_vitals.rr_brpm <= 18.0


def test_estimate_effective_sample_rate_handles_burst_timestamps() -> None:
    """Samples drained in the same ms burst (dt == 0) must not halve estimated fs."""
    from vitalsense5.algorithms.core.preprocessing import estimate_effective_sample_rate

    ts_burst2 = np.repeat(np.arange(0, 60000, 10, dtype=np.int64), 2)
    assert estimate_effective_sample_rate(ts_burst2, nominal_fs=200.0) == pytest.approx(200.0, abs=0.5)
    assert estimate_effective_sample_rate(np.zeros(50, dtype=np.int64), nominal_fs=200.0) == 200.0


def test_rr_estimator_mayer_wave_immunity_and_bradypnea_extension() -> None:
    """
    Strong 0.14 Hz (8.4 brpm) Mayer-wave interference must not pull 16/18/20 brpm down to ~10 brpm,
    while clean multi-channel 9.0 brpm (0.15 Hz) slow breathing is still accepted via the extension.
    """
    fs = 200.0
    duration_sec = 60.0
    t = np.arange(int(duration_sec * fs), dtype=np.float64) / fs
    pipe = PPGEdgePipeline(fs=fs)

    def _synth_ppg(true_rr_bpm: float, mayer_gain: float) -> np.ndarray:
        f_resp = true_rr_bpm / 60.0
        inst_hr = (
            1.25
            + 0.045 * np.sin(2.0 * np.pi * f_resp * t)
            + mayer_gain * 0.045 * np.sin(2.0 * np.pi * 0.14 * t)
        )
        phase = 2.0 * np.pi * np.cumsum(inst_hr) / fs
        u = (phase % (2.0 * np.pi)) / (2.0 * np.pi)
        cardiac = np.exp(-0.5 * ((u - 0.20) / 0.055) ** 2) + 0.35 * np.exp(-0.5 * ((u - 0.45) / 0.08) ** 2)
        riav_mod = (
            1.0
            + 0.05 * np.sin(2.0 * np.pi * f_resp * t)
            + mayer_gain * 0.05 * np.sin(2.0 * np.pi * 0.14 * t)
        )
        riiv_mod = (
            0.07 * np.sin(2.0 * np.pi * f_resp * t)
            + mayer_gain * 0.09 * np.sin(2.0 * np.pi * 0.14 * t)
        )
        return 100000.0 + 1200.0 * (cardiac * riav_mod + riiv_mod)

    for true_rr in (16.0, 18.0, 20.0):
        res = pipe.process_window(_synth_ppg(true_rr, mayer_gain=1.0), fs=fs)
        rr = res["rr"]
        assert rr["is_valid"] is True
        assert abs(rr["rr_bpm"] - true_rr) <= 1.5, f"true={true_rr}, got={rr}"

    slow_res = pipe.process_window(_synth_ppg(9.0, mayer_gain=0.0), fs=fs)
    slow_rr = slow_res["rr"]
    assert slow_rr["is_valid"] is True
    assert 7.5 <= slow_rr["rr_bpm"] <= 10.5, f"expected ~9.0 brpm, got={slow_rr}"


def test_serial_adapter_60s_calibration_and_per_output_cadences() -> None:
    """Default calibration is 60s (blank during calibration), with 3s PRV/PR/SpO2/PI, 5s RR, and 10s BP cadences."""
    adapter = SerialVitalAdapter(sample_rate_hz=200.0)
    assert adapter._calibration_seconds == 60.0
    assert adapter._prv_interval_s == 3.0
    assert adapter._rr_interval_s == 5.0
    assert adapter._bp_interval_s == 10.0
    assert adapter._oximetry_interval_s == 3.0

    # At t=0 (initial run), all 4 groups are due
    assert adapter._due_outputs(100.0) == (True, True, True, True)

    adapter._last_prv_run = 100.0
    adapter._last_rr_run = 100.0
    adapter._last_bp_run = 100.0
    adapter._last_oximetry_run = 100.0

    assert adapter._due_outputs(102.5) == (False, False, False, False)
    assert adapter._due_outputs(103.0) == (True, False, False, True)
    assert adapter._due_outputs(105.0) == (True, True, False, True)
    assert adapter._due_outputs(110.0) == (True, True, True, True)

    # Mark UART connected so latest_vitals() exposes cached snapshot values
    adapter.ingest_ndjson_line(
        json.dumps({"type": "t", "up": 60, "src": "clip", "clip": 1, "ob": 0, "f": 1, "v": 8.0, "i": 100.0, "soc": 80, "chg": 0, "drp": 0})
    )

    # Verify selective updates preserve previous values for skipped outputs
    adapter._apply_pipeline_result(
        {
            "is_valid": True,
            "sqi": {"status": "VALID", "relative_power": 0.9},
            "total_latency_ms": 10.0,
            "prv": {"is_valid": True, "mean_ppi": 750.0, "rmssd": 42.0, "sdppi": 55.0, "pppi50": 12.0, "lf": 100.0, "hf": 80.0, "lf_hf_ratio": 1.25},
            "rr": {"is_valid": True, "rr_bpm": 15.0},
            "bp": {"is_valid": True, "sbp_mmHg": 118.0, "dbp_mmHg": 76.0},
        },
        pi_percent=2.4,
        spo2_percent=98.0,
        update_prv=True,
        update_rr=True,
        update_bp=True,
        update_oximetry=True,
    )
    v1 = adapter.latest_vitals()
    assert v1.bpm == 80 and v1.prv_rmssd_ms == 42.0 and v1.rr_brpm == 15.0
    assert v1.bp_sys_mmhg == 118 and v1.bp_dia_mmhg == 76
    assert v1.pi_percent == 2.4 and v1.spo2_percent == 98.0

    # Update only PRV/PR & oximetry (3s tick): RR and BP must be preserved
    adapter._apply_pipeline_result(
        {
            "is_valid": True,
            "sqi": {"status": "VALID", "relative_power": 0.9},
            "total_latency_ms": 6.0,
            "prv": {"is_valid": True, "mean_ppi": 800.0, "rmssd": 48.0, "sdppi": 60.0, "pppi50": 14.0, "lf": 110.0, "hf": 85.0, "lf_hf_ratio": 1.29},
            "rr": {"is_valid": False, "status": "SKIPPED"},
            "bp": {"is_valid": False, "status": "SKIPPED"},
        },
        pi_percent=2.6,
        spo2_percent=99.0,
        update_prv=True,
        update_rr=False,
        update_bp=False,
        update_oximetry=True,
    )
    v2 = adapter.latest_vitals()
    assert v2.bpm == 75 and v2.prv_rmssd_ms == 48.0
    assert v2.pi_percent == 2.6 and v2.spo2_percent == 99.0
    assert v2.rr_brpm == 15.0
    assert v2.bp_sys_mmhg == 118 and v2.bp_dia_mmhg == 76
