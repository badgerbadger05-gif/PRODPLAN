from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import func, or_, tuple_
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import set_committed_value

from ..models import (
    DefaultSpecification,
    Item,
    LedgerFutureSupply,
    LedgerFutureSupplyCurrent,
    MrpFreezeComponent,
    PaintWeldChainLink,
    PaintWeldPair,
    PlanningRun,
    ProductionOrder,
    ProductionOrderLineState,
    ProductionProduct,
    SpecComponent,
    StockBin,
    StockWarehouse,
    Unit,
)
from .production_control_common import (
    date_to_iso as _date_to_iso,
    looks_like_guid,
    to_float as _to_float,
    to_float_strict as _to_float_strict,
)
from .production_control_domain import (
    default_spec_id as _default_spec_id,
    unit_display as _unit_display,
)
from .item_ledger.future_supply_read import future_supply_model
from .planning_truth import (
    CAPABILITY_FUTURE_SUPPLY,
    CAPABILITY_PHYSICAL_LEDGER,
    require_accepted_truth,
)
from .production_output_truth import (
    accepted_product_output,
    accepted_product_remaining_expr,
)
from .one_c_export_common import DEFAULT_ORGANIZATION_REF1C
from .production_material_custody_projection import (
    MaterialCustodySnapshotUnavailable,
)


class MaterialCoverageSnapshotUnavailable(RuntimeError):
    def __init__(
        self,
        *,
        product_id: int,
        expected_generation_id: int,
        stored_generation_id: int | None,
    ) -> None:
        self.detail = {
            "code": "material_coverage_snapshot_unavailable",
            "status": "unavailable",
            "product_id": int(product_id),
            "expected_generation_id": int(expected_generation_id),
            "stored_generation_id": stored_generation_id,
            "reason": (
                "material coverage snapshot is missing or belongs to another "
                "Ledger generation; publish a complete Ledger generation"
            ),
        }
        super().__init__(self.detail["reason"])


def _components_for_product(
    db: Session,
    product: ProductionProduct,
    *,
    spec_id_override: int | None = None,
    unit_display_by_raw: Mapping[str, str] | None = None,
) -> Tuple[Optional[int], List[Dict[str, Any]]]:
    spec_id = int(spec_id_override) if spec_id_override is not None else _default_spec_id(db, product)
    if not spec_id:
        return None, []
    rows = (
        db.query(SpecComponent, Item)
        .join(Item, Item.item_id == SpecComponent.item_id)
        .filter(SpecComponent.spec_id == spec_id)
        .order_by(Item.item_name.asc())
        .all()
    )
    qty = _to_float_strict(accepted_product_output(product).remaining_qty, field="production_output.remaining_qty")
    components: List[Dict[str, Any]] = []
    for comp, item in rows:
        required = _to_float_strict(comp.quantity, field="spec_component.quantity") * qty
        if required <= 0:
            continue
        components.append(
            {
                "component_item_id": int(item.item_id),
                "item_code": str(item.item_code or ""),
                "item_name": str(item.item_name or ""),
                "item_article": str(item.item_article or ""),
                "unit": _bulk_unit_display(
                    db, item.unit, unit_display_by_raw=unit_display_by_raw,
                ),
                "qty_per_unit": _to_float(comp.quantity),
                "required_qty": required,
                "source_spec_id": spec_id,
                "characteristic_ref": "",
                "organization_ref": DEFAULT_ORGANIZATION_REF1C,
            }
        )
    return spec_id, components


class AmbiguousFrozenMaterialBom(ValueError):
    pass


@dataclass
class _BulkPreviewContext:
    """Shared read-only inputs for one bounded material-preview batch."""

    ledger_generation_id: int
    allow_building_read: bool
    positions: Dict[int, Dict[str, float]]
    custody: Any
    future_supply_eta: Dict[int, List[Dict[str, Any]]]
    reservation_orders: Dict[int, List[Dict[str, Any]]]
    resolved: Dict[int, tuple[int | None, Item | None, int, bool, int | None, List[Dict[str, Any]]]]
    unit_display_by_raw: Dict[str, str]
    workshop_warehouse_by_product: Dict[int, Tuple[str, str]]
    warehouse_stock_by_item: Dict[Tuple[str, int, str, str], float]
    feeder_warehouse_by_product: Dict[int, Tuple[str, str, str | None, str | None]]
    feeder_stock_by_item: Dict[Tuple[str, int, str, str], float]


def _material_workshop_warehouse(
    db: Session,
    product: ProductionProduct,
    *,
    custody_product_id: int,
    spec_id: int | None,
) -> Tuple[str, str]:
    """Return the canonical material destination for this executor line."""
    from .workshop_resolution import (
        resolve_workshop_for_product,
        warehouse_binding_for_workshop,
    )

    material_product = product
    if int(custody_product_id) != int(product.product_id):
        material_product = db.get(ProductionProduct, int(custody_product_id))
        if material_product is None:
            raise ValueError("Связанная строка заказа для material custody не найдена")
    workshop_id = resolve_workshop_for_product(
        db, material_product, spec_id=spec_id,
    )
    binding = warehouse_binding_for_workshop(db, workshop_id)
    if binding is None:
        return "", ""
    ref = str(binding.warehouse_ref1c or "")
    name = str(getattr(binding, "warehouse_name", "") or "")
    if ref and not name:
        # The binding stores the 1С business key (warehouse_ref1c), not the
        # local integer PK, so the name lookup must filter by ref1c. A
        # primary-key get with a GUID makes Postgres raise
        # InvalidTextRepresentation (invalid input syntax for type integer)
        # and kills the material-availability publication for the line.
        warehouse = (
            db.query(StockWarehouse)
            .filter(StockWarehouse.warehouse_ref1c == ref)
            .one_or_none()
        )
        name = str(getattr(warehouse, "warehouse_name", "") or "")
    return ref, name


def _material_feeder_warehouse(
    db: Session,
    product: ProductionProduct,
    *,
    custody_product_id: int,
    spec_id: int | None,
) -> Tuple[str, str, str | None, str | None]:
    """Resolve the one feeder configured for the executor's workshop."""
    from .workshop_resolution import resolve_workshop_for_product, warehouse_binding_for_workshop

    material_product = product
    if int(custody_product_id) != int(product.product_id):
        material_product = db.get(ProductionProduct, int(custody_product_id))
        if material_product is None:
            return "", "", None, "linked_custody_product_missing"
    workshop_id = resolve_workshop_for_product(db, material_product, spec_id=spec_id)
    binding = warehouse_binding_for_workshop(db, workshop_id)
    ref = str(getattr(binding, "feeder_warehouse_ref1c", "") or "") if binding else ""
    if not ref:
        return "", "", None, "workshop_feeder_assignment_missing"
    warehouse = db.query(StockWarehouse).filter(
        StockWarehouse.warehouse_ref1c == ref
    ).one_or_none()
    if warehouse is None:
        return "", "", None, "workshop_feeder_warehouse_unknown"
    revision = f"workshop-feeder:{int(workshop_id)}:{ref}"
    return ref, str(warehouse.warehouse_name or ref), revision, None


