"""Persisted read boundary for the production-control journal.

The expensive journal projection is built while a Ledger generation is still
``building``.  Public GETs only page immutable rows belonging to the current
accepted generation; they never rebuild the projection or fall back to live
operational tables.

Mutation services intentionally remain separate.  They validate and write
commands against normalized state, while a later worker publication produces
the next read model.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

from fastapi.encoders import jsonable_encoder
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app import models
from app.services.bom_specification_resolver import BomSpecificationResolver
from app.services.production_control_printing import build_route_sheet_snapshot_payloads
from app.services.production_control_live_launch import (
    overlay_execution_state,
    overlay_launch_facts,
    route_sheets_after_cutoff,
)
from app.services.item_ledger.drum_schedule_persistence import (
    DrumReadinessLinkMissing,
    drum_readiness_view,
)
from app.services.item_ledger.future_supply_capture import verify_future_supply_capture
from app.services.item_ledger.reservation import (
    replenishment_remaining,
    reservation_business_identity,
)
from app.services.planning_truth import (
    CAPABILITY_EXECUTION_ALLOCATIONS,
    CAPABILITY_PHYSICAL_LEDGER,
    CAPABILITY_PLANNING_SNAPSHOTS,
    CAPABILITY_PRODUCTION_CONTROL_JOURNAL,
    CAPABILITY_RESERVATION_REPLAY,
    PlanningTruthReadiness,
    PlanningTruthUnavailable,
    get_truth_state,
)
from app.services.production_control_journal import (
    _ShelfPull,
    STATUS_FILTER_GROUPS,
    _build_make_proposals_from_work_like,
    list_journal,
    list_make_proposals,
)
from app.services.production_control_common import DONE_STATE_KEY


CONSUMER = "production_control_journal"
SNAPSHOT_KEY = "journal:v1"
ROW_KIND = "production_order"
PROPOSAL_ROW_KIND = "production_proposal"
ROW_KINDS = (ROW_KIND, PROPOSAL_ROW_KIND)
REQUIRED = (
    CAPABILITY_PHYSICAL_LEDGER,
    CAPABILITY_RESERVATION_REPLAY,
    CAPABILITY_EXECUTION_ALLOCATIONS,
    CAPABILITY_PLANNING_SNAPSHOTS,
    CAPABILITY_PRODUCTION_CONTROL_JOURNAL,
)
_PAGE_SIZE = 500


class ProductionControlJournalUnavailable(RuntimeError):
    def __init__(self, detail: dict[str, Any]):
        self.detail = detail
        super().__init__(detail["reason"])

    def as_dict(self) -> dict[str, Any]:
        return dict(self.detail)


class RouteSheetSnapshotUnavailable(RuntimeError):
    def __init__(self, detail: dict[str, Any]):
        self.detail = detail
        super().__init__(detail["reason"])

    def as_dict(self) -> dict[str, Any]:
        return dict(self.detail)


class ProductionControlJournalPromotionError(RuntimeError):
    """A building journal candidate cannot be exposed as accepted truth."""


def _public_journal_row(payload: Mapping[str, Any]) -> dict[str, Any]:
    row = dict(payload)
    snapshot = row.get("material_coverage_snapshot")
    if row.get("product_id") is not None and (
        not isinstance(snapshot, Mapping)
        or snapshot.get("coverage_status") in (None, "")
    ):
        row["coverage_status"] = "unavailable"
        row["coverage_label"] = "Недоступно"
        row["material_coverage_status"] = "unavailable"
        row["material_coverage_label"] = "Недоступно"
    row.pop("material_coverage_snapshot", None)
    row.pop("_route_sheet_snapshot", None)
    row.pop("_material_quantity_snapshots", None)
    # reservation_id is an internal compatibility locator.  It remains in
    # the saved/current payload for mutation resolution, but is not part of
    # the public journal DTO (which deliberately forbids extra fields).
    row.pop("reservation_id", None)
    return row


def _current_executor_payloads(db, truth, product_ids, run_ids, roots_by_product, *, material_snapshots=None):
    from .production_control_material_availability import preview_materials_bulk
    ids = sorted(set(map(int, product_ids)))
    materials = dict(material_snapshots or {})
    missing_material_ids = [product_id for product_id in ids if product_id not in materials]
    if missing_material_ids:
        materials.update(preview_materials_bulk(
            db, missing_material_ids,
            ledger_generation_id=truth.generation_id, _current_only=True,
        ))
    routes = build_route_sheet_snapshot_payloads(db, product_ids=ids, ledger_generation_id=truth.generation_id)
    result = {}
    for product_id in ids:
        page = list_journal(db, truth=truth, _accepted_run_ids_override=run_ids,
                            _material_coverage_by_product=materials, product_id=product_id, limit=2)
        if len(page["rows"]) != 1:
            raise ValueError("Строка заказа недоступна для публикации")
        row = dict(page["rows"][0])
        row["material_coverage_snapshot"] = materials[product_id]
        row["_route_sheet_snapshot"] = routes[product_id]
        row["root_item_ids"] = list(roots_by_product.get(product_id) or [])
        row["current_identity"] = _candidate_business_identity(row)
        row.pop("journal_row_key", None)
        row.pop("work_item_id", None)
        result[row["current_identity"]] = _compact_business_payload(row)
    return result


def _publish_local_payloads(
    db, truth, manifest, payloads, *,
    affected_product_ids: Sequence[int] = (),
    affected_identities: Sequence[str] = (),
):
    from .item_ledger.current_execution import publish_current_production_control_from_payload
    from .accepted_command_mutation import (
        lock_accepted_mutation_state,
        record_locked_accepted_production_mutation,
    )
    expected_manifest = (
        int(manifest.source_generation_id or 0),
        str(manifest.source_revision or ""),
        str(manifest.content_hash or ""),
        bool(manifest.result_ready),
    )
    pointer, mutation_state = lock_accepted_mutation_state(db)
    if int(pointer.current_generation_id or 0) != int(truth.generation_id):
        raise RuntimeError("accepted pointer moved before local payload publication")
    manifest = (
        db.query(models.CurrentExecutionScope)
        .filter_by(
            entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
        )
        .populate_existing()
        .with_for_update()
        .one()
    )
    actual_manifest = (
        int(manifest.source_generation_id or 0),
        str(manifest.source_revision or ""),
        str(manifest.content_hash or ""),
        bool(manifest.result_ready),
    )
    if actual_manifest != expected_manifest:
        raise RuntimeError("production manifest changed before local payload publication")
    rows = [payloads[key] for key in sorted(payloads)]
    prefix = f"accepted:g{truth.generation_id}:production_control_journal:local"
    meta = dict(manifest.summary or {})
    meta.pop("row_count", None)
    published = publish_current_production_control_from_payload(db, int(truth.generation_id),
        {"meta": meta, "rows": rows, "summary": {"total_rows": len(rows)}}, source_revision=prefix)
    db.flush()
    revision = f"{prefix}:{manifest.content_hash[:20]}"
    manifest.source_revision = revision
    db.flush()
    if not published.idempotent:
        record_locked_accepted_production_mutation(
            db,
            pointer=pointer,
            state=mutation_state,
            mutation_kind="production_payload",
            product_ids=affected_product_ids,
            business_identities=affected_identities,
        )
    return revision


def rebase_production_payload_for_accepted_mutations(
    db: Session,
    payload: Mapping[str, Any],
    *,
    parent_generation_id: int,
    product_ids: Sequence[int],
    business_identities: Sequence[str] = (),
    target_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Overlay accepted command metadata on canonical TARGET journal rows.

    The caller must rebuild ``target_payload`` with the target generation's
    physical/custody context after the command.  Target rows own every factual
    quantity, coverage and residual proposal; current accepted rows contribute
    only operational metadata and compatible quantity-preview caches.
    """
    from .planning_truth import require_accepted_truth
    from .item_ledger.current_execution import load_current_execution_rows

    ids = sorted({int(value) for value in product_ids})
    identities = sorted({str(value) for value in business_identities if str(value)})
    if not ids and not identities:
        return dict(target_payload or payload)
    truth = require_accepted_truth(db, "production.publisher_rebase")
    if int(truth.generation_id or 0) != int(parent_generation_id):
        raise RuntimeError("accepted pointer moved before production payload rebase")
    if target_payload is None:
        raise RuntimeError("accepted mutation rebase requires canonical target payload")

    result = deepcopy(dict(target_payload))
    rows = [deepcopy(dict(row)) for row in target_payload.get("rows") or ()]
    target_by_identity = {
        str(row.get("current_identity") or ""): row
        for row in rows if str(row.get("current_identity") or "")
    }
    target_by_product = {
        int(row["product_id"]): row
        for row in rows if row.get("product_id") is not None
    }
    current_rows_by_id: dict[int, Any] = {}
    if identities:
        for current in load_current_execution_rows(
            db, entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
            business_identities=identities,
        ):
            current_rows_by_id[int(current.id)] = current
    if ids:
        for current in load_current_execution_rows(
            db, entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
            product_ids=ids,
        ):
            current_rows_by_id[int(current.id)] = current
    current_by_identity = {
        str(row.business_identity): deepcopy(dict(row.payload or {}))
        for row in current_rows_by_id.values()
    }

    metadata_keys = (
        "order_ref1c", "order_one_c_number", "status", "issue_status",
        "issue_count", "route_sheet_printed_at", "comment",
        "available_actions", "selection_disabled_reason", "opened_at",
    )
    product_basis_keys = (
        "product_id", "order_id", "item_id", "quantity", "spec_id",
        "spec_revision_hash",
    )
    proposal_basis_keys = (
        "item_id", "source_mrp_requirement_id", "source_run_id",
        "reservation_id", "quantity", "launchable_qty",
        "materialized_order_qty", "spec_id", "spec_revision_hash",
    )

    for product_id in ids:
        target = target_by_product.get(product_id)
        if target is None:
            raise RuntimeError("canonical target payload lacks accepted executor")
        identity = str(target.get("current_identity") or "")
        current = current_by_identity.get(identity)
        if current is None:
            raise RuntimeError("accepted executor metadata is unavailable")
        if not all(target.get(key) == current.get(key) for key in product_basis_keys):
            raise RuntimeError("production business basis changed during metadata reconciliation")
        for key in metadata_keys:
            if key in current:
                target[key] = deepcopy(current[key])

    for identity in identities:
        current = current_by_identity.get(identity)
        target = target_by_identity.get(identity)
        if current is None or target is None:
            # Insert/delete/residual transitions are already represented by the
            # canonical target builder. Never resurrect a parent-current row.
            continue
        basis_keys = (
            product_basis_keys
            if target.get("product_id") is not None
            else proposal_basis_keys
        )
        cache_basis_compatible = (
            all(target.get(key) == current.get(key) for key in basis_keys)
            and target.get("material_coverage_snapshot")
            == current.get("material_coverage_snapshot")
        )
        if cache_basis_compatible:
            if "_material_quantity_snapshots" in current:
                target["_material_quantity_snapshots"] = deepcopy(
                    current["_material_quantity_snapshots"]
                )
        else:
            target.pop("_material_quantity_snapshots", None)

    result["rows"] = rows
    if isinstance(result.get("meta"), Mapping):
        result["meta"] = {**dict(result["meta"]), "row_count": len(rows)}
    if isinstance(result.get("summary"), Mapping):
        result["summary"] = {**dict(result["summary"]), "total_rows": len(rows)}
    return result


