"""
backend/app/services/ruleset_loader.py
Loads and normalizes the versioned declarative agronomic ruleset JSON (Report §4.4.4).
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any, Dict, Tuple

RULESET_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "rulesets")
DEFAULT_RULESET_PATH = os.path.join(RULESET_DIR, "wheat_punjab_v1.json")


@lru_cache(maxsize=4)
def load_ruleset(path: str = DEFAULT_RULESET_PATH) -> Dict[str, Any]:
    """Load and cache the versioned JSON agronomic ruleset."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if "ruleset_version" not in data or "rules" not in data:
        raise ValueError(f"Invalid agronomic ruleset schema in {path}")
    return data


def normalize_soil_texture(raw: str | None) -> str:
    """Normalize free-text soil texture to canonical FAO-56 USDA key."""
    if not raw:
        return "clay_loam"
    s = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if "sandy" in s:
        return "sandy_loam"
    if "clay_loam" in s or ("clay" in s and "loam" in s):
        return "clay_loam"
    if "clay" in s:
        return "clay"
    if "loam" in s:
        return "loam"
    return "clay_loam"


def normalize_soil_fertility(raw: str | None) -> str:
    """Normalize soil fertility tier to poor | medium | fertile."""
    if not raw:
        return "medium"
    s = raw.strip().lower()
    if "poor" in s or "low" in s or "weak" in s:
        return "poor"
    if "fertile" in s or "rich" in s or "high" in s:
        return "fertile"
    return "medium"


def normalize_variety(raw: str | None) -> str:
    """Normalize wheat variety name to canonical ruleset key."""
    if not raw:
        return "default"
    s = raw.strip().lower().replace(" ", "-")
    if "akbar" in s:
        return "akbar-2019"
    if "dilkash" in s:
        return "dilkash-2020"
    if "subhani" in s:
        return "subhani-2021"
    if "fakhar" in s or "bhakkar" in s:
        return "fakhar-e-bhakkar"
    return "default"


def normalize_sowing_method(raw: str | None) -> str:
    """Normalize sowing method to drill | bed | broadcast."""
    if not raw:
        return "drill"
    s = raw.strip().lower()
    if "bed" in s or "firb" in s or "ridge" in s:
        return "bed"
    if "broadcast" in s or "chhatta" in s:
        return "broadcast"
    return "drill"


def normalize_fertilizer_type(raw: str | None, fertilizer_company: str | None = None) -> str:
    """
    Normalize fertilizer chemistry portfolio to dap_urea | nitrophos_can | ssp_urea | organic_urea.
    If fertilizer_type is omitted (legacy rows), infer safely from fertilizer_company without mutating brand.
    """
    if raw:
        s = raw.strip().lower().replace(" ", "_").replace("+", "_").replace("-", "_")
        if "organic" in s or "fym" in s or "manure" in s:
            return "organic_urea"
        if "ssp" in s or "superphosphate" in s:
            return "ssp_urea"
        if "nitrophos" in s or "np" in s or "can" in s:
            return "nitrophos_can"
        if "dap" in s or "urea" in s:
            return "dap_urea"
    if fertilizer_company:
        c = fertilizer_company.strip().lower()
        if "fatima" in c or "sarsabz" in c:
            return "nitrophos_can"
    return "dap_urea"


def resolve_brand_profile(fertilizer_company: str | None, ruleset: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Map FertilizerCompany brand name to exact regional product grades (Report §1.2 review fix)."""
    brand_map = ruleset["brand_grade_map"]
    if not fertilizer_company:
        return "default", brand_map["default"]
    c = fertilizer_company.strip().lower()
    if "fatima" in c or "sarsabz" in c:
        return "fatima", brand_map["fatima"]
    if "engro" in c or "zarkhez" in c or "zorawar" in c:
        return "engro", brand_map["engro"]
    if "ffc" in c or "fauji" in c or "sona" in c:
        return "ffc", brand_map["ffc"]
    return "default", brand_map["default"]