def _warehouse_stock(
    db: Session,
    *,
    ledger_generation_id: int,
    warehouse_refs: Sequence[str],
    physical_keys: Sequence[Tuple[int, str, str]],
) -> Dict[Tuple[str, int, str, str], float]:
    refs = sorted({str(ref) for ref in warehouse_refs if str(ref)})
    keys = sorted({(int(item_id), str(characteristic), str(organization)) for item_id, characteristic, organization in physical_keys})
    if not refs or not keys:
        return {}
    from .mrp_stock_helpers import current_stock_bin_query

    rows = (
        current_stock_bin_query(
            db,
            int(ledger_generation_id),
            StockBin.warehouse_ref1c,
            StockBin.item_id,
            StockBin.characteristic_ref,
            StockBin.organization_ref,
            StockBin.on_hand,
        )
        .filter(
            StockBin.warehouse_ref1c.in_(refs),
            tuple_(
                StockBin.item_id,
                StockBin.characteristic_ref,
                StockBin.organization_ref,
            ).in_(keys),
        )
        .all()
    )
    return {
        (
            str(warehouse_ref),
            int(item_id),
            str(characteristic_ref or ""),
            str(organization_ref or ""),
        ): _to_float_strict(
            qty, field="stock_bin.workshop_on_hand"
        )
        for warehouse_ref, item_id, characteristic_ref, organization_ref, qty in rows
    }


def _bulk_unit_display(
    db: Session,
    raw_unit: Any,
    *,
    unit_display_by_raw: Mapping[str, str] | None,
) -> str:
    """Use the scalar unit contract without a query per component in bulk."""

    if unit_display_by_raw is None:
        return _unit_display(db, raw_unit)
    raw = str(raw_unit or "").strip()
    if not raw:
        return ""
    resolved = unit_display_by_raw.get(raw)
    if resolved is not None:
        return resolved
    return "" if looks_like_guid(raw) else raw


def _resolve_preview_components(
    db: Session,
    product: ProductionProduct,
    *,
    unit_display_by_raw: Mapping[str, str] | None = None,
) -> tuple[int | None, Item | None, int, bool, int | None, List[Dict[str, Any]]]:
    """Resolve one product's canonical basis/BOM without availability reads."""
    basis_spec_id, basis_item, custody_product_id = _paint_weld_material_basis(db, product)
    material_product = product
    if custody_product_id != int(product.product_id):
        material_product = db.get(ProductionProduct, custody_product_id)
        if material_product is None:
            raise ValueError("Связанная строка заказа для material custody не найдена")
        basis_spec_id = _default_spec_id(db, material_product)
    ambiguous_bom = False
    try:
        frozen_components = (
            _frozen_components_for_product(
                db,
                material_product,
                parent_item_id=int(basis_item.item_id),
                unit_display_by_raw=unit_display_by_raw,
            )
            if basis_item is not None
            else None
        )
    except AmbiguousFrozenMaterialBom:
        ambiguous_bom = True
        frozen_components = []
    spec_id, components = _components_for_product(
        db,
        material_product,
        spec_id_override=basis_spec_id,
        unit_display_by_raw=unit_display_by_raw,
    )
    if frozen_components is not None:
        components = frozen_components
    return (
        basis_spec_id,
        basis_item,
        custody_product_id,
        ambiguous_bom,
        spec_id,
        components,
    )


def _unique_frozen_components(rows: Sequence[MrpFreezeComponent]) -> List[MrpFreezeComponent]:
    """Read one per-unit BOM, rather than its copies under every plan root."""
    unique: Dict[tuple, MrpFreezeComponent] = {}
    signatures: Dict[tuple, tuple] = {}
    for row in rows:
        key = (row.run_id, row.freeze_version, row.parent_item_id, row.component_item_id)
        signature = tuple(getattr(row, field) for field in (
            "spec_ref", "spec_version", "child_spec_ref", "child_spec_version",
            "parent_characteristic_ref", "parent_organization_ref", "parent_planning_stock_pool",
            "component_characteristic_ref", "component_organization_ref", "component_planning_stock_pool",
            "norm_qty_per_unit", "unit_coef",
        ))
        if key in signatures and signatures[key] != signature:
            raise AmbiguousFrozenMaterialBom("Frozen material BOM is ambiguous across plan roots")
        signatures[key] = signature
        unique.setdefault(key, row)
    return list(unique.values())


def _frozen_components_for_product(
    db: Session,
    product: ProductionProduct,
    *,
    parent_item_id: int,
    unit_display_by_raw: Mapping[str, str] | None = None,
) -> List[Dict[str, Any]] | None:
    order = getattr(product, "order", None)
    run_id = getattr(order, "source_run_id", None)
    if str(getattr(order, "source", "") or "").lower() != "mrp" or run_id is None:
        return None
    run = db.get(PlanningRun, int(run_id))
    if run is None or run.active_freeze_version is None:
        return []
    rows = (
        db.query(MrpFreezeComponent, Item)
        .join(Item, Item.item_id == MrpFreezeComponent.component_item_id)
        .filter(
            MrpFreezeComponent.run_id == int(run.run_id),
            MrpFreezeComponent.freeze_version == int(run.active_freeze_version),
            MrpFreezeComponent.parent_item_id == int(parent_item_id),
        )
        .order_by(Item.item_name.asc(), MrpFreezeComponent.id.asc())
        .all()
    )
    remaining_qty = _to_float_strict(
        accepted_product_output(product).remaining_qty,
        field="production_output.remaining_qty",
    )
    components: List[Dict[str, Any]] = []
    items_by_id = {int(item.item_id): item for _, item in rows}
    for frozen in _unique_frozen_components([frozen for frozen, _ in rows]):
        item = items_by_id[int(frozen.component_item_id)]
        qty_per_unit = _to_float_strict(
            frozen.norm_qty_per_unit,
            field="mrp_freeze_component.norm_qty_per_unit",
        ) * _to_float_strict(
            frozen.unit_coef,
            field="mrp_freeze_component.unit_coef",
        )
        required_qty = qty_per_unit * remaining_qty
        if required_qty <= 0:
            continue
        components.append(
            {
                "component_item_id": int(item.item_id),
                "item_code": str(item.item_code or ""),
                "item_name": str(item.item_name or ""),
                "item_article": str(item.item_article or ""),
                "unit": _bulk_unit_display(
                    db, item.unit, unit_display_by_raw=unit_display_by_raw,
                ),
                "qty_per_unit": qty_per_unit,
                "required_qty": required_qty,
                "source_spec_id": None,
                "source_spec_ref": str(frozen.spec_ref or ""),
                "source_spec_version": str(frozen.spec_version or "") or None,
                "characteristic_ref": str(frozen.component_characteristic_ref or ""),
                "organization_ref": str(
                    frozen.component_organization_ref or DEFAULT_ORGANIZATION_REF1C
                ),
            }
        )
    return components


def _paint_weld_material_basis(
    db: Session,
    product: ProductionProduct,
) -> tuple[int | None, Item | None, int]:
    """Resolve the BOM and custody owner used to cover one journal row.

    The painted row is the operator-facing entry point of a weld -> paint
    chain.  Its launch readiness is therefore owned by the welded item's BOM,
    not by stock of the welded intermediate.  If the welded executor already
    exists, its own custody reservations must count as this chain's coverage.
    """
    pair = (
        db.query(PaintWeldPair)
        .filter(
            PaintWeldPair.painted_item_id == int(product.item_id),
            PaintWeldPair.is_active.is_(True),
        )
        .one_or_none()
    )
    if pair is None:
        return None, None, int(product.product_id)

    welded_item = db.get(Item, int(pair.welded_item_id))
    welded_spec_id = None
    if welded_item is not None:
        preview = ProductionProduct(item_id=int(welded_item.item_id))
        welded_spec_id = _default_spec_id(db, preview)

    custody_product_id = int(product.product_id)
    if product.order_id is not None:
        link = (
            db.query(PaintWeldChainLink)
            .filter(PaintWeldChainLink.painted_order_id == int(product.order_id))
            .one_or_none()
        )
        if link is not None:
            welded_product_id = (
                db.query(ProductionProduct.product_id)
                .filter(ProductionProduct.order_id == int(link.welded_order_id))
                .order_by(ProductionProduct.line_number.asc(), ProductionProduct.product_id.asc())
                .scalar()
            )
            if welded_product_id is not None:
                custody_product_id = int(welded_product_id)
    return welded_spec_id, welded_item, custody_product_id