def publish_current_executor_changes(db: Session, product_ids: Sequence[int], *,
                                     expected_source_revision: str | None = None,
                                     current_identities: Sequence[str] | None = None,
                                     recalculate_materials: bool = False) -> dict[str, Any]:
    """Worker publication after operational changes, including 1C export.

    Refreshes saved journal/material/print results for current executors only.
    It neither exports documents nor changes frozen obligations or proposals.
    """
    from fastapi import HTTPException
    from .planning_truth import require_accepted_truth
    from .production_control_journal import _accepted_fixed_run_ids
    from .item_ledger.current_execution import require_current_execution_scope, load_current_execution_rows
    db.query(models.PlanningTruthState).filter_by(id=1).with_for_update().one()
    truth = require_accepted_truth(db, "production.executor_publish")
    manifest = require_current_execution_scope(db, entity_kind="production_control_journal", scope_key="production:all-live-orders")
    if expected_source_revision is not None and manifest.source_revision != expected_source_revision:
        raise HTTPException(409, detail="Снимок журнала изменился. Обновите журнал.")
    records = load_current_execution_rows(db, entity_kind="production_control_journal", scope_key="production:all-live-orders")
    by_product = {int(row.payload["product_id"]): row for row in records if row.payload.get("product_id") is not None}
    ids = sorted(set(map(int, product_ids)))
    if not ids or any(pid not in by_product for pid in ids):
        raise ValueError("Текущая строка выбранного заказа недоступна")
    if current_identities is not None and set(current_identities) != {by_product[pid].business_identity for pid in ids}:
        raise ValueError("Текущие строки не совпадают с выбранными заказами")
    # A shared paint/weld sheet contains both orders and both transfers.
    order_ids = {int(by_product[pid].payload["order_id"]) for pid in ids}
    links = db.query(models.PaintWeldChainLink).filter(or_(
        models.PaintWeldChainLink.painted_order_id.in_(order_ids),
        models.PaintWeldChainLink.welded_order_id.in_(order_ids))).all()
    related = {int(value) for link in links for value in (link.painted_order_id, link.welded_order_id)}
    ids = sorted(set(ids) | {pid for pid, row in by_product.items() if int(row.payload.get("order_id") or 0) in related})
    payloads = {str(row.business_identity): deepcopy(dict(row.payload)) for row in records}
    # 1C document references and issue lifecycle are operational metadata.
    # Keep the already accepted material calculation when its quantity/spec
    # basis is unchanged; an unpublished physical tail must not prevent a
    # successful export's number from appearing in the journal and print.
    material_snapshots = {pid: deepcopy(by_product[pid].payload.get("material_coverage_snapshot")) for pid in ids}
    products = {int(product.product_id): product for product in db.query(models.ProductionProduct)
                .filter(models.ProductionProduct.product_id.in_(ids)).all()}
    recalculated = [pid for pid in ids if recalculate_materials or not material_snapshots[pid]
                    or Decimal(str(products[pid].quantity)) != Decimal(str(by_product[pid].payload.get("quantity")))
                    or products[pid].spec_id != by_product[pid].payload.get("spec_id")
                    or products[pid].spec_revision_hash != by_product[pid].payload.get("spec_revision_hash")]
    if recalculated:
        from .production_control_material_availability import preview_materials_bulk
        material_snapshots.update(preview_materials_bulk(db, recalculated,
                                  ledger_generation_id=truth.generation_id, _current_only=True))
    updated = _current_executor_payloads(db, truth, ids,
        _accepted_fixed_run_ids(db, ledger_generation_id=truth.generation_id),
        {pid: by_product[pid].payload.get("root_item_ids") for pid in ids}, material_snapshots=material_snapshots)
    for pid in ids:
        payloads.pop(str(by_product[pid].business_identity), None)
    payloads.update(updated)
    revision = _publish_local_payloads(
        db, truth, manifest, payloads,
        affected_product_ids=ids,
        affected_identities=tuple(sorted(updated)),
    )
    return {"status": "refreshed", "product_ids": ids,
            "current_identities": sorted(updated), "source_revision": revision}


def publish_local_make_changes(db: Session, work_item_ids: Sequence[int]) -> str:
    """Publish bounded local executors and their residual MAKE rows atomically.

    Called by the command worker, never by a public GET. Frozen obligations
    and accepted physical truth stay unchanged; existing canonical builders
    own every quantity, status, material and route-sheet result.
    """
    from .planning_truth import require_accepted_truth
    from .mrp_mutation_guard import require_current_run, require_selected_make_work_items
    from .production_control_journal import _active_mrp_products_for_requirement
    from .production_control_material_availability import preview_make_work_item_materials
    from .item_ledger.current_execution import (
        require_current_execution_scope, load_current_execution_rows,
    )

    truth = require_accepted_truth(db, "production.local_make_publish")
    manifest = require_current_execution_scope(db, entity_kind="production_control_journal", scope_key="production:all-live-orders")
    records = load_current_execution_rows(db, entity_kind="production_control_journal", scope_key="production:all-live-orders")
    payloads = {str(row.business_identity): deepcopy(dict(row.payload)) for row in records}
    affected_identity_set: set[str] = set()
    affected_product_set: set[int] = set()
    for work_id in sorted(set(map(int, work_item_ids))):
        work = db.get(models.ReplenishmentWorkItem, work_id)
        if work is None:
            raise ValueError("Рабочая строка не найдена")
        run, generation_id = require_current_run(db, work.run_id, consumer="production.local_make_publish")
        owner = require_selected_make_work_items(db, [work], run=run, generation_id=generation_id)[work.id]
        identity = f"mrp-reservation:{owner.current_identity}"
        affected_identity_set.add(identity)
        previous = payloads.get(identity)
        if previous is None:
            raise ValueError("Текущая строка MRP недоступна")
        requirement = db.get(models.MrpRequirement, work.requirement_id)
        products = [product for product, _ in _active_mrp_products_for_requirement(db, requirement)]
        ids = [int(product.product_id) for product in products]
        executors = _current_executor_payloads(db, truth, ids, [run.run_id],
                         {pid: previous.get("root_item_ids") for pid in ids})
        payloads.update(executors)
        affected_identity_set.update(executors)
        affected_product_set.update(ids)
        remaining = replenishment_remaining(owner.replenishment_required_qty, owner.replenishment_received_qty)
        source = SimpleNamespace(id=work.id, reservation_id=owner.id, item_id=work.item_id,
                                 requirement_id=work.requirement_id, run_id=run.run_id,
                                 replenishment_required_qty=owner.replenishment_required_qty,
                                 replenishment_fulfilled_qty=owner.replenishment_received_qty,
                                 replenishment_remaining_qty=remaining)
        shelves = {}
        if previous.get("launch_source") == "shelf_pull":
            require_current_execution_scope(db, entity_kind="shelf_projection", scope_key="shelf:all-live-mrps")
            for saved in load_current_execution_rows(db, entity_kind="shelf_projection", scope_key="shelf:all-live-mrps"):
                shelf = saved.payload
                if int(shelf.get("item_id") or 0) == work.item_id:
                    shelves[work.item_id] = _ShelfPull(work.item_id, str(shelf["warehouse_ref1c"]),
                         float(shelf["pull_qty"]), float(shelf["materialized_qty"]),
                         date.fromisoformat(shelf["first_shortage_date"]) if shelf.get("first_shortage_date") else None,
                         date.fromisoformat(shelf["latest_start_date"]) if shelf.get("latest_start_date") else None)
                    break
            if not shelves:
                raise ValueError("Текущий снимок полки недоступен")
        proposals = _build_make_proposals_from_work_like(db, ledger_generation_id=generation_id,
                     run_ids=[run.run_id], work_items=[source],
                     readiness_pull_by_run_item=_drum_readiness_pull_by_run_item(db, generation_id), shelf_by_item=shelves)
        if proposals:
            row = dict(proposals[0])
            row["current_identity"] = identity
            row["reservation_id"] = owner.id
            row["root_item_ids"] = list(previous.get("root_item_ids") or [])
            if row.get("spec_id") is not None and row.get("launchable_qty", 0) > 0:
                snapshot = preview_make_work_item_materials(db, work_item_id=work.id,
                           item_id=work.item_id, quantity=row["launchable_qty"], spec_id=row["spec_id"],
                           ledger_generation_id=generation_id, order_number=row["order_number"], run_id=run.run_id, _current_only=True)
                snapshot.pop("work_item_id", None)
                row["material_coverage_snapshot"] = _compact_business_payload(snapshot)
                row.update(coverage_status=snapshot["coverage_status"], coverage_label=snapshot["coverage_label"],
                           material_coverage_status=snapshot["coverage_status"], material_coverage_label=snapshot["coverage_label"])
            row.pop("journal_row_key", None)
            row.pop("work_item_id", None)
            payloads[identity] = _compact_business_payload(row)
        else:
            payloads.pop(identity, None)
    affected_identities = tuple(sorted(affected_identity_set))
    affected_product_ids = tuple(sorted(affected_product_set))
    return _publish_local_payloads(
        db, truth, manifest, payloads,
        affected_product_ids=affected_product_ids,
        affected_identities=affected_identities,
    )


def prepare_current_work_materials(db: Session, *, work_item_id: int, qty: float,
                                  current_identity: str, expected_source_revision: str) -> dict[str, Any]:
    """Command-worker preparation of a quantity-specific persisted preview."""
    from decimal import Decimal
    from fastapi import HTTPException
    from .mrp_mutation_guard import require_current_run, require_selected_make_work_items
    from .production_control_material_availability import preview_make_work_item_materials, public_materials_payload
    from .item_ledger.current_execution import require_current_execution_scope
    from .accepted_command_mutation import (
        lock_accepted_mutation_state,
        record_locked_accepted_production_mutation,
    )

    mutation_boundary = lock_accepted_mutation_state(db)
    manifest = require_current_execution_scope(db, entity_kind="production_control_journal", scope_key="production:all-live-orders")
    if str(manifest.source_revision) != expected_source_revision:
        raise HTTPException(409, detail={"code": "production_current_revision_stale", "expected_source_revision": manifest.source_revision})
    work = db.get(models.ReplenishmentWorkItem, work_item_id)
    if work is None:
        raise ValueError("Рабочая строка не найдена")
    run, generation_id = require_current_run(db, work.run_id, consumer="production.prepare_materials")
    require_selected_make_work_items(db, [work], run=run, generation_id=generation_id)
    record = db.query(models.CurrentExecutionRow).filter_by(entity_kind="production_control_journal",
             scope_key="production:all-live-orders", business_identity=current_identity,
             result_status="accepted", result_ready=True).with_for_update().one_or_none()
    if record is None:
        raise ValueError("Текущая строка MRP недоступна")
    row = dict(record.payload)
    if int(row.get("source_mrp_requirement_id") or 0) != work.requirement_id or int(row.get("item_id") or 0) != work.item_id:
        raise ValueError("Текущая строка MRP не совпадает с выбранным резервом")
    quantity = Decimal(str(qty))
    if not quantity.is_finite() or quantity <= 0 or quantity > Decimal(str(row.get("launchable_qty") or 0)) + Decimal("0.000001"):
        raise HTTPException(400, detail="Количество запуска вне доступного остатка")
    key = format(quantity.normalize(), "f")
    variants = dict(row.get("_material_quantity_snapshots") or {})
    saved = variants.get(key)
    from .production_control_material_availability import material_supported_snapshot_is_consistent
    if saved and saved.get("source_revision") == expected_source_revision and material_supported_snapshot_is_consistent(saved['payload']):
        snapshot = saved["payload"]
        wrote_preview = False
    else:
        snapshot = preview_make_work_item_materials(db, work_item_id=work.id, item_id=work.item_id,
                   quantity=float(quantity), spec_id=row.get("spec_id"), ledger_generation_id=generation_id,
                   order_number=str(row.get("order_number") or ""), run_id=run.run_id, _current_only=True)
        snapshot.pop("work_item_id", None)
        snapshot = _compact_business_payload(snapshot)
        variants[key] = {"source_revision": expected_source_revision, "payload": snapshot}
        for obsolete in sorted(set(variants) - {key})[:-3]:
            variants.pop(obsolete)
        row["_material_quantity_snapshots"] = variants
        record.payload = jsonable_encoder(row)
        db.flush()
        wrote_preview = True
    if wrote_preview:
        record_locked_accepted_production_mutation(
            db,
            pointer=mutation_boundary[0],
            state=mutation_boundary[1],
            mutation_kind="material_preview",
            item_ids=(int(work.item_id),),
            business_identities=(str(current_identity),),
        )
    public = public_materials_payload(dict(snapshot))
    generation = db.get(models.LedgerGeneration, generation_id)
    public.update(work_item_id=work_item_id, ledger_generation_id=generation_id,
                  truth_status="accepted", cutoff=generation.cutoff.isoformat())
    return public


