"""Material master writes and shared plate identity checks."""
from __future__ import annotations

from app.modules.tubes.bom_catalog import require_bom_tube
from app.platform.stamping_references import current_stamping_source_ids

from .bom_common import PART_FIELDS, PLATE, TUBE_KINDS, part, plate_code, positive, revision_time
from .costing_grades import MATERIAL_GRADES
from .domain import material_grade_for_code
from .specification import _parse_material_spec_text
from .weights import validated_net_weight


class PlateConflict(ValueError):
    pass


def reserved_plate_code(code):
    if code.startswith("板料/"):
        return True
    grade, _, spec = code.partition("/")
    dimensions = spec.split("×")
    if grade.upper() not in MATERIAL_GRADES or len(dimensions) != 3:
        return False
    try:
        dims = [positive(v, "板料尺寸") for v in dimensions]
    except ValueError:
        return False
    row = dict(zip(("thickness", "width", "length"), dims, strict=True))
    return code.casefold() == plate_code(grade, row).casefold()


def reserved_stamp_codes(conn):
    # The code itself is the durable source ID for a locally created BOM stamp.
    return {key[4:].casefold() for key in current_stamping_source_ids(conn) if key.startswith("bom/")}


def stamp_fields(conn, code, data, *, creating, reserved):
    if creating and code.casefold() in (reserved_stamp_codes(conn) if reserved is None else reserved):
        raise ValueError("成本单仍在引用此编码的原材料来源，请先解除引用或使用其他编码。")
    dims = _parse_material_spec_text(data.get("spec"))
    plate = stock(conn, material_grade_for_code(code), dims, stamp_code=code)
    pieces = positive(data.get("pieces"), "下料只数")
    blank = dict(thickness=dims[0], width=dims[1], length=dims[2], pieces=pieces)
    return dict(plate=plate, pieces=pieces, net_weight=validated_net_weight(blank, data.get("net_weight")))


def save_part(conn, values):
    if values["kind"] in TUBE_KINDS:
        require_bom_tube(conn, values["code"])
    changed = conn.execute("""INSERT INTO bom_parts(code,name,model,kind,plate,pieces,net_weight,grade,thickness,width,length,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET name=excluded.name,model=excluded.model,
        plate=excluded.plate,pieces=excluded.pieces,net_weight=excluded.net_weight,updated_at=excluded.updated_at
        WHERE bom_parts.kind=excluded.kind""",
        [*(values.get(k) for k in PART_FIELDS), revision_time()])
    if changed.rowcount != 1:
        raise ValueError(f"编码 {values['code']} 已被其他类型的物料使用，请核对编码。")


def stock(conn, grade, dimensions, *, stamp_code):
    dims = [positive(v, "板料尺寸") for v in dimensions]
    row = dict(zip(("thickness", "width", "length"), dims, strict=True))
    code = plate_code(grade, row)
    if stamp_code.casefold() == code.casefold():
        raise PlateConflict(f"冲压件编码不能与板料编码 {code} 相同，请更换零件编码。")
    existing = part(conn, code)
    if existing:
        if (existing["kind"] != PLATE or existing["code"] != code or existing["grade"] != grade
                or existing["plate"] or any(existing[key] != dim for key, dim in row.items())):
            raise PlateConflict(f"板料编码 {code} 与已有物料冲突，请先核对材料明细中的编码、类型和规格。")
    else:
        save_part(conn, {**row, "code": code, "name": grade, "grade": grade, "kind": PLATE})
    return code