def _future_supply_eta_by_item(
    db: Session,
    item_ids: Sequence[int],
    *,
    ledger_generation_id: Optional[int],
    current_only: bool = False,
) -> Dict[int, List[Dict[str, Any]]]:
    """
    Per-item future ETA from one Ledger generation's ``ledger_future_supply``
    rows.

    Only exact rows with positive open quantity and ETA date are included.
    """
    ids = [int(x) for x in item_ids if x is not None]
    if not ids or ledger_generation_id is None:
        return {}

    source = future_supply_model(db, int(ledger_generation_id))
    query = db.query(
        source.item_id,
        source.eta_date,
        source.open_qty_at_cutoff,
        source.supply_kind,
        source.source_ref,
    ).filter(source.item_id.in_(ids))
    query = query.filter(source.ledger_generation_id == int(ledger_generation_id))
    query = (
        query
        .filter(source.evidence_status == "exact")
        .filter(source.open_qty_at_cutoff > 0)
        .filter(source.eta_date.isnot(None))
        .filter(source.supply_kind.in_(("supplier_order", "wip_order")))
    )
    rows = query.order_by(
            source.eta_date.asc().nulls_last(),
            source.source_ref.asc().nulls_last(),
        ).all()

    result: Dict[int, List[Dict[str, Any]]] = {}
    for iid, eta_date, open_qty, supply_kind, source_ref in rows:
        result.setdefault(int(iid), []).append(
            {
                "source": str(supply_kind),
                "date": _date_to_iso(eta_date),
                "qty": _to_float_strict(open_qty, field="ledger_future_supply.open_qty_at_cutoff"),
                "ref": str(source_ref or ""),
            }
        )
    return result

def _component_coverage_label(required: float, available: float) -> str:
    if required <= 1e-9:
        return "ok"
    if available + 1e-9 >= required:
        return "ok"
    if available > 1e-9:
        return "partial"
    return "shortage"


def _ui_coverage_status(label: str) -> str:
    return "ready" if label == "ok" else label


def _ui_coverage_label(label: str) -> str:
    return {
        "ok": "Обеспечен",
        "ready": "Обеспечен",
        "partial": "Частично",
        "shortage": "Дефицит",
        "unavailable": "Недоступно",
    }.get(label, label)


def _aggregate_coverage(component_labels: Sequence[str]) -> str:
    """
    Plan rules:
    - any 'shortage' -> 'shortage' (whole order blocked on at least one comp)
    - any 'partial' (and no shortage) -> 'partial'
    - all 'ok' -> 'ready'
    Empty list -> 'shortage' (no spec / no materials = nothing to cover with).
    """
    if not component_labels:
        return "shortage"
    if any(label == "unavailable" for label in component_labels):
        return "unavailable"
    if any(label == "shortage" for label in component_labels):
        return "shortage"
    if any(label == "partial" for label in component_labels):
        return "partial"
    return "ready"


def _reservation_orders_by_item(
    db: Session,
    reservation_state: Any,
    *,
    exclude_product_id: int,
) -> Dict[int, List[Dict[str, Any]]]:
    product_ids: List[int] = []
    for product_id, reservation in reservation_state.by_product.items():
        if int(product_id) == int(exclude_product_id):
            continue
        has_reservation = any(qty > 1e-9 for qty in reservation.in_transit.values()) or any(
            qty > 1e-9 for qty in reservation.at_workshop.values()
        )
        if has_reservation:
            product_ids.append(int(product_id))
    product_ids.sort()
    if not product_ids:
        return {}

    products = (
        db.query(ProductionProduct)
        .options(joinedload(ProductionProduct.order), joinedload(ProductionProduct.item))
        .filter(ProductionProduct.product_id.in_(product_ids))
        .all()
    )
    product_by_id = {int(product.product_id): product for product in products}
    result: Dict[int, List[Dict[str, Any]]] = {}
    for product_id in product_ids:
        product = product_by_id.get(product_id)
        reservation = reservation_state.by_product.get(product_id)
        if product is None or reservation is None:
            continue
        order = product.order
        display_number = str(getattr(order, "order_number", "") or "")
        for cid in sorted(set(reservation.in_transit) | set(reservation.at_workshop)):
            qty_total = reservation.total(cid)
            if qty_total <= 1e-9:
                continue
            result.setdefault(int(cid), []).append(
                {
                    "product_id": int(product.product_id),
                    "order_id": int(product.order_id),
                    "order_number": display_number,
                    "order_ref1c": str(getattr(order, "order_ref1c", "") or "") or None,
                    "item_name": str(getattr(product.item, "item_name", "") or ""),
                    "reserved_qty": qty_total,
                    "reserved_at_workshop_qty": reservation.at_workshop.get(cid, 0.0),
                    "reserved_in_transit_qty": reservation.in_transit.get(cid, 0.0),
                }
            )

    for rows in result.values():
        rows.sort(key=lambda row: (-_to_float(row.get("reserved_qty")), str(row.get("order_number") or "")))
    return result


