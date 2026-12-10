"""Core deterministic supply-chain calculation and validation modules for Hosmed."""

from core.evaluator import validate_transfer_proposal
from core.math_tools import (
    calculate_burn_velocity,
    calculate_donor_safe_surplus,
    compute_usable_expiry_cap,
    generate_split_transfer_plan,
    predict_days_to_stockout,
)

__all__ = [
    "calculate_burn_velocity",
    "predict_days_to_stockout",
    "compute_usable_expiry_cap",
    "calculate_donor_safe_surplus",
    "generate_split_transfer_plan",
    "validate_transfer_proposal",
]
