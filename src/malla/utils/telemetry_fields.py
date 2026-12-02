"""Display metadata for every telemetry field a node can report.

Malla reads TELEMETRY_APP packets by reflecting over the protobuf schema, not
by a fixed field list, so a sensor added to the firmware (or a node reporting
an unusual combination) shows up without code changes. This module supplies
only the presentation layer: the unit and coarse chart group for each field,
plus a human label for the packet-detail rows.

Units mirror the upstream ``meshtastic/telemetry.proto`` comments. Fields with
no entry here still appear (unit-less, ``other`` group, name-derived label), so
an unknown-but-present field is never dropped the way a hard-coded allowlist
would drop it.
"""

from __future__ import annotations

from typing import Any

# (sub_message, field) -> (unit, chart group)
FIELD_META: dict[tuple[str, str], tuple[str, str]] = {}


def _add(sub_message: str, group: str, fields: dict[str, str]) -> None:
    for field, unit in fields.items():
        FIELD_META[(sub_message, field)] = (unit, group)


# Weather station / environment sensors.
_add(
    "environment_metrics",
    "environment",
    {
        "temperature": "°C",
        "relative_humidity": "%",
        "barometric_pressure": "hPa",
        "gas_resistance": "MΩ",
        "iaq": "",
        "lux": "lx",
        "white_lux": "lx",
        "ir_lux": "lx",
        "uv_lux": "lx",
        "distance": "mm",
        "weight": "kg",
        "radiation": "µR/h",
    },
)

# Wind and rain share the weather group but their own chart (units differ
# wildly from the rest of the environment block: ° vs m/s vs mm).
_add(
    "environment_metrics",
    "weather",
    {
        "wind_speed": "m/s",
        "wind_gust": "m/s",
        "wind_lull": "m/s",
        "wind_direction": "°",
        "rainfall_1h": "mm",
        "rainfall_24h": "mm",
    },
)

# Voltage/current measured by the environment board; superseded by
# power_metrics in Meshtastic 3.x but still reported by 2.x firmware.
_add(
    "environment_metrics",
    "power",
    {
        "voltage": "V",
        "current": "A",
    },
)

_add(
    "environment_metrics",
    "soil",
    {
        "soil_moisture": "%",
        "soil_temperature": "°C",
    },
)

# Multi-channel ADC inputs (volts) and one-wire temperature probes (°C).
_add(
    "environment_metrics",
    "environment",
    {f"one_wire_temperature_ch{i}": "°C" for i in range(8)},
)
_add(
    "environment_metrics",
    "environment",
    {f"adc_voltage_ch{i}": "V" for i in range(8)},
)

_add(
    "environment_metrics",
    "weather",
    {
        "lightning_strike_count_1h": "",
        "lightning_distance_km": "km",
    },
)

# On-board device health.
_add(
    "device_metrics",
    "power",
    {"battery_level": "%", "voltage": "V"},
)
_add(
    "device_metrics",
    "channel",
    {"channel_utilization": "%", "air_util_tx": "%"},
)
_add("device_metrics", "system", {"uptime_seconds": "s"})

# Particle, CO2, VOC and formaldehyde sensors.
_add(
    "air_quality_metrics",
    "air_quality",
    {
        "pm10_standard": "µg/m³",
        "pm25_standard": "µg/m³",
        "pm100_standard": "µg/m³",
        "pm40_standard": "µg/m³",
        "pm10_environmental": "µg/m³",
        "pm25_environmental": "µg/m³",
        "pm100_environmental": "µg/m³",
        "particles_03um": "#/0.1L",
        "particles_05um": "#/0.1L",
        "particles_10um": "#/0.1L",
        "particles_25um": "#/0.1L",
        "particles_40um": "#/0.1L",
        "particles_50um": "#/0.1L",
        "particles_100um": "#/0.1L",
        "particles_tps": "µm",
        "co2": "ppm",
        "co2_temperature": "°C",
        "co2_humidity": "%",
        "form_formaldehyde": "ppb",
        "form_humidity": "%",
        "form_temperature": "°C",
        "pm_temperature": "°C",
        "pm_humidity": "%",
        "pm_voc_idx": "",
        "pm_nox_idx": "",
        "pm_status_flags": "",
    },
)

# INA3221-style multi-channel power monitors. Current is reported in mA.
_add(
    "power_metrics",
    "power",
    {
        **{f"ch{i}_voltage": "V" for i in range(1, 9)},
        **{f"ch{i}_current": "mA" for i in range(1, 9)},
    },
)

# Soil and water probe chemistry.
_add(
    "soil_water_metrics",
    "soil",
    {
        "soil_ph": "",
        "ph": "",
        "electrical_conductivity": "mS/cm",
        "salinity": "mg/L",
        "nitrogen": "mg/kg",
        "phosphorus": "mg/kg",
        "potassium": "mg/kg",
        "dissolved_oxygen": "mg/L",
        "orp": "mV",
        "chemical_oxygen_demand": "mg/L",
        "biochemical_oxygen_demand": "mg/L",
        "turbidity": "NTU",
        "nitrate": "ppm",
        "ammonium": "ppm",
        "solar_irradiance": "W/m²",
    },
)

# Wearable / medical telemetry.
_add(
    "health_metrics",
    "health",
    {"heart_bpm": "bpm", "spO2": "%", "temperature": "°C"},
)

# Node self-reported network statistics.
_add(
    "local_stats",
    "radio",
    {
        "channel_utilization": "%",
        "air_util_tx": "%",
        "noise_floor": "dBm",
        "uptime_seconds": "s",
        "heap_total_bytes": "B",
        "heap_free_bytes": "B",
        "num_packets_tx": "",
        "num_packets_rx": "",
        "num_packets_rx_bad": "",
        "num_rx_dupe": "",
        "num_tx_relay": "",
        "num_tx_relay_canceled": "",
        "num_tx_dropped": "",
        "num_online_nodes": "",
        "num_total_nodes": "",
    },
)

