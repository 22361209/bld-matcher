from __future__ import annotations

from bisect import bisect_left
import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook

from app.product_variants import build_variant_groups, default_variant, variant_base


CATALOG_HEADER_ALIASES = {
    "BLD NO.": {"BLD NO.", "BLD NO", "BLDNO", "BOLAIDE NO", "PART NO"},
    "OE NO.1": {"OE NO.1", "OE NO1", "OE1", "OE NO.", "OE NO", "OE REFERENCE", "OE REF", "OE 号", "OE号"},
    "OE NO.2": {"OE NO.2", "OE NO2", "OE2", "OTHER REFERENCE", "OTHER REF", "BRAND NO", "BRAND NUMBER", "品牌号码", "品牌号"},
    "SERIES": {"SERIES", "BRAND", "品牌"},
    "ITEM": {"ITEM", "DESCRIPTION", "PRODUCT", "产品名称", "品名"},
    "Models": {"MODELS", "MODEL", "APPLICATION", "车型", "适用车型"},
    "产品状态": {"产品状态", "PRODUCT STATUS"},
    "导入单价": {"导入单价", "UNIT PRICE", "PRICE", "含税单价"},
    "图片": {"图片", "PRODUCT IMAGE", "IMAGE"},
}

LOOKALIKE_TRANSLATION = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "У": "Y",
        "Х": "X",
        "а": "A",
        "в": "B",
        "е": "E",
        "к": "K",
        "м": "M",
        "н": "H",
        "о": "O",
        "р": "P",
        "с": "C",
        "т": "T",
        "у": "Y",
        "х": "X",
    }
)

PSA_352X_BRANDS = ("PEUGEOT", "CITROEN", "CITROËN", "PSA", "标致", "雪铁龙")
MAX_MATCH_CODE_LENGTH = 256


@dataclass(frozen=True)
class CatalogMatch:
    bld_no: str
    score: int
    reason: str
    row: dict
    matched_codes: tuple[str, ...] = ()
    unmatched_codes: tuple[str, ...] = ()
    candidate_rows: tuple[dict, ...] = ()


def normalize_code(value: object) -> str:
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    text = "" if value is None else str(value).strip()
    if len(text) > MAX_MATCH_CODE_LENGTH:
        return ""
    if isinstance(value, str) and re.fullmatch(r"\d+\.0+", text):
        try:
            numeric_value = Decimal(text)
        except InvalidOperation:
            pass
        else:
            if numeric_value == numeric_value.to_integral_value():
                if numeric_value and numeric_value.adjusted() >= MAX_MATCH_CODE_LENGTH:
                    return ""
                text = str(int(numeric_value))
    text = text.translate(LOOKALIKE_TRANSLATION)
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def zero_o_key(value: object) -> str:
    return normalize_code(value).replace("O", "0")


def psa_352x_key(value: object) -> tuple[str, bool] | None:
    text = compact_text(value).translate(LOOKALIKE_TRANSLATION).upper()
    match = re.fullmatch(r"(352[01])\s*[.．]\s*([A-Z0-9]{2})", text)
    if match:
        return f"{match.group(1)}{match.group(2)}", True

    key = normalize_code(value)
    if re.fullmatch(r"352[01][A-Z0-9]{2}", key):
        return key, False
    return None


def split_codes(value: object) -> list[str]:
    if value is None:
        return []
    text = str(value).strip()
    if not text:
        return []
    parts = re.split(r"[\n\r\t,;/，；、]+", text)
    return [part.strip() for part in parts if normalize_code(part)]


BRAND_PREFIX_EQUIVALENCES: tuple[frozenset[str], ...] = (
    frozenset({"RK", "CK", "K"}),
    frozenset({"CMS", "MS", "GS"}),
)


def _brand_prefix_variants(key: str) -> list[str]:
    if not key:
        return []
    for group in BRAND_PREFIX_EQUIVALENCES:
        for prefix in group:
            if key.startswith(prefix):
                suffix = key[len(prefix) :]
                if suffix and suffix.isdigit():
                    return [f"{other}{suffix}" for other in group if other != prefix]
    return []