def preview_materials(
    db: Session,
    product_id: int,
    *,
    ledger_generation_id: int | None = None,
    _product_override: ProductionProduct | None = None,
    _bulk_context: _BulkPreviewContext | None = None,
    _current_only: bool = False,
) -> Dict[str, Any]:
    """
    Return the BOM components required for a production line plus per-component
    availability and ETA. This is a pure candidate-builder calculation: it
    never mutates workflow state and can be pinned to a BUILDING generation.

    Per-component fields:
      required_qty   вЂ” needed for this order line
      available_qty  вЂ” signed stock minus open material-issue reservations
      missing_qty    вЂ” max(0, required - available)
      coverage       вЂ” 'ok' | 'partial' | 'shortage'
      eta_dates      вЂ” chronological list of {source, date, qty, ref} from
                       LedgerFutureSupply rows for the selected Ledger generation,
                       only populated when coverage is not 'ok'

    Order-level field `coverage` aggregates per-component labels per the plan
    rules (any shortage -> shortage, else any partial -> partial, else ready).
    """
    allow_building_read = ledger_generation_id is not None and not _current_only
    if ledger_generation_id is None:
        truth = require_accepted_truth(
            db,
            "production_control.material_coverage",
            required_capabilities=(
                CAPABILITY_PHYSICAL_LEDGER,
                CAPABILITY_FUTURE_SUPPLY,
            ),
        )
        ledger_generation_id = int(truth.generation_id)
    else:
        ledger_generation_id = int(ledger_generation_id)
    product = _product_override or (
        db.query(ProductionProduct)
        .options(
            joinedload(ProductionProduct.order),
            joinedload(ProductionProduct.item),
            joinedload(ProductionProduct.control_state),
        )
        .filter(ProductionProduct.product_id == int(product_id))
        .first()
    )
    if not product:
        raise ValueError("Строка заказа не найдена")
    resolved = (
        _bulk_context.resolved.get(int(product.product_id))
        if _bulk_context is not None
        else None
    )
    if resolved is None:
        resolved = _resolve_preview_components(db, product)
    (
        _basis_spec_id,
        basis_item,
        custody_product_id,
        ambiguous_bom,
        spec_id,
        resolved_components,
    ) = resolved
    components = deepcopy(resolved_components)

    comp_ids = [int(c["component_item_id"]) for c in components]
    if _bulk_context is not None:
        ledger_positions = {
            int(item_id): dict(position)
            for item_id, position in _bulk_context.positions.items()
            if int(item_id) in set(comp_ids)
        }
    else:
        from .item_ledger import item_ledger_position

        ledger_positions = item_ledger_position(
            db,
            comp_ids,
            ledger_generation_id=ledger_generation_id,
            allow_building_read=allow_building_read,
        )
    stock_by_item = {
        item_id: _to_float_strict(position["on_hand"], field="item_ledger_position.on_hand")
        for item_id, position in ledger_positions.items()
    }

    if _bulk_context is not None:
        reservation_state = _bulk_context.custody
    else:
        from .production_material_custody_projection import load_material_custody_projection

        if _current_only:
            from .production_material_custody_projection import load_compact_current_material_custody
            custody_generation, reservation_state = load_compact_current_material_custody(db, consumer="production.current_materials")
            if custody_generation != int(ledger_generation_id):
                raise ValueError("Поколение текущего снимка материалов изменилось")
        else:
            reservation_state = load_material_custody_projection(db, ledger_generation_id=int(ledger_generation_id))
    # Components held by OTHER lines are unavailable; components this line
    # already holds (in transit or delivered to its workshop) count as its own
    # coverage instead of re-entering the pool.
    reservations = reservation_state.total_by_item(
        exclude_product_id=custody_product_id
    )
    own_reservation = reservation_state.for_product(custody_product_id)
    if _bulk_context is not None:
        reserved_orders_by_item = {
            int(item_id): [
                dict(row)
                for row in values
                if int(row.get("product_id") or 0) != int(custody_product_id)
            ]
            for item_id, values in _bulk_context.reservation_orders.items()
        }
        future_supply_eta = {
            int(item_id): [dict(row) for row in values]
            for item_id, values in _bulk_context.future_supply_eta.items()
            if int(item_id) in set(comp_ids)
        }
    else:
        reserved_orders_by_item = _reservation_orders_by_item(
            db,
            reservation_state,
            exclude_product_id=custody_product_id,
        )
        future_supply_eta = _future_supply_eta_by_item(
            db,
            comp_ids,
            ledger_generation_id=ledger_generation_id,
            current_only=not allow_building_read,
        )
    if _bulk_context is not None:
        workshop_ref, workshop_name = _bulk_context.workshop_warehouse_by_product.get(
            int(product.product_id), ("", "")
        )
        workshop_stock_by_item = _bulk_context.warehouse_stock_by_item
        feeder_ref, feeder_name, feeder_source_revision, feeder_unavailable_reason = (
            _bulk_context.feeder_warehouse_by_product.get(
                int(product.product_id), ("", "", None, "workshop_feeder_assignment_missing")
            )
        )
        feeder_stock_by_item = _bulk_context.feeder_stock_by_item
    else:
        workshop_ref, workshop_name = _material_workshop_warehouse(
            db,
            product,
            custody_product_id=int(custody_product_id),
            spec_id=spec_id,
        )
        workshop_stock_by_item = _warehouse_stock(
            db,
            ledger_generation_id=int(ledger_generation_id),
            warehouse_refs=[workshop_ref],
            physical_keys=[
                (
                    int(component["component_item_id"]),
                    str(component.get("characteristic_ref") or ""),
                    str(component.get("organization_ref") or ""),
                )
                for component in components
            ],
        )
        feeder_ref, feeder_name, feeder_source_revision, feeder_unavailable_reason = (
            _material_feeder_warehouse(
                db, product, custody_product_id=int(custody_product_id), spec_id=spec_id,
            )
        )
        feeder_stock_by_item = _warehouse_stock(
            db,
            ledger_generation_id=int(ledger_generation_id),
            warehouse_refs=[feeder_ref],
            physical_keys=[
                (
                    int(component["component_item_id"]),
                    str(component.get("characteristic_ref") or ""),
                    str(component.get("organization_ref") or ""),
                )
                for component in components
            ],
        )

    for comp in components:
        iid = int(comp["component_item_id"])
        required = _to_float_strict(comp["required_qty"], field="component.required_qty")
        raw_stock = stock_by_item.get(iid, 0.0)
        reserved = reservations.get(iid, 0.0)
        own_reserved = own_reservation.total(iid)
        available = raw_stock - reserved - own_reserved
        own_at_workshop = own_reservation.at_workshop.get(iid, 0.0)
        own_in_transit = own_reservation.in_transit.get(iid, 0.0)
        characteristic_ref = str(comp.get("characteristic_ref") or "")
        organization_ref = str(comp.get("organization_ref") or "")
        exact_custody_scope_supported = (
            not characteristic_ref
            and organization_ref == DEFAULT_ORGANIZATION_REF1C
        )
        if workshop_ref:
            workshop_stock = workshop_stock_by_item.get(
                (workshop_ref, iid, characteristic_ref, organization_ref), 0.0
            )
            workshop_reserved_total = reservation_state.reserved_at_warehouse(
                workshop_ref, iid
            )
            own_at_workshop_cell = reservation_state.reserved_for_product_at_warehouse(
                int(custody_product_id),
                workshop_ref,
                iid,
                location_kind="workshop",
            )
            own_at_workshop_cell_total = reservation_state.reserved_for_product_at_warehouse(
                int(custody_product_id), workshop_ref, iid
            )
            workshop_reserved_other = max(
                0.0, workshop_reserved_total - own_at_workshop_cell_total
            )
            workshop_free = max(0.0, workshop_stock - workshop_reserved_total)
            workshop_overheld = max(0.0, workshop_reserved_total - workshop_stock)
            workshop_unavailable_reason = (
                "unsupported_exact_custody_scope"
                if not exact_custody_scope_supported
                else "negative_physical_stock"
                if workshop_stock < -1e-9
                else "custody_exceeds_physical"
                if workshop_overheld > 1e-9
                else None
            )
        else:
            workshop_stock = None
            own_at_workshop_cell = None
            workshop_reserved_other = None
            workshop_free = None
            workshop_overheld = None
            workshop_unavailable_reason = "workshop_warehouse_unresolved"
        if workshop_ref and workshop_unavailable_reason is None:
            workshop_covering = float(own_at_workshop_cell or 0.0) + float(workshop_free or 0.0)
            workshop_label = _component_coverage_label(required, workshop_covering)
        else:
            workshop_covering = None
            workshop_label = "unavailable"
        # Owner decision §60: launch coverage is global accepted free stock
        # plus every exact hold of this order, regardless of whether the hold
        # is still in transit or already at the workshop.  Workshop-local
        # readiness remains a separate field and still guards consumption.
        covering = available + own_reserved
        missing = max(0.0, required - covering)
        label = _component_coverage_label(required, covering)
        comp["available_qty"] = available
        comp["stock_qty"] = raw_stock
        comp["reserved_qty"] = reserved
        comp["reserved_for_order_qty"] = own_reserved
        comp["reserved_at_workshop_qty"] = own_at_workshop
        comp["reserved_in_transit_qty"] = own_in_transit
        comp["workshop_warehouse_ref1c"] = workshop_ref or None
        comp["workshop_warehouse_name"] = workshop_name or None
        comp["workshop_stock_qty"] = workshop_stock
        comp["workshop_reserved_for_order_qty"] = own_at_workshop_cell
        comp["workshop_reserved_other_qty"] = workshop_reserved_other
        comp["workshop_free_qty"] = workshop_free
        comp["workshop_overheld_qty"] = workshop_overheld
        comp["workshop_availability_reason"] = workshop_unavailable_reason
        comp["workshop_coverage_qty"] = workshop_covering
        comp["workshop_coverage_status"] = _ui_coverage_status(workshop_label)
        comp["workshop_coverage_label"] = _ui_coverage_label(workshop_label)
        if feeder_ref and exact_custody_scope_supported:
            feeder_stock = feeder_stock_by_item.get(
                (feeder_ref, iid, characteristic_ref, organization_ref), 0.0
            )
            feeder_reserved = reservation_state.reserved_at_warehouse(feeder_ref, iid)
            feeder_free = max(0.0, feeder_stock - feeder_reserved)
            feeder_need = max(0.0, required - own_reserved)
            feeder_pending = max(0.0, feeder_need - feeder_free)
            feeder_reason = None
            feeder_status = _component_coverage_label(feeder_need, feeder_free)
        else:
            feeder_stock = feeder_free = feeder_pending = None
            feeder_reason = feeder_unavailable_reason or (
                "feeder_assignment_missing" if not feeder_ref
                else "unsupported_exact_custody_scope"
            )
            feeder_status = "unavailable"
        comp["feeder_warehouse_ref1c"] = feeder_ref or None
        comp["feeder_warehouse_name"] = feeder_name or None
        comp["feeder_source_revision"] = feeder_source_revision
        comp["feeder_stock_qty"] = feeder_stock
        comp["feeder_free_qty"] = feeder_free
        comp["feeder_pending_qty"] = feeder_pending
        comp["feeder_status"] = _ui_coverage_status(feeder_status)
        comp["feeder_label"] = _ui_coverage_label(feeder_status)
        comp["feeder_unavailable_reason"] = feeder_reason
        comp["feeder_unavailable_label"] = (
            f"Для участка {workshop_name or 'не определён'} не указан склад-питатель"
            if feeder_reason == "workshop_feeder_assignment_missing"
            else "Склад-питатель участка не найден в справочнике складов"
            if feeder_reason == "workshop_feeder_warehouse_unknown"
            else None
        )
        comp["reserved_orders"] = reserved_orders_by_item.get(iid, [])
        comp["missing_qty"] = missing
        launch_covering = max(own_at_workshop, raw_stock - reserved)
        comp["launch_available_qty"] = max(0.0, launch_covering)
        comp["launch_coverage"] = _component_coverage_label(required, launch_covering)
        comp["coverage"] = label
        comp["availability_status"] = _ui_coverage_status(label)
        comp["coverage_status"] = _ui_coverage_status(label)
        comp["coverage_label"] = _ui_coverage_label(label)
        if ledger_positions:
            pos = ledger_positions.get(iid)
            if pos is not None:
                comp["ledger_available"] = pos["available"]
                comp["ledger_projected"] = pos["projected"]
                comp["ledger_uncovered"] = pos["uncovered"]
        if label == "ok":
            comp["eta_dates"] = []
            comp["expected_dates"] = []
        else:
            etas: List[Dict[str, Any]] = list(future_supply_eta.get(iid, []))
            etas.sort(key=lambda e: e.get("date") or "")
            comp["eta_dates"] = etas
            comp["expected_dates"] = [
                {
                    "source": eta.get("source"),
                    "date": eta.get("date"),
                    "qty": eta.get("qty"),
                    "order_number": eta.get("ref"),
                    "ref": eta.get("ref"),
                }
                for eta in etas
            ]

    order_coverage = "unavailable" if ambiguous_bom else _aggregate_coverage([str(c["coverage"]) for c in components])

    remaining = accepted_product_output(product).remaining_qty
    supported = max(Decimal('0'), Decimal(str(remaining)))
    launchable = supported
    for component in components:
        norm = Decimal(str(component['qty_per_unit']))
        if norm <= 0:
            supported = Decimal('0')
            launchable = Decimal('0')
            break
        if component.get('launch_coverage') != 'ok':
            launchable = min(launchable, _supported_whole_count(Decimal(str(component['launch_available_qty'])), norm))
        if component.get('coverage') == 'ok':
            continue
        covering = max(Decimal('0'), Decimal(str(component['required_qty'])) - Decimal(str(component['missing_qty'])))
        supported = min(supported, _supported_whole_count(covering, norm))
    # Executable production lots are whole output units. Fractional component
    # norms remain Decimal; future supply never increases physical support.
    supported = supported.to_integral_value(rounding=ROUND_FLOOR)
    launchable = launchable.to_integral_value(rounding=ROUND_FLOOR)
    if ambiguous_bom:
        supported = Decimal('0')
        launchable = Decimal('0')

    payload = {
        "ledger_generation_id": ledger_generation_id,
        "product_id": int(product.product_id),
        "order_number": str(product.order.order_number or ""),
        "item_name": str(product.item.item_name or ""),
        "item_article": str(product.item.item_article or ""),
        "qty": _to_float_strict(
            accepted_product_output(product).remaining_qty,
            field="production_output.remaining_qty",
        ),
        # Количество, скомандованное оператором по этой строке. Оно подвижно —
        # заказ исполнительный, — и по нему видно, что комплектацию посчитали на
        # прежнее количество и её пора пересобрать. `qty` для этого не годится:
        # он уже уменьшен на принятый выпуск и меняется вместе с Ledger.
        "line_quantity": _to_float_strict(
            accepted_product_output(product).planned_qty,
            field="production_output.planned_qty",
        ),
        "spec_id": spec_id,
        "components": components,
        "coverage": order_coverage,
        "coverage_status": order_coverage,
        "material_supported_qty": float(supported),
        "material_launchable_qty": float(launchable),
        "material_launch_coverage_status": "unavailable" if ambiguous_bom else _aggregate_coverage([str(c['launch_coverage']) for c in components]),
        "workshop_coverage_status": "unavailable" if ambiguous_bom else _aggregate_coverage([str(c['workshop_coverage_status']) for c in components]),
        "workshop_coverage_label": "Неоднозначная спецификация" if ambiguous_bom else _ui_coverage_label(_aggregate_coverage([str(c['workshop_coverage_status']) for c in components])),
        "coverage_label": "Неоднозначная спецификация" if ambiguous_bom else _ui_coverage_label(order_coverage),
        "coverage_basis": "welded_bom" if basis_item is not None else "direct_bom",
        "coverage_basis_item_id": int(basis_item.item_id) if basis_item is not None else int(product.item_id),
        "coverage_basis_item_name": str(basis_item.item_name or "") if basis_item is not None else str(product.item.item_name or ""),
        "coverage_basis_item_article": str(basis_item.item_article or "") if basis_item is not None else str(product.item.item_article or ""),
    }
    return payload


