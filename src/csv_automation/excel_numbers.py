"""SPEC §8.1.1 の十進値を保持するための共通判定。"""

from decimal import Decimal
from math import isfinite

from .excel_text import MAX_CELL_TEXT


def numeric_candidate(value: Decimal) -> float | None:
    if not value.is_finite():
        raise ValueError("非有限数は保存できません")
    if value.is_zero():
        return 0.0
    significant = "".join(map(str, value.as_tuple().digits)).strip("0")
    if len(significant) > 15 or not Decimal("1E-6") <= value.copy_abs() < Decimal("1E15"):
        return None
    candidate = float(value)
    if (isfinite(candidate) and Decimal(str(candidate)) == value
            and Decimal(format(candidate, ".15g")) == value):
        return candidate
    return None


def decimal_text(value: Decimal) -> str:
    # Bound fixed-point formatting before expanding an arbitrarily large exponent.
    if decimal_text_length(value) > MAX_CELL_TEXT:
        raise ValueError("十進文字列がExcelの文字列長の制限を超えています")
    return format(value, "f")


def decimal_text_length(value: Decimal) -> int:
    sign, digits, exponent = value.as_tuple()
    if exponent >= 0:
        return sign + (1 if value.is_zero() else len(digits) + exponent)
    return sign + max(1, len(digits) + exponent) + 1 - exponent