def brand_code_aliases(code: str) -> list[str]:
    aliases = [code]
    text = str(code).strip()
    if not text:
        return []

    colon_parts = [part.strip() for part in re.split(r"[:：]", text)[1:] if normalize_code(part)]
    aliases.extend(colon_parts)

    for alias in list(aliases):
        key = normalize_code(alias)
        match = re.fullmatch(r"[A-Z]{1,4}(\d{4,})", key)
        if match:
            aliases.append(match.group(1))
        aliases.extend(_brand_prefix_variants(key))

    unique = []
    seen = set()
    for alias in aliases:
        key = normalize_code(alias)
        if key and key not in seen:
            seen.add(key)
            unique.append(alias)
    return unique


def compact_text(value: object) -> str:
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", "" if value is None else str(value)).strip()


def _canonical_header(value: object) -> str:
    return re.sub(r"[^A-Z0-9\u4E00-\u9FFF]+", "", "" if value is None else str(value).upper())


def find_catalog_header_row(rows: list[tuple], max_scan: int = 20) -> tuple[int, list[str]]:
    alias_lookup = {
        _canonical_header(alias): canonical
        for canonical, aliases in CATALOG_HEADER_ALIASES.items()
        for alias in aliases
    }

    best_index = -1
    best_headers: list[str] = []
    best_score = 0
    for index, row in enumerate(rows[:max_scan]):
        headers: list[str] = []
        score = 0
        for cell in row:
            canonical = alias_lookup.get(_canonical_header(cell), compact_text(cell))
            headers.append(canonical)
            if canonical in CATALOG_HEADER_ALIASES:
                score += 1
        if score > best_score:
            best_index = index
            best_headers = headers
            best_score = score

    if best_score < 3:
        raise ValueError("没有在产品目录里找到可识别的表头，需要包含 BLD NO. 和 OE NO. 等字段。")
    return best_index, best_headers