def preview_materials_bulk(
    db: Session,
    product_ids: Sequence[int],
    *,
    ledger_generation_id: int,
    _current_only: bool = False,
    _custody_override: Any | None = None,
    _use_current_stock_bins: bool = False,
) -> Dict[int, Dict[str, Any]]:
    """Preview bounded production products with shared Ledger read context.

    Product-specific BOM, frozen-plan, paint/weld, and custody-owner rules
    remain in :func:`preview_materials`.  Only immutable read inputs that are
    independent of the product being rendered are loaded once for the batch:
    item positions, custody projection, future-supply ETA rows, and reserved
    order display data.
    """
    ids = tuple(dict.fromkeys(int(value) for value in product_ids))
    if not ids:
        return {}
    products = (
        db.query(ProductionProduct)
        .options(
            joinedload(ProductionProduct.order),
            joinedload(ProductionProduct.item),
            joinedload(ProductionProduct.control_state),
        )
        .filter(ProductionProduct.product_id.in_(ids))
        .all()
    )
    products_by_id = {int(product.product_id): product for product in products}
    missing = [product_id for product_id in ids if product_id not in products_by_id]
    if missing:
        raise ValueError(f"Строка заказа не найдена: {missing[0]}")

    return _preview_material_products_bulk(
        db,
        products_by_id,
        ledger_generation_id=int(ledger_generation_id),
        _current_only=_current_only,
        _custody_override=_custody_override,
        _use_current_stock_bins=_use_current_stock_bins,
    )


