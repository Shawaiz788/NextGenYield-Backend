"""
backend/app/services/fertilizer_calculator.py
Simple, exact, deterministic step-by-step sequential fertilizer calculator.
Reconciled 100% with Punjab Agriculture Department / SFRI elemental NPK targets,
brand-to-grade mapping, 0.25-bag upward rounding, and post-rounding safety cap checks.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from app.services.ruleset_loader import (
    load_ruleset,
    normalize_fertilizer_type,
    normalize_soil_fertility,
    normalize_soil_texture,
    resolve_brand_profile,
)


def ceil_quarter_bag(val: float) -> float:
    """Round UP to nearest 0.25 bag so nutrient minimums are never under-supplied."""
    if val <= 1e-9:
        return 0.0
    return math.ceil(round(val, 6) * 4.0) / 4.0


def calculate_fertilizer_plan(
    *,
    soil_fertility: str = "medium",
    soil_texture: str = "clay_loam",
    is_saline: bool = False,
    fertilizer_type: Optional[str] = None,
    fertilizer_company: Optional[str] = None,
    area_acres: float = 1.0,
    applied_split_numbers: Optional[List[int]] = None,
    ruleset: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Closed-form sequential stoichiometric fertilizer calculation:
      Step 1: Meet P2O5 target using the portfolio's P-carrier (brand-mapped grade).
      Step 2: Credit N supplied by P-carrier; meet remaining N using the N-carrier.
      Step 3: Meet K2O target using SOP (0-0-50).
      Step 4: Round UP to 0.25-bag increments, verify upper safety caps, scale to field acreage,
              and partition into the 3 official Punjab wheat application splits.
    """
    rs = ruleset or load_ruleset()
    fert_tier = normalize_soil_fertility(soil_fertility)
    soil_key = normalize_soil_texture(soil_texture)
    portfolio_key = normalize_fertilizer_type(fertilizer_type, fertilizer_company)
    brand_key, brand_profile = resolve_brand_profile(fertilizer_company, rs)

    target_spec = rs["soil_fertility_targets"][fert_tier]
    portfolio = rs["fertilizer_portfolios"][portfolio_key]
    products = rs["fertilizer_products"]
    soil_spec = rs["soil_profiles"][soil_key]
    applied_set = set(applied_split_numbers or [])
    acres = max(0.01, float(area_acres or 1.0))

    # Elemental season targets (kg/acre)
    n_target = round(float(target_spec["n_kg_ac"]) * float(portfolio["organic_n_credit_mult"]), 2)
    p_target = round(float(target_spec["p2o5_kg_ac"]) * float(portfolio["organic_p_credit_mult"]), 2)
    k_target = round(float(target_spec["k2o_kg_ac"]), 2)

    # Resolve P, N, K carrier products using brand -> grade map
    p_prod_key = (
        brand_profile["nitrophos_product"]
        if portfolio["p_carrier"] == "brand_nitrophos"
        else portfolio["p_carrier"]
    )
    n_prod_key = portfolio["n_carrier"]
    k_prod_key = portfolio["k_carrier"]

    p_prod = products[p_prod_key]
    n_prod = products[n_prod_key]
    k_prod = products[k_prod_key]

    warnings_en: List[str] = []
    warnings_ur: List[str] = []
    steps_en: List[str] = []
    steps_ur: List[str] = []

    # Step 1: Phosphorus carrier
    raw_p_bags = p_target / float(p_prod["p2o5_kg_per_bag"])
    p_bags = ceil_quarter_bag(raw_p_bags)
    if p_bags > float(p_prod["max_bags_per_acre"]):
        p_bags = float(p_prod["max_bags_per_acre"])
        warnings_en.append(
            f"{p_prod['name_en']} capped at {p_bags:g} bags/ac; supplement remaining P2O5 with DAP if needed."
        )
        warnings_ur.append(
            f"{p_prod['name_ur']} زیادہ سے زیادہ {p_bags:g} بوری/ایکڑ تک محدود؛ بقیہ فاسفورس کے لیے ڈی اے پی ملائیں۔"
        )

    p_delivered = round(p_bags * float(p_prod["p2o5_kg_per_bag"]), 2)
    n_from_p = round(p_bags * float(p_prod["n_kg_per_bag"]), 2)
    steps_en.append(
        f"1. Phosphorus ({p_target:g} kg P2O5/ac): {p_bags:g} bags {p_prod['name_en']} → delivers {p_delivered:g} kg P2O5 + {n_from_p:g} kg starter N."
    )
    steps_ur.append(
        f"1. فاسفورس ({p_target:g} کلو/ایکڑ): {p_bags:g} بوری {p_prod['name_ur']} → {p_delivered:g} کلو فاسفورس اور {n_from_p:g} کلو نائٹروجن فراہم کرتی ہے۔"
    )

    # Step 2: Remaining Nitrogen carrier
    n_remaining = max(0.0, round(n_target - n_from_p, 2))
    raw_n_bags = n_remaining / float(n_prod["n_kg_per_bag"]) if n_remaining > 0 else 0.0
    n_bags = ceil_quarter_bag(raw_n_bags)
    if n_bags > float(n_prod["max_bags_per_acre"]):
        n_bags = float(n_prod["max_bags_per_acre"])
        warnings_en.append(
            f"{n_prod['name_en']} capped at {n_bags:g} bags/ac to prevent excessive vegetative lodging."
        )
        warnings_ur.append(
            f"فصل گرنے سے بچانے کے لیے {n_prod['name_ur']} {n_bags:g} بوری/ایکڑ تک محدود رکھی گئی ہے۔"
        )

    n_from_n = round(n_bags * float(n_prod["n_kg_per_bag"]), 2)
    n_delivered = round(n_from_p + n_from_n, 2)
    steps_en.append(
        f"2. Remaining Nitrogen ({n_remaining:g} kg N/ac): {n_bags:g} bags {n_prod['name_en']} → total {n_delivered:g} kg N/ac."
    )
    steps_ur.append(
        f"2. بقیہ نائٹروجن ({n_remaining:g} کلو/ایکڑ): {n_bags:g} بوری {n_prod['name_ur']} → کل {n_delivered:g} کلو نائٹروجن/ایکڑ۔"
    )

    # Step 3: Potash carrier
    k_bags = ceil_quarter_bag(k_target / float(k_prod["k2o_kg_per_bag"])) if k_target > 0 else 0.0
    k_bags = min(k_bags, float(k_prod["max_bags_per_acre"]))
    k_delivered = round(k_bags * float(k_prod["k2o_kg_per_bag"]), 2)
    steps_en.append(
        f"3. Potash ({k_target:g} kg K2O/ac): {k_bags:g} bags {k_prod['name_en']} → delivers {k_delivered:g} kg K2O/ac."
    )
    steps_ur.append(
        f"3. پوٹاش ({k_target:g} کلو/ایکڑ): {k_bags:g} بوری {k_prod['name_ur']} → {k_delivered:g} کلو پوٹاش/ایکڑ۔"
    )

    # Zinc check (Saline/Alkaline or Poor soils)
    zinc_needed = bool(is_saline or fert_tier == "poor")
    zinc_grade = int(brand_profile.get("zinc_grade_pct", 33))
    zinc_kg_ac = 6.0 if zinc_grade >= 30 else 9.5
    if zinc_needed:
        warnings_en.append(
            f"Apply {zinc_kg_ac:g} kg/ac Zinc Sulphate ({zinc_grade}%) at 1st irrigation — NEVER mix physically with raw DAP at sowing (chemical lockup)."
        )
        warnings_ur.append(
            f"پہلے پانی پر {zinc_kg_ac:g} کلو/ایکڑ زنک سلفیٹ ({zinc_grade}%) دیں — ڈی اے پی میں ہرگز نہ ملائیں۔"
        )

    # Partition N-carrier into Split 1 (basal starter only if P-carrier has 0% N), Split 2 (CRI), Split 3 (Jointing)
    basal_n_bags = 0.0
    if float(p_prod["n_kg_per_bag"]) == 0.0 and n_bags >= 0.5:
        basal_n_bags = 0.5
    topdress_n_total = max(0.0, round(n_bags - basal_n_bags, 2))
    # Split remaining N: ~60% at CRI, ~40% at Jointing, rounded cleanly to 0.25 bags
    cri_n_bags = ceil_quarter_bag(topdress_n_total * 0.55) if topdress_n_total > 0 else 0.0
    cri_n_bags = min(cri_n_bags, topdress_n_total)
    jointing_n_bags = max(0.0, round(topdress_n_total - cri_n_bags, 2))

    cri_das = int(soil_spec["cri_das"])
    jointing_das = 52 + int(soil_spec["irrigation_interval_delta_days"])

    # Build 3 structured splits
    split1_dose_en = f"{p_bags:g} bag {p_prod['name_en']}"
    split1_dose_ur = f"{p_bags:g} بوری {p_prod['name_ur']}"
    if k_bags > 0:
        split1_dose_en += f" + {k_bags:g} bag {k_prod['name_en']}"
        split1_dose_ur += f" + {k_bags:g} بوری {k_prod['name_ur']}"
    if basal_n_bags > 0:
        split1_dose_en += f" + {basal_n_bags:g} bag {n_prod['name_en']}"
        split1_dose_ur += f" + {basal_n_bags:g} بوری {n_prod['name_ur']}"

    split2_dose_en = f"{cri_n_bags:g} bag {n_prod['name_en']}"
    split2_dose_ur = f"{cri_n_bags:g} بوری {n_prod['name_ur']}"
    if zinc_needed:
        split2_dose_en += f" + {zinc_kg_ac:g} kg Zinc ({zinc_grade}%)"
        split2_dose_ur += f" + {zinc_kg_ac:g} کلو زنک ({zinc_grade}%)"

    split3_dose_en = (
        f"{jointing_n_bags:g} bag {n_prod['name_en']}"
        if jointing_n_bags > 0
        else "Foliar Potassium / Micronutrient Check (No Soil N)"
    )
    split3_dose_ur = (
        f"{jointing_n_bags:g} بوری {n_prod['name_ur']}"
        if jointing_n_bags > 0
        else "پوٹاش / مائیکرو نیوٹرینٹ کا جائزہ (زمینی نائٹروجن مکمل)"
    )

    splits = [
        {
            "split_number": 1,
            "target_das": 0,
            "title_en": f"Basal {p_prod['name_en']} + {k_prod['name_en']}",
            "title_ur": f"بوائی پر بنیادی کھاد ({p_prod['name_ur']})",
            "dose_per_acre_en": f"{split1_dose_en} / Acre",
            "dose_per_acre_ur": f"{split1_dose_ur} فی ایکڑ",
            "is_applied": 1 in applied_set,
            "products": [
                {"product_key": p_prod_key, "name_en": p_prod["name_en"], "bags_per_acre": p_bags, "total_bags": round(p_bags * acres, 2)},
                *([{"product_key": k_prod_key, "name_en": k_prod["name_en"], "bags_per_acre": k_bags, "total_bags": round(k_bags * acres, 2)}] if k_bags > 0 else []),
                *([{"product_key": n_prod_key, "name_en": n_prod["name_en"], "bags_per_acre": basal_n_bags, "total_bags": round(basal_n_bags * acres, 2)}] if basal_n_bags > 0 else []),
            ],
        },
        {
            "split_number": 2,
            "target_das": cri_das,
            "title_en": f"1st Topdress {n_prod['name_en']} (CRI)",
            "title_ur": f"پہلی قسط {n_prod['name_ur']} (کور کا پانی)",
            "dose_per_acre_en": f"{split2_dose_en} / Acre",
            "dose_per_acre_ur": f"{split2_dose_ur} فی ایکڑ",
            "is_applied": 2 in applied_set,
            "products": [
                *([{"product_key": n_prod_key, "name_en": n_prod["name_en"], "bags_per_acre": cri_n_bags, "total_bags": round(cri_n_bags * acres, 2)}] if cri_n_bags > 0 else []),
            ],
        },
        {
            "split_number": 3,
            "target_das": jointing_das,
            "title_en": f"2nd Topdress {n_prod['name_en']} (Jointing)",
            "title_ur": f"دوسری قسط {n_prod['name_ur']} (گولی مرحلہ)",
            "dose_per_acre_en": f"{split3_dose_en} / Acre" if jointing_n_bags > 0 else split3_dose_en,
            "dose_per_acre_ur": f"{split3_dose_ur} فی ایکڑ" if jointing_n_bags > 0 else split3_dose_ur,
            "is_applied": 3 in applied_set,
            "products": [
                *([{"product_key": n_prod_key, "name_en": n_prod["name_en"], "bags_per_acre": jointing_n_bags, "total_bags": round(jointing_n_bags * acres, 2)}] if jointing_n_bags > 0 else []),
            ],
        },
    ]

    # Costs per acre and total farm
    cost_per_acre = (
        p_bags * float(p_prod["price_pkr"])
        + n_bags * float(n_prod["price_pkr"])
        + k_bags * float(k_prod["price_pkr"])
        + (1600.0 if zinc_needed else 0.0)
    )
    total_cost_pkr = round(cost_per_acre * acres, 0)

    bag_items = [
        {
            "product_key": p_prod_key,
            "name_en": p_prod["name_en"],
            "name_ur": p_prod["name_ur"],
            "bags_per_acre": p_bags,
            "total_bags": round(p_bags * acres, 2),
            "unit_price_pkr": p_prod["price_pkr"],
            "subtotal_pkr": round(p_bags * acres * float(p_prod["price_pkr"]), 0),
        },
        {
            "product_key": n_prod_key,
            "name_en": n_prod["name_en"],
            "name_ur": n_prod["name_ur"],
            "bags_per_acre": n_bags,
            "total_bags": round(n_bags * acres, 2),
            "unit_price_pkr": n_prod["price_pkr"],
            "subtotal_pkr": round(n_bags * acres * float(n_prod["price_pkr"]), 0),
        },
    ]
    if k_bags > 0:
        bag_items.append(
            {
                "product_key": k_prod_key,
                "name_en": k_prod["name_en"],
                "name_ur": k_prod["name_ur"],
                "bags_per_acre": k_bags,
                "total_bags": round(k_bags * acres, 2),
                "unit_price_pkr": k_prod["price_pkr"],
                "subtotal_pkr": round(k_bags * acres * float(k_prod["price_pkr"]), 0),
            }
        )

    return {
        "method": "closed_form_sequential",
        "soil_fertility": fert_tier,
        "fertilizer_type": portfolio_key,
        "fertilizer_type_label_en": portfolio["label_en"],
        "fertilizer_type_label_ur": portfolio["label_ur"],
        "brand_resolved": brand_profile["brand_label"],
        "brand_key": brand_key,
        "area_acres": round(acres, 2),
        "prices_as_of": rs["prices_as_of"],
        "target_npk_kg_per_acre": {"n": n_target, "p2o5": p_target, "k2o": k_target},
        "delivered_npk_kg_per_acre": {"n": n_delivered, "p2o5": p_delivered, "k2o": k_delivered},
        "bags_summary": bag_items,
        "estimated_cost_per_acre_pkr": round(cost_per_acre, 0),
        "estimated_total_cost_pkr": total_cost_pkr,
        "zinc_recommended": zinc_needed,
        "zinc_kg_per_acre": zinc_kg_ac if zinc_needed else 0.0,
        "zinc_grade_pct": zinc_grade,
        "splits": splits,
        "step_by_step_en": steps_en,
        "step_by_step_ur": steps_ur,
        "warnings_en": warnings_en,
        "warnings_ur": warnings_ur,
        "confidence": portfolio["confidence"],
        "citation": target_spec["citation"],
    }