class ProductCatalog:
    def __init__(
        self, rows: list[dict], manual_map: dict[str, str] | None = None, headers: list[str] | None = None,
        *, legacy_aliases: dict[str, str] | None = None, inactive_blds: set[str] | None = None,
    ):
        self.rows = rows
        self.headers = headers or []
        current, legacy = manual_map or {}, legacy_aliases or {}
        self.legacy_alias_conflicts = sorted(
            (code, old, current[code]) for code, old in legacy.items()
            if code in current and old.upper() != current[code].upper()
        )
        self.manual_map = {code: target for code, target in (legacy | current).items() if target}
        self._bld_groups: dict[str, list[dict]] = {}
        self.by_oe: dict[str, list[dict]] = {}
        self.by_oe_zero_o: dict[str, list[dict]] = {}
        self.by_oe_fields: dict[str, set[str]] = {}
        self.by_oe_zero_o_fields: dict[str, set[str]] = {}
        self.by_psa_352x: dict[str, list[dict]] = {}
        self.quick_search_rows: list[tuple[dict, str, str, tuple[tuple[str, str, str], ...]]] = []

        for row in rows:
            bld_no = compact_text(row.get("BLD NO."))
            bld_key = normalize_code(bld_no)
            quick_codes: list[tuple[str, str, str]] = []
            if bld_no:
                self._bld_groups.setdefault(bld_key, []).append(row)
            for field in ("OE NO.1", "OE NO.2"):
                for code in split_codes(row.get(field)):
                    aliases = brand_code_aliases(code) if field == "OE NO.2" else [code]
                    for alias in aliases:
                        code_key = normalize_code(alias)
                        quick_codes.append((field, code, code_key))
                        tolerant_key = zero_o_key(alias)
                        self.by_oe.setdefault(code_key, []).append(row)
                        self.by_oe_zero_o.setdefault(tolerant_key, []).append(row)
                        self.by_oe_fields.setdefault(code_key, set()).add(field)
                        self.by_oe_zero_o_fields.setdefault(tolerant_key, set()).add(field)
                        psa_key = psa_352x_key(alias)
                        if psa_key and self._row_is_psa_352x(row):
                            self.by_psa_352x.setdefault(psa_key[0], []).append(row)
            self.quick_search_rows.append((row, bld_no, bld_key, tuple(quick_codes)))
        self._inactive_blds = {compact_text(code).upper() for code in inactive_blds or ()}
        self._inactive_keys = {normalize_code(code) for code in self._inactive_blds}
        self.by_bld: dict[str, dict] = {
            key: group[0] for key, group in self._bld_groups.items() if len(group) == 1 and key not in self._inactive_keys
        }
        self._sorted_oe_keys: tuple[str, ...] = tuple(sorted(self.by_oe))
        self._variant_groups = build_variant_groups(rows)

    def bld_row(self, value: object) -> dict | None:
        """Compare literal codes before allowing punctuation-insensitive lookup."""
        key = normalize_code(value)
        if key in self.by_bld:
            return self.by_bld[key]
        literal = compact_text(value).upper()
        if literal in self._inactive_blds:
            return None
        exact = [row for row in self._bld_groups.get(key, ()) if compact_text(row.get("BLD NO.")).upper() == literal]
        return exact[0] if len(exact) == 1 else None

    def known_bld(self, value: object) -> bool:
        # Keep retired kits together, but never join independent worksheet cells.
        if re.search(r"[\n\r\t]", str(value or "").strip()):
            return False
        return compact_text(value).upper() in self._inactive_blds or self.literal_bld(value)

    def unavailable_reason(self, value: object) -> str:
        key = normalize_code(value)
        if key in self._inactive_keys and not self.literal_bld(value):
            return "原型号或近似型号已停用，请核对 BLD 编号"
        target = self.manual_map.get(key)
        if target and not self.literal_bld(target) and not self.literal_bld(value):
            return "人工映射产品已停用或不存在，请核对映射"
        return ""

    def _bld_match(self, value: object, *, multiple: bool = False) -> CatalogMatch | None:
        key = normalize_code(value)
        if not key or key not in self._bld_groups or self.unavailable_reason(value):
            return None
        row = self.bld_row(value)
        codes = (compact_text(value),)
        if row is None:
            return self._ambiguous_match(self._bld_groups[key], 80, "相似 BLD 编号，请人工确认", codes)
        reason = "BLD NO. 多号码精准命中" if multiple else "BLD NO. 精准命中"
        return CatalogMatch(compact_text(row["BLD NO."]), 92, reason, row, matched_codes=codes)

    def _exact_oe_match(self, key: str, codes: tuple[str, ...], *, multiple: bool = False) -> CatalogMatch | None:
        rows = self._unique_rows(self.by_oe[key])
        row = rows[0] if len(rows) == 1 else self._pick_variant_row(rows)
        if row is None:
            return self._ambiguous_match(rows, 80, "同一号码命中不同 BLD，请人工确认", codes)
        reason = self._multi_exact_reason(key) if multiple else self._exact_reason(key)
        return CatalogMatch(compact_text(row["BLD NO."]), 95, reason, row, matched_codes=codes)

    def variant_options_for(self, bld_no: object) -> list[dict]:
        """Return the same-model status variants (e.g. K8053LA/K8053LB)."""
        parsed = variant_base(bld_no)
        if not parsed:
            return []
        return list(self._variant_groups.get(parsed[0], ()))

    def _pick_variant_row(self, rows: list[dict]) -> dict | None:
        """Return the default status variant when all rows share one model."""
        unique_rows = self._unique_rows(rows)
        if len(unique_rows) < 2:
            return None
        base = None
        for row in unique_rows:
            variant = variant_base(row.get("BLD NO."))
            if variant is None or (base is not None and variant[0] != base):
                return None
            base = variant[0]
        if base not in self._variant_groups:
            return None
        return default_variant(unique_rows)

    @classmethod
    def from_excel(cls, path: Path, manual_map: dict[str, str] | None = None) -> "ProductCatalog":
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            if "目录说明" in workbook.sheetnames and workbook["目录说明"]["B2"].value == "zh":
                raise ValueError("中文展示目录不能作为英文主数据导入。")
            worksheet = workbook.active
            if worksheet is None:
                raise ValueError("产品目录缺少可读取的工作表。")
            raw_rows = list(worksheet.iter_rows(values_only=True))
            header_index, headers = find_catalog_header_row(raw_rows)

            rows: list[dict] = []
            for raw in raw_rows[header_index + 1 :]:
                row = {}
                for header, value in zip(headers, raw):
                    if header:
                        row[header] = value
                if compact_text(row.get("BLD NO.")):
                    rows.append(row)
            return cls(rows, manual_map=manual_map, headers=headers)
        finally:
            workbook.close()

    def literal_bld(self, value: object) -> bool:
        """A literal can contain punctuation, but cannot span separate input columns or lines."""
        text = str(value or "").strip()
        if not text or re.search(r"[\n\r\t]", text):
            return False
        row = self.bld_row(text)
        return bool(row and compact_text(row["BLD NO."]).upper() == compact_text(text).upper())

    def match(self, inquiry_name: object, inquiry_oe: object, inquiry_desc: object = "") -> CatalogMatch | None:
        parts = split_codes(inquiry_oe)
        if len(parts) > 1 and not self.known_bld(inquiry_oe):
            return self._match_split_oe_parts(parts)
        return self._match_number(inquiry_oe, name=inquiry_name)

    def _match_number(self, value: object, *, name: object = "", multiple: bool = False) -> CatalogMatch | None:
        if self.unavailable_reason(value):
            return None
        if bld := self._bld_match(value, multiple=multiple):
            return bld
        key = normalize_code(value)
        codes = (compact_text(value),) if compact_text(value) else ()
        manual = self.manual_map.get(key)
        if not manual and name and len(split_codes(name)) == 1:
            manual = self.manual_map.get(normalize_code(name))
            if manual and self.literal_bld(name):
                return self._bld_match(name)
        if manual and not self.literal_bld(manual):
            return None
        if manual and (row := self.bld_row(manual)):
            reason = "多号码人工确认映射" if multiple else "人工确认映射"
            return CatalogMatch(compact_text(row["BLD NO."]), 100, reason, row, matched_codes=codes)

        psa_probe = psa_352x_key(value)
        psa_match = self._match_psa_352x(value)
        if psa_match or (psa_probe and psa_probe[1]):
            return psa_match
        if key and key in self.by_oe:
            return self._exact_oe_match(key, codes, multiple=multiple)

        # Exact character substitutions in either direction precede partial matches.
        tolerant = zero_o_key(value)
        if tolerant and tolerant in self.by_oe_zero_o:
            rows = self._unique_rows(self.by_oe_zero_o[tolerant])
            row = rows[0] if len(rows) == 1 else self._pick_variant_row(rows)
            if row is None:
                return self._ambiguous_match(rows, 80, "字符容错命中不同 BLD，请人工确认", codes)
            reason = self._multi_tolerant_reason(tolerant) if multiple else self._tolerant_reason(tolerant)
            return CatalogMatch(compact_text(row["BLD NO."]), 88, reason, row, matched_codes=codes)
        if not multiple and (prefix := self._match_unique_oe_prefix(key, value)):
            return prefix
        suffix = self._match_oe_suffix_variant(key, value)
        if suffix or not name or (len(split_codes(name)) > 1 and not self.literal_bld(name)):
            return suffix
        return self._bld_match(name)

    def _match_unique_oe_prefix(self, key: str, inquiry_oe: object) -> CatalogMatch | None:
        if len(key) < 5:
            return None

        rows: list[dict] = []
        fields: set[str] = set()
        for code_key in self._oe_keys_with_prefix(key):
            if code_key == key:
                continue
            code_rows = self.by_oe[code_key]
            rows.extend(code_rows)
            fields.update(self.by_oe_fields.get(code_key, set()))

        unique_rows = self._unique_rows(rows)
        if len(unique_rows) != 1:
            return None

        row = unique_rows[0]
        reason = "品牌号码组合前缀命中" if fields == {"OE NO.2"} else "OE 组合前缀命中"
        return CatalogMatch(
            compact_text(row.get("BLD NO.")),
            96,
            reason,
            row,
            matched_codes=((compact_text(inquiry_oe),) if compact_text(inquiry_oe) else ()),
        )

    def _match_oe_suffix_variant(self, key: str, inquiry_oe: object) -> CatalogMatch | None:
        suffix_match = re.fullmatch(r"(.+\d)[A-Z]+", key)
        if not suffix_match:
            return None

        base_key = suffix_match.group(1)
        if len(base_key) < 5:
            return None

        rows: list[dict] = []
        fields: set[str] = set()
        for code_key in self._oe_keys_with_prefix(base_key):
            if not re.fullmatch(r"[A-Z]*", code_key[len(base_key):]):
                continue
            rows.extend(self.by_oe[code_key])
            fields.update(self.by_oe_fields.get(code_key, set()))

        unique_rows = self._unique_rows(rows)
        if len(unique_rows) != 1:
            return None

        row = unique_rows[0]
        reason = "品牌号码尾字母容错命中" if fields == {"OE NO.2"} else "OE 尾字母容错命中"
        return CatalogMatch(
            compact_text(row.get("BLD NO.")),
            89,
            reason,
            row,
            matched_codes=((compact_text(inquiry_oe),) if compact_text(inquiry_oe) else ()),
        )

    def _oe_keys_with_prefix(self, prefix: str) -> tuple[str, ...]:
        if not prefix:
            return ()
        start = bisect_left(self._sorted_oe_keys, prefix)
        # OE keys are normalized to ASCII A-Z/0-9, so the maximum Unicode
        # code point safely bounds every possible suffix for this prefix.
        stop = bisect_left(self._sorted_oe_keys, prefix + "\U0010ffff", lo=start)
        return self._sorted_oe_keys[start:stop]

    def _match_psa_352x(self, inquiry_oe: object) -> CatalogMatch | None:
        probe = psa_352x_key(inquiry_oe)
        if not probe:
            return None

        key, has_separator = probe
        psa_rows = self._unique_rows(self.by_psa_352x.get(key, []))
        exact_rows = self._unique_rows(self.by_oe.get(key, []))
        non_psa_exact_rows = [row for row in exact_rows if not self._row_is_psa_352x(row)]
        matched_codes = ((compact_text(inquiry_oe),) if compact_text(inquiry_oe) else ())

        if has_separator:
            if len(psa_rows) == 1:
                row = psa_rows[0]
                return CatalogMatch(compact_text(row.get("BLD NO.")), 97, "PSA 号码点号容错命中", row, matched_codes=matched_codes)
            if len(psa_rows) > 1:
                return self._ambiguous_match(psa_rows, 80, "PSA 号码命中多个 BLD，请人工确认", matched_codes)
            return None

        if psa_rows and non_psa_exact_rows:
            combined_rows = self._unique_rows(psa_rows + non_psa_exact_rows)
            if len(combined_rows) == 1:
                row = combined_rows[0]
                return CatalogMatch(compact_text(row.get("BLD NO.")), 97, "PSA 号码点号容错命中", row, matched_codes=matched_codes)
            return self._ambiguous_match(combined_rows, 80, "3520/3521 号码同时命中 PSA 与其他品牌，请人工确认", matched_codes)

        if len(psa_rows) == 1:
            row = psa_rows[0]
            return CatalogMatch(compact_text(row.get("BLD NO.")), 97, "PSA 号码点号容错命中", row, matched_codes=matched_codes)
        if len(psa_rows) > 1:
            return self._ambiguous_match(psa_rows, 80, "PSA 号码命中多个 BLD，请人工确认", matched_codes)
        return None

    def _match_split_oe_parts(self, oe_parts: list[str]) -> CatalogMatch | None:
        if len(oe_parts) <= 1:
            return None

        matches = [(part, hit) for part in oe_parts if (hit := self._match_number(part, multiple=True))]
        unique: dict[str, CatalogMatch] = {}
        matched_parts = tuple(part for part, _ in matches)
        matched_keys = {normalize_code(part) for part in matched_parts}
        unmatched_parts = tuple(part for part in oe_parts if normalize_code(part) not in matched_keys)
        for _, match in matches:
            unique.setdefault(match.bld_no, match)

        if not unique:
            return None
        if any(match.candidate_rows for _, match in matches):
            candidates = [row for _, match in matches for row in (match.candidate_rows or (match.row,))]
            rows = tuple(self._unique_rows(candidates))
            return CatalogMatch(" / ".join(compact_text(row["BLD NO."]) for row in rows), 80,
                                "命中多个 BLD，请人工确认", rows[0], matched_codes=matched_parts,
                                unmatched_codes=unmatched_parts, candidate_rows=rows)
        if len(unique) == 1:
            match = next(iter(unique.values()))
            return CatalogMatch(match.bld_no, match.score, match.reason, match.row, matched_codes=matched_parts, unmatched_codes=unmatched_parts)

        unique_matches = list(unique.values())
        picked_row = self._pick_variant_row([match.row for match in unique_matches])
        if picked_row is not None:
            chosen = next(match for match in unique_matches if match.row is picked_row)
            return CatalogMatch(chosen.bld_no, chosen.score, chosen.reason, chosen.row, matched_codes=matched_parts, unmatched_codes=unmatched_parts)

        bld_list = " / ".join(unique)
        first = unique_matches[0]
        return CatalogMatch(bld_list, 80, "多个号码命中不同 BLD，请人工确认", first.row, matched_codes=matched_parts, unmatched_codes=unmatched_parts, candidate_rows=tuple(match.row for match in unique_matches))

    def _ambiguous_match(self, rows: list[dict], score: int, reason: str, matched_codes: tuple[str, ...]) -> CatalogMatch | None:
        unique_rows = self._unique_rows(rows)
        if not unique_rows:
            return None
        bld_list = " / ".join(compact_text(row.get("BLD NO.")) for row in unique_rows)
        return CatalogMatch(bld_list, score, reason, unique_rows[0], matched_codes=matched_codes, candidate_rows=tuple(unique_rows))

    @staticmethod
    def _unique_rows(rows: list[dict]) -> list[dict]:
        seen = set()
        unique = []
        for row in rows:
            key = compact_text(row.get("BLD NO."))
            if key and key not in seen:
                seen.add(key)
                unique.append(row)
        return unique

    @staticmethod
    def _row_is_psa_352x(row: dict) -> bool:
        text = f"{compact_text(row.get('SERIES'))} {compact_text(row.get('Models'))}".upper()
        return any(brand in text for brand in PSA_352X_BRANDS)

    def _is_brand_code_key(self, key: str, *, tolerant: bool = False) -> bool:
        fields = self.by_oe_zero_o_fields if tolerant else self.by_oe_fields
        return fields.get(key) == {"OE NO.2"}

    def _exact_reason(self, key: str) -> str:
        return "品牌号码精准命中" if self._is_brand_code_key(key) else "OE 精准命中"

    def _tolerant_reason(self, key: str) -> str:
        return "品牌号码字符容错命中" if self._is_brand_code_key(key, tolerant=True) else "OE 字符容错命中"

    def _multi_exact_reason(self, key: str) -> str:
        return "品牌号码多号码精准命中" if self._is_brand_code_key(key) else "OE 多号码精准命中"

    def _multi_tolerant_reason(self, key: str) -> str:
        return "品牌号码多号码字符容错命中" if self._is_brand_code_key(key, tolerant=True) else "OE 多号码字符容错命中"