def _preview_material_products_bulk(
    db: Session,
    products_by_id: Mapping[int, ProductionProduct],
    *,
    ledger_generation_id: int,
    _current_only: bool = False,
    _custody_override: Any | None = None,
    _use_current_stock_bins: bool = False,
) -> Dict[int, Dict[str, Any]]:
    """Render already-resolved product objects through one shared read context."""
    ids = tuple(products_by_id)
    if not ids:
        return {}

    unit_display_by_raw = {
        str(unit.unit_ref1c or "").strip(): str(
            unit.short_name or unit.unit_name or unit.unit_code or ""
        ).strip()
        for unit in db.query(Unit).all()
        if str(unit.unit_ref1c or "").strip()
    }
    resolved: dict[
        int,
        tuple[int | None, Item | None, int, bool, int | None, List[Dict[str, Any]]],
    ] = {}
    component_ids: set[int] = set()
    workshop_warehouse_by_product: Dict[int, Tuple[str, str]] = {}
    for product_id in ids:
        value = _resolve_preview_components(
            db,
            products_by_id[product_id],
            unit_display_by_raw=unit_display_by_raw,
        )
        resolved[product_id] = value
        component_ids.update(int(row["component_item_id"]) for row in value[5])
        workshop_warehouse_by_product[product_id] = _material_workshop_warehouse(
            db,
            products_by_id[product_id],
            custody_product_id=int(value[2]),
            spec_id=value[4],
        )

    from .item_ledger import item_ledger_position
    from .production_material_custody_projection import load_material_custody_projection

    generation_id = int(ledger_generation_id)
    positions = item_ledger_position(
        db,
        sorted(component_ids),
        ledger_generation_id=generation_id,
        allow_building_read=not _current_only,
        use_current_stock_bins=_use_current_stock_bins,
    )
    if _custody_override is not None:
        custody = _custody_override
    elif _current_only:
        from .production_material_custody_projection import load_compact_current_material_custody
        custody_generation, custody = load_compact_current_material_custody(db, consumer="production.current_materials_bulk")
        if custody_generation != generation_id:
            raise ValueError("Поколение текущего снимка материалов изменилось")
    else:
        custody = load_material_custody_projection(db, ledger_generation_id=generation_id)
    reservation_orders = _reservation_orders_by_item(
        db,
        custody,
        exclude_product_id=-1,
    )
    future_supply_eta = _future_supply_eta_by_item(
        db,
        sorted(component_ids),
        ledger_generation_id=generation_id,
        current_only=_current_only,
    )
    warehouse_stock_by_item = _warehouse_stock(
        db,
        ledger_generation_id=generation_id,
        warehouse_refs=[value[0] for value in workshop_warehouse_by_product.values()],
        physical_keys=[
            (
                int(component["component_item_id"]),
                str(component.get("characteristic_ref") or ""),
                str(component.get("organization_ref") or ""),
            )
            for value in resolved.values()
            for component in value[5]
        ],
    )
    feeder_warehouse_by_product = {
        int(product_id): _material_feeder_warehouse(
            db,
            products_by_id[product_id],
            custody_product_id=int(resolved[product_id][2]),
            spec_id=resolved[product_id][4],
        )
        for product_id in ids
    }
    feeder_stock_by_item = _warehouse_stock(
        db,
        ledger_generation_id=generation_id,
        warehouse_refs=[value[0] for value in feeder_warehouse_by_product.values()],
        physical_keys=[
            (
                int(component["component_item_id"]),
                str(component.get("characteristic_ref") or ""),
                str(component.get("organization_ref") or ""),
            )
            for value in resolved.values()
            for component in value[5]
        ],
    )
    context = _BulkPreviewContext(
        ledger_generation_id=generation_id,
        allow_building_read=not _current_only,
        positions=positions,
        custody=custody,
        future_supply_eta=future_supply_eta,
        reservation_orders=reservation_orders,
        resolved=resolved,
        unit_display_by_raw=unit_display_by_raw,
        workshop_warehouse_by_product=workshop_warehouse_by_product,
        warehouse_stock_by_item=warehouse_stock_by_item,
        feeder_warehouse_by_product=feeder_warehouse_by_product,
        feeder_stock_by_item=feeder_stock_by_item,
    )
    return {
        product_id: preview_materials(
            db,
            product_id,
            ledger_generation_id=generation_id,
            _product_override=products_by_id[product_id],
            _bulk_context=context,
            _current_only=_current_only,
        )
        for product_id in ids
    }


def preview_make_work_item_materials(
    db: Session,
    *,
    work_item_id: int,
    item_id: int,
    quantity: float,
    spec_id: int | None,
    ledger_generation_id: int,
    order_number: str,
    run_id: int | None = None,
    _current_only: bool = False,
) -> Dict[str, Any]:
    """Preview one saved MAKE obligation without creating an executor order."""
    item = db.get(Item, int(item_id))
    if item is None:
        raise ValueError("Номенклатура расчётной строки не найдена")
    preview_product = ProductionProduct(
        product_id=-int(work_item_id), order_id=-int(work_item_id), item_id=int(item_id),
        quantity=float(quantity), produced_qty=0, remaining_qty=float(quantity),
        spec_id=int(spec_id) if spec_id is not None else None,
    )
    set_committed_value(preview_product, "item", item)
    set_committed_value(preview_product, "order", ProductionOrder(
        order_number=str(order_number or ""),
        source="mrp" if run_id is not None else "1c",
        source_run_id=int(run_id) if run_id is not None else None,
    ))
    payload = preview_materials(
        db, -int(work_item_id), ledger_generation_id=int(ledger_generation_id),
        _product_override=preview_product,
        _current_only=_current_only,
    )
    payload["work_item_id"] = int(work_item_id)
    payload["product_id"] = None
    # Persisted as the stored snapshot, like a production line's: it keeps
    # ``line_quantity`` - the quantity it was previewed for - which the
    # work-item reader checks.  ``public_materials_payload`` shapes the HTTP
    # response, not the stored row.
    return payload


