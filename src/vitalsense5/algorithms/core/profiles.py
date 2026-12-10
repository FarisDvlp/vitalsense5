"""
Sensor Profile Configurations for Dual-Hardware Operation (`Models_v2`).

Defines explicit DSP and SQI contracts separating:
1. `MAX30102Profile`: Real-world edge hardware (200 Hz raw optical DC+AC PPG,
   strict physiological Perfusion Index [0.2%, 20.0%], full 5-RIV respiratory fusion).
2. `PM6100Profile`: Clinical reference benchmark monitor (`Data Uji*`, 200 Hz
   AC-coupled/AGC-clamped PPG, bypasses PI upper bound, timing-first RR fusion).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Mapping, Tuple, Union


def _freeze_weights(weights: Mapping[str, float]) -> Mapping[str, float]:
    return MappingProxyType({str(k): float(v) for k, v in weights.items()})


@dataclass(frozen=True)
class SensorProfile:
    """Immutable configuration profile governing SQI, conditioning, and fusion."""

    name: str
    fs: float = 200.0
    enforce_pi_upper: bool = True
    pi_min: float = 0.2
    pi_max: float = 20.0
    is_agc_clamped: bool = False
    min_skewness: float = 0.05
    min_cardiac_power: float = 0.50
    max_rail_clip_ratio: float = 0.15
    max_flatline_sec: float = 1.0
    beat_template_min_corr: float = 0.80
    resp_band_hz: tuple[float, float] = (0.15, 0.55)
    resp_high_pnr_lowcut_hz: float = 0.10
    artifact_notch_bands_hz: Tuple[Tuple[float, float], ...] = ()
    rr_weights: Mapping[str, float] = field(
        default_factory=lambda: _freeze_weights(
            {
                "RIFV": 0.30,
                "RPWV": 0.20,
                "RIAV": 0.20,
                "RIIV": 0.20,
                "RISSDV": 0.10,
            }
        )
    )

    def __call__(self, **overrides: Any) -> "SensorProfile":
        """Allow calling a profile instance like a constructor with optional overrides."""
        if not overrides:
            return self
        if "rr_weights" in overrides and not isinstance(overrides["rr_weights"], MappingProxyType):
            overrides["rr_weights"] = _freeze_weights(overrides["rr_weights"])
        if "artifact_notch_bands_hz" in overrides:
            overrides["artifact_notch_bands_hz"] = tuple(
                (float(b[0]), float(b[1])) for b in overrides["artifact_notch_bands_hz"]
            )
        return replace(self, **overrides)


MAX30102Profile = SensorProfile(
    name="max30102",
    fs=200.0,
    enforce_pi_upper=True,
    pi_min=0.2,
    pi_max=20.0,
    is_agc_clamped=False,
    min_skewness=0.05,
    min_cardiac_power=0.50,
    max_rail_clip_ratio=0.15,
    max_flatline_sec=1.0,
    beat_template_min_corr=0.80,
    resp_band_hz=(0.15, 0.60),
    resp_high_pnr_lowcut_hz=0.10,
    artifact_notch_bands_hz=(),
    rr_weights=_freeze_weights(
        {
            "RIFV": 0.30,
            "RPWV": 0.20,
            "RIAV": 0.20,
            "RIIV": 0.20,
            "RISSDV": 0.10,
        }
    ),
)

PM6100Profile = SensorProfile(
    name="pm6100",
    fs=200.0,
    enforce_pi_upper=False,
    pi_min=0.1,
    pi_max=250.0,
    is_agc_clamped=True,
    min_skewness=0.05,
    min_cardiac_power=0.50,
    max_rail_clip_ratio=0.15,
    max_flatline_sec=1.0,
    beat_template_min_corr=0.80,
    resp_band_hz=(0.15, 0.55),
    resp_high_pnr_lowcut_hz=0.15,
    artifact_notch_bands_hz=((0.385, 0.435),),
    rr_weights=_freeze_weights(
        {
            "RIFV": 0.65,
            "RPWV": 0.25,
            "RIAV": 0.05,
            "RIIV": 0.05,
            "RISSDV": 0.00,
        }
    ),
)

_PROFILE_REGISTRY = {
    "max30102": MAX30102Profile,
    "pm6100": PM6100Profile,
}


def get_sensor_profile(
    profile: Union[str, SensorProfile, None] = "max30102",
) -> SensorProfile:
    """Resolve a sensor profile from a string identifier or SensorProfile instance."""
    if profile is None:
        return MAX30102Profile
    if isinstance(profile, SensorProfile):
        return profile
    key = str(profile).strip().lower()
    if key not in _PROFILE_REGISTRY:
        raise ValueError(
            f"Unknown sensor profile '{profile}'. Expected one of {list(_PROFILE_REGISTRY.keys())}."
        )
    return _PROFILE_REGISTRY[key]


__all__ = [
    "SensorProfile",
    "MAX30102Profile",
    "PM6100Profile",
    "get_sensor_profile",
]