_add(
    "traffic_management_stats",
    "radio",
    {
        "packets_inspected": "",
        "position_dedup_drops": "",
        "nodeinfo_cache_hits": "",
        "rate_limit_drops": "",
        "unknown_packet_drops": "",
        "hop_exhausted_packets": "",
        "router_hops_preserved": "",
    },
)

# Host / gateway process metrics (the "Host metrics" payload preview).
_add(
    "host_metrics",
    "host",
    {
        "uptime_seconds": "s",
        "freemem_bytes": "B",
        "diskfree1_bytes": "B",
        "diskfree2_bytes": "B",
        "diskfree3_bytes": "B",
        "load1": "",
        "load5": "",
        "load15": "",
        "user_string": "",
    },
)


# Packet-detail section titles, in the order sections are shown. Variants not
# listed still render (title derived from the message name), so a firmware
# variant newer than this table is never hidden.
VARIANT_TITLES: dict[str, str] = {
    "device_metrics": "Device Metrics",
    "environment_metrics": "Environment Metrics",
    "air_quality_metrics": "Air Quality Metrics",
    "power_metrics": "Power Metrics",
    "soil_water_metrics": "Soil / Water Metrics",
    "health_metrics": "Health Metrics",
    "host_metrics": "Host Metrics",
    "local_stats": "Local Stats",
    "traffic_management_stats": "Traffic Management",
}


def telemetry_rows(telemetry: Any) -> list[dict[str, Any]]:
    """Packet-detail rows for every variant and field the packet reports.

    Returns one ``{"title", "sub_message", "fields"}`` block per populated
    variant, in schema order. Each field is ``{"label", "text"}`` with the
    value already formatted for display, so the template renders rows without
    knowing any sensor name, unit or format.
    """
    blocks: list[dict[str, Any]] = []
    for sub_field, sub_value in telemetry.ListFields():
        if sub_field.name == "time" or sub_field.message_type is None:
            continue
        fields: list[dict[str, Any]] = []
        for field, value in sub_value.ListFields():
            unit = FIELD_META.get((sub_field.name, field.name), ("", ""))[0]
            values = list(value) if field.is_repeated else [value]
            for item in values:
                fields.append(
                    {
                        "field": field.name,
                        "label": field_label(field.name),
                        "text": _format_value(item, unit),
                    }
                )
        if fields:
            blocks.append(
                {
                    "title": VARIANT_TITLES.get(
                        sub_field.name, field_label(sub_field.name)
                    ),
                    "sub_message": sub_field.name,
                    "fields": fields,
                }
            )
    # Keep the canonical section order even if ListFields order ever changes.
    order = {name: i for i, name in enumerate(VARIANT_TITLES)}
    blocks.sort(key=lambda b: order.get(b["sub_message"], len(order)))
    return blocks


def _format_value(value: Any, unit: str) -> str:
    """Compact display text: ints verbatim, floats to 4 significant digits."""
    if isinstance(value, str):
        return value
    if float(value).is_integer() and abs(value) < 1e6:
        text = str(int(value))
    else:
        text = f"{value:.4g}"
    return f"{text} {unit}" if unit else text


# Fields whose plain title-casing reads wrong (sensor part numbers, units
# embedded in the name). Keyed by field name; shared across variants.
_LABEL_OVERRIDES: dict[str, str] = {
    "iaq": "IAQ",
    "co2": "CO2",
    "pm10_standard": "PM1.0 (standard)",
    "pm25_standard": "PM2.5 (standard)",
    "pm40_standard": "PM4.0 (standard)",
    "pm100_standard": "PM10.0 (standard)",
    "pm10_environmental": "PM1.0 (environmental)",
    "pm25_environmental": "PM2.5 (environmental)",
    "pm100_environmental": "PM10.0 (environmental)",
    "pm_voc_idx": "PM VOC Index",
    "pm_nox_idx": "PM NOx Index",
    "pm_status_flags": "PM Status Flags",
    "heart_bpm": "Heart Rate",
    "soil_ph": "Soil pH",
    "ph": "pH",
}

# Word-level spellings that title-casing would get wrong: adc_voltage_ch3 ->
# "ADC Voltage Ch3", co2_temperature -> "CO2 Temperature".
_ACRONYMS: dict[str, str] = {
    "adc": "ADC",
    "co2": "CO2",
    "iaq": "IAQ",
    "ir": "IR",
    "nox": "NOx",
    "orp": "ORP",
    "pm": "PM",
    "spO2": "SpO2",
    "uv": "UV",
    "voc": "VOC",
}


def field_label(field: str) -> str:
    """Human label for a telemetry field: ``wind_speed`` -> ``Wind Speed``."""
    if field in _LABEL_OVERRIDES:
        return _LABEL_OVERRIDES[field]
    words = field.replace("_", " ").split()
    return " ".join(_ACRONYMS.get(w, w[:1].upper() + w[1:]) for w in words)


def series_meta(sub_message: str, field: str) -> tuple[str, str, str]:
    """``(series_key, unit, group)`` for one protobuf field.

    The series key is the field name; it is unique across sub-messages because
    a Telemetry packet carries exactly one variant (the ``payload_variant``
    oneof), so ``environment_metrics.voltage`` and ``device_metrics.voltage``
    never coexist in one packet.
    """
    unit, group = FIELD_META.get((sub_message, field), ("", "other"))
    return field, unit, group