def preview_make_work_items_materials_bulk(
    db: Session,
    rows: Sequence[Mapping[str, Any]],
    *,
    ledger_generation_id: int,
    _current_only: bool = False,
    _allow_synthetic_ids: bool = False,
    _custody_override: Any | None = None,
    _use_current_stock_bins: bool = False,
) -> Dict[int, Dict[str, Any]]:
    """Render detailed MAKE snapshots with one transaction-bounded read context.

    This is the batch equivalent of :func:`preview_make_work_item_materials`.
    It still delegates every row to :func:`preview_materials`; only the
    immutable Ledger positions, custody state and future-supply inputs are
    shared for this call.
    """
    normalized: list[tuple[int, int, float, int | None, str, int | None]] = []
    seen: set[int] = set()
    for row in rows:
        work_item_id = int(row["work_item_id"])
        if (
            work_item_id == 0
            or (work_item_id < 0 and not _allow_synthetic_ids)
            or work_item_id in seen
        ):
            raise ValueError("Строки MAKE должны иметь уникальный положительный идентификатор")
        seen.add(work_item_id)
        normalized.append((
            work_item_id,
            int(row["item_id"]),
            float(row["quantity"]),
            int(row["spec_id"]) if row.get("spec_id") is not None else None,
            str(row.get("order_number") or ""),
            int(row["run_id"]) if row.get("run_id") is not None else None,
        ))
    if not normalized:
        return {}

    item_ids = sorted({item_id for _work_id, item_id, *_rest in normalized})
    items = {
        int(item.item_id): item
        for item in db.query(Item).filter(Item.item_id.in_(item_ids)).all()
    }
    missing = [item_id for item_id in item_ids if item_id not in items]
    if missing:
        raise ValueError(f"Номенклатура расчётной строки не найдена: {missing[0]}")

    products_by_id: dict[int, ProductionProduct] = {}
    work_id_by_product_id: dict[int, int] = {}
    for work_item_id, item_id, quantity, spec_id, order_number, run_id in normalized:
        product_id = -work_item_id
        preview_product = ProductionProduct(
            product_id=product_id,
            order_id=product_id,
            item_id=item_id,
            quantity=quantity,
            produced_qty=0,
            remaining_qty=quantity,
            spec_id=spec_id,
        )
        set_committed_value(preview_product, "item", items[item_id])
        set_committed_value(preview_product, "order", ProductionOrder(
            order_number=order_number,
            source="mrp" if run_id is not None else "1c",
            source_run_id=run_id,
        ))
        products_by_id[product_id] = preview_product
        work_id_by_product_id[product_id] = work_item_id

    previews = _preview_material_products_bulk(
        db,
        products_by_id,
        ledger_generation_id=int(ledger_generation_id),
        _current_only=_current_only,
        _custody_override=_custody_override,
        _use_current_stock_bins=_use_current_stock_bins,
    )
    result: Dict[int, Dict[str, Any]] = {}
    for product_id, payload in previews.items():
        work_item_id = work_id_by_product_id[int(product_id)]
        snapshot = dict(payload)
        snapshot["work_item_id"] = work_item_id
        snapshot["product_id"] = None
        result[work_item_id] = snapshot
    return result


def preview_make_work_items_coverage(
    db: Session,
    rows: Sequence[Mapping[str, Any]],
    *,
    ledger_generation_id: int,
    _current_only: bool = False,
    _custody_override: Any | None = None,
    _use_current_stock_bins: bool = False,
) -> Dict[int, Dict[str, str]]:
    """Calculate proposal material coverage in bulk for one Ledger generation.

    The production journal may contain thousands of unmaterialized MAKE rows.
    Calling :func:`preview_make_work_item_materials` once per row would reload
    the same Ledger positions and custody projection thousands of times.  This
    helper keeps the exact same coverage formula, but loads every specification,
    component position and custody hold once for the whole candidate.
    """
    proposals = [
        row for row in rows
        if row.get("work_item_id") is not None and row.get("spec_id") is not None
    ]
    if not proposals:
        return {}

    painted_item_ids = sorted({int(row["item_id"]) for row in proposals})
    welded_by_painted = {
        int(painted_id): int(welded_id)
        for painted_id, welded_id in (
            db.query(PaintWeldPair.painted_item_id, PaintWeldPair.welded_item_id)
            .filter(
                PaintWeldPair.is_active.is_(True),
                PaintWeldPair.painted_item_id.in_(painted_item_ids),
            )
            .all()
        )
    }
    welded_spec_by_item = {
        int(item_id): int(spec_id)
        for item_id, spec_id in (
            db.query(DefaultSpecification.item_id, DefaultSpecification.spec_id)
            .filter(DefaultSpecification.item_id.in_(sorted(set(welded_by_painted.values())) or [-1]))
            .order_by(DefaultSpecification.id.asc())
            .all()
        )
    }

    proposal_run_ids = sorted({int(row["source_run_id"]) for row in proposals if row.get("source_run_id") is not None})
    freeze_by_run = {
        int(run_id): int(freeze_version)
        for run_id, freeze_version in (
            db.query(PlanningRun.run_id, PlanningRun.active_freeze_version)
            .filter(PlanningRun.run_id.in_(proposal_run_ids))
            .filter(PlanningRun.active_freeze_version.isnot(None))
            .all()
        )
    }
    welded_parent_ids = sorted(set(welded_by_painted.values()))
    frozen_norms: Dict[Tuple[int, int], List[Tuple[int, float]]] = {}
    ambiguous_boms: set[Tuple[int, int]] = set()
    if proposal_run_ids and welded_parent_ids:
        frozen_rows = (
            db.query(MrpFreezeComponent)
            .filter(
                MrpFreezeComponent.run_id.in_(proposal_run_ids),
                MrpFreezeComponent.parent_item_id.in_(welded_parent_ids),
            )
            .order_by(MrpFreezeComponent.id.asc())
            .all()
        )
        grouped: Dict[Tuple[int, int], List[MrpFreezeComponent]] = {}
        for row in frozen_rows:
            if freeze_by_run.get(int(row.run_id)) == int(row.freeze_version):
                grouped.setdefault((int(row.run_id), int(row.parent_item_id)), []).append(row)
        resolved = []
        for key, group in grouped.items():
            try:
                resolved.extend(_unique_frozen_components(group))
            except AmbiguousFrozenMaterialBom:
                ambiguous_boms.add(key)
        for frozen in resolved:
            frozen_norms.setdefault(
                (int(frozen.run_id), int(frozen.parent_item_id)), []
            ).append(
                (
                    int(frozen.component_item_id),
                    _to_float_strict(frozen.norm_qty_per_unit, field="mrp_freeze_component.norm_qty_per_unit")
                    * _to_float_strict(frozen.unit_coef, field="mrp_freeze_component.unit_coef"),
                )
            )

    def _proposal_spec_id(row: Mapping[str, Any]) -> int:
        welded_item_id = welded_by_painted.get(int(row["item_id"]))
        if welded_item_id is not None and welded_item_id in welded_spec_by_item:
            return int(welded_spec_by_item[welded_item_id])
        return int(row["spec_id"])

    spec_ids = sorted({_proposal_spec_id(row) for row in proposals})
    component_rows = (
        db.query(
            SpecComponent.spec_id,
            SpecComponent.item_id,
            SpecComponent.quantity,
        )
        .filter(SpecComponent.spec_id.in_(spec_ids))
        .order_by(SpecComponent.spec_id.asc(), SpecComponent.component_id.asc())
        .all()
    )
    components_by_spec: Dict[int, List[Tuple[int, float]]] = {}
    component_ids: set[int] = {
        component_id
        for norms in frozen_norms.values()
        for component_id, _qty in norms
    }
    for spec_id, item_id, quantity in component_rows:
        component_id = int(item_id)
        components_by_spec.setdefault(int(spec_id), []).append(
            (component_id, _to_float_strict(quantity, field="spec_component.quantity"))
        )
        component_ids.add(component_id)

    from .item_ledger import item_ledger_position
    from .production_material_custody_projection import load_material_custody_projection

    positions = item_ledger_position(
        db,
        sorted(component_ids),
        ledger_generation_id=int(ledger_generation_id),
        allow_building_read=not _current_only,
        use_current_stock_bins=_use_current_stock_bins,
    )
    if _custody_override is not None:
        custody = _custody_override
    elif _current_only:
        from .production_material_custody_projection import (
            load_compact_current_material_custody,
        )

        custody_generation, custody = load_compact_current_material_custody(
            db, consumer="production.current_make_coverage"
        )
        if custody_generation != int(ledger_generation_id):
            raise ValueError("Поколение текущего снимка материалов изменилось")
    else:
        custody = load_material_custody_projection(
            db,
            ledger_generation_id=int(ledger_generation_id),
        )
    reserved_by_item = custody.total_by_item()

    result: Dict[int, Dict[str, str]] = {}
    for row in proposals:
        labels: List[str] = []
        quantity = _to_float_strict(row.get("quantity"), field="proposal.quantity")
        welded_item_id = welded_by_painted.get(int(row["item_id"]))
        run_id = int(row["source_run_id"]) if row.get("source_run_id") is not None else None
        if (run_id, welded_item_id) in ambiguous_boms:
            result[int(row["work_item_id"])] = {
                "coverage_status": "unavailable",
                "coverage_label": "Неоднозначная спецификация",
            }
            continue
        component_norms = (
            frozen_norms.get((run_id, welded_item_id), [])
            if run_id is not None and welded_item_id is not None
            else components_by_spec.get(_proposal_spec_id(row), [])
        )
        for component_id, qty_per_unit in component_norms:
            required = qty_per_unit * quantity
            on_hand = _to_float_strict(
                positions.get(component_id, {}).get("on_hand", 0.0),
                field="item_ledger_position.on_hand",
            )
            available = on_hand - _to_float(reserved_by_item.get(component_id))
            labels.append(_component_coverage_label(required, available))
        coverage = _aggregate_coverage(labels)
        result[int(row["work_item_id"])] = {
            "coverage_status": coverage,
            "coverage_label": _ui_coverage_label(coverage),
        }
    return result