def matcher_rules() -> list[dict]:
    return [
        {
            "brand": "Moog",
            "prefixes": sorted({"RK", "CK", "K"}),
            "description": "Moog 品牌号前缀 RK、CK、K 视为等价，后续数字一致即视为同一号码。",
            "example": "RK623344、CK623344、K623344",
        },
        {
            "brand": "Mevotech",
            "prefixes": sorted({"CMS", "MS", "GS"}),
            "description": "Mevotech 品牌号前缀 CMS、MS、GS 视为等价，后续数字一致即视为同一号码。",
            "example": "CMS801114、MS801114、GS801114",
        },
    ]


def matcher_strategies() -> list[dict]:
    return [
        {"name": "BLD NO. 精准命中", "description": "查询号码与目录 BLD NO. 完全一致时直接命中。"},
        {"name": "OE 精准命中", "description": "查询号码与目录 OE NO.1 或 OE NO.2 完全一致时命中。"},
        {"name": "品牌号码组合前缀命中", "description": "查询号码（长度 ≥ 5）是目录品牌号的唯一前缀时命中。"},
        {"name": "品牌号码尾字母容错命中", "description": "查询号码末尾多出一个或多个字母，去掉后仍能唯一命中目录品牌号时命中。"},
        {"name": "品牌号码字符容错命中", "description": "查询号码将数字 0 与字母 O 互换后能唯一命中目录品牌号时命中。"},
        {"name": "PSA 号码点号容错命中", "description": "3520/3521 系列 PSA 号码忽略点号位置差异后命中。"},
        {"name": "人工确认映射", "description": "优先识别完整 BLD，再按各号码查询人工映射。"},
    ]


def load_manual_map(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    return {normalize_code(key): compact_text(value) for key, value in data.items() if compact_text(value)}


def save_manual_map(path: Path, mapping: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {normalize_code(key): compact_text(value) for key, value in mapping.items() if normalize_code(key) and compact_text(value)}
    with path.open("w", encoding="utf-8") as handle:
        json.dump(clean, handle, ensure_ascii=False, indent=2, sort_keys=True)


def catalog_summary(catalog: ProductCatalog) -> dict[str, int]:
    return {
        "products": len(catalog.rows),
        "oe_keys": len(catalog.by_oe),
        "bld_keys": len(catalog.by_bld),
        "manual_mappings": len(catalog.manual_map),
    }