_GENERATION_REFERENCE_KEYS = frozenset({
    "generation_id", "ledger_generation_id", "source_generation_id",
    "parent_generation_id", "truth_generation_id", "current_generation_id",
    "snapshot_id",
})


def _compact_business_payload(value: Any) -> Any:
    """Remove only technical generation locators from nested evidence."""
    if isinstance(value, Mapping):
        return {
            str(key): _compact_business_payload(child)
            for key, child in value.items()
            if str(key) not in _GENERATION_REFERENCE_KEYS
        }
    if isinstance(value, list):
        return [_compact_business_payload(child) for child in value]
    if isinstance(value, tuple):
        return tuple(_compact_business_payload(child) for child in value)
    return value


def _drum_readiness_pull_by_run_item(
    db: Session,
    ledger_generation_id: int,
) -> dict[tuple[int, int], dict[str, Any]]:
    """Collapse per-tile make actions into journal-ready pull provenance."""
    slot_rows = (
        db.query(models.DrumSlot, models.AssemblyQueueLine)
        .join(models.DrumSchedule, models.DrumSchedule.id == models.DrumSlot.drum_schedule_id)
        .join(
            models.AssemblyQueueLine,
            models.AssemblyQueueLine.id == models.DrumSlot.assembly_queue_line_id,
        )
        .filter(models.DrumSchedule.ledger_generation_id == int(ledger_generation_id))
        .order_by(models.DrumSlot.slot_date, models.DrumSlot.id)
        .all()
    )
    result: dict[tuple[int, int], dict[str, Any]] = {}
    for slot, line in slot_rows:
        protected = {
            "drum_slot_id": int(slot.id),
            "root_item_id": int(slot.item_id),
            "slot_date": slot.slot_date.isoformat(),
            "slot_qty": str(slot.slot_qty),
            "readiness_phase": str(slot.readiness_phase),
        }
        for action in list(slot.action_manifest or []):
            if str(action.get("action_kind") or "") not in {"make", "rework", "kitting"}:
                continue
            item_id = int(action["item_id"])
            key = (int(line.planning_run_id), item_id)
            entry = result.setdefault(key, {
                "readiness_required_qty": 0.0,
                "readiness_need_date": None,
                "readiness_action_date": None,
                "readiness_priority_key": str(line.sort_key),
                "protected_drum_slots": [],
            })
            entry["readiness_required_qty"] += float(action.get("qty") or 0)
            action_date = action.get("available_date")
            if action_date and (
                entry["readiness_action_date"] is None
                or str(action_date) < str(entry["readiness_action_date"])
            ):
                entry["readiness_action_date"] = str(action_date)
            if str(line.sort_key) < str(entry["readiness_priority_key"]):
                entry["readiness_priority_key"] = str(line.sort_key)
            known_ids = {row["drum_slot_id"] for row in entry["protected_drum_slots"]}
            if protected["drum_slot_id"] not in known_ids:
                entry["protected_drum_slots"].append(protected)
            need_date = protected["slot_date"]
            if entry["readiness_need_date"] is None or need_date < entry["readiness_need_date"]:
                entry["readiness_need_date"] = need_date
    return result


def _route_sheet_payload_value(row: Mapping[str, Any], *, product_id: int) -> dict[str, Any]:
    route_payload = row.get("_route_sheet_snapshot")
    if not isinstance(route_payload, dict):
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate route-sheet snapshot is malformed"
        )

    try:
        version = int(route_payload["version"])
        if version <= 0:
            raise TypeError

        anchor_product_id = int(route_payload["anchor_product_id"])
        sheet = route_payload["sheet"]
        if not isinstance(sheet, dict):
            raise TypeError

        chain = sheet.get("chain") or {}
        if not isinstance(chain, dict):
            raise TypeError

        sheet_product_id = int(sheet["product_id"])
        if sheet_product_id <= 0 or anchor_product_id <= 0:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate route-sheet snapshot is malformed"
        ) from exc

    components = sheet.get("components")
    if not isinstance(components, list):
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate route-sheet snapshot is malformed"
        )
    for component in components:
        if not isinstance(component, Mapping):
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate route-sheet snapshot is malformed"
            )
        try:
            required_qty = float(component.get("required_qty"))
            qty_per_unit = float(component.get("qty_per_unit"))
        except (TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate route-sheet snapshot is malformed"
            ) from exc
        if required_qty < 0 or qty_per_unit < 0:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate route-sheet snapshot is malformed"
            )

    if chain:
        try:
            weld_product_id = int(chain.get("weld_product_id"))
            weld_qty = float(chain.get("weld_qty"))
        except (TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate route-sheet snapshot is malformed"
            ) from exc
        if weld_qty < 0 or weld_product_id <= 0:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate route-sheet snapshot is malformed"
            )
        if product_id not in {anchor_product_id, weld_product_id}:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate route-sheet snapshot is malformed"
            )
    elif anchor_product_id != product_id:
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate route-sheet snapshot is malformed"
        )

    try:
        remaining_qty = float(sheet.get("remaining_qty"))
    except (TypeError, ValueError) as exc:
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate route-sheet snapshot is malformed"
        ) from exc
    if remaining_qty < 0:
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate route-sheet snapshot is malformed"
        )

    return dict(deepcopy(route_payload))


def list_root_product_options(
    db: Session,
) -> list[dict[str, Any]]:
    # Runtime reads use the compact accepted current owner.
    from app.services.item_ledger.current_execution import (
        CurrentExecutionUnavailable,
        require_current_execution_scope,
    )
    try:
        manifest = require_current_execution_scope(
            db,
            entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
        )
    except CurrentExecutionUnavailable as exc:
        raise _unavailable(db, str(exc)) from exc
    options = (manifest.summary or {}).get("root_product_options")
    if options is not None:
        if not isinstance(options, list) or any(not isinstance(row, dict) for row in options):
            raise _unavailable(db, "accepted production-control root options are malformed")
        return [dict(row) for row in options]
    raise _unavailable(db, "accepted production-control root options are missing")



def _root_product_options(
    db: Session,
    roots_by_product: Mapping[object, set[int]],
) -> list[dict[str, Any]]:
    root_ids = sorted({root_id for values in roots_by_product.values() for root_id in values})
    if not root_ids:
        return []
    items = db.query(models.Item).filter(models.Item.item_id.in_(root_ids)).all()
    by_id = {int(item.item_id): item for item in items}
    if set(by_id) != set(root_ids):
        raise ValueError("production-control root product display identity is missing")
    options = [
        {
            "item_id": item_id,
            "item_name": str(by_id[item_id].item_name or ""),
            "item_article": by_id[item_id].item_article,
            "item_code": by_id[item_id].item_code,
        }
        for item_id in root_ids
    ]
    options.sort(
        key=lambda row: (
            str(row.get("item_article") or row.get("item_name") or row.get("item_code") or ""),
            str(row.get("item_name") or ""),
            str(row.get("item_code") or ""),
            int(row["item_id"]),
        )
    )
    return options


def _generation_cutoff(db: Session, generation_id: int | None):
    """Cutoff поколения, которому принадлежит снимок.

    Граница между «уже в снимке» и «появилось позже» — только этот cutoff.
    """
    if generation_id is None:
        return None
    generation = db.get(models.LedgerGeneration, int(generation_id))
    return generation.cutoff if generation is not None else None


def _unavailable(
    db: Session,
    reason: str,
    truth: Mapping[str, Any] | None = None,
) -> ProductionControlJournalUnavailable:
    state = get_truth_state(db)
    detail: dict[str, Any] = {
        "code": "production_control_journal_current_unavailable",
        "consumer": CONSUMER,
        "status": "unavailable",
        "truth_status": state.status,
        "ledger_generation": state.generation_id,
        "cutoff": state.cutoff.isoformat() if state.cutoff else None,
        "reason": reason,
    }
    if truth is not None:
        detail["truth"] = jsonable_encoder(dict(truth))
    return ProductionControlJournalUnavailable(detail)


def _route_sheet_unavailable(
    db: Session,
    reason: str,
    truth: Mapping[str, Any] | None = None,
) -> RouteSheetSnapshotUnavailable:
    state = get_truth_state(db)
    detail: dict[str, Any] = {
        "code": "route_sheet_snapshot_unavailable",
        "consumer": CONSUMER,
        "status": "unavailable",
        "truth_status": state.status,
        "ledger_generation": state.generation_id,
        "cutoff": state.cutoff.isoformat() if state.cutoff else None,
        "reason": reason,
    }
    if truth is not None:
        detail["truth"] = jsonable_encoder(dict(truth))
    return RouteSheetSnapshotUnavailable(detail)


def _candidate_truth(generation: models.LedgerGeneration) -> PlanningTruthReadiness:
    return PlanningTruthReadiness(
        truth_status="building",
        ready=False,
        ledger_generation=int(generation.id),
        generation_key=str(generation.generation_key or ""),
        cutoff=generation.cutoff,
        source_watermarks=dict(generation.source_watermarks or {}),
        capabilities={
            str(name): bool(enabled)
            for name, enabled in dict(generation.capabilities or {}).items()
        },
        algorithm_version=generation.algorithm_version,
        replay_version=generation.replay_version,
        reason="unpublished production-control journal candidate",
        accepted_at=None,
    )