# Внутреннее поле снимка комплектации: количество, скомандованное оператором по
# строке. По нему видно, что комплектацию считали на прежнее количество и её пора
# пересобрать. В публичный контракт `ProductionMaterialsResponse` оно не входит —
# тот запрещает лишние поля, — поэтому снимается на выходе к читателю.
_INTERNAL_MATERIAL_KEYS = ("line_quantity",)


def public_materials_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    public = dict(payload)
    for key in _INTERNAL_MATERIAL_KEYS:
        public.pop(key, None)
    return public


def _supported_whole_count(covering: Decimal, norm: Decimal) -> Decimal:
    count = (covering / norm).to_integral_value(rounding=ROUND_FLOOR)
    # Use the same coverage tolerance as a quantity-specific preview, rather
    # than losing an output unit to float serialization at an integer boundary.
    candidate = count + 1
    if _component_coverage_label(float(norm * candidate), float(covering)) == 'ok':
        count = candidate
    return count


def material_supported_snapshot_is_consistent(snapshot: Mapping[str, Any]) -> bool:
    """A known full-coverage count must not contradict its own quantity."""

    supported = snapshot.get('material_supported_qty')
    launchable = snapshot.get('material_launchable_qty')
    if supported is not None and launchable is None:
        return False
    quantity = snapshot.get('qty')
    return not (
        supported is not None and snapshot.get('coverage_status') == 'ready'
        and quantity is not None and float(quantity).is_integer()
        and supported != quantity
    )


def material_workshop_snapshot_is_consistent(snapshot: Mapping[str, Any]) -> bool:
    """A materialized executor snapshot must carry warehouse-local evidence."""
    if snapshot.get("workshop_coverage_status") in (None, ""):
        return False
    components = snapshot.get("components")
    if not isinstance(components, list) or any(
        not isinstance(component, Mapping)
        or "workshop_coverage_status" not in component
        or "workshop_free_qty" not in component
        for component in components
    ):
        return False
    return material_supported_snapshot_is_consistent(snapshot)


def _snapshot_matches_line_command(
    db: Session,
    product_id: int,
    material: Dict[str, Any],
) -> bool:
    """Комплектацию считали на то же количество, что скомандовано сейчас?

    Сравнивается только количество заказа — команда оператора. Принятый выпуск
    сюда не входит: он принадлежит Ledger, меняется своим чередом, и
    пересобирать снимок из-за него нельзя.
    """
    stored = material.get("line_quantity")
    if stored is None:
        # Снимок прежнего формата: сравнивать не с чем, отдаём как есть.
        return True
    product = db.get(ProductionProduct, int(product_id))
    if product is None:
        return True
    return abs(_to_float(product.quantity) - _to_float(stored)) <= 1e-6




def _active_product_ids(db: Session, *, limit: int = 0) -> List[int]:
    from sqlalchemy import or_

    from ..models import ProductionOrder
    from .production_control_common import DONE_STATE_KEY
    from .production_control_journal import _TERMINAL_LINE_STATUSES

    remaining_expr = accepted_product_remaining_expr(
        ProductionProduct.quantity,
        ProductionProduct.produced_qty,
    )
    query = (
        db.query(ProductionProduct.product_id)
        .join(ProductionOrder, ProductionOrder.order_id == ProductionProduct.order_id)
        .outerjoin(ProductionOrderLineState, ProductionOrderLineState.product_id == ProductionProduct.product_id)
        .filter(ProductionOrder.deletion_mark == False)
        .filter(or_(ProductionOrder.order_state_key.is_(None), func.lower(ProductionOrder.order_state_key) != DONE_STATE_KEY))
        .filter(remaining_expr > 0)
        .filter(func.coalesce(ProductionOrderLineState.status, "shortage").notin_(tuple(_TERMINAL_LINE_STATUSES)))
        .order_by(ProductionOrder.order_date.desc(), ProductionOrder.order_number.asc(), ProductionProduct.line_number.asc())
    )
    if limit:
        query = query.limit(max(0, int(limit)))
    return [int(row[0]) for row in query.all()]


def get_materials_snapshot(db: Session, product_id: int) -> Dict[str, Any]:
    """Read the persisted current journal coverage; never replay a snapshot."""

    from .. import models
    from .item_ledger.current_execution import (
        CurrentExecutionUnavailable,
        load_current_execution_rows,
        require_current_execution_scope,
    )

    manifest = require_current_execution_scope(
        db,
        entity_kind="production_control_journal",
        scope_key="production:all-live-orders",
    )
    matching = [
        row for row in load_current_execution_rows(
            db,
            entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
        )
        if int((row.payload or {}).get("product_id") or 0) == int(product_id)
    ]
    if len(matching) != 1:
        raise CurrentExecutionUnavailable("current production material row is missing or ambiguous")
    material = (matching[0].payload or {}).get("material_coverage_snapshot")
    if not isinstance(material, dict):
        raise CurrentExecutionUnavailable("current production material coverage is missing")
    if not material_workshop_snapshot_is_consistent(material):
        raise CurrentExecutionUnavailable(
            "current production material coverage lacks warehouse-local evidence"
        )
    public = public_materials_payload(material)
    public["truth_status"] = "accepted"
    # Generation provenance belongs to the accepted current manifest, not to
    # the persisted nested material DTO.  Reattach it only at this read
    # boundary for the response contract without creating a GC-blocking JSON
    # dependency inside ``current_execution_row.payload``.
    public["ledger_generation_id"] = int(manifest.source_generation_id or 0)
    generation = db.get(models.LedgerGeneration, int(manifest.source_generation_id or 0))
    public["cutoff"] = generation.cutoff.isoformat() if generation and generation.cutoff else None
    return public
