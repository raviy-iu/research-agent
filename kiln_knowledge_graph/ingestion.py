"""
kiln_knowledge_graph/ingestion.py -- Parse kiln_rules.json and extract
equipment, sub-parts, and sensor tags from parameter naming conventions.

Public API:
    load_rules(path)                  -> list of parsed rule dicts
    extract_equipment_subpart(param)  -> (equipment, subpart_key | None, subpart_label | None)
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Equipment prefix mapping (longest-match-first ordering is handled in code)
# ---------------------------------------------------------------------------
EQUIPMENT_PREFIXES: dict[str, str] = {
    "PREHEATER": "Preheater",
    "PHFANFAN": "PH Fan",
    "PHFAN": "PH Fan",
    "PH": "Preheater",
    "KILN_GB": "Kiln Gearbox",
    "KILN_ROLLER_BEARING": "Kiln",
    "KILN_COAL_CONVEYING": "Kiln",
    "KILN_I_L_ANALY": "Kiln",
    "KILN": "Kiln",
    "CALCINER": "Calciner",
    "CALC": "Calciner",
    "CLINKER": "Cooler",
    "COOLER": "Cooler",
    "STRING": "Cyclone",
    "ESP": "ESP",
    "FUEL": "Fuel System",
    "GB": "Kiln Gearbox",
    "JET_AIR_BLOWER": "Cooler",
    "JET": "Cooler",
    "PC_COAL_CONVEYING_BLOWER": "PC Coal System",
    "PC_ROTARY": "PC Coal System",
    "PC": "PC Coal System",
    "SCL_LINE_2_COAL_MILL": "Lab Quality",
    "SCL_LINE_2_RAW_MEAL": "Lab Quality",
    "SCL": "Lab Quality",
    "TOTAL": "System",
}

# Sorted by key length descending for longest-match-first
_SORTED_PREFIXES = sorted(EQUIPMENT_PREFIXES.items(), key=lambda x: len(x[0]), reverse=True)

# ---------------------------------------------------------------------------
# Sub-part keyword mapping
# ---------------------------------------------------------------------------
SUBPART_KEYWORDS: list[tuple[str, str]] = [
    ("COAL_CONVEYING_BLOWER", "Coal Conveying Blower"),
    ("ROTARY_VALUE_FEEDER", "Rotary Valve Feeder"),
    ("ROLLER_BEARING", "Roller Bearing"),
    ("MOTOR_BEARING", "Motor Bearing"),
    ("FAN_BEARING", "Fan Bearing"),
    ("MAIN_DRIVE", "Main Drive"),
    ("O_L_ANALYSER", "Outlet Analyser"),
    ("I_L_ANALY", "Inlet Analyser"),
    ("TWIN_CYCLONE", "Twin Cyclone"),
    ("COAL_MILL", "Coal Mill"),
    ("RAW_MEAL", "Raw Meal"),
    ("WINDINGTEMP", "Motor Winding"),
    ("WINDING", "Motor Winding"),
    ("LUB_OIL", "Lubrication Oil"),
    ("LUB_PUMP", "Lubrication Pump"),
    ("VIBRATION", "Vibration"),
    ("BEARING", "Bearing"),
    ("MOTOR", "Motor"),
    ("FAN", "Fan"),
]

# Suffix qualifiers appended to sub-part labels
# Order matters: check longer/more-specific patterns first
_SIDE_SUFFIXES: list[tuple[str, str]] = [
    ("NDE_HORZONTAL", " (NDE Horizontal)"),  # sic: typo in source data
    ("NDE_HORIZONTAL", " (NDE Horizontal)"),
    ("NDE_VERTICAL", " (NDE Vertical)"),
    ("DEVERTICAL", " (DE Vertical)"),
    ("DE_HORIZONTAL", " (DE Horizontal)"),
    ("DE_VERTICAL", " (DE Vertical)"),
    ("_NDE", " (NDE)"),
    ("_DE", " (DE)"),
]

# ---------------------------------------------------------------------------
# Special-case params that don't follow standard naming
# ---------------------------------------------------------------------------
_SPECIAL_PARAMS: dict[str, tuple[str, str | None, str | None]] = {
    "Coal CV fluctuation": ("Fuel System", "Fuel System::Coal Quality", "Coal Quality"),
    "Coal Sulphur": ("Fuel System", "Fuel System::Coal Quality", "Coal Quality"),
    "TOTAL_COOLING_AIR_FLOW": ("Cooler", None, None),
    "TOTAL_FUEL_IN_PERCENT": ("Fuel System", None, None),
    "GB_LUB_OIL_TEMP": ("Kiln Gearbox", "Kiln Gearbox::Lubrication Oil", "Lubrication Oil"),
    "PHFANFAN_BEARING_TEMP_DE": ("PH Fan", "PH Fan::Fan Bearing (DE)", "Fan Bearing (DE)"),
    "PHFAN_FAN_BEARING_TEMP_NDE": ("PH Fan", "PH Fan::Fan Bearing (NDE)", "Fan Bearing (NDE)"),
    "PHFAN_MOTOR_BEARING_TEMP_DE": ("PH Fan", "PH Fan::Motor Bearing (DE)", "Motor Bearing (DE)"),
    "PHFAN_MOTOR_BEARING_TEMP_NDE": ("PH Fan", "PH Fan::Motor Bearing (NDE)", "Motor Bearing (NDE)"),
    "KILN_GB_BRG_VIB_DE_X": ("Kiln Gearbox", "Kiln Gearbox::Bearing Vibration (DE)", "Bearing Vibration (DE)"),
    "KILN_GB_BRG_VIB_DE_Y": ("Kiln Gearbox", "Kiln Gearbox::Bearing Vibration (DE)", "Bearing Vibration (DE)"),
    "KILN_GB_BRG_VIB_NDE_X": ("Kiln Gearbox", "Kiln Gearbox::Bearing Vibration (NDE)", "Bearing Vibration (NDE)"),
    "KILN_GB_BRG_VIB_NDE_Y": ("Kiln Gearbox", "Kiln Gearbox::Bearing Vibration (NDE)", "Bearing Vibration (NDE)"),
    "KILN_GB_LUBE_OIL_FLOW": ("Kiln Gearbox", "Kiln Gearbox::Lubrication Oil", "Lubrication Oil"),
    "KILN_GB_LUB_PUMP_DISCHARGE_OIL_PRESSURE": ("Kiln Gearbox", "Kiln Gearbox::Lubrication Pump", "Lubrication Pump"),
}


def extract_equipment_subpart(
    param: str,
) -> tuple[str, str | None, str | None]:
    """
    Extract equipment and sub-part from a sensor parameter name.

    Returns:
        (equipment_name, subpart_key or None, subpart_label or None)

    subpart_key is a composite ``"Equipment::Label"`` for uniqueness in Neo4j.
    """
    # Handle special cases first
    if param in _SPECIAL_PARAMS:
        return _SPECIAL_PARAMS[param]

    # Handle STRING_N_CYCLONE patterns
    m = re.match(
        r"STRING_(\d+)(?:_(\d+))?_(?:(LEFT|RIGHT)_)?(?:TWIN_)?CYCLONE_?(\d+)?(?:_(\d+))?",
        param,
    )
    if m:
        string_nums = m.group(1)
        if m.group(2):
            string_nums += "_" + m.group(2)
        equip = f"Cyclone String {string_nums}"

        side = m.group(3)
        stage_a = m.group(4)
        stage_b = m.group(5)

        if side:
            label = f"{side.title()} Twin Cyclone"
        elif "TWIN_CYCLONE" in param:
            label = "Twin Cyclone"
        elif stage_a and stage_b:
            label = f"Stage {stage_a}-{stage_b}"
        elif stage_a:
            label = f"Stage {stage_a}"
        else:
            label = None

        if label:
            key = f"{equip}::{label}"
            return equip, key, label
        return equip, None, None

    # Standard prefix matching
    upper = param.upper()
    equipment = "Unknown"
    remainder = param

    for prefix, equip_name in _SORTED_PREFIXES:
        if upper.startswith(prefix):
            equipment = equip_name
            # Strip prefix and leading underscore
            remainder = param[len(prefix):]
            if remainder.startswith("_"):
                remainder = remainder[1:]
            break

    # Extract sub-part from remainder (check full param too for prefix-consumed keywords)
    subpart_label = None
    param_upper = param.upper()
    for keyword, label in SUBPART_KEYWORDS:
        if keyword in remainder.upper() or keyword in param_upper:
            subpart_label = label
            break

    # For roller bearings, include the station number
    if subpart_label and subpart_label == "Roller Bearing":
        rb_match = re.search(r"ROLLER_BEARING_(\d+)", param)
        if rb_match:
            subpart_label = f"Roller Bearing Station {rb_match.group(1)}"

    # For coal conveying blower, include the number
    if subpart_label and subpart_label == "Coal Conveying Blower":
        cb_match = re.search(r"BLOWER(\d+)", param)
        if cb_match:
            subpart_label = f"Coal Conveying Blower {cb_match.group(1)}"

    # For SCL params, distinguish coal mill vs raw meal
    if equipment == "Lab Quality" and not subpart_label:
        if "COAL_MILL" in param_upper:
            subpart_label = "Coal Mill"
        elif "RAW_MEAL" in param_upper:
            subpart_label = "Raw Meal"

    # For PC Coal System, extract sub-part
    if equipment == "PC Coal System" and not subpart_label:
        if "COAL_CONVEYING_BLOWER" in param_upper:
            cb_match = re.search(r"BLOWER(\d+)", param)
            subpart_label = f"Coal Conveying Blower {cb_match.group(1)}" if cb_match else "Coal Conveying Blower"
        elif "ROTARY_VALUE_FEEDER" in param_upper:
            subpart_label = "Rotary Valve Feeder"

    # For Kiln coal conveying blower
    if equipment == "Kiln" and "COAL_CONVEYING" in param_upper and not subpart_label:
        cb_match = re.search(r"BLOWER(\d+)", param)
        subpart_label = f"Coal Conveying Blower {cb_match.group(1)}" if cb_match else "Coal Conveying Blower"

    # Append side qualifier (DE/NDE/etc.)
    if subpart_label:
        rem_upper = remainder.upper()
        for suffix, qualifier in _SIDE_SUFFIXES:
            if rem_upper.endswith(suffix) or suffix in rem_upper:
                subpart_label += qualifier
                break

    if subpart_label:
        key = f"{equipment}::{subpart_label}"
        return equipment, key, subpart_label

    return equipment, None, None


# ---------------------------------------------------------------------------
# Rule parsing
# ---------------------------------------------------------------------------

def _extract_checks_from_groups(
    groups: list[dict[str, Any]],
    branch: str = "main",
) -> list[dict[str, Any]]:
    """Extract all checks from a list of groups."""
    checks_out: list[dict[str, Any]] = []
    for g_idx, group in enumerate(groups):
        group_logic = group.get("logic", "AND")
        for c_idx, check in enumerate(group.get("checks", [])):
            checks_out.append({
                "param": check["param"],
                "op": check.get("op", ""),
                "value": check.get("value"),
                "duration_s": check.get("duration_s", 0),
                "units": check.get("units", ""),
                "group_index": g_idx,
                "check_index": c_idx,
                "logic": group_logic,
                "branch": branch,
            })
    return checks_out


def _extract_checks_from_block(
    block: dict[str, Any],
    branch: str = "main",
) -> list[dict[str, Any]]:
    """Extract checks from a block that may contain 'groups' or 'checks'."""
    checks_out: list[dict[str, Any]] = []
    if "groups" in block:
        checks_out.extend(_extract_checks_from_groups(block["groups"], branch))
    if "checks" in block:
        logic = block.get("logic", "AND")
        for c_idx, check in enumerate(block.get("checks", [])):
            checks_out.append({
                "param": check["param"],
                "op": check.get("op", ""),
                "value": check.get("value"),
                "duration_s": check.get("duration_s", 0),
                "units": check.get("units", ""),
                "group_index": 0,
                "check_index": c_idx,
                "logic": logic,
                "branch": branch,
            })
    return checks_out


def parse_rule(rule: dict[str, Any]) -> dict[str, Any]:
    """
    Parse a single rule into structured data.

    Returns::

        {
            "failure_mode": {id, name, logic, diagnostics, recommendation},
            "checks": [list of check dicts with equipment/subpart extracted],
            "affected_equipment": set of equipment names,
        }
    """
    fm = {
        "id": rule["id"],
        "name": rule["name"],
        "logic": rule.get("logic", "AND"),
        "diagnostics": rule.get("diagnostics", ""),
        "recommendation": rule.get("recommendation", ""),
    }

    checks: list[dict[str, Any]] = []

    if rule.get("logic") == "IF":
        # IF-THEN-ELSE structure
        if "if" in rule:
            checks.extend(_extract_checks_from_block(rule["if"], branch="if"))
        if "then" in rule:
            checks.extend(_extract_checks_from_block(rule["then"], branch="then"))
        if "else" in rule:
            checks.extend(_extract_checks_from_block(rule["else"], branch="else"))
    else:
        # Standard AND/OR groups
        if "groups" in rule:
            checks.extend(_extract_checks_from_groups(rule["groups"], branch="main"))

    # Enrich checks with equipment/subpart info
    affected_equipment: set[str] = set()
    for check in checks:
        equip, sp_key, sp_label = extract_equipment_subpart(check["param"])
        check["equipment"] = equip
        check["subpart_key"] = sp_key
        check["subpart_label"] = sp_label
        affected_equipment.add(equip)

    return {
        "failure_mode": fm,
        "checks": checks,
        "affected_equipment": affected_equipment,
    }


def load_rules(path: Path | None = None) -> list[dict[str, Any]]:
    """Load kiln_rules.json and return a list of parsed rule dicts."""
    if path is None:
        path = Path(__file__).parent / "kiln_rules.json"

    with open(path, encoding="utf-8-sig") as f:
        raw_rules = json.load(f)

    parsed = [parse_rule(r) for r in raw_rules]
    logger.info("Parsed %d rules from %s", len(parsed), path.name)
    return parsed