def _build_rows(
    db: Session,
    generation: models.LedgerGeneration,
    accepted_run_ids: Sequence[int],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    truth = _candidate_truth(generation)
    run_ids = tuple(sorted({int(value) for value in accepted_run_ids}))
    from app.services.production_control_material_availability import (
        _active_product_ids,
        preview_materials_bulk,
    )

    material_coverage_by_product = preview_materials_bulk(
        db,
        _active_product_ids(db),
        ledger_generation_id=int(generation.id),
    )
    rows: list[dict[str, Any]] = []
    offset = 0
    total = 0
    latest_run_id: int | None = None
    latest_source_plan_id: int | None = None
    while True:
        page = list_journal(
            db,
            truth=truth,
            _accepted_run_ids_override=run_ids,
            _material_coverage_by_product=material_coverage_by_product,
            limit=_PAGE_SIZE,
            offset=offset,
        )
        if offset == 0:
            total = int(page["total"])
            latest_run_id = page.get("latest_run_id")
            latest_source_plan_id = page.get("latest_source_plan_id")
        page_rows = page.get("rows")
        if not isinstance(page_rows, list):
            raise ValueError("production-control journal builder returned malformed rows")
        rows.extend(dict(row) for row in page_rows)
        if len(rows) >= total:
            break
        if not page_rows:
            raise ValueError("production-control journal builder stopped before total")
        offset += len(page_rows)

    if len(rows) != total:
        raise ValueError("production-control journal builder row count changed during build")
    readiness_pull = _drum_readiness_pull_by_run_item(db, int(generation.id))
    proposal_rows = list_make_proposals(
        db,
        ledger_generation_id=int(generation.id),
        accepted_run_ids=run_ids,
        readiness_pull_by_run_item=readiness_pull,
    )
    from app.services.production_control_material_availability import (
        preview_make_work_items_materials_bulk,
        preview_make_work_items_coverage,
    )


    proposal_coverage = preview_make_work_items_coverage(
        db,
        proposal_rows,
        ledger_generation_id=int(generation.id),
    )
    detailed_inputs = [
        {
            "work_item_id": int(row["work_item_id"]),
            "item_id": int(row["item_id"]),
            "quantity": float(row["launchable_qty"]),
            "spec_id": int(row["spec_id"]),
            "order_number": f"MRP-R-{int(row['source_mrp_requirement_id'])}",
            "run_id": (
                int(row["source_run_id"])
                if row.get("source_run_id") is not None
                else None
            ),
        }
        for row in proposal_rows
        if row.get("spec_id") is not None
        and row.get("launchable_qty") not in (None, 0)
    ]
    detailed_snapshots = preview_make_work_items_materials_bulk(
        db,
        detailed_inputs,
        ledger_generation_id=int(generation.id),
    )
    for row in proposal_rows:
        coverage = proposal_coverage.get(int(row["work_item_id"]))
        if coverage is not None:
            row["coverage_status"] = coverage["coverage_status"]
            row["coverage_label"] = coverage["coverage_label"]
            row["material_coverage_status"] = coverage["coverage_status"]
            row["material_coverage_label"] = coverage["coverage_label"]
            row["material_coverage_calculated_at"] = generation.cutoff.isoformat()
        # Persist the exact proposal quantity coverage at publication time.
        # Current GETs must not replay BOM/ledger/custody; a different requested
        # quantity is therefore rejected until a worker publishes that quantity.
        if row.get("spec_id") is not None and row.get("launchable_qty") not in (None, 0):
            row["material_coverage_snapshot"] = detailed_snapshots[
                int(row["work_item_id"])
            ]
        source_run_id = row.get("source_run_id")
        pull = (
            readiness_pull.get((int(source_run_id), int(row["item_id"])))
            if source_run_id is not None else None
        )
        if pull is not None:
            row.update(deepcopy(pull))
            row["launch_source"] = "drum_readiness"
    rows.extend(proposal_rows)
    product_ids = [
        int(row["product_id"])
        for row in rows
        if row.get("product_id") is not None
    ]
    if len(product_ids) != len(set(product_ids)):
        raise ValueError("production-control journal candidate has duplicate products")

    route_snapshots = build_route_sheet_snapshot_payloads(
        db,
        product_ids=product_ids,
        ledger_generation_id=int(generation.id),
    )
    for row in rows:
        if row.get("product_id") is None:
            continue
        product_id = int(row["product_id"])
        row_snapshot = route_snapshots.get(product_id)
        if not isinstance(row_snapshot, Mapping):
            raise ValueError("production-control journal candidate is missing route-sheet snapshot")
        row["_route_sheet_snapshot"] = deepcopy(row_snapshot)
    return rows, {
        "latest_run_id": latest_run_id,
        "latest_source_plan_id": latest_source_plan_id,
    }


def _parent_current_material_coverage(
    db: Session,
    *,
    parent_generation_id: int,
    affected_item_ids: Sequence[int] | None,
) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """Reuse accepted material DTOs and identify rows invalidated by a delta.

    ``preview_materials`` is canonical but intentionally a per-production-line
    adapter. Rebuilding it for every unchanged line made a physical refresh
    proportional to the whole production journal. Current rows already hold
    the exact parent-boundary snapshot, so only rows whose product/component is
    named by the bounded physical delta need a fresh preview.
    """
    from app.services.item_ledger.current_execution import (
        get_current_execution_scope,
        load_current_execution_rows,
    )

    scope = get_current_execution_scope(
        db,
        entity_kind="production_control_journal",
        scope_key="production:all-live-orders",
    )
    if (
        scope is None
        or not bool(scope.result_ready)
        or int(scope.source_generation_id or 0) != int(parent_generation_id)
    ):
        return {}, set()
    reusable: dict[int, dict[str, Any]] = {}
    touched = _touched_item_ids(affected_item_ids)
    invalidated: set[int] = set()
    for row in load_current_execution_rows(
        db,
        entity_kind="production_control_journal",
        scope_key="production:all-live-orders",
    ):
        payload = row.payload if isinstance(row.payload, Mapping) else None
        if not isinstance(payload, Mapping) or payload.get("product_id") is None:
            continue
        try:
            product_id = int(payload["product_id"])
        except (TypeError, ValueError):
            continue
        if product_id <= 0:
            continue
        snapshot = payload.get("material_coverage_snapshot")
        if isinstance(snapshot, Mapping):
            snapshot_copy = deepcopy(dict(snapshot))
        else:
            # Compact current owners intentionally strip nested generation
            # evidence. Scalar coverage is still a valid reusable read-model
            # value for an untouched product; the caller separately identifies
            # affected products from the bounded item/spec dependency query.
            status = payload.get("material_coverage_status") or payload.get("coverage_status")
            label = payload.get("material_coverage_label") or payload.get("coverage_label")
            if status in (None, ""):
                invalidated.add(product_id)
                continue
            snapshot_copy = {
                "coverage_status": str(status),
                "coverage_label": str(label or status),
            }
        from .production_control_material_availability import (
            material_workshop_snapshot_is_consistent,
        )
        if not material_workshop_snapshot_is_consistent(snapshot_copy):
            invalidated.add(product_id)
        reusable[product_id] = snapshot_copy
        if _snapshot_is_touched(
            payload, snapshot_copy, touched, label=f"product {product_id}"
        ):
            invalidated.add(product_id)
    return reusable, invalidated


def _touched_item_ids(affected_item_ids: Sequence[int] | None) -> set[int]:
    touched: set[int] = set()
    for value in affected_item_ids or ():
        if value in (None, ""):
            continue
        try:
            item_id = int(value)
        except (TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                f"compact production affected item id is malformed: {value!r}"
            ) from exc
        if item_id > 0:
            touched.add(item_id)
    return touched


def _snapshot_is_touched(
    payload: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    touched: set[int],
    *,
    label: str,
) -> bool:
    """Whether the bounded delta names the row's item or one of its components.

    The one reuse rule for every persisted material snapshot: an untouched
    row's parent-boundary snapshot is still exact; a touched one is rebuilt.
    """
    if payload.get("product_id") is not None:
        from .production_control_material_availability import (
            material_workshop_snapshot_is_consistent,
        )
        if not material_workshop_snapshot_is_consistent(snapshot):
            return True
    if not touched:
        return False
    if int(payload.get("item_id") or 0) in touched:
        return True
    components = snapshot.get("components")
    if isinstance(components, list):
        for component in components:
            if not isinstance(component, Mapping):
                continue
            raw_component_id = component.get("component_item_id")
            if raw_component_id in (None, ""):
                continue
            try:
                component_id = int(raw_component_id)
            except (TypeError, ValueError) as exc:
                raise ProductionControlJournalPromotionError(
                    "compact production material snapshot has malformed "
                    f"component item id for {label}: {raw_component_id!r}"
                ) from exc
            if component_id in touched:
                return True
    return False


def _parent_current_proposal_snapshots(
    db: Session,
    *,
    parent_generation_id: int,
    affected_item_ids: Sequence[int] | None,
) -> dict[str, tuple[dict[str, Any], Any]]:
    """Reusable parent-boundary material snapshots of MAKE proposals.

    Keyed by the proposal's stable current identity, each with the launchable
    quantity it was computed for - the row's own ``launchable_qty``, which
    also covers snapshots stored while the preview stripped ``line_quantity``.  Only a snapshot the
    bounded delta does not touch is returned - see
    ``physical_refresh_current_publish.production_affected_item_ids`` for
    what the delta names; without an explicit delta nothing is reused.
    """
    if affected_item_ids is None:
        return {}
    from app.services.item_ledger.current_execution import (
        get_current_execution_scope,
        load_current_execution_rows,
    )

    scope = get_current_execution_scope(
        db,
        entity_kind="production_control_journal",
        scope_key="production:all-live-orders",
    )
    if (
        scope is None
        or not bool(scope.result_ready)
        or int(scope.source_generation_id or 0) != int(parent_generation_id)
    ):
        return {}
    touched = _touched_item_ids(affected_item_ids)
    result: dict[str, dict[str, Any]] = {}
    for row in load_current_execution_rows(
        db,
        entity_kind="production_control_journal",
        scope_key="production:all-live-orders",
    ):
        identity = str(row.business_identity or "")
        payload = row.payload if isinstance(row.payload, Mapping) else None
        if (
            not identity.startswith("mrp-reservation:")
            or not isinstance(payload, Mapping)
            or payload.get("product_id") is not None
        ):
            continue
        snapshot = payload.get("material_coverage_snapshot")
        if not isinstance(snapshot, Mapping):
            continue
        if _snapshot_is_touched(payload, snapshot, touched, label=identity):
            continue
        result[identity] = (deepcopy(dict(snapshot)), payload.get("launchable_qty"))
    return result


def _affected_production_product_ids(
    db: Session,
    *,
    product_ids: Sequence[int],
    affected_item_ids: Sequence[int],
) -> set[int]:
    """Resolve the bounded product subset whose material basis may change."""
    touched: set[int] = set()
    for value in affected_item_ids:
        if value in (None, ""):
            continue
        try:
            item_id = int(value)
        except (TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                f"compact production affected item id is malformed: {value!r}"
            ) from exc
        if item_id > 0:
            touched.add(item_id)
    if not touched or not product_ids:
        return set()
    product_rows = db.query(
        models.ProductionProduct.product_id,
        models.ProductionProduct.item_id,
        models.ProductionProduct.spec_id,
    ).filter(models.ProductionProduct.product_id.in_(sorted({int(v) for v in product_ids}))).all()
    impacted: set[int] = set()
    for product_id, item_id, _spec_id in product_rows:
        if product_id is None or item_id is None:
            raise ProductionControlJournalPromotionError(
                "compact production product dependency has missing product/item id"
            )
        if int(item_id) in touched:
            impacted.add(int(product_id))
    item_ids = sorted({int(item_id) for _pid, item_id, _spec_id in product_rows})
    default_specs = {
        int(item_id): int(spec_id)
        for item_id, spec_id in db.query(
            models.DefaultSpecification.item_id,
            models.DefaultSpecification.spec_id,
        ).filter(models.DefaultSpecification.item_id.in_(item_ids or [-1])).all()
        if item_id is not None and spec_id is not None
    }
    # ``ProductionProduct.spec_id`` is nullable for ordinary 1C order lines.
    # Resolve a missing selector from the item default without ever coercing
    # the nullable column itself to ``int``.
    spec_ids: set[int] = set()
    for _product_id, item_id, spec_id in product_rows:
        resolved_spec_id = spec_id
        if resolved_spec_id in (None, ""):
            resolved_spec_id = default_specs.get(int(item_id))
        if resolved_spec_id in (None, ""):
            continue
        try:
            resolved_spec_id = int(resolved_spec_id)
        except (TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                "compact production product dependency has malformed spec id: "
                f"product_id={_product_id!r}, spec_id={resolved_spec_id!r}"
            ) from exc
        if resolved_spec_id > 0:
            spec_ids.add(resolved_spec_id)
    spec_ids.update(default_specs.values())
    if not spec_ids:
        return impacted
    affected_specs = {
        int(spec_id)
        for spec_id, in db.query(models.SpecComponent.spec_id).filter(
            models.SpecComponent.spec_id.in_(sorted(spec_ids)),
            models.SpecComponent.item_id.in_(sorted(touched)),
        ).distinct().all()
        if spec_id is not None
    }
    impacted.update(
        int(product_id)
        for product_id, item_id, spec_id in product_rows
        if int(spec_id or default_specs.get(int(item_id), 0) or 0) in affected_specs
    )
    return impacted


def _root_membership_by_row(
    db: Session,
    *,
    rows: Sequence[Mapping[str, Any]],
    accepted_run_ids: Sequence[int],
) -> dict[str, set[int]]:
    run_ids = sorted({int(value) for value in accepted_run_ids})
    if not rows or not run_ids:
        return {}
    run_plan_rows = (
        db.query(models.PlanningRun.run_id, models.PlanningRun.source_plan_id)
        .filter(models.PlanningRun.run_id.in_(run_ids))
        .filter(models.PlanningRun.source_plan_id.isnot(None))
        .all()
    )
    plan_by_run = {int(run_id): int(plan_id) for run_id, plan_id in run_plan_rows}
    if not plan_by_run:
        return {}
    roots_by_plan: dict[int, set[int]] = {}
    for plan_id, item_id in (
        db.query(models.ProductionPlanLine.plan_id, models.ProductionPlanLine.item_id)
        .filter(models.ProductionPlanLine.plan_id.in_(sorted(set(plan_by_run.values()))))
        .all()
    ):
        roots_by_plan.setdefault(int(plan_id), set()).add(int(item_id))
    root_ids = sorted({root for roots in roots_by_plan.values() for root in roots})
    descendants = (
        BomSpecificationResolver(db).descendant_ids_by_root(root_ids)
        if root_ids
        else {}
    )
    result: dict[str, set[int]] = {}
    for row in rows:
        source_run_id = row.get("source_run_id")
        if source_run_id is None:
            continue
        plan_id = plan_by_run.get(int(source_run_id))
        if plan_id is None:
            continue
        item_id = int(row["item_id"])
        matched = {
            root_id
            for root_id in roots_by_plan.get(plan_id, set())
            if item_id in descendants.get(root_id, {root_id})
        }
        if matched:
            result[str(row["journal_row_key"])] = matched
    return result




def _candidate_business_identity(payload: Mapping[str, Any]) -> str:
    requirement_id = payload.get("source_mrp_requirement_id") or payload.get("requirement_id")
    if requirement_id not in (None, ""):
        allocation = payload.get("source_mrp_allocation_key") or payload.get("source_mrp_allocation_id")
        if allocation not in (None, ""):
            product_id = payload.get("product_id")
            if product_id not in (None, ""):
                discriminator = f"{str(allocation).strip()}:product:{int(product_id)}"
            else:
                line = payload.get("line_number")
                discriminator = (
                    f"{str(allocation).strip()}:line:{str(line).strip()}"
                    if line not in (None, "")
                    else str(allocation).strip()
                )
        else:
            discriminator = payload.get("item_id") or "default"
        return f"production-mrp-requirement:{int(requirement_id)}:{discriminator}"
    order_id = payload.get("order_id")
    if order_id not in (None, ""):
        line = payload.get("line_number") or payload.get("product_id") or payload.get("item_id")
        if line in (None, ""):
            raise ValueError("production order row lacks stable line identity")
        return f"production-order-line:{int(order_id)}:{line}"
    journal_key = str(payload.get("journal_row_key") or payload.get("row_key") or "")
    if journal_key.startswith("work-item:"):
        raise ValueError("production proposal lacks stable MRP requirement identity")
    if not journal_key:
        raise ValueError("production row lacks stable identity")
    return journal_key


def _build_candidate_components(
    db: Session,
    generation_id: int,
    *,
    accepted_run_ids: Sequence[int],
) -> tuple[models.LedgerGeneration, dict[str, Any], list[dict[str, Any]], dict[str, set[int]]]:
    generation = db.get(models.LedgerGeneration, int(generation_id))
    if (
        generation is None
        or str(generation.status) != "building"
        or generation.cutoff is None
    ):
        raise ValueError(
            "production-control journal candidate requires BUILDING Ledger generation"
        )
    verify_future_supply_capture(
        db,
        int(generation.id),
    )
    run_ids = tuple(sorted({int(value) for value in accepted_run_ids}))
    rows, journal_meta = _build_rows(db, generation, run_ids)
    roots_by_row = _root_membership_by_row(
        db,
        rows=rows,
        accepted_run_ids=run_ids,
    )
    root_product_options = _root_product_options(db, roots_by_row)
    payload = {
        "meta": {
            "ledger_generation_id": int(generation.id),
            "cutoff": generation.cutoff.isoformat(),
            "truth_status": "building",
            "read_only": True,
            "row_count": len(rows),
            "accepted_run_ids": list(run_ids),
            "root_product_options": root_product_options,
            **journal_meta,
        }
    }
    return generation, payload, rows, roots_by_row


def _proposal_owner_identities(
    db: Session, rows: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """Stable reservation identity of every MAKE proposal row, by row key.

    The identity is the canonical ``reservation_business_identity`` of the
    work item's reservation - the same one the stable current owner carries -
    so it does not depend on whether the reservation is still BUILDING staging.
    """
    work_item_ids = {
        int(row["work_item_id"])
        for row in rows
        if row.get("product_id") in (None, "") and row.get("work_item_id") not in (None, "")
    }
    if not work_item_ids:
        return {}
    pairs = (
        db.query(models.ReplenishmentWorkItem.id, models.ReservationEntry)
        .join(
            models.ReservationEntry,
            models.ReservationEntry.id == models.ReplenishmentWorkItem.reservation_id,
        )
        .filter(models.ReplenishmentWorkItem.id.in_(sorted(work_item_ids)))
        .all()
    )
    by_work_item = {
        int(work_item_id): reservation_business_identity(
            int(reservation.requirement_id), str(reservation.realization_mode or "")
        )
        for work_item_id, reservation in pairs
    }
    return {
        str(row["journal_row_key"]): by_work_item[int(row["work_item_id"])]
        for row in rows
        if row.get("product_id") in (None, "")
        and row.get("work_item_id") not in (None, "")
        and int(row["work_item_id"]) in by_work_item
    }


def build_candidate_payload(
    db: Session,
    generation_id: int,
    *,
    accepted_run_ids: Sequence[int],
) -> dict[str, Any]:
    """Build the production journal candidate without persisting snapshot rows.

    The returned structure is the direct input to the compact current owner.
    Each row carries its exact root membership so runtime publication does not
    need an
    intermediate owner.
    """
    _generation, payload, rows, roots_by_row = _build_candidate_components(
        db,
        generation_id,
        accepted_run_ids=accepted_run_ids,
    )
    proposal_owner_identity = _proposal_owner_identities(db, rows)
    direct_rows: list[dict[str, Any]] = []
    for row in rows:
        direct = dict(row)
        owner_identity = proposal_owner_identity.get(str(row["journal_row_key"]))
        # A MAKE proposal is the stable current reservation owner's row; the
        # bounded path names it by that owner (``mrp-reservation:<identity>``)
        # and so must this one, or every alternation between the two paths
        # closes one row and inserts its twin.
        direct["current_identity"] = (
            f"mrp-reservation:{owner_identity}"
            if owner_identity
            else _candidate_business_identity(direct)
        )
        direct["root_item_ids"] = sorted(
            int(value) for value in roots_by_row.get(str(row["journal_row_key"]), set())
        )
        direct_rows.append(direct)
    return {
        **payload,
        "rows": direct_rows,
        "summary": {"total_rows": len(direct_rows)},
    }


def build_compact_current_production_control_payload(
    db: Session,
    *,
    target_generation_id: int,
    parent_generation_id: int,
    assembly_payload: Mapping[str, Any],
    drum_payload: Mapping[str, Any] | Any,
    shelf_payload: Mapping[str, Any] | Any,
    accepted_run_ids: Sequence[int],
    affected_item_ids: Sequence[int] | None = None,
    custody_override: Any | None = None,
    use_target_material_context: bool = False,
    use_current_stock_bins: bool = False,
    reservation_views_override: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Build the production-control current DTO without generation staging.

    Ordinary 1C production orders still come from ``list_journal``.  MAKE
    proposal rows are derived from stable current reservations and the compact
    drum/shelf DTOs; no ``ReplenishmentWorkItem`` or target queue/readiness/drum
    row is read or created. Material coverage uses the accepted parent by
    default. Publisher catch-up explicitly opts into the BUILDING target's
    sealed physical/future basis and supplies its simulated custody owner;
    public accepted readers never use that private mode.
    """

    target = db.get(models.LedgerGeneration, int(target_generation_id))
    parent = db.get(models.LedgerGeneration, int(parent_generation_id))
    target_status = str(target.status or "") if target is not None else ""
    if target is None or target_status not in {"building", "accepted"}:
        raise ProductionControlJournalPromotionError(
            "compact production payload requires a BUILDING target"
        )
    if parent is None or str(parent.status or "") != "accepted":
        raise ProductionControlJournalPromotionError(
            "compact production payload requires an accepted parent"
        )
    if target.cutoff is None or parent.cutoff is None:
        raise ProductionControlJournalPromotionError(
            "compact production payload requires generation cutoffs"
        )
    pointer = db.get(models.PlanningTruthState, 1)
    if pointer is None or int(pointer.current_generation_id or -1) != int(parent.id):
        raise ProductionControlJournalPromotionError(
            "compact production payload parent is not current truth"
        )
    if target_status == "accepted" and int(pointer.current_generation_id or -1) == int(target.id):
        raise ProductionControlJournalPromotionError(
            "compact production payload cannot rebuild the published pointer"
        )
    run_ids = tuple(sorted({int(value) for value in accepted_run_ids}))
    if not run_ids:
        raise ProductionControlJournalPromotionError(
            "compact production payload requires fixed live run ids"
        )

    from app.services.production_control_material_availability import (
        _active_product_ids,
        preview_materials_bulk,
        preview_make_work_items_coverage,
    )
    active_product_ids = _active_product_ids(db)
    active_product_id_set = {int(product_id) for product_id in active_product_ids}
    reusable_coverage, invalidated_product_ids = _parent_current_material_coverage(
        db,
        parent_generation_id=int(parent.id),
        affected_item_ids=affected_item_ids,
    )
    if affected_item_ids is not None:
        invalidated_product_ids.update(
            _affected_production_product_ids(
                db,
                product_ids=active_product_ids,
                affected_item_ids=tuple(affected_item_ids),
            )
        )
    # Direct callers without an explicit delta must retain the historical
    # builder semantics.  The physical publisher supplies affected item ids;
    # then unchanged parent snapshots are reused and only the bounded product
    # set is recalculated.
    if affected_item_ids is None or not reusable_coverage:
        coverage_product_ids = active_product_ids
        material_coverage: dict[int, dict[str, Any]] = {}
    else:
        coverage_product_ids = [
            int(product_id)
            for product_id in active_product_ids
            if int(product_id) not in reusable_coverage
            or int(product_id) in invalidated_product_ids
        ]
        material_coverage = {
            int(product_id): snapshot
            for product_id, snapshot in reusable_coverage.items()
            if int(product_id) in active_product_id_set
            and int(product_id) not in invalidated_product_ids
        }
    if coverage_product_ids:
        material_coverage.update(
            preview_materials_bulk(
                db,
                coverage_product_ids,
                ledger_generation_id=int(
                    target.id if use_target_material_context else parent.id
                ),
                _current_only=not use_target_material_context,
                _use_current_stock_bins=use_current_stock_bins,
                _custody_override=custody_override,
            )
        )
    truth = _candidate_truth(target if use_target_material_context else parent)
    rows: list[dict[str, Any]] = []
    offset = 0
    latest_run_id: int | None = None
    latest_source_plan_id: int | None = None
    while True:
        page = list_journal(
            db,
            truth=truth,
            _accepted_run_ids_override=run_ids,
            _material_coverage_by_product=material_coverage,
            limit=_PAGE_SIZE,
            offset=offset,
        )
        if offset == 0:
            latest_run_id = page.get("latest_run_id")
            latest_source_plan_id = page.get("latest_source_plan_id")
        page_rows = page.get("rows")
        if not isinstance(page_rows, list):
            raise ProductionControlJournalPromotionError(
                "compact production order source returned malformed rows"
            )
        rows.extend(dict(row) for row in page_rows)
        total = int(page.get("total") or 0)
        if len(rows) >= total:
            break
        if not page_rows:
            raise ProductionControlJournalPromotionError(
                "compact production order source stopped before total"
            )
        offset += len(page_rows)

    roots_by_row = _root_membership_by_row(
        db, rows=rows, accepted_run_ids=run_ids
    )
    product_ids = [int(row["product_id"]) for row in rows if row.get("product_id") is not None]
    route_snapshots = build_route_sheet_snapshot_payloads(
        db, product_ids=product_ids,
        ledger_generation_id=int(
            target.id if use_target_material_context else parent.id
        ),
    )
    direct_rows: list[dict[str, Any]] = []
    for row in rows:
        direct = dict(row)
        # The persisted coverage snapshot stays: the current material readers
        # serve it (``production_control`` work-item/product materials) and the
        # staged path publishes it.  Stripping it here made every alternation
        # between the two paths rewrite each production row, and left the
        # readers without coverage after any bounded refresh.
        key = str(row.get("journal_row_key") or row.get("current_identity") or "")
        direct["current_identity"] = _candidate_business_identity(direct)
        direct["root_item_ids"] = sorted(
            int(value) for value in roots_by_row.get(key, set())
        )
        if direct.get("material_coverage_calculated_at") is not None:
            direct["material_coverage_calculated_at"] = target.cutoff.isoformat()
        if row.get("product_id") is not None:
            snapshot = route_snapshots.get(int(row["product_id"]))
            if not isinstance(snapshot, Mapping):
                raise ProductionControlJournalPromotionError(
                    "compact production order is missing route-sheet snapshot"
                )
            direct["_route_sheet_snapshot"] = deepcopy(snapshot)
        direct_rows.append(direct)

    drum_rows = list(
        (drum_payload.get("rows", ()) if isinstance(drum_payload, Mapping)
         else getattr(drum_payload, "rows", ())) or []
    )
    shelf_rows = list(
        (shelf_payload.get("rows", ()) if isinstance(shelf_payload, Mapping)
         else getattr(shelf_payload, "rows", ())) or []
    )
    shelf_by_item: dict[int, Mapping[str, Any]] = {}
    for row in shelf_rows:
        if not isinstance(row, Mapping) or str(row.get("entity_kind")) != "shelf_projection":
            continue
        shelf = row.get("payload")
        if not isinstance(shelf, Mapping) or shelf.get("item_id") in (None, ""):
            raise ProductionControlJournalPromotionError(
                "compact shelf payload row is malformed"
            )
        try:
            shelf_item_id = int(shelf["item_id"])
        except (TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                "compact shelf payload row is malformed"
            ) from exc
        if shelf_item_id in shelf_by_item:
            raise ProductionControlJournalPromotionError(
                "compact shelf payload contains duplicate item"
            )
        shelf_by_item[shelf_item_id] = shelf
    # A drum tile no longer carries its own copy of the readiness explanation:
    # the ``assembly_readiness`` row of the same plan line owns it, and the
    # tile projection is applied from there through the single drum helper.
    readiness_by_plan_line: dict[int, Mapping[str, Any]] = {}
    for raw in (
        (assembly_payload.get("readiness_rows", ()) if isinstance(assembly_payload, Mapping)
         else getattr(assembly_payload, "readiness_rows", ())) or ()
    ):
        payload = raw.get("payload") if isinstance(raw, Mapping) else None
        if not isinstance(payload, Mapping) or payload.get("plan_line_id") is None:
            raise ProductionControlJournalPromotionError(
                "compact assembly readiness row is malformed"
            )
        readiness_by_plan_line[int(payload["plan_line_id"])] = payload
    readiness_pull: dict[tuple[int, int], dict[str, Any]] = {}
    for raw in drum_rows:
        if not isinstance(raw, Mapping) or str(raw.get("entity_kind")) != "drum_slot":
            continue
        payload = raw.get("payload") or {}
        if not isinstance(payload, Mapping):
            raise ProductionControlJournalPromotionError(
                "compact drum payload row is malformed"
            )
        run_id = int(payload.get("run_id") or 0)
        slot_item = int(payload.get("item_id") or 0)
        slot_identity = str(raw.get("business_identity") or "").strip()
        if run_id <= 0 or slot_item <= 0 or not slot_identity:
            raise ProductionControlJournalPromotionError(
                "compact drum payload identity is malformed"
            )
        try:
            slot_view = drum_readiness_view(
                readiness_by_plan_line.get(int(payload.get("plan_line_id") or 0)),
                entity_kind="drum_slot",
                payload=payload,
            )
        except DrumReadinessLinkMissing as exc:
            raise ProductionControlJournalPromotionError(str(exc)) from exc
        for action in list(slot_view.get("action_manifest") or []):
            if not isinstance(action, Mapping):
                raise ProductionControlJournalPromotionError(
                    "compact drum action is malformed"
                )
            if str(action.get("action_kind") or "") not in {"make", "rework", "kitting"}:
                continue
            item_id = int(action.get("item_id") or 0)
            entry = readiness_pull.setdefault((run_id, item_id), {
                "readiness_required_qty": 0.0,
                "readiness_need_date": payload.get("slot_date"),
                "readiness_action_date": action.get("available_date"),
                "readiness_priority_key": f"{payload.get('slot_date') or ''}|{slot_item}",
                "protected_drum_slots": [],
            })
            entry["readiness_required_qty"] += float(action.get("qty") or 0)
            if action.get("available_date") and (
                not entry["readiness_action_date"]
                or str(action["available_date"]) < str(entry["readiness_action_date"])
            ):
                entry["readiness_action_date"] = action["available_date"]
            entry["protected_drum_slots"].append({
                "drum_slot_identity": slot_identity,
                "root_item_id": slot_item,
                "slot_date": payload.get("slot_date"),
                "slot_qty": payload.get("slot_qty"),
                "readiness_phase": payload.get("readiness_phase"),
            })

    if reservation_views_override is None:
        reservations = (
            db.query(models.ReservationEntry)
            .filter(
                models.ReservationEntry.is_current.is_(True),
                models.ReservationEntry.owner_kind == "current",
                models.ReservationEntry.lifecycle_status == "active",
                models.ReservationEntry.realization_mode == "make",
                models.ReservationEntry.current_identity != "",
                models.ReservationEntry.run_id.in_(run_ids),
            )
            .order_by(models.ReservationEntry.priority_period_from, models.ReservationEntry.id)
            .all()
        )
    else:
        reservations = sorted(
            (
                SimpleNamespace(
                    id=int(row.stage_reservation_id),
                    current_identity=str(row.current_identity),
                    item_id=int(row.item_id),
                    characteristic_ref=str(row.characteristic_ref or ""),
                    organization_ref=str(row.organization_ref or ""),
                    planning_stock_pool=str(row.planning_stock_pool or ""),
                    run_id=int(row.run_id) if row.run_id is not None else None,
                    freeze_version=int(row.freeze_version),
                    requirement_id=int(row.requirement_id),
                    realization_mode=str(row.realization_mode or ""),
                    reserved_qty=row.reserved_qty,
                    covered_from_stock_at_freeze_qty=row.covered_from_stock_at_freeze_qty,
                    replenishment_required_qty=row.replenishment_required_qty,
                    replenishment_received_qty=row.replenishment_received_qty,
                    realized_qty=row.realized_qty,
                    lifecycle_status=str(row.lifecycle_status or ""),
                    priority_period_from=row.priority_period_from,
                    priority_period_to=row.priority_period_to,
                )
                for row in reservation_views_override
                if str(row.lifecycle_status or "") == "active"
                and str(row.realization_mode or "") == "make"
                and row.run_id is not None and int(row.run_id) in run_ids
            ),
            key=lambda row: (row.priority_period_from, row.id),
        )
    seen_current_identities: set[str] = set()
    for reservation in reservations:
        identity = str(reservation.current_identity or "").strip()
        expected_identity = reservation_business_identity(
            int(reservation.requirement_id),
            str(reservation.realization_mode or ""),
        )
        if not identity or identity != expected_identity:
            raise ProductionControlJournalPromotionError(
                "compact MAKE owner has an ambiguous stable reservation identity"
            )
        if identity in seen_current_identities:
            raise ProductionControlJournalPromotionError(
                "compact MAKE owners contain duplicate stable reservation identity"
            )
        seen_current_identities.add(identity)
    requirements = {
        int(row.id): row
        for row in (
            db.query(models.MrpRequirement)
            .filter(models.MrpRequirement.id.in_({int(item.requirement_id) for item in reservations}))
            .all()
            if reservations else []
        )
    }
    runs = {
        int(run.run_id): run
        for run in db.query(models.PlanningRun).filter(models.PlanningRun.run_id.in_(run_ids)).all()
    }
    items = {
        int(item.item_id): item
        for item in (
            db.query(models.Item)
            .filter(models.Item.item_id.in_({int(item.item_id) for item in reservations}))
            .all()
            if reservations else []
        )
    }
    compact_shelf_by_item: dict[int, _ShelfPull] = {}
    for item_id, payload in shelf_by_item.items():
        def _shelf_date(value: Any) -> date | None:
            if value in (None, ""):
                return None
            if isinstance(value, date):
                return value
            try:
                return date.fromisoformat(str(value))
            except ValueError as exc:
                raise ProductionControlJournalPromotionError(
                    "compact shelf payload date is malformed"
                ) from exc

        compact_shelf_by_item[int(item_id)] = _ShelfPull(
            item_id=int(item_id),
            warehouse_ref1c=str(payload.get("warehouse_ref1c") or ""),
            pull_qty=float(payload.get("pull_qty") or 0.0),
            materialized_qty=float(payload.get("materialized_qty") or 0.0),
            first_shortage_date=_shelf_date(payload.get("first_shortage_date")),
            latest_start_date=_shelf_date(payload.get("latest_start_date")),
        )

    compact_work_items: list[Any] = []
    reservation_by_work_id: dict[int, models.ReservationEntry] = {}
    for reservation in reservations:
        requirement = requirements.get(int(reservation.requirement_id))
        run = runs.get(int(reservation.run_id or 0))
        item = items.get(int(reservation.item_id))
        if requirement is None or run is None or item is None:
            raise ProductionControlJournalPromotionError(
                "compact MAKE proposal has incomplete current reservation lineage"
            )
        remaining = replenishment_remaining(
            reservation.replenishment_required_qty or 0,
            reservation.replenishment_received_qty or 0,
        )
        source_identity = str(reservation.current_identity or "").strip()
        if not source_identity:
            raise ProductionControlJournalPromotionError(
                "compact MAKE proposal lacks stable current reservation identity"
            )
        reservation_id = int(
            getattr(reservation, "id", None) or reservation.reservation_id
        )
        synthetic_id = -reservation_id
        compact_work_items.append(SimpleNamespace(
            id=synthetic_id,
            reservation_id=reservation_id,
            item_id=int(item.item_id),
            requirement_id=int(requirement.id),
            run_id=int(run.run_id),
            replenishment_required_qty=reservation.replenishment_required_qty,
            replenishment_fulfilled_qty=reservation.replenishment_received_qty,
            replenishment_remaining_qty=remaining,
        ))
        reservation_by_work_id[synthetic_id] = reservation

    canonical_proposals = _build_make_proposals_from_work_like(
        db,
        ledger_generation_id=int(target.id),
        run_ids=run_ids,
        work_items=compact_work_items,
        readiness_pull_by_run_item=readiness_pull,
        shelf_by_item=compact_shelf_by_item,
    )
    # The canonical bulk helper already folds the component positions and
    # custody projection once for the whole candidate.  Calling the per-row
    # preview here used to repeat that work for every current MAKE owner (and
    # then discard its nested snapshot below), turning a bounded refresh into
    # a Python/DB loop proportional to all active proposals.  Keep only the
    # scalar coverage fields, exactly as the staged journal path does.
    proposal_coverage = preview_make_work_items_coverage(
        db,
        canonical_proposals,
        ledger_generation_id=int(
            target.id if use_target_material_context else parent.id
        ),
        _current_only=not use_target_material_context,
        _use_current_stock_bins=use_current_stock_bins,
        _custody_override=custody_override,
    )
    # Preserve the same row-level BOM membership used by ordinary production
    # lines.  A run may have multiple roots; assigning the complete run root
    # set to every MAKE proposal makes a component appear under unrelated
    # products.  The synthetic proposal keeps the stable item/run fields, so
    # the canonical mapper can resolve only the roots containing that item.
    proposal_root_rows = []
    proposal_root_keys: dict[int, str] = {}
    for proposal in canonical_proposals:
        synthetic_id = int(proposal["work_item_id"])
        row_key = str(proposal.get("journal_row_key") or f"make:{synthetic_id}")
        proposal_root_keys[synthetic_id] = row_key
        proposal_root_rows.append({
            "journal_row_key": row_key,
            "source_run_id": proposal.get("source_run_id"),
            "item_id": proposal.get("item_id"),
        })
    roots_by_proposal = _root_membership_by_row(
        db,
        rows=proposal_root_rows,
        accepted_run_ids=run_ids,
    )
    from app.services.production_control_material_availability import (
        preview_make_work_items_materials_bulk,
    )

    reusable_proposal_snapshots = (
        {}
        if use_target_material_context
        else _parent_current_proposal_snapshots(
            db,
            parent_generation_id=int(parent.id),
            affected_item_ids=affected_item_ids,
        )
    )
    proposal_material_snapshots: dict[str, dict[str, Any]] = {}
    preview_inputs: list[dict[str, Any]] = []
    preview_identity_by_work_item: dict[int, str] = {}
    for proposal in canonical_proposals:
        if proposal.get("spec_id") is None or proposal.get("launchable_qty") in (None, 0):
            continue
        synthetic_id = int(proposal["work_item_id"])
        reservation = reservation_by_work_id[synthetic_id]
        source_identity = str(reservation.current_identity or "").strip()
        current_identity = f"mrp-reservation:{source_identity}"
        launchable = float(proposal["launchable_qty"])
        reused = reusable_proposal_snapshots.get(current_identity)
        if reused is not None and reused[1] is not None and abs(
            float(reused[1]) - launchable
        ) <= 1e-9:
            proposal_material_snapshots[current_identity] = reused[0]
            continue
        # Preserve the former scalar preview identity exactly. It received the
        # synthetic ``-reservation.id`` work-item locator and therefore built
        # a virtual product with ``+reservation.id``. Custody exclusion is
        # keyed by that product id, so changing its sign here would change
        # availability when the locator collides with a real product.
        preview_work_item_id = synthetic_id
        if preview_work_item_id in preview_identity_by_work_item:
            raise ProductionControlJournalPromotionError(
                "compact MAKE proposal preview identity is duplicated"
            )
        preview_identity_by_work_item[preview_work_item_id] = current_identity
        preview_inputs.append({
            "work_item_id": preview_work_item_id,
            "item_id": int(proposal["item_id"]),
            "quantity": launchable,
            "spec_id": int(proposal["spec_id"]),
            "order_number": f"MRP-R-{int(proposal['source_mrp_requirement_id'])}",
            "run_id": (
                int(proposal["source_run_id"])
                if proposal.get("source_run_id") is not None else None
            ),
        })
    if preview_inputs:
        preview_kwargs = {
            "ledger_generation_id": int(
                target.id if use_target_material_context else parent.id
            ),
            "_current_only": not use_target_material_context,
            "_allow_synthetic_ids": True,
            "_use_current_stock_bins": use_current_stock_bins,
        }
        if custody_override is not None:
            preview_kwargs["_custody_override"] = custody_override
        previewed = preview_make_work_items_materials_bulk(
            db,
            preview_inputs,
            **preview_kwargs,
        )
        if set(previewed) != set(preview_identity_by_work_item):
            raise ProductionControlJournalPromotionError(
                "compact MAKE proposal material preview is incomplete"
            )
        for work_item_id, snapshot in previewed.items():
            direct_snapshot = dict(snapshot)
            direct_snapshot.pop("work_item_id", None)
            proposal_material_snapshots[
                preview_identity_by_work_item[int(work_item_id)]
            ] = direct_snapshot
    for proposal in canonical_proposals:
        synthetic_id = int(proposal["work_item_id"])
        reservation = reservation_by_work_id[synthetic_id]
        source_identity = str(reservation.current_identity or "").strip()
        proposal["current_identity"] = f"mrp-reservation:{source_identity}"
        # The work-item materials reader serves this persisted snapshot, and
        # the staged path publishes it for every launchable proposal - so the
        # bounded path must too.  An untouched proposal of the same quantity
        # reuses its parent-boundary snapshot; any other one is previewed with
        # the same canonical preview the staged path uses.
        #
        # Boundary: like the scalar coverage above (and every compact builder)
        # the preview reads the accepted parent's compact current owners -
        # StockBin, custody, future supply - which this transaction has
        # already advanced by the delta; the BUILDING target has no staged
        # copy of them.  The content therefore equals a target-boundary
        # preview, and the generation locators that would differ are dropped
        # at publication (``_drop_production_generation_references``).
        if proposal.get("spec_id") is not None and proposal.get("launchable_qty") not in (None, 0):
            snapshot = proposal_material_snapshots.get(proposal["current_identity"])
            if snapshot is None:
                raise ProductionControlJournalPromotionError(
                    "compact MAKE proposal material preview is missing"
                )
            proposal["material_coverage_snapshot"] = snapshot
        proposal["reservation_id"] = int(
            getattr(reservation, "id", None) or reservation.reservation_id
        )
        proposal["root_item_ids"] = sorted(
            roots_by_proposal.get(proposal_root_keys[synthetic_id], set())
        )
        proposal.pop("work_item_id", None)
        proposal.pop("journal_row_key", None)
        coverage = proposal_coverage.get(synthetic_id)
        if coverage is not None:
            proposal.update({
                "coverage_status": coverage.get("coverage_status") or "unavailable",
                "coverage_label": coverage.get("coverage_label") or "Не доступно",
                "material_coverage_status": coverage.get("coverage_status") or "unavailable",
                "material_coverage_label": coverage.get("coverage_label") or "Не доступно",
                "material_coverage_calculated_at": target.cutoff.isoformat(),
            })
        direct_rows.append(proposal)

    direct_rows.sort(
        key=lambda row: (
            str(row.get("planned_start_date") or ""),
            int(row.get("source_run_id") or 0),
            str(row.get("current_identity") or ""),
        )
    )
    root_product_options = _root_product_options(
        db,
        {
            "current_rows": {
                int(root_id)
                for row in direct_rows
                for root_id in row.get("root_item_ids") or ()
            }
        },
    )
    payload = {
        "meta": {
            "ledger_generation_id": int(target.id),
            "cutoff": target.cutoff.isoformat() if target.cutoff else None,
            "truth_status": "building", "read_only": True,
            "row_count": len(direct_rows),
            "accepted_run_ids": list(run_ids),
            "root_product_options": root_product_options,
            "latest_run_id": latest_run_id,
            "latest_source_plan_id": latest_source_plan_id,
            "compact_source": "current_owners",
        },
        "rows": direct_rows,
        "summary": {"total_rows": len(direct_rows)},
    }
    validate_candidate_payload(payload, target)
    return payload




def validate_candidate_payload(
    payload: Mapping[str, Any],
    generation: models.LedgerGeneration,
) -> None:
    """Validate a direct production candidate without querying snapshot rows."""
    meta = payload.get("meta") if isinstance(payload, Mapping) else None
    if (
        not isinstance(meta, Mapping)
        or meta.get("read_only") is not True
        or int(meta.get("ledger_generation_id") or -1) != int(generation.id)
        or meta.get("truth_status") not in {"building", "accepted"}
    ):
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate is missing or stale"
        )
    rows = payload.get("rows") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate rows are missing"
        )
    try:
        expected_count = int(meta.get("row_count", len(rows)))
    except (TypeError, ValueError) as exc:
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate row count is malformed"
        ) from exc
    if expected_count < 0 or expected_count != len(rows):
        raise ProductionControlJournalPromotionError(
            "production-control journal candidate rows are incomplete"
        )
    product_ids: set[int] = set()
    work_item_ids: set[int] = set()
    for raw in rows:
        if not isinstance(raw, Mapping):
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate row is malformed"
            )
        row = raw.get("payload") if isinstance(raw.get("payload"), Mapping) else raw
        try:
            item_id = int(row["item_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate row is malformed"
            ) from exc
        if item_id <= 0:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate row is malformed"
            )
        root_ids = row.get("root_item_ids", [])
        if not isinstance(root_ids, (list, tuple)):
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate root membership is malformed"
            )
        try:
            if any(int(root_id) <= 0 for root_id in root_ids):
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate root membership is malformed"
            ) from exc
        if row.get("product_id") is None:
            try:
                proposal_identity = int(
                    row.get("work_item_id")
                    if row.get("work_item_id") is not None
                    else row["reservation_id"]
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ProductionControlJournalPromotionError(
                    "production-control journal proposal row is malformed"
                ) from exc
            if proposal_identity <= 0 or proposal_identity in work_item_ids:
                raise ProductionControlJournalPromotionError(
                    "production-control journal proposal row is malformed"
                )
            work_item_ids.add(proposal_identity)
            continue
        try:
            product_id = int(row["product_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate row is malformed"
            ) from exc
        if product_id <= 0 or product_id in product_ids:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate row is malformed"
            )
        if "_route_sheet_snapshot" not in row:
            raise ProductionControlJournalPromotionError(
                "production-control journal candidate row is missing route-sheet snapshot"
            )
        _route_sheet_payload_value(row, product_id=product_id)
        product_ids.add(product_id)






def read_route_sheet_snapshot_rows(
    db: Session,
    product_ids: Sequence[int],
) -> list[dict[str, Any]]:
    ids = [int(product_id) for product_id in product_ids if product_id is not None]
    if not ids:
        return []

    from app.services.item_ledger.current_execution import (
        CurrentExecutionUnavailable,
        load_current_execution_rows,
        require_current_execution_scope,
    )
    try:
        manifest = require_current_execution_scope(
            db,
            entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
        )
    except CurrentExecutionUnavailable as exc:
        raise _route_sheet_unavailable(db, str(exc)) from exc

    product_ids_sorted = sorted(set(ids))
    rows = [
        row for row in load_current_execution_rows(
            db,
            entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
        )
        if int((row.payload or {}).get("product_id") or -1) in product_ids_sorted
    ]

    route_snapshot_by_product_id: dict[int, dict[str, Any]] = {}
    for row in rows:
        row_payload = row.payload if isinstance(row.payload, dict) else None
        if not isinstance(row_payload, dict):
            raise _route_sheet_unavailable(
                db,
                "accepted production-control route-sheets snapshot rows are malformed",
            )
        try:
            route_product_id = int(row_payload["product_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise _route_sheet_unavailable(
                db,
                "accepted production-control route-sheets snapshot rows are malformed",
            ) from exc
        if "_route_sheet_snapshot" not in row_payload:
            raise _route_sheet_unavailable(
                db,
                "accepted production-control route-sheets snapshot rows are missing payload",
            )
        try:
            route_snapshot = _route_sheet_payload_value(
                row_payload,
                product_id=route_product_id,
            )
        except ProductionControlJournalPromotionError as exc:
            raise _route_sheet_unavailable(
                db,
                "accepted production-control route-sheets snapshot rows are malformed",
            ) from exc
        route_snapshot_by_product_id[route_product_id] = route_snapshot

    missing_ids = sorted(set(ids) - set(route_snapshot_by_product_id))
    if missing_ids:
        # Aggregated paint-weld journal rows persist one route-sheet payload on
        # the painted anchor. Resolve a requested welded product from that
        # same immutable snapshot instead of requiring a duplicate row.
        missing_set = set(missing_ids)
        anchor_rows = rows
        for row in anchor_rows:
            row_payload = row.payload if isinstance(row.payload, dict) else None
            if not isinstance(row_payload, dict) or "_route_sheet_snapshot" not in row_payload:
                continue
            try:
                anchor_product_id = int(row_payload["product_id"])
                route_snapshot = _route_sheet_payload_value(
                    row_payload,
                    product_id=anchor_product_id,
                )
                chain = route_snapshot.get("sheet", {}).get("chain") or {}
                weld_product_id = int(chain.get("weld_product_id"))
            except (KeyError, TypeError, ValueError, ProductionControlJournalPromotionError):
                continue
            if weld_product_id in missing_set:
                route_snapshot_by_product_id[weld_product_id] = route_snapshot
                missing_set.remove(weld_product_id)
                if not missing_set:
                    break
        missing_ids = sorted(missing_set)
    if missing_ids:
        # Изделие, созданное после cutoff принятого поколения, в снимок попасть
        # не могло.  Маршрутный лист — документ по физическому заказу, а не
        # плановая гипотеза, поэтому он печатается сразу после запуска.
        live_payloads = route_sheets_after_cutoff(
            db,
            missing_ids,
            cutoff=_generation_cutoff(db, manifest.source_generation_id),
            ledger_generation_id=int(manifest.source_generation_id),
        )
        for product_id, payload in live_payloads.items():
            route_snapshot_by_product_id[int(product_id)] = dict(payload)
        missing_ids = sorted(set(missing_ids) - set(live_payloads))
    if missing_ids:
        raise _route_sheet_unavailable(
            db,
            "accepted production-control route-sheets snapshot does not contain "
            + ", ".join(str(product_id) for product_id in missing_ids),
        )

    ordered: list[dict[str, Any]] = []
    seen_anchors: set[int] = set()
    for product_id in ids:
        route_snapshot = route_snapshot_by_product_id.get(product_id)
        if route_snapshot is None:
            continue
        try:
            anchor_product_id = int(route_snapshot.get("anchor_product_id"))
        except (TypeError, ValueError) as exc:
            raise _route_sheet_unavailable(
                db,
                "accepted production-control route-sheets snapshot rows are malformed",
            ) from exc
        if anchor_product_id in seen_anchors:
            continue
        seen_anchors.add(anchor_product_id)
        ordered.append(route_snapshot)
    return ordered




def read_current_projection(
    db: Session,
    *,
    product_id: int | None = None,
    order_id: int | None = None,
    root_item_id: int | None = None,
    workshop_id: int | None = None,
    status: str | None = None,
    coverage_status: str | None = None,
    planning_contour: str | None = None,
    launch_source: str | None = None,
    search: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Read the accepted production journal from compact current rows only."""
    from app.services.item_ledger.current_execution import (
        CurrentExecutionUnavailable,
        load_current_execution_rows,
        require_current_execution_scope,
    )
    try:
        manifest = require_current_execution_scope(
            db,
            entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
        )
        records = load_current_execution_rows(
            db,
            entity_kind="production_control_journal",
            scope_key="production:all-live-orders",
        )
    except CurrentExecutionUnavailable as exc:
        raise _unavailable(db, str(exc)) from exc

    def _matches(row: Any) -> bool:
        payload = dict(row.payload or {})
        if product_id is not None and int(payload.get("product_id") or -1) != int(product_id):
            return False
        if order_id is not None and int(payload.get("order_id") or -1) != int(order_id):
            return False
        roots = {int(value) for value in payload.get("root_item_ids") or []}
        if root_item_id is not None and int(root_item_id) not in roots:
            return False
        if workshop_id is not None and int(payload.get("workshop_id") or -1) != int(workshop_id):
            return False
        if status:
            values = STATUS_FILTER_GROUPS.get(str(status), (str(status),))
            if str(payload.get("status") or "") not in values:
                return False
        if coverage_status and str(payload.get("coverage_status") or "") != str(coverage_status):
            return False
        if planning_contour:
            contour = str(planning_contour).strip().lower()
            if contour not in {"mrp", "1c"}:
                raise ValueError("unknown planning_contour")
            if str(payload.get("order_source") or "").lower() != contour:
                return False
        if launch_source and str(payload.get("launch_source") or "") != str(launch_source).strip():
            return False
        if search and search.strip():
            needle = search.strip().lower()
            if not any(needle in str(payload.get(key) or "").lower() for key in (
                "order_number", "item_name", "item_article", "item_code",
            )):
                return False
        row_date = str(payload.get("order_date") or "")
        if date_from and row_date < str(date_from):
            return False
        if date_to and row_date > str(date_to):
            return False
        return True

    completed_order_ids = {
        int(order_id)
        for order_id in db.execute(
            select(models.ProductionOrder.order_id).where(
                func.lower(func.coalesce(models.ProductionOrder.order_state_key, ""))
                == DONE_STATE_KEY
            )
        ).scalars().all()
    }
    filtered = [
        row
        for row in records
        if _matches(row)
        and int((dict(row.payload or {}).get("order_id") or 0)) not in completed_order_ids
    ]
    sort_key = str(sort_by or "").strip().lower()
    sortable_primary_fields = {
        "planned_start_date", "planned_finish_date", "readiness_need_date",
        "readiness_action_date", "readiness_priority_key",
    }
    if sort_key in sortable_primary_fields:
        primary_field = sort_key
        descending = str(sort_dir or "").strip().lower() == "desc"
    else:
        primary_field = "order_date"
        descending = True

    def _tie_key(row: Any) -> tuple[str, int, str]:
        payload = dict(row.payload or {})
        raw_line = payload.get("line_number")
        try:
            line_number = int(raw_line) if raw_line is not None else 0
        except (TypeError, ValueError):
            line_number = 0
        return (
            str(payload.get("order_number") or ""),
            line_number,
            str(raw_line or ""),
        )

    # Keep business tie-breakers ascending regardless of the primary
    # direction. Partitioning also makes NULLS LAST explicit instead of
    # allowing ``reverse=True`` to move missing values to the front.
    filtered.sort(key=_tie_key)
    present = [
        row for row in filtered
        if dict(row.payload or {}).get(primary_field) is not None
    ]
    missing = [
        row for row in filtered
        if dict(row.payload or {}).get(primary_field) is None
    ]
    present.sort(
        key=lambda row: str(dict(row.payload or {}).get(primary_field)),
        reverse=descending,
    )
    filtered[:] = [*present, *missing]
    total = len(filtered)
    effective_limit = max(1, min(int(limit or 100), 500))
    requested_offset = max(0, int(offset or 0))
    max_offset = max(0, ((total - 1) // effective_limit) * effective_limit) if total else 0
    effective_offset = min(requested_offset, max_offset)
    page = filtered[effective_offset:effective_offset + effective_limit]
    public_rows = []
    for row in page:
        public = _public_journal_row(dict(row.payload or {}))
        public["current_identity"] = str(row.business_identity)
        public["source_revision"] = str(manifest.source_revision)
        public_rows.append(public)
    # Execution overlays are mutable operational facts, not a second planning
    # snapshot.  Apply them to the persisted current projection while keeping
    # the accepted planning quantities and coverage unchanged.
    overlay_launch_facts(
        db,
        public_rows,
        cutoff=_generation_cutoff(db, manifest.source_generation_id),
    )
    overlay_execution_state(db, public_rows)
    summary = dict(manifest.summary or {})
    return {
        "rows": public_rows,
        "total": total,
        "limit": effective_limit,
        "offset": effective_offset,
        "latest_run_id": summary.get("latest_run_id"),
        "latest_source_plan_id": summary.get("latest_source_plan_id"),
        "source_revision": str(manifest.source_revision),
    }
