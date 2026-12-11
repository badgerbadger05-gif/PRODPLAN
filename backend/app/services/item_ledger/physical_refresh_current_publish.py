"""Atomic bounded publication for forward physical-refresh deltas.

The normal refresh path deliberately has no generation-local execution model.
It applies the explicitly imported delta to the compact current owners, builds
all dependent DTOs while the candidate is still BUILDING, and only then marks
the candidate accepted and moves the planning-truth pointer.  The caller owns
the transaction; this module never commits.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from threading import RLock
from types import SimpleNamespace
import time
from typing import Any, Callable, Mapping, Sequence

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.services.item_ledger.assembly_output_persistence import (
    apply_bounded_assembly_output_plan_execution,
)
from app.services.item_ledger.current_execution import (
    assembly_queue_scope_summary,
    build_compact_current_assembly_payload,
    get_current_execution_scope,
    publish_current_execution_scope,
    publish_current_obligation_views_from_generation,
    prepare_current_obligation_views_from_generation,
    install_prepared_current_obligation_views,
    prepare_compact_current_execution_views,
    install_prepared_compact_current_execution_views,
    prepare_current_production_control_from_payload,
    install_prepared_current_execution_scope,
    CurrentExecutionPreparedBasisConflict,
    resolve_compact_queue_owner_ids,
)
from app.services.item_ledger.current_replenishment import (
    BoundedBuyReceiptDeltaManifest,
    PreparedCurrentReplenishmentBasisConflict,
    prepare_current_replenishment_for_bounded_buy_scopes,
    install_prepared_bounded_buy_replenishment,
    prepare_current_replenishment_for_bounded_make_scopes,
    install_prepared_bounded_make_replenishment,
    require_facts_not_over_allocated,
)
from app.services.item_ledger.reservation_current import (
    PreparedCurrentReservationsBasisConflict,
    install_prepared_current_reservations,
    prepare_current_reservations,
    prepared_reservation_views_with_execution,
    retire_prepared_closed_owner_allocations,
)
from app.services.item_ledger.document_net_output import NETTED_MOVEMENT_KINDS
from app.services.item_ledger.drum_schedule_persistence import (
    build_compact_current_drum_payload,
)
from app.services.item_ledger.future_supply_capture import (
    FUTURE_SUPPLY_CAPTURE_ALGORITHM_VERSION,
    FUTURE_SUPPLY_CAPTURE_STAGE,
    carry_forward_future_supply_evidence,
    publish_current_future_supply,
    replace_future_supply_capture,
)
from app.services.item_ledger.live_plan_scope import sealed_lineage_read_batch
from app.services.item_ledger.physical_refresh_provenance import (
    apply_bounded_current_material_custody_events,
    install_verified_material_custody_handoff,
)
from app.services.item_ledger.supplier_future_supply import (
    SupplierFutureSupplyDelta,
    supplier_future_supply_delta,
)
from app.services.item_ledger.physical_refresh_stock_bin import (
    BoundedPhysicalDeltaManifest,
    apply_bounded_current_stock_bins,
)
from app.services.item_ledger.physical import (
    CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE,
    canonical_content_hash,
    canonical_decimal,
)
from app.services.item_ledger.physical_visibility import visible_sle_query
from app.services.item_ledger.physical_refresh_retirement_source import (
    AUDIT_SOURCE,
    TARGETED_SOURCE,
    retirement_source_facts,
)
from app.services.item_ledger.r3_contract import business_identity_for_cutoff_balance_adjustment
from app.services.item_ledger.physical_refresh_supplier_evidence import (
    lost_supplier_receipt_provenance_sle_ids,
    build_bounded_supplier_receipt_manifest,
    is_supplier_document_type,
    persist_standalone_supplier_order_receipts,
    qualify_standalone_supplier_repair_rows,
)
from app.services.mrp_result_projection import build_mrp_result_current_payload
from app.services.planning_truth import (
    _serialize_publication,
    publication_context,
    publish_generation,
)
from app.services.item_ledger.shelf_projection_persistence import (
    build_compact_current_shelf_payload,
)
from app.services.production_control_journal_projection import (
    build_compact_current_production_control_payload,
    rebase_production_payload_for_accepted_mutations,
)
from app.services.accepted_command_mutation import (
    accepted_mutation_tail,
    lock_publication_epoch,
)
from app.services.purchase_control_projection import (
    build_compact_current_purchase_control_payload,
)
from app.services.production_material_custody_projection import (
    build_terminal_custody_event_specs,
    fold_candidate_custody_event_specs,
    install_precomputed_current_material_custody,
    lock_current_custody_marker,
    material_custody_state_from_values,
)
from app.services.production_material_custody_events import (
    build_transfer_custody_event_specs_for_recorder,
    candidate_custody_spec_from_payload,
    materialize_candidate_custody_event_specs,
)
from app.services.item_ledger.ingest import DEFERRED_CUSTODY_SPECS_KEY
from app.services.item_ledger.physical_visibility import visible_sle_query


class ForwardPhysicalRefreshUnavailable(RuntimeError):
    """The explicit delta is not safe for the bounded current publisher."""


_PHASE_STATUS_LOCK = RLock()
_PHASE_STATUS: dict[int, dict[str, Any]] = {}
_PHASE_FAILURE_STATUS: dict[int, dict[str, Any]] = {}
_LAST_PHASE_FAILURE: dict[str, Any] | None = None


class _PhaseTracker:
    """In-memory, transaction-independent progress for one refresh attempt.

    The refresh transaction must remain atomic, so persisting a status row at
    every phase would both add WAL and make rollback diagnostics misleading.
    This small registry is read-only to callers and is cleared in the public
    publisher's ``finally`` block.
    """

    def __init__(self, target_generation_id: int):
        self.target_generation_id = int(target_generation_id)
        self.started = 0.0
        self.phase_started = 0.0
        self.current_phase = "validation"
        self._phase_active = True
        self._timings: dict[str, int] = {}

    def start(self) -> None:
        self.started = time.monotonic()
        self.phase_started = self.started
        with _PHASE_STATUS_LOCK:
            _PHASE_TRACKERS[self.target_generation_id] = self
            # A retry for the same candidate starts a fresh diagnostic record.
            _PHASE_FAILURE_STATUS.pop(self.target_generation_id, None)
            _PHASE_STATUS[self.target_generation_id] = {
                "target_generation_id": self.target_generation_id,
                "current_phase": self.current_phase,
                "elapsed_ms": 0,
                "phase_elapsed_ms": 0,
                "phase_timings": {},
            }

    def failure(self, exc: BaseException) -> dict[str, Any]:
        """Freeze the last phase before the live registry is cleared.

        Publication errors are intentionally re-raised unchanged so the caller
        can perform its normal rollback/recovery.  The immutable snapshot is
        attached to that exception and retained separately for the operator
        status endpoint; it never participates in the business transaction.
        """
        now = time.monotonic()
        if self._phase_active and self.current_phase and self.phase_started:
            self._record(self.current_phase, now - self.phase_started)
        self._publish(now)
        snapshot = {
            "target_generation_id": self.target_generation_id,
            "current_phase": self.current_phase,
            "elapsed_ms": max(0, int((now - self.started) * 1000)),
            "phase_elapsed_ms": max(0, int((now - self.phase_started) * 1000)),
            "phase_timings": dict(self._timings),
            "failed": True,
            "error": str(exc)[:1000],
        }
        global _LAST_PHASE_FAILURE
        with _PHASE_STATUS_LOCK:
            _PHASE_FAILURE_STATUS[self.target_generation_id] = dict(snapshot)
            _LAST_PHASE_FAILURE = dict(snapshot)
        return snapshot

    def begin(self, name: str) -> None:
        now = time.monotonic()
        if self._phase_active and self.current_phase and self.current_phase != name and self.phase_started:
            self._record(self.current_phase, now - self.phase_started)
        self.current_phase = str(name)
        self.phase_started = now
        self._phase_active = True
        self._publish(now)

    def complete(self, name: str) -> None:
        now = time.monotonic()
        if self._phase_active and self.current_phase == str(name) and self.phase_started:
            self._record(str(name), now - self.phase_started)
            self._phase_active = False
        self._publish(now)

    def _record(self, name: str, elapsed: float) -> None:
        self._timings[str(name)] = max(0, int(elapsed * 1000))

    def _publish(self, now: float) -> None:
        with _PHASE_STATUS_LOCK:
            status = _PHASE_STATUS.get(self.target_generation_id)
            if status is None:
                return
            status.update({
                "current_phase": self.current_phase,
                "elapsed_ms": max(0, int((now - self.started) * 1000)),
                "phase_elapsed_ms": (
                    max(0, int((now - self.phase_started) * 1000))
                    if self._phase_active else 0
                ),
                "phase_timings": dict(self._timings),
            })

    def timings(self) -> tuple[tuple[str, int], ...]:
        return tuple((name, int(duration)) for name, duration in self._timings.items())

    def clear(self) -> None:
        with _PHASE_STATUS_LOCK:
            _PHASE_STATUS.pop(self.target_generation_id, None)
            _PHASE_TRACKERS.pop(self.target_generation_id, None)


def physical_refresh_phase_status(target_generation_id: int) -> dict[str, Any]:
    """Return live bounded-refresh phase progress, or an empty mapping.

    This is deliberately an in-memory diagnostic surface: it never reads or
    writes business tables and therefore cannot create a second publication
    source or break the caller-owned transaction boundary.
    """
    with _PHASE_STATUS_LOCK:
        status = _PHASE_STATUS.get(int(target_generation_id))
        if status is None:
            status = _PHASE_FAILURE_STATUS.get(int(target_generation_id))
        if status is None:
            return {}
        snapshot = dict(status)
        snapshot["phase_timings"] = dict(status.get("phase_timings") or {})
        now = time.monotonic()
        tracker = _PHASE_TRACKERS.get(int(target_generation_id))
        if tracker is not None:
            snapshot["elapsed_ms"] = max(0, int((now - tracker.started) * 1000))
            snapshot["phase_elapsed_ms"] = (
                max(0, int((now - tracker.phase_started) * 1000))
                if tracker._phase_active else 0
            )
        return snapshot


def physical_refresh_last_failure_status() -> dict[str, Any]:
    """Return the last failed phase snapshot for process-local diagnostics."""
    with _PHASE_STATUS_LOCK:
        if _LAST_PHASE_FAILURE is None:
            return {}
        snapshot = dict(_LAST_PHASE_FAILURE)
        snapshot["phase_timings"] = dict(snapshot.get("phase_timings") or {})
        return snapshot


def _clear_phase_failure(target_generation_id: int) -> None:
    global _LAST_PHASE_FAILURE
    with _PHASE_STATUS_LOCK:
        _PHASE_FAILURE_STATUS.pop(int(target_generation_id), None)
        if (
            _LAST_PHASE_FAILURE is not None
            and int(_LAST_PHASE_FAILURE.get("target_generation_id") or -1)
            == int(target_generation_id)
        ):
            _LAST_PHASE_FAILURE = None


_PHASE_TRACKERS: dict[int, _PhaseTracker] = {}


@dataclass(frozen=True)
class PhysicalRefreshCurrentPublishResult:
    target_generation_id: int
    parent_generation_id: int
    affected_scopes: tuple[str, ...]
    input_delta_rows: int
    replayed_rows: int
    queue_changed_rows: int
    readiness_changed_rows: int
    production_changed_rows: int
    purchase_changed_rows: int
    phase_timings: tuple[tuple[str, int], ...] = ()


def _text(value: Any) -> str:
    return str(value or "").strip()


def _rows(delta_manifest: Mapping[str, Any], name: str = "rows") -> tuple[Any, ...]:
    rows = tuple(delta_manifest.get(name) or ())
    by_id: set[int] = set()
    for row in rows:
        try:
            row_id = int(row.id)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ForwardPhysicalRefreshUnavailable("physical delta contains an untyped row") from exc
        if row_id <= 0 or row_id in by_id:
            raise ForwardPhysicalRefreshUnavailable("physical delta contains duplicate row ids")
        by_id.add(row_id)
    return rows


def _backdate_boundary(delta_manifest: Mapping[str, Any]) -> datetime | None:
    """Read the declared earliest changed boundary of a bounded replay.

    A boundary is the operator-visible proof that this refresh knows how far
    back the correction reaches.  Without it a backdated fact or a supersession
    stays fail-closed: the bounded writers would otherwise fold a delta onto a
    basis that never contained the affected prefix.
    """
    raw = delta_manifest.get("backdate_from")
    if raw in (None, ""):
        return None
    if isinstance(raw, datetime):
        return raw
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError as exc:
        raise ForwardPhysicalRefreshUnavailable(
            "physical delta backdate boundary is malformed"
        ) from exc


def _comparable(value: datetime) -> datetime:
    """Compare SQLite-naive and PostgreSQL-aware source timestamps uniformly."""
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


def _is_supplier_document_movement(row: Any) -> bool:
    # Expense legs need the same document classifier: a sale must retain an
    # explicit non-supplier exclusion, while a supplier return remains signed.
    # Otherwise a later complete BUY-scope replay sees an untyped expense.
    return (
        is_supplier_document_type(row.recorder_type)
        and _text(row.movement_kind) in {"receipt", "supplier_receipt", "expense"}
    )


def _is_cutoff_adjustment(row: Any) -> bool:
    return _text(row.movement_kind) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE


def _partition_persisted_rows(
    db: Session,
    rows: Sequence[Any],
    *,
    parent: models.LedgerGeneration,
    target: models.LedgerGeneration,
    supersessions: Sequence[Any],
    backdate_from: datetime | None = None,
) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """Keep the complete physical manifest and its target-visible business facts.

    A row imported and superseded during this refresh still belongs in the
    StockBin fold (add A, add B, subtract A), but must not enter receipt,
    custody, or execution attribution as a second fact.
    """
    ids = tuple(int(row.id) for row in rows)
    persisted = tuple(db.query(models.StockLedgerEntry).filter(
        models.StockLedgerEntry.id.in_(ids),
    ).all())
    by_id = {int(row.id): row for row in persisted}
    if set(by_id) != set(ids):
        raise ForwardPhysicalRefreshUnavailable("physical delta references a missing persisted SLE")
    lower = int(parent.physical_import_batch_id or 0)
    upper = int(target.physical_import_batch_id or 0)
    if lower <= 0 or upper <= lower:
        raise ForwardPhysicalRefreshUnavailable("physical refresh import boundary is invalid")
    visible_ids = {
        int(row.id) for row in visible_sle_query(
            db, physical_import_batch_id=upper, cutoff=target.cutoff,
        ).filter(models.StockLedgerEntry.id.in_(ids)).all()
    }
    transient_ids = set(ids) - visible_ids
    persisted_edges = db.query(models.StockLedgerFactSupersession).filter(
        models.StockLedgerFactSupersession.old_sle_id.in_(transient_ids)
        if transient_ids else models.StockLedgerFactSupersession.id < 0,
        models.StockLedgerFactSupersession.import_batch_id > lower,
        models.StockLedgerFactSupersession.import_batch_id <= upper,
    ).all()
    declared_edge_ids = {int(edge.id) for edge in supersessions}
    edges_by_old: dict[int, list[Any]] = {}
    for edge in persisted_edges:
        edges_by_old.setdefault(int(edge.old_sle_id), []).append(edge)
    for row in persisted:
        batch_id = int(row.ingest_batch_id or 0)
        posting_at = row.posting_at
        if not posting_at:
            raise ForwardPhysicalRefreshUnavailable(
                f"physical delta row has no posting boundary "
                f"(sle_id={int(row.id)}, import_batch_id={batch_id})"
            )
        if not lower < batch_id <= upper:
            raise ForwardPhysicalRefreshUnavailable(
                f"physical delta row is outside target import boundary "
                f"(sle_id={int(row.id)}, import_batch_id={batch_id})"
            )
        if _comparable(posting_at) <= _comparable(parent.cutoff):
            if backdate_from is None:
                raise ForwardPhysicalRefreshUnavailable("incremental physical refresh supports forward facts only; backdate requires maintenance")
            if _comparable(posting_at) < _comparable(backdate_from):
                raise ForwardPhysicalRefreshUnavailable(
                    f"physical delta row {int(row.id)} precedes the declared bounded "
                    "backdate boundary"
                )
        if _comparable(posting_at) > _comparable(target.cutoff):
            raise ForwardPhysicalRefreshUnavailable(
                f"physical delta row is after target cutoff "
                f"(sle_id={int(row.id)}, import_batch_id={batch_id})"
            )
        row_id = int(row.id)
        if row_id in visible_ids:
            if not bool(row.active):
                raise ForwardPhysicalRefreshUnavailable(
                    f"target-visible physical delta row is inactive "
                    f"(sle_id={row_id}, import_batch_id={batch_id})"
                )
        else:
            edges = edges_by_old.get(row_id, ())
            if (
                bool(row.active)
                or len(edges) != 1
                or int(edges[0].id) not in declared_edge_ids
                or int(edges[0].import_batch_id) < batch_id
            ):
                raise ForwardPhysicalRefreshUnavailable(
                    "physical delta row is non-visible without one declared "
                    "in-window supersession "
                    f"(sle_id={row_id}, import_batch_id={batch_id}, "
                    f"active={bool(row.active)}, edge_ids={[int(e.id) for e in edges]})"
                )
    ordered = tuple(sorted(persisted, key=lambda row: int(row.id)))
    return ordered, tuple(row for row in ordered if int(row.id) in visible_ids)


def _assert_bounded_custody_source_visibility(
    db: Session,
    *,
    source_ids: set[int],
    parent: models.LedgerGeneration,
    target: models.LedgerGeneration,
    supersessions: Sequence[Any],
) -> None:
    """Require a visible fact or its complete, declared retirement chain.

    Custody refolds must see transient events as well as their final facts.
    A retired source is admissible only with the exact persisted in-window
    edge and every successor explicitly carried to a visible fact/tombstone.
    """
    visible_ids = {
        int(row.id) for row in visible_sle_query(
            db, physical_import_batch_id=int(target.physical_import_batch_id),
            cutoff=target.cutoff,
        ).filter(models.StockLedgerEntry.id.in_(source_ids)).all()
    }
    retired_ids = source_ids - visible_ids
    if not retired_ids:
        return
    entries = {
        int(row.id): row for row in db.query(models.StockLedgerEntry).filter(
            models.StockLedgerEntry.id.in_(retired_ids),
        ).all()
    }
    declared = {
        int(edge.id): (edge.old_sle_id, edge.new_sle_id, edge.import_batch_id)
        for edge in supersessions
    }
    edges_by_old: dict[int, list[Any]] = {}
    for edge in db.query(models.StockLedgerFactSupersession).filter(
        models.StockLedgerFactSupersession.old_sle_id.in_(retired_ids),
        models.StockLedgerFactSupersession.import_batch_id > int(parent.physical_import_batch_id),
        models.StockLedgerFactSupersession.import_batch_id <= int(target.physical_import_batch_id),
    ).all():
        edges_by_old.setdefault(int(edge.old_sle_id), []).append(edge)
    for source_id in sorted(retired_ids):
        cursor = source_id
        visited: set[int] = set()
        while cursor not in visible_ids:
            row = entries.get(cursor)
            edges = edges_by_old.get(cursor, ())
            if (
                cursor in visited or row is None or bool(row.active)
                or row.posting_at is None
                or _comparable(row.posting_at) > _comparable(target.cutoff)
                or len(edges) != 1
                or declared.get(int(edges[0].id)) != (
                    edges[0].old_sle_id, edges[0].new_sle_id, edges[0].import_batch_id,
                )
                or int(edges[0].import_batch_id) < int(row.ingest_batch_id)
            ):
                raise ForwardPhysicalRefreshUnavailable(
                    "bounded custody source lost target physical visibility "
                    f"(sle_ids={[source_id]})"
                )
            visited.add(cursor)
            successor = edges[0].new_sle_id
            if successor is None:
                break
            if int(successor) not in source_ids:
                raise ForwardPhysicalRefreshUnavailable(
                    "bounded custody source lost target physical visibility "
                    f"(sle_ids={[source_id]}; undeclared_successor={int(successor)})"
                )
            cursor = int(successor)


def _persisted_basis_rows(
    db: Session,
    rows: Sequence[Any],
    *,
    parent: models.LedgerGeneration,
    target: models.LedgerGeneration,
    supersessions: Sequence[Any],
) -> tuple[Any, ...]:
    """Resolve accepted facts that this refresh removes from the basis.

    Only a fact named as the ``old_sle_id`` of a declared supersession edge may
    enter the bounded scope derivation from outside the target import window.
    Anything else would silently widen the replay beyond the proven manifest.
    """
    if not rows:
        return ()
    if not supersessions:
        raise ForwardPhysicalRefreshUnavailable(
            "physical delta basis rows require declared supersession edges"
        )
    old_ids = {int(edge.old_sle_id) for edge in supersessions if edge.old_sle_id is not None}
    ids = tuple(int(row.id) for row in rows)
    foreign = sorted(set(ids) - old_ids)
    if foreign:
        raise ForwardPhysicalRefreshUnavailable(
            "physical delta basis row is not a declared superseded fact "
            f"(sle_ids={foreign})"
        )
    persisted = tuple(db.query(models.StockLedgerEntry).filter(
        models.StockLedgerEntry.id.in_(ids),
    ).all())
    if {int(row.id) for row in persisted} != set(ids):
        raise ForwardPhysicalRefreshUnavailable(
            "physical delta references a missing superseded SLE"
        )
    lower = int(parent.physical_import_batch_id or 0)
    for row in persisted:
        if row.posting_at is None:
            raise ForwardPhysicalRefreshUnavailable(
                "superseded fact has no posting boundary"
            )
        if int(row.ingest_batch_id or 0) > lower:
            raise ForwardPhysicalRefreshUnavailable(
                "superseded fact outside the parent basis must travel as a delta row"
            )
        if _comparable(row.posting_at) > _comparable(target.cutoff):
            raise ForwardPhysicalRefreshUnavailable(
                "superseded fact is after target cutoff"
            )
    return tuple(sorted(persisted, key=lambda row: int(row.id)))


# These are ordinary stock movements.  Only the canonical supplier document
# types enter an R4 allocation writer.
_SUPPORTED_MOVEMENT_KINDS = frozenset({
    "assembly_in", "assembly_out", "transfer_in", "transfer_out",
    "receipt", "expense",
})


def _assert_retired_cutoff_snap_remainder(
    db: Session,
    row: Any,
    *,
    parent_batch_id: int,
    target_batch_id: int,
    parent_cutoff: datetime,
    validated_batches: dict[int, frozenset[int]],
    require_active: bool = True,
) -> None:
    """Prove an old-dated synthetic row is the canonical retirement remainder.

    A matching recorder string is not evidence.  The retirement writer leaves
    a completed, content-addressed batch and old-to-new supersession edges;
    their old quantity minus the reissued remainder must be explained by
    newly imported physical documents on the same cell and posting axis.
    """
    def refuse() -> None:
        raise ForwardPhysicalRefreshUnavailable(
            "old-dated cutoff adjustment lacks canonical retirement proof"
        )

    batch_id = int(row.ingest_batch_id)
    if require_active and not bool(row.active):
        refuse()
    if batch_id in validated_batches:
        if int(row.id) not in validated_batches[batch_id]:
            refuse()
        return
    batch = db.get(models.PhysicalImportBatch, int(row.ingest_batch_id))
    if batch is None:
        refuse()
    metadata = dict(batch.source_watermarks or {})
    previous = metadata.get("previous_import_batch_id")
    try:
        previous_id = int(previous)
        retired_rows = int(metadata.get("retired_rows"))
    except (TypeError, ValueError):
        refuse()
    if not (
        _text(batch.status) == "completed"
        and _text(metadata.get("source")) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
        and _text(metadata.get("operation")) == "retire_cutoff_snaps_absorbing_facts"
        and parent_batch_id < previous_id < int(batch.id) <= target_batch_id
        and retired_rows > 0
    ):
        refuse()
    edges = tuple(db.query(models.StockLedgerFactSupersession).filter(
        models.StockLedgerFactSupersession.import_batch_id == int(batch.id),
    ).order_by(models.StockLedgerFactSupersession.id.asc()).all())
    if len(edges) != retired_rows or len({int(e.old_sle_id) for e in edges}) != len(edges):
        refuse()
    old_rows = {
        int(old.id): old for old in db.query(models.StockLedgerEntry).filter(
            models.StockLedgerEntry.id.in_([int(e.old_sle_id) for e in edges]),
        ).all()
    }
    replacement_ids = {int(e.new_sle_id) for e in edges if e.new_sle_id is not None}
    replacements = {
        int(new.id): new for new in db.query(models.StockLedgerEntry).filter(
            models.StockLedgerEntry.ingest_batch_id == int(batch.id),
        ).all()
    }
    if (
        set(replacements) != replacement_ids
        or len(replacement_ids) != sum(e.new_sle_id is not None for e in edges)
        or int(row.id) not in replacement_ids
    ):
        refuse()

    plan: list[list[int | str]] = []
    consumed: dict[tuple[int, str, str], Decimal] = {}
    snap_dates: dict[tuple[int, str, str], list[datetime]] = {}
    source_lower_by_key: dict[tuple[int, str, str], int] = {}
    old_dates: list[datetime] = []
    order: list[tuple[int, str, str, datetime, int]] = []
    for edge in edges:
        old = old_rows.get(int(edge.old_sle_id))
        new = replacements.get(int(edge.new_sle_id)) if edge.new_sle_id is not None else None
        if old is None or int(old.ingest_batch_id) >= int(batch.id):
            refuse()
        if int(old.ingest_batch_id) > parent_batch_id:
            _assert_retired_cutoff_snap_remainder(
                db, old,
                parent_batch_id=parent_batch_id,
                target_batch_id=int(old.ingest_batch_id),
                parent_cutoff=parent_cutoff,
                validated_batches=validated_batches,
                require_active=False,
            )
        if not (
            _is_cutoff_adjustment(old)
            and _text(old.recorder_type) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
            and _text(old.ingest_source) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
            and _text(old.line_no) == "0"
            and _text(old.characteristic_ref) == ""
            and not bool(old.active)
            and _comparable(old.posting_at) <= _comparable(parent_cutoff)
        ):
            refuse()
        prior = db.query(models.StockLedgerFactSupersession.id).filter(
            models.StockLedgerFactSupersession.old_sle_id == int(old.id),
            models.StockLedgerFactSupersession.import_batch_id < int(batch.id),
        ).first()
        if prior is not None:
            refuse()
        key = (int(old.item_id), _text(old.organization_ref), _text(old.warehouse_ref1c))
        old_qty = Decimal(old.qty or 0)
        if _text(old.record_type) != ("Receipt" if old_qty > 0 else "Expense"):
            refuse()
        remaining = Decimal(new.qty or 0) if new is not None else Decimal("0")
        taken = old_qty - remaining
        if old_qty == 0 or taken == 0 or (taken > 0) != (old_qty > 0):
            refuse()
        if (remaining != 0 and (remaining > 0) != (old_qty > 0)) or abs(remaining) >= abs(old_qty):
            refuse()
        if new is not None:
            expected_ref = canonical_content_hash({
                "retired_sle_id": int(old.id),
                "item_id": key[0],
                "organization_ref": key[1],
                "warehouse_ref1c": key[2],
            })[:40]
            if not (
                _is_cutoff_adjustment(new)
                and _text(new.recorder_type) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
                and _text(new.ingest_source) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
                and _text(new.line_no) == "0"
                and _text(new.characteristic_ref) == ""
                and _text(new.recorder_ref) == expected_ref
                and _text(new.source_content_hash) == expected_ref
                and (int(new.item_id), _text(new.organization_ref), _text(new.warehouse_ref1c)) == key
                and _comparable(new.posting_at) == _comparable(old.posting_at)
                and _text(new.record_type) == ("Receipt" if remaining > 0 else "Expense")
            ):
                refuse()
        quantity_format = _text(metadata.get("quantity_format"))
        if quantity_format == "canonical_decimal/1":
            serialized_remainder = canonical_decimal(remaining)
        elif not quantity_format:
            # Legacy writer hashed str(Decimal) before insertion.  A fully
            # retired row has no replacement to reload, so preserve the
            # persisted old NUMERIC scale when reconstructing its zero.
            serialized_remainder = str(
                remaining if new is not None else remaining.quantize(old_qty)
            )
        else:
            refuse()
        plan.append([int(old.id), serialized_remainder])
        old_dates.append(old.posting_at)
        order.append((*key, _comparable(old.posting_at), int(old.id)))
        if key in consumed and (consumed[key] > 0) != (taken > 0):
            refuse()
        consumed[key] = consumed.get(key, Decimal("0")) + taken
        snap_dates.setdefault(key, []).append(old.posting_at)
        source_lower_by_key[key] = max(
            source_lower_by_key.get(key, parent_batch_id),
            int(old.ingest_batch_id),
        )
    if order != sorted(order):
        refuse()
    content_hash = canonical_content_hash(plan)
    if not (
        _text(metadata.get("content_hash")) == content_hash
        and _text(batch.batch_key) == f"cutoff-snap-retire:{content_hash[:40]}"
        and batch.cutoff is not None
        and _comparable(batch.cutoff) == max(_comparable(d) for d in old_dates)
    ):
        refuse()
    for edge in edges:
        if edge.new_sle_id is None:
            continue
        new = replacements[int(edge.new_sle_id)]
        expected_identity = business_identity_for_cutoff_balance_adjustment(
            new.recorder_ref, "0", item_id=int(new.item_id),
            characteristic_ref="", organization_ref=_text(new.organization_ref),
            warehouse_ref1c=_text(new.warehouse_ref1c),
            snap_content_hash=content_hash,
        )
        if _text(new.business_identity) != expected_identity:
            refuse()

    # A self-consistent synthetic edge is insufficient without the physical
    # document quantity it retired.  Exclude replacement revisions: the
    # canonical writer only retires snaps for newly discovered facts.
    audit_retirement = _text(metadata.get("reason")) == (
        "historical recorder audit imported the real 1C document"
    )
    targeted_retirement = _text(metadata.get("reason")) == (
        "targeted convergence repair imported the real recorder"
    )
    explicit_source = any(metadata.get(name) is not None for name in (
        "source_lower_batch_id", "source_upper_batch_id", "source_selection",
    ))
    if explicit_source:
        try:
            source_lower = int(metadata["source_lower_batch_id"])
            source_upper = int(metadata["source_upper_batch_id"])
            selection = str(metadata["source_selection"])
        except (KeyError, TypeError, ValueError):
            refuse()
        if not (
            parent_batch_id <= source_lower < source_upper <= previous_id
            and (
                (audit_retirement and selection == AUDIT_SOURCE and source_lower == parent_batch_id)
                or (targeted_retirement and selection == TARGETED_SOURCE and source_upper == previous_id)
            )
        ):
            refuse()
        try:
            fresh = retirement_source_facts(
                db, lower_batch_id=source_lower, upper_batch_id=source_upper,
                selection=selection,
                parent_cutoff=parent_cutoff if audit_retirement else None,
                item_ids={key[0] for key in consumed},
            )
        except ValueError:
            refuse()
        revisions: set[int] = set()
    else:
        # Already persisted retirement batches used only the post-import
        # terminal. Preserve their historical proof path; new canonical
        # batches carry the exact audit or targeted input window above.
        if audit_retirement:
            fresh_query = visible_sle_query(
                db, physical_import_batch_id=previous_id,
            ).filter(models.StockLedgerEntry.posting_at <= parent_cutoff)
        else:
            fresh_query = db.query(models.StockLedgerEntry)
        fresh = tuple(fresh_query.filter(
            models.StockLedgerEntry.ingest_batch_id > parent_batch_id,
            models.StockLedgerEntry.ingest_batch_id <= previous_id,
            models.StockLedgerEntry.item_id.in_({key[0] for key in consumed}),
            models.StockLedgerEntry.recorder_type.like("Document_%"),
        ).all())
        revision_edges = db.query(
            models.StockLedgerFactSupersession.old_sle_id,
            models.StockLedgerFactSupersession.new_sle_id,
        ).filter(
            models.StockLedgerFactSupersession.import_batch_id > parent_batch_id,
            models.StockLedgerFactSupersession.import_batch_id <= previous_id,
        ).all()
        revisions = {int(new_id) for _, new_id in revision_edges if new_id is not None}
    for key, dates in snap_dates.items():
        dated_facts = [fact for fact in fresh if
            int(fact.id) not in revisions
            and (explicit_source or int(fact.ingest_batch_id) > source_lower_by_key[key])
            and _text(fact.recorder_type).startswith("Document_")
            and (int(fact.item_id), _text(fact.organization_ref), _text(fact.warehouse_ref1c)) == key
            and fact.posting_at is not None
        ]
        if not dated_facts:
            refuse()
        # The canonical retirement writer nets *the whole imported fact batch*
        # for a cell, then uses only its earliest posting to decide which snap
        # could have absorbed that batch.  Later facts may therefore reduce an
        # earlier snap; a cumulative quantity-at-snap-date check is not its
        # rule and would reject a valid retirement.
        earliest = min(_comparable(fact.posting_at) for fact in dated_facts)
        if any(_comparable(date) < earliest for date in dates):
            refuse()
        witnessed = sum((Decimal(fact.qty or 0) for fact in dated_facts), Decimal("0"))
        taken = consumed[key]
        if (taken > 0 and witnessed < taken) or (taken < 0 and witnessed > taken):
            refuse()
    validated_batches[int(batch.id)] = frozenset(replacement_ids)


def _assert_supported_delta(
    rows: Sequence[Any],
    *,
    db: Session,
    parent_batch_id: int,
    target_batch_id: int,
    parent_cutoff: datetime,
    target_cutoff: datetime,
    backdate_from: datetime | None,
    validated_retirement_batches: dict[int, frozenset[int]] | None = None,
) -> None:
    if validated_retirement_batches is None:
        validated_retirement_batches = {}
    for row in rows:
        posting_at = getattr(row, "posting_at", None)
        if posting_at is None:
            raise ForwardPhysicalRefreshUnavailable(
                "physical delta row is inactive or has no posting boundary"
            )
        if _comparable(posting_at) <= _comparable(parent_cutoff):
            if backdate_from is None:
                raise ForwardPhysicalRefreshUnavailable(
                    "incremental physical refresh supports forward facts only; backdate requires maintenance"
                )
            if _comparable(posting_at) < _comparable(backdate_from):
                raise ForwardPhysicalRefreshUnavailable(
                    f"physical delta row {int(row.id)} precedes the declared bounded "
                    "backdate boundary"
                )
        kind = _text(getattr(row, "movement_kind", ""))
        if kind == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE:
            if not (
                _text(row.recorder_type) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
                and _text(row.ingest_source) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
            ):
                raise ForwardPhysicalRefreshUnavailable(
                    "cutoff balance adjustment does not match the canonical source"
                )
            if _comparable(posting_at) != _comparable(target_cutoff):
                _assert_retired_cutoff_snap_remainder(
                    db, row,
                    parent_batch_id=parent_batch_id,
                    target_batch_id=target_batch_id,
                    parent_cutoff=parent_cutoff,
                    validated_batches=validated_retirement_batches,
                )
            continue
        if kind not in _SUPPORTED_MOVEMENT_KINDS:
            raise ForwardPhysicalRefreshUnavailable(
                f"incremental physical refresh movement kind is unsupported: {kind or '<empty>'}"
            )


def _assert_supported_basis(rows: Sequence[Any]) -> None:
    """A removed accepted fact must still be a kind this refresh can scope."""
    for row in rows:
        kind = _text(getattr(row, "movement_kind", ""))
        if kind == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE:
            continue
        if kind not in _SUPPORTED_MOVEMENT_KINDS:
            raise ForwardPhysicalRefreshUnavailable(
                "superseded fact movement kind is unsupported: "
                f"{kind or '<empty>'} (sle_id={int(row.id)})"
            )


def _assert_superseded_scopes_are_resolvable(
    db: Session,
    *,
    basis_rows: Sequence[Any],
    scopes: Sequence[tuple[int, str, str, str, str]],
) -> None:
    """Fail closed when a correction removes an allocation we cannot scope.

    A superseded fact that still carries a current replenishment assignment
    must fall inside a derived distribution scope, otherwise the bounded
    replay would leave an orphaned assignment behind while reporting success.
    """
    ids = [int(row.id) for row in basis_rows]
    if not ids:
        return
    known = set(scopes)
    rows = (
        db.query(
            models.ReservationConsumptionAllocation.sle_id,
            models.ReservationEntry.item_id,
            models.ReservationEntry.characteristic_ref,
            models.ReservationEntry.organization_ref,
            models.ReservationEntry.planning_stock_pool,
            models.ReservationEntry.realization_mode,
        )
        .join(
            models.ReservationEntry,
            models.ReservationEntry.id
            == models.ReservationConsumptionAllocation.reservation_id,
        )
        .filter(
            models.ReservationConsumptionAllocation.is_current.is_(True),
            models.ReservationConsumptionAllocation.sle_id.in_(sorted(ids)),
        )
        .all()
    )
    for sle_id, item_id, characteristic, organization, pool, mode in rows:
        realization = _text(mode)
        scope = (
            int(item_id), _text(characteristic), _text(organization), _text(pool),
            "make" if realization == "rework" else realization,
        )
        if scope not in known:
            raise ForwardPhysicalRefreshUnavailable(
                "supersession of allocated fact "
                f"{int(sle_id)} has no resolvable distribution scope "
                f"({':'.join(str(part) for part in scope)}); "
                "explicit maintenance replay is required"
            )


def _affected_keys(rows: Sequence[Any]) -> tuple[tuple[int, str, str, str], ...]:
    return tuple(sorted({
        (
            int(row.item_id),
            _text(row.characteristic_ref),
            _text(row.organization_ref),
            _text(row.warehouse_ref1c),
        )
        for row in rows
    }))


def _current_owner_rows(
    db: Session,
    rows: Sequence[Any],
    *,
    planning_pool_by_warehouse: Mapping[str, str],
) -> tuple[models.ReservationEntry, ...]:
    """Load only current owners relevant to this physical delta."""
    relevant_item_ids = {
        int(row.item_id)
        for row in rows
        if _text(row.movement_kind) in NETTED_MOVEMENT_KINDS
        or (
            is_supplier_document_type(row.recorder_type)
            and _text(row.movement_kind) in {"receipt", "supplier_receipt", "expense"}
            and _text(row.warehouse_ref1c)
            and _text(planning_pool_by_warehouse.get(_text(row.warehouse_ref1c)))
        )
    }
    if not relevant_item_ids:
        return ()
    return tuple(db.query(models.ReservationEntry).filter(
        models.ReservationEntry.item_id.in_(sorted(relevant_item_ids)),
        models.ReservationEntry.realization_mode.in_(("make", "buy", "rework")),
        models.ReservationEntry.lifecycle_status == "active",
        models.ReservationEntry.owner_kind == "current",
        models.ReservationEntry.is_current.is_(True),
    ).all())


def _current_scopes(
    rows: Sequence[Any],
    *,
    planning_pool_by_warehouse: Mapping[str, str],
    current_owners: Sequence[models.ReservationEntry],
) -> tuple[tuple[int, str, str, str, str], ...]:
    scopes: set[tuple[int, str, str, str, str]] = set()
    # Both netted kinds open a MAKE scope.  The creditable quantity of an
    # ``assembly_in`` line is its document's net output, so an ``assembly_out``
    # leg arriving on its own - a re-posted or backdated document line - changes
    # how much of that document was produced and must replay the scope; scoping
    # on receipts alone left the stale credit in place.
    assembly_rows = tuple(
        row for row in rows if _text(row.movement_kind) in NETTED_MOVEMENT_KINDS
    )
    if assembly_rows:
        for row in assembly_rows:
            scopes.update(_make_scopes_for_assembly_row(row, current_owners))

    # Supplier receipts enter BUY only when the physical warehouse is inside
    # the configured planning contour.  Unmapped warehouses are legitimate
    # stock-only receipts (for example surplus outside the planning contour).
    for row in rows:
        scope = _buy_scope_for_receipt(
            row,
            planning_pool_by_warehouse=planning_pool_by_warehouse,
            current_owners=current_owners,
        )
        if scope is not None:
            scopes.add(scope)
    return tuple(sorted(scopes))


def _canonical_scope(value: Any, mode: str) -> tuple[int, str, str, str, str]:
    """The distribution scope of a fact or an owner, through the one pool key.

    ``mrp_freeze.distribution_scope_for`` is that key; every frozen
    reservation column was written through it, so a physical row has to be
    keyed the same way before the two can be compared.  Comparing raw columns
    was a second rule and it never matched live data.
    """
    from app.services.mrp_freeze import distribution_scope_for

    return distribution_scope_for(
        int(value.item_id),
        _text(getattr(value, "characteristic_ref", "")),
        _text(getattr(value, "organization_ref", "")),
        mode=mode,
    )


def _owner_scopes_for(
    row: Any,
    current_owners: Sequence[models.ReservationEntry],
    modes: set[str],
    *,
    scope_mode: str,
) -> tuple[tuple[int, str, str, str, str], ...]:
    """Scopes of the current owners of this row's item, in the given modes.

    ``modes`` selects which owners this kind of fact can realize; the scope
    itself is emitted in ``scope_mode``.  Canon §18 says an accepted
    ``assembly_in`` closes a ``rework`` reserve as well as a ``make`` one, and
    it is the same physical fact either way - so rework owners join the MAKE
    scope and the allocator settles them addressed-then-FIFO with the make
    ones, instead of a second scope replaying the same fact a second time.
    """
    return tuple({
        _canonical_scope(owner, scope_mode)
        for owner in current_owners
        if int(owner.item_id) == int(row.item_id)
        and _text(owner.realization_mode) in modes
    })


def _single_scope_or_fail(
    row: Any,
    scopes: tuple[tuple[int, str, str, str, str], ...],
) -> tuple[int, str, str, str, str] | None:
    """One scope, or fail closed with the one ambiguity verdict."""
    if not scopes:
        return None
    if len(scopes) > 1:
        raise ForwardPhysicalRefreshUnavailable(
            f"facts for item {int(row.item_id)} have ambiguous distribution pools"
        )
    return scopes[0]


def _make_scopes_for_assembly_row(
    row: Any,
    current_owners: Sequence[models.ReservationEntry],
) -> tuple[tuple[int, str, str, str, str], ...]:
    """The MAKE/rework scopes one ``assembly_in`` fact realizes, if any.

    An assembly fact without a current owner in those modes is a valid
    stock/output-only fact: no pool is invented from the physical warehouse
    and the R4 writer is not invoked for it.

    Both sides are keyed through the canonical collapse, so a fact with a real
    characteristic and the 1C organization still reaches the owner that was
    frozen with the collapsed key.  ``rework`` owners are realized in this
    same MAKE scope (canon §18), so one physical output is replayed once and
    settled across make and rework reserves by the canonical allocator.

    At most one scope, and a second one is the single ambiguity verdict this
    module gives.
    """
    scope = _single_scope_or_fail(
        row,
        _owner_scopes_for(
            row, current_owners, {"make", "rework"}, scope_mode="make",
        ),
    )
    return () if scope is None else (scope,)


def all_current_make_scopes(
    db: Session,
) -> tuple[tuple[int, str, str, str, str], ...]:
    """Every MAKE distribution scope the live current owners span.

    The bounded publisher derives its MAKE scopes from the delta's facts
    (:func:`_make_scopes_for_assembly_row`); this is the same question asked of
    the owners instead of the facts, for the one-off bootstrap of a stand whose
    first bounded refresh never touched the historical assembly outputs.  Both
    key the owner through the one canonical pool key, so the two agree by
    construction; enumerating owners here is deliberately not a second scope
    rule.

    Canon §18/§44: a ``rework`` owner is realized inside the MAKE scope of its
    item, so it contributes that same scope and never a second one.
    """
    owners = db.query(
        models.ReservationEntry.item_id,
        models.ReservationEntry.characteristic_ref,
        models.ReservationEntry.organization_ref,
    ).filter(
        models.ReservationEntry.is_current.is_(True),
        models.ReservationEntry.owner_kind == "current",
        models.ReservationEntry.lifecycle_status == "active",
        models.ReservationEntry.current_identity != "",
        models.ReservationEntry.realization_mode.in_(("make", "rework")),
    ).distinct().all()
    return tuple(sorted({
        _canonical_scope(
            SimpleNamespace(
                item_id=int(item_id),
                characteristic_ref=characteristic_ref,
                organization_ref=organization_ref,
            ),
            "make",
        )
        for item_id, characteristic_ref, organization_ref in owners
    }))


def _buy_scope_for_receipt(
    row: Any,
    *,
    planning_pool_by_warehouse: Mapping[str, str],
    current_owners: Sequence[models.ReservationEntry],
) -> tuple[int, str, str, str, str] | None:
    """The BUY distribution scope one supplier receipt belongs to, if any.

    Two rules, and only one of them looks at the physical row.  The warehouse
    decides *whether* the receipt is planning-relevant at all: outside the
    configured contour it is a legitimate stock-only receipt.  The scope
    itself is the canonical pool key of the item's current BUY owner - the
    same key the reservation was frozen with, and the same one the
    generation-wide writer resolves
    (``current_replenishment.apply_current_replenishment_for_accepted_generation``,
    which attaches receipts to reservations by item and states the reason: a
    physical receipt carries no pool identity).
    """
    if not _is_supplier_document_movement(row):
        return None
    warehouse = _text(row.warehouse_ref1c)
    # Only membership is used, never the mapped value: today every contour
    # warehouse maps to the one canonical pool (``pool_key_for``), so the
    # value would be redundant and comparing it would be a second rule.  It
    # becomes meaningful again when multi-pool support widens that function.
    if not warehouse or not _text(planning_pool_by_warehouse.get(warehouse)):
        return None
    return _single_scope_or_fail(
        row, _owner_scopes_for(row, current_owners, {"buy"}, scope_mode="buy"),
    )


def _typed_supplier_sle_ids(
    db: Session,
    target_generation_id: int,
    rows: Sequence[Any],
) -> set[int]:
    """Which of these delta rows the target already owns typed evidence for."""
    ids = sorted({int(row.id) for row in rows})
    if not ids:
        return set()
    return {
        int(value)
        for (value,) in db.query(
            models.StockLedgerSupplierReceiptProvenance.stock_ledger_entry_id
        ).filter(
            models.StockLedgerSupplierReceiptProvenance.ledger_generation_id
            == int(target_generation_id),
            models.StockLedgerSupplierReceiptProvenance.stock_ledger_entry_id.in_(ids),
        )
    }


def _untyped_buy_owned_receipt_ids(
    rows: Sequence[Any],
    *,
    current_owners: Sequence[models.ReservationEntry],
    planning_pool_by_warehouse: Mapping[str, str],
    typed_sle_ids: set[int],
) -> tuple[int, ...]:
    """Delta receipts owed to a current BUY order that nothing has typed.

    Bounded to this refresh's own delta, like the MAKE gate beside it.  CANON
    "Объём вычислений штатного физического refresh" makes the delta the unit
    of work, and scanning the whole visible prefix also judged history the
    refresh is not responsible for: a receipt that predates its item's BUY
    owner was covered at freeze time (``covered_from_stock_at_freeze``), not
    by replenishment, and would have blocked every future refresh for ever.
    The historical count stays visible - the migration postflight reports it
    as ``pre_deploy_backlog`` - but it is information, not a verdict.

    Uses the same resolver as the delta itself, so the gate cannot disagree
    with the publisher about which receipts belong to a BUY scope.
    """
    return tuple(
        int(row.id) for row in rows
        if int(row.id) not in typed_sle_ids
        and _buy_scope_for_receipt(
            row,
            planning_pool_by_warehouse=planning_pool_by_warehouse,
            current_owners=current_owners,
        ) is not None
    )


def _mapped_supplier_rows(
    rows: Sequence[Any],
    *,
    planning_pool_by_warehouse: Mapping[str, str],
    current_owners: Sequence[models.ReservationEntry],
) -> tuple[Any, ...]:
    """Return only supplier receipts that resolve to a current BUY scope."""
    return tuple(
        row for row in rows
        if _buy_scope_for_receipt(
            row,
            planning_pool_by_warehouse=planning_pool_by_warehouse,
            current_owners=current_owners,
        ) is not None
    )


def _buy_connected_supersession_edge_ids(
    *,
    rows: Sequence[Any],
    supersessions: Sequence[Any],
    buy_scopes: Sequence[tuple[int, str, str, str, str]],
    planning_pool_by_warehouse: Mapping[str, str],
    current_owners: Sequence[models.ReservationEntry],
) -> tuple[int, ...]:
    """Pass the complete persisted chains touching an in-contour BUY document.

    StockBin receives every physical edge.  R4 only owns supplier documents in
    BUY scopes, but a relevant terminal can have an intermediate revision that
    moved outside the contour; retain its connected predecessor edges too.
    """
    by_id = {int(row.id): row for row in rows}
    scope_set = set(buy_scopes)
    seeds: set[int] = set()
    for row in rows:
        scope = _buy_scope_for_receipt(
            row, planning_pool_by_warehouse=planning_pool_by_warehouse,
            current_owners=current_owners,
        )
        if scope in scope_set:
            seeds.add(int(row.id))
    selected_ids: set[int] = set()
    connected = set(seeds)
    remaining = tuple(supersessions)
    while remaining:
        newly_connected = [
            edge for edge in remaining
            if int(edge.old_sle_id) in connected
            or (edge.new_sle_id is not None and int(edge.new_sle_id) in connected)
        ]
        if not newly_connected:
            break
        for edge in newly_connected:
            old_id = int(edge.old_sle_id)
            new_id = int(edge.new_sle_id) if edge.new_sle_id is not None else None
            if old_id not in by_id or (new_id is not None and new_id not in by_id):
                raise ForwardPhysicalRefreshUnavailable(
                    f"BUY supersession chain references an undeclared SLE "
                    f"(edge_id={int(edge.id)}, old_sle_id={old_id}, new_sle_id={new_id})"
                )
            selected_ids.add(int(edge.id))
            connected.add(old_id)
            if new_id is not None:
                connected.add(new_id)
        remaining = tuple(edge for edge in remaining if int(edge.id) not in selected_ids)
    return tuple(int(edge.id) for edge in supersessions if int(edge.id) in selected_ids)


def _standalone_supplier_rows(
    rows: Sequence[Any],
    *,
    planning_pool_by_warehouse: Mapping[str, str],
    current_owners: Sequence[models.ReservationEntry],
) -> tuple[Any, ...]:
    """In-contour supplier deltas with no current BUY owner to allocate to."""
    return tuple(
        row for row in rows
        if is_supplier_document_type(row.recorder_type)
        and _text(row.movement_kind) in {"receipt", "supplier_receipt", "expense"}
        and _text(planning_pool_by_warehouse.get(_text(row.warehouse_ref1c)))
        and (
            _buy_scope_for_receipt(
                row,
                planning_pool_by_warehouse=planning_pool_by_warehouse,
                current_owners=current_owners,
            ) is None
            if _is_supplier_document_movement(row)
            else not _owner_scopes_for(
                row, current_owners, {"buy"}, scope_mode="buy",
            )
        )
    )


def _capture_bounded_future_supply(
    db: Session,
    *,
    parent: models.LedgerGeneration,
    target: models.LedgerGeneration,
    supplier_evidence: Sequence[Any],
) -> int:
    """Stage the complete future-supply contour of the publishing generation.

    A physical generation is the canonical point at which mutable supplier
    documents become immutable evidence (decision §25).  WIP is carried from
    the accepted parent, supplier lines are the freshly qualified mirror, and
    both kinds are replaced in the one mandatory capture batch - replacing per
    kind would let the second call erase the first.
    """

    batch_key = f"future-supply-capture:g{int(target.id)}"
    batch = db.query(models.LedgerBuildBatch).filter(
        models.LedgerBuildBatch.ledger_generation_id == int(target.id),
        models.LedgerBuildBatch.stage == FUTURE_SUPPLY_CAPTURE_STAGE,
        models.LedgerBuildBatch.batch_key == batch_key,
    ).one_or_none()
    if batch is None:
        batch = models.LedgerBuildBatch(
            ledger_generation_id=int(target.id),
            stage=FUTURE_SUPPLY_CAPTURE_STAGE,
            batch_key=batch_key,
            status="building",
            algorithm_version=FUTURE_SUPPLY_CAPTURE_ALGORITHM_VERSION,
            metrics={},
        )
        db.add(batch)
        db.flush()
    if str(batch.algorithm_version) != FUTURE_SUPPLY_CAPTURE_ALGORITHM_VERSION:
        raise ForwardPhysicalRefreshUnavailable(
            "physical future supply requires the canonical capture algorithm"
        )
    wip = carry_forward_future_supply_evidence(
        db,
        parent_generation_id=int(parent.id),
        target_generation_id=int(target.id),
        supply_kinds=("wip_order",),
    )
    metrics = replace_future_supply_capture(
        db,
        int(target.id),
        int(batch.id),
        (*wip, *tuple(supplier_evidence)),
    )
    batch.status = "completed"
    batch.completed_at = datetime.now(timezone.utc)
    db.flush()
    return int(metrics.get("rows", 0) or 0)


def _fixed_run_ids(db: Session) -> tuple[int, ...]:
    return tuple(int(value) for (value,) in db.query(models.PlanningRun.run_id).filter(
        models.PlanningRun.status == "FIXED_SNAPSHOT",
    ).order_by(models.PlanningRun.run_id.asc()).all())


def build_period_plan_execution_current_payloads(
    db: Session,
    *,
    generation_id: int,
    run_ids: Sequence[int],
) -> Mapping[str, Any]:
    """Build the canonical period-execution current payloads for one generation.

    ``period_plan_service`` imports the ledger publishers, so this module-level
    seam keeps the canonical builder reachable (and patchable in tests) without
    creating an import cycle.
    """
    from app.services.period_plan_service import (
        build_period_plan_execution_current_payloads_for_generation,
    )

    return build_period_plan_execution_current_payloads_for_generation(
        db,
        int(generation_id),
        run_ids=tuple(int(value) for value in run_ids),
    )


def _build_obligation_view_payloads(
    db: Session,
    *,
    generation_id: int,
    run_ids: Sequence[int],
    allow_stale_parent: bool = False,
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    """Build the MRP and period current payloads with the canonical builders.

    The bounded refresh advances the accepted pointer, and the current readers
    of ``mrp_result``/``period_plan_execution`` require their manifest to match
    that pointer exactly.  Republishing them from the same canonical builders
    used by the full accept path is therefore part of every publication, not an
    optional extra.

    Those builders run inside the publication context (§40), so the age gate
    does not apply to them: the physical refresh is the only mechanism that
    makes the pointer fresh, and refusing to build on an old pointer is a
    self-deadlock.  Coherence with the exact pointer, its capabilities and any
    operator invalidation are still enforced; only the clock is ignored, and
    only inside a publication.
    """
    with sealed_lineage_read_batch(db):
        mrp_payloads = {
            str(run_id): build_mrp_result_current_payload(
                db, int(run_id), allow_stale_parent=allow_stale_parent,
            )
            for run_id in sorted({int(value) for value in run_ids})
        }
        period_payloads = build_period_plan_execution_current_payloads(
            db, generation_id=int(generation_id), run_ids=run_ids,
        )
    return mrp_payloads, period_payloads


def _member(value: Any, name: str, default: Any = ()) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def production_affected_item_ids(
    db: Session,
    *,
    rows: Sequence[Any],
    stock_result: Any,
    custody_source_sle_ids: Sequence[int],
    custody_event_id_range: tuple[int, int] | None = None,
) -> tuple[int, ...]:
    """Every item whose material basis this bounded refresh may have changed.

    A persisted material snapshot (production order or MAKE proposal) is
    reused only when none of these names its item or one of its components:

    * the items of the physical delta (supplier receipts among them - a
      receipt is how a supplier line's open future supply moves in this path);
    * the items whose compact ``StockBin`` this refresh restamped;
    * the components of the custody events this refresh folded.
      The exact old/new custody watermark range includes source-SLE-free
      terminal releases produced for unrelated closed current holds.

    Future supply rows themselves (``LedgerFutureSupplyCurrent``) and
    competing demand change only in an obligation refresh or a full accept,
    which rebuild every snapshot; the bounded path only hands their
    provenance over, so they need no signal here.
    """
    items = {int(row.item_id) for row in rows}
    changed_keys = getattr(stock_result, "changed_keys", ())
    if isinstance(changed_keys, (list, tuple)):
        items.update(int(key.item_id) for key in changed_keys)
    source_ids = sorted({int(value) for value in custody_source_sle_ids})
    if source_ids:
        items.update(
            int(item_id)
            for (item_id,) in db.query(
                models.ProductionMaterialCustodyEvent.component_item_id
            ).filter(
                models.ProductionMaterialCustodyEvent.source_sle_id.in_(source_ids)
            ).distinct()
        )
    if custody_event_id_range is not None:
        lower, upper = (int(value) for value in custody_event_id_range)
        if upper < lower:
            raise ForwardPhysicalRefreshUnavailable(
                "custody event watermark moved backwards during publication"
            )
        if upper > lower:
            items.update(
                int(item_id)
                for (item_id,) in db.query(
                    models.ProductionMaterialCustodyEvent.component_item_id
                ).filter(
                    models.ProductionMaterialCustodyEvent.id > lower,
                    models.ProductionMaterialCustodyEvent.id <= upper,
                ).distinct()
            )
    return tuple(sorted(items))


def _publish_assembly_current(
    db: Session,
    *,
    target_id: int,
    assembly_payload: Any,
    revision: str,
) -> tuple[int, int]:
    queue_rows = tuple(_member(assembly_payload, "queue_rows") or ())
    total_queue_qty = sum(
        (
            Decimal(str(_member(row, "payload", {}).get("assembly_remaining_qty") or "0"))
            for row in queue_rows
        ),
        Decimal("0"),
    )
    queue_result = publish_current_execution_scope(
        db,
        source_revision=revision,
        source_generation_id=target_id,
        scope_key="assembly:all-live-plans",
        rows=queue_rows,
        entity_kinds=("assembly_queue",),
        # The scope has one summary contract, owned by
        # ``assembly_queue_scope_summary``.  Writing a partial one here
        # overwrote ``total_queue_qty`` on every bounded refresh and the
        # reader - which requires it - 503'd until the next full accept.
        summary=assembly_queue_scope_summary(queue_rows),
    )
    readiness_rows = resolve_compact_queue_owner_ids(
        db, tuple(_member(assembly_payload, "readiness_rows") or ())
    )
    readiness_result = publish_current_execution_scope(
        db,
        source_revision=revision,
        source_generation_id=target_id,
        scope_key="assembly:all-live-plans",
        rows=readiness_rows,
        entity_kinds=("assembly_readiness",),
        summary=dict(_member(assembly_payload, "readiness_metrics", {}) or {}),
    )
    return int(queue_result.changed_rows), int(readiness_result.changed_rows)


def publish_forward_physical_refresh_current(
    db: Session,
    *,
    target_generation_id: int,
    parent_generation_id: int,
    delta_manifest: Mapping[str, Any],
    odata_client: object | None,
    source_revision: int | str,
    planning_pool_by_warehouse: Mapping[str, str],
    custody_source_sle_ids: Sequence[int] = (),
    standalone_supplier_repair_sle_ids: Sequence[int] = (),
    phase_hook: Callable[[str], None] | None = None,
) -> PhysicalRefreshCurrentPublishResult:
    """Publish a bounded delta and expose live phase progress while running."""
    tracker = _PhaseTracker(int(target_generation_id))
    tracker.start()
    try:
        # §40: this publication is what makes the pointer fresh, so nothing
        # inside it may be gated on the pointer's age.
        with publication_context():
            result = _publish_forward_physical_refresh_current(
                db,
                target_generation_id=target_generation_id,
                parent_generation_id=parent_generation_id,
                delta_manifest=delta_manifest,
                odata_client=odata_client,
                source_revision=source_revision,
                planning_pool_by_warehouse=planning_pool_by_warehouse,
                custody_source_sle_ids=custody_source_sle_ids,
                standalone_supplier_repair_sle_ids=standalone_supplier_repair_sle_ids,
                phase_hook=phase_hook,
                _phase_tracker=tracker,
            )
        _clear_phase_failure(int(target_generation_id))
        return replace(result, phase_timings=tracker.timings())
    except Exception as exc:
        failure = tracker.failure(exc)
        # Keep the original exception type/message for recovery policy while
        # making phase/timing diagnostics available to the orchestrator.
        try:
            setattr(exc, "physical_refresh_phase_status", failure)
        except Exception:
            pass
        raise
    finally:
        tracker.clear()


def _publish_forward_physical_refresh_current(
    db: Session,
    *,
    target_generation_id: int,
    parent_generation_id: int,
    delta_manifest: Mapping[str, Any],
    odata_client: object | None,
    source_revision: int | str,
    planning_pool_by_warehouse: Mapping[str, str],
    custody_source_sle_ids: Sequence[int] = (),
    standalone_supplier_repair_sle_ids: Sequence[int] = (),
    phase_hook: Callable[[str], None] | None = None,
    _phase_tracker: _PhaseTracker | None = None,
) -> PhysicalRefreshCurrentPublishResult:
    """Publish one proven forward delta atomically into current owners.

    This function intentionally has no ``commit`` call.  Any error, including
    a late payload or pointer validation failure, is left to the caller's
    rollback boundary and therefore restores every current owner it touched.
    """
    target = db.get(models.LedgerGeneration, int(target_generation_id))
    parent = db.get(models.LedgerGeneration, int(parent_generation_id))
    pointer = db.get(models.PlanningTruthState, 1)
    if target is None or _text(target.status) != "building":
        raise ForwardPhysicalRefreshUnavailable("target generation must be BUILDING")
    if parent is None or _text(parent.status) != "accepted":
        raise ForwardPhysicalRefreshUnavailable("parent generation must be accepted")
    if pointer is None or int(pointer.current_generation_id or -1) != int(parent.id):
        raise ForwardPhysicalRefreshUnavailable("parent generation is not current truth")
    if (
        target.cutoff is None
        or parent.cutoff is None
        or _comparable(target.cutoff) < _comparable(parent.cutoff)
    ):
        raise ForwardPhysicalRefreshUnavailable("physical refresh generation boundary is invalid")
    raw_candidate_specs = list(
        (target.source_watermarks or {}).get(DEFERRED_CUSTODY_SPECS_KEY) or ()
    )
    try:
        candidate_custody_specs = tuple(
            candidate_custody_spec_from_payload(value)
            for value in raw_candidate_specs
        )
    except ValueError as exc:
        raise ForwardPhysicalRefreshUnavailable(str(exc)) from exc
    candidate_spec_sle_ids = tuple(
        int(spec.source_sle_id)
        for spec in candidate_custody_specs if spec.source_sle_id is not None
    )

    def start_phase(name: str) -> None:
        if _phase_tracker is not None:
            _phase_tracker.begin(name)

    def phase(name: str) -> None:
        if _phase_tracker is not None:
            _phase_tracker.complete(name)
        if phase_hook is not None:
            phase_hook(name)

    rows = _rows(delta_manifest)
    supersessions = tuple(delta_manifest.get("supersessions") or ())
    custody_source_ids = tuple(
        int(value)
        for value in (
            tuple(custody_source_sle_ids)
            + tuple(delta_manifest.get("custody_source_sle_ids") or ())
        )
    )
    # Supplier orders are mutable 1C documents whose supply-relevant fields are
    # accepted only by a new physical generation (§25), so a tick which found
    # no movement at all still has a reason to publish when the 1C order
    # contour moved.  The orchestrator already answered that question to decide
    # against discarding the candidate; the evidence itself is qualified below,
    # after this refresh has written its own receipt provenance.
    supplier_changed = bool(delta_manifest.get("supplier_future_supply_changed"))
    if (
        not rows and not supersessions and not custody_source_ids
        and not supplier_changed and not standalone_supplier_repair_sle_ids
    ):
        raise ForwardPhysicalRefreshUnavailable(
            "empty physical delta is a no-op; discard the candidate without publication"
        )
    backdate_from = _backdate_boundary(delta_manifest)
    if supersessions and backdate_from is None:
        raise ForwardPhysicalRefreshUnavailable(
            "incremental physical refresh supports forward facts only; supersession requires maintenance"
        )
    physical_rows, rows = (
        _partition_persisted_rows(
            db, rows, parent=parent, target=target,
            supersessions=supersessions, backdate_from=backdate_from,
        )
        if rows else ((), ())
    )
    basis_rows = _persisted_basis_rows(
        db,
        _rows(delta_manifest, "basis_rows"),
        parent=parent,
        target=target,
        supersessions=supersessions,
    )
    validated_retirement_batches: dict[int, frozenset[int]] = {}
    if rows:
        _assert_supported_delta(
            rows,
            db=db,
            parent_batch_id=int(parent.physical_import_batch_id),
            target_batch_id=int(target.physical_import_batch_id),
            parent_cutoff=parent.cutoff,
            target_cutoff=target.cutoff,
            backdate_from=backdate_from,
            validated_retirement_batches=validated_retirement_batches,
        )
    visible_ids = {int(row.id) for row in rows}
    for row in physical_rows:
        if int(row.id) in visible_ids:
            continue
        kind = _text(row.movement_kind)
        if kind == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE:
            if not (
                _text(row.recorder_type) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
                and _text(row.ingest_source) == CUTOFF_BALANCE_ADJUSTMENT_RECORDER_TYPE
            ):
                raise ForwardPhysicalRefreshUnavailable(
                    f"transient cutoff adjustment has a foreign source (sle_id={int(row.id)})"
                )
            if _comparable(row.posting_at) != _comparable(target.cutoff):
                _assert_retired_cutoff_snap_remainder(
                    db, row,
                    parent_batch_id=int(parent.physical_import_batch_id),
                    target_batch_id=int(target.physical_import_batch_id),
                    parent_cutoff=parent.cutoff,
                    validated_batches=validated_retirement_batches,
                    require_active=False,
                )
        elif kind not in _SUPPORTED_MOVEMENT_KINDS:
            raise ForwardPhysicalRefreshUnavailable(
                f"transient physical delta row has unsupported kind "
                f"(sle_id={int(row.id)}, movement_kind={kind or '<empty>'})"
            )
    _assert_supported_basis(basis_rows)
    standalone_repair_rows = qualify_standalone_supplier_repair_rows(
        db,
        parent_generation_id=int(parent.id),
        target_generation_id=int(target.id),
        sle_ids=standalone_supplier_repair_sle_ids,
        planning_pool_by_warehouse=planning_pool_by_warehouse,
    )
    # The bounded replay scope must cover both the facts this refresh adds and
    # the accepted facts it removes; folding only the former would leave the
    # removed fact's key and assignments behind.
    scoped_rows = tuple(physical_rows) + tuple(basis_rows)
    if custody_source_ids:
        _assert_bounded_custody_source_visibility(
            db, source_ids=set(custody_source_ids), parent=parent, target=target,
            supersessions=supersessions,
        )
    if _phase_tracker is not None:
        _phase_tracker.complete("validation")
        _phase_tracker.begin("custody")
    parent_custody_manifest = db.get(
        models.ProductionMaterialCustodyProjectionManifest, int(parent.id)
    )
    if parent_custody_manifest is None or str(parent_custody_manifest.status) != "complete":
        raise ForwardPhysicalRefreshUnavailable("accepted custody manifest is unavailable")
    custody_watermark_before = int(
        parent_custody_manifest.source_event_high_watermark_id or 0
    )
    physical_custody_ids = tuple(dict.fromkeys(
        tuple(int(row.id) for row in rows)
        + tuple(int(row.id) for row in basis_rows)
        + custody_source_ids
        + candidate_spec_sle_ids
    ))
    persisted_candidate_events = (
        db.query(models.ProductionMaterialCustodyEvent)
        .filter(models.ProductionMaterialCustodyEvent.id > custody_watermark_before)
        .filter(models.ProductionMaterialCustodyEvent.source_sle_id.in_(physical_custody_ids))
        .order_by(models.ProductionMaterialCustodyEvent.id.asc())
        .all()
        if physical_custody_ids else []
    )
    prefix_physical_events = (
        db.query(models.ProductionMaterialCustodyEvent)
        .filter(models.ProductionMaterialCustodyEvent.id <= custody_watermark_before)
        .filter(models.ProductionMaterialCustodyEvent.source_sle_id.in_(physical_custody_ids))
        .order_by(models.ProductionMaterialCustodyEvent.id.asc())
        .all()
        if physical_custody_ids else []
    )
    prefix_source_ids = {
        int(event.source_sle_id) for event in prefix_physical_events
        if event.source_sle_id is not None
    }
    target_visible_prefix_ids = {
        int(row.id) for row in visible_sle_query(
            db, physical_import_batch_id=int(target.physical_import_batch_id),
            cutoff=target.cutoff,
        ).filter(models.StockLedgerEntry.id.in_(prefix_source_ids)).all()
    } if prefix_source_ids else set()
    parent_visible_prefix_ids = {
        int(row.id) for row in visible_sle_query(
            db, physical_import_batch_id=int(parent.physical_import_batch_id),
            cutoff=parent.cutoff,
        ).filter(models.StockLedgerEntry.id.in_(prefix_source_ids)).all()
    } if prefix_source_ids else set()
    newly_visible_prefix_ids = target_visible_prefix_ids - parent_visible_prefix_ids
    newly_visible_persisted_event_ids = {
        int(event.id) for event in prefix_physical_events
        if int(event.source_sle_id or 0) in newly_visible_prefix_ids
    }
    persisted_candidate_events.extend(
        event for event in prefix_physical_events
        if int(event.id) in newly_visible_persisted_event_ids
    )
    baseline_custody_rows = {
        (
            int(row.product_id), int(row.component_item_id),
            str(row.location_kind), str(row.warehouse_ref1c or ""),
        ): float(row.reserved_qty)
        for row in db.query(models.ProductionMaterialCustodyProjection).filter(
            models.ProductionMaterialCustodyProjection.is_current.is_(True)
        ).all()
    }
    candidate_custody_rows = fold_candidate_custody_event_specs(
        db,
        generation=target,
        baseline_generation_id=int(parent.id),
        baseline_high_watermark_id=custody_watermark_before,
        baseline_cutoff=parent.cutoff,
        baseline_rows=baseline_custody_rows,
        candidate_events=tuple(persisted_candidate_events) + candidate_custody_specs,
    )
    terminal_specs = tuple(
        replace(
            spec,
            virtual_ordinal=len(candidate_custody_specs) + ordinal,
        )
        for ordinal, spec in enumerate(
            build_terminal_custody_event_specs(
                db, generation=target, cells=candidate_custody_rows,
            ),
            start=1,
        )
    )
    if terminal_specs:
        candidate_custody_rows = fold_candidate_custody_event_specs(
            db,
            generation=target,
            baseline_generation_id=int(parent.id),
            baseline_high_watermark_id=custody_watermark_before,
            baseline_cutoff=parent.cutoff,
            baseline_rows=baseline_custody_rows,
            candidate_events=(
                tuple(persisted_candidate_events)
                + candidate_custody_specs
                + terminal_specs
            ),
        )
    candidate_custody_state = material_custody_state_from_values(
        candidate_custody_rows
    )
    custody_event_rows = (
        len(persisted_candidate_events)
        + len(candidate_custody_specs)
        + len(terminal_specs)
    )
    custody_watermark_after = custody_watermark_before
    if _phase_tracker is not None:
        _phase_tracker.complete("custody")
        _phase_tracker.begin("scope")
    keys = _affected_keys(scoped_rows)
    current_owners = _current_owner_rows(
        db, scoped_rows, planning_pool_by_warehouse=planning_pool_by_warehouse,
    )
    scopes = _current_scopes(
        scoped_rows,
        planning_pool_by_warehouse=planning_pool_by_warehouse,
        current_owners=current_owners,
    )
    _assert_superseded_scopes_are_resolvable(
        db, basis_rows=basis_rows, scopes=scopes,
    )
    revision = int(source_revision)
    target_batch = int(target.physical_import_batch_id or 0)
    if target_batch <= 0:
        raise ForwardPhysicalRefreshUnavailable("target import boundary is missing")
    if _phase_tracker is not None:
        _phase_tracker.complete("scope")

    start_phase("stock")
    stock_result = apply_bounded_current_stock_bins(
        db,
        target_generation_id=int(target.id),
        parent_generation_id=int(parent.id),
        affected_physical_keys=keys,
        delta_manifest=BoundedPhysicalDeltaManifest(
            new_sle_ids=tuple(int(row.id) for row in physical_rows),
            supersession_edge_ids=tuple(int(edge.id) for edge in supersessions),
            backdate_from=backdate_from,
        ),
    )
    phase("stock")

    make_scopes = tuple(scope for scope in scopes if scope[4] == "make")
    buy_scopes = tuple(scope for scope in scopes if scope[4] == "buy")
    prepared_current_reservations = prepare_current_reservations(
        db, generation_id=int(target.id), retire_run_ids=(),
    )
    prepared_make = None
    start_phase("make")
    if make_scopes:
        prepared_make = prepare_current_replenishment_for_bounded_make_scopes(
            db,
            target_generation_id=int(target.id),
            parent_generation_id=int(parent.id),
            target_cutoff=target.cutoff,
            affected_scopes=make_scopes,
            # R4 markers carry the publishing generation, not the import
            # batch (``current_replenishment.GENERATION_REVISION``).
        )
        phase("make")
    elif _phase_tracker is not None:
        _phase_tracker.complete("make")

    supplier_rows = _mapped_supplier_rows(
        rows,
        planning_pool_by_warehouse=planning_pool_by_warehouse,
        current_owners=current_owners,
    )
    supplier_ids = tuple(int(row.id) for row in supplier_rows)
    superseded_supplier_ids = tuple(
        int(row.id) for row in basis_rows
        if _buy_scope_for_receipt(
            row, planning_pool_by_warehouse=planning_pool_by_warehouse,
            current_owners=current_owners,
        ) in buy_scopes
    )
    buy_edge_ids = _buy_connected_supersession_edge_ids(
        rows=scoped_rows, supersessions=supersessions, buy_scopes=buy_scopes,
        planning_pool_by_warehouse=planning_pool_by_warehouse,
        current_owners=current_owners,
    )
    buy_manifest = BoundedBuyReceiptDeltaManifest()
    prepared_buy = None
    if buy_scopes and (supplier_ids or superseded_supplier_ids or buy_edge_ids):
        start_phase("supplier_manifest")
        if phase_hook is not None:
            phase_hook("supplier_manifest")
        buy_manifest = build_bounded_supplier_receipt_manifest(
            db,
            parent_generation_id=int(parent.id),
            target_generation_id=int(target.id),
            target_cutoff=target.cutoff,
            odata_client=odata_client,
            changed_sle_ids=supplier_ids,
            affected_scopes=buy_scopes,
            backdate_from=backdate_from,
            supersession_edge_ids=buy_edge_ids,
            planning_pool_by_warehouse=planning_pool_by_warehouse,
        )
        if _phase_tracker is not None:
            _phase_tracker.complete("supplier_manifest")
        if buy_manifest.excluded_supplier_entries:
            from .generation_lifecycle import _persist_non_supplier_receipt_rows
            _persist_non_supplier_receipt_rows(
                db, generation_id=int(target.id), supplier_candidates=tuple(supplier_rows),
                ignored_stock_ledger_entries=buy_manifest.excluded_supplier_entries,
            )
        start_phase("buy")
        prepared_buy = prepare_current_replenishment_for_bounded_buy_scopes(
            db,
            target_generation_id=int(target.id),
            parent_generation_id=int(parent.id),
            target_cutoff=target.cutoff,
            affected_scopes=buy_scopes,
            delta_manifest=buy_manifest,
            planning_pool_by_warehouse=planning_pool_by_warehouse,
        )
    else:
        start_phase("buy")
    phase("buy")
    prepared_execution_views = tuple(
        view
        for prepared in (prepared_make, prepared_buy)
        if prepared is not None
        for change in prepared.changes
        for view in change.target_reservations
    )
    target_reservation_views = prepared_reservation_views_with_execution(
        prepared_current_reservations,
        prepared_execution_views,
    )
    merged_reservation_views = target_reservation_views

    def refresh_prepared_reservation_views() -> None:
        """Rebase canonical R11/R4 plans after an accepted command tail."""
        nonlocal prepared_current_reservations
        nonlocal prepared_make
        nonlocal prepared_buy
        nonlocal merged_reservation_views
        restore_status = str(target.status)
        if restore_status == "accepted":
            target.status = "building"
            db.flush()
        try:
            prepared_current_reservations = prepare_current_reservations(
                db, generation_id=int(target.id), retire_run_ids=(),
            )
            prepared_make = (
                prepare_current_replenishment_for_bounded_make_scopes(
                    db,
                    target_generation_id=int(target.id),
                    parent_generation_id=int(parent.id),
                    target_cutoff=target.cutoff,
                    affected_scopes=make_scopes,
                )
                if make_scopes else None
            )
            prepared_buy = (
                prepare_current_replenishment_for_bounded_buy_scopes(
                    db,
                    target_generation_id=int(target.id),
                    parent_generation_id=int(parent.id),
                    target_cutoff=target.cutoff,
                    affected_scopes=buy_scopes,
                    delta_manifest=buy_manifest,
                    planning_pool_by_warehouse=planning_pool_by_warehouse,
                )
                if buy_scopes and (
                    supplier_ids or superseded_supplier_ids or buy_edge_ids
                ) else None
            )
        finally:
            if restore_status == "accepted":
                target.status = "accepted"
                db.flush()
        execution_views = tuple(
            view
            for prepared in (prepared_make, prepared_buy)
            if prepared is not None
            for change in prepared.changes
            for view in change.target_reservations
        )
        merged_reservation_views = prepared_reservation_views_with_execution(
            prepared_current_reservations, execution_views,
        )
    standalone_supplier_rows = _standalone_supplier_rows(
        rows,
        planning_pool_by_warehouse=planning_pool_by_warehouse,
        current_owners=current_owners,
    )
    if standalone_supplier_rows:
        persist_standalone_supplier_order_receipts(
            db,
            target_generation_id=int(target.id),
            rows=standalone_supplier_rows,
            odata_client=odata_client,
        )
    if standalone_repair_rows:
        persist_standalone_supplier_order_receipts(
            db,
            target_generation_id=int(target.id),
            rows=standalone_repair_rows,
            odata_client=odata_client,
            require_all_exact=True,
        )
    # Invariants 2-3 (planning-truth-contract): a fact is counted once and its
    # current allocations never exceed it.  Bounded to the facts this refresh
    # brought in (decision §41): history it did not touch is not its verdict.
    delta_sle_ids = {int(row.id) for row in rows}
    if delta_sle_ids:
        require_facts_not_over_allocated(
            db,
            sle_ids=delta_sle_ids,
            # This publication's own prefix: at the pointer the delta's own
            # document legs are not visible yet, and the gate would net an
            # incomplete document.
            physical_import_batch_id=int(target.physical_import_batch_id),
            cutoff=target.cutoff,
        )

    start_phase("assembly_output")
    assembly_in_ids = tuple(
        int(row.id) for row in rows if _text(row.movement_kind) == "assembly_in"
    )
    output = None
    # A tick published only for a moved 1C order contour (§25) or a custody
    # tail has no physical key: there is no output to replay.
    if keys or assembly_in_ids:
        output = apply_bounded_assembly_output_plan_execution(
            db,
            target_generation_id=int(target.id),
            parent_generation_id=int(parent.id),
            affected_sle_ids=assembly_in_ids,
            affected_physical_scopes=tuple((key[0], key[1], key[2]) for key in keys),
            # A backdated or superseded output moves the earliest boundary back so
            # the canonical document netting still sees the complete document.
            earliest_posting_at=min(
                (row.posting_at for row in scoped_rows), default=None,
            ),
            source_revision=str(revision),
        )
    phase("assembly_output")

    # Qualify and seal the supplier contour after this refresh wrote its own
    # receipt provenance: the realized quantity of an order line includes the
    # receipts this very delta typed.
    start_phase("future_supply")
    prepared_supplier_delta = delta_manifest.get("supplier_future_supply_delta")
    supplier_delta = (
        # A tick which brought no fact at all wrote no receipt provenance, so
        # the qualification the orchestrator already ran against this same
        # target is still the current one: qualify the mirror once per tick.
        prepared_supplier_delta
        if isinstance(prepared_supplier_delta, SupplierFutureSupplyDelta)
        and not rows
        and not basis_rows
        and not standalone_repair_rows
        else supplier_future_supply_delta(
            db,
            int(target.id),
            planning_pool_by_warehouse=planning_pool_by_warehouse,
        )
    )
    supplier_scopes = tuple(supplier_delta.changed_scopes)
    _capture_bounded_future_supply(
        db,
        parent=parent,
        target=target,
        supplier_evidence=supplier_delta.evidence,
    )
    phase("future_supply")

    start_phase("assembly_payload")
    assembly_payload = build_compact_current_assembly_payload(
        db,
        target_generation_id=int(target.id),
        parent_generation_id=int(parent.id),
        affected_physical_keys=keys,
    )
    if _phase_tracker is not None:
        _phase_tracker.complete("assembly_payload")
    start_phase("drum_payload")
    drum_payload = build_compact_current_drum_payload(
        db,
        target_generation_id=int(target.id),
        parent_generation_id=int(parent.id),
        assembly_payload=assembly_payload,
    )
    if _phase_tracker is not None:
        _phase_tracker.complete("drum_payload")
    start_phase("shelf_payload")
    shelf_payload = build_compact_current_shelf_payload(
        db,
        target_generation_id=int(target.id),
        parent_generation_id=int(parent.id),
        drum_payload=drum_payload,
    )
    if _phase_tracker is not None:
        _phase_tracker.complete("shelf_payload")
    run_ids = _fixed_run_ids(db)
    start_phase("production_payload")
    base_production_affected_item_ids = set(production_affected_item_ids(
        db,
        rows=scoped_rows,
        stock_result=stock_result,
        custody_source_sle_ids=tuple(dict.fromkeys(
            tuple(int(row.id) for row in rows) + custody_source_ids
        )),
        custody_event_id_range=(
            custody_watermark_before, custody_watermark_after,
        ),
    ))
    production_payload = build_compact_current_production_control_payload(
        db,
        target_generation_id=int(target.id),
        parent_generation_id=int(parent.id),
        assembly_payload=assembly_payload,
        drum_payload=drum_payload,
        shelf_payload=shelf_payload,
        accepted_run_ids=run_ids,
        custody_override=candidate_custody_state,
        use_target_material_context=True,
        use_current_stock_bins=True,
        reservation_views_override=merged_reservation_views,
        affected_item_ids=tuple(sorted(
            base_production_affected_item_ids
            | {int(spec.component_item_id) for spec in terminal_specs}
        )),
    )
    marks = dict(target.source_watermarks or {})
    captured_epoch = int(marks.get("accepted_production_mutation_epoch", -1))
    if captured_epoch < 0:
        raise ForwardPhysicalRefreshUnavailable(
            "physical refresh lacks accepted mutation basis"
        )
    mutation_tail = accepted_mutation_tail(db, after_epoch=captured_epoch)
    if mutation_tail.through_epoch != captured_epoch:
        if mutation_tail.full_scope:
            raise ForwardPhysicalRefreshUnavailable(
                "full production dependency changed during physical build"
            )
        if mutation_tail.product_ids or mutation_tail.item_ids:
            recorder_refs = sorted({
                str(spec.source_ref2c)
                for spec in candidate_custody_specs
                if spec.source_ref2c
            })
            regenerated_specs = []
            for recorder_ref in recorder_refs:
                recorder_rows = visible_sle_query(
                    db,
                    physical_import_batch_id=int(target.physical_import_batch_id),
                    cutoff=target.cutoff,
                ).filter(
                    models.StockLedgerEntry.recorder_type
                    == "Document_ПеремещениеЗапасов",
                    models.StockLedgerEntry.recorder_ref == recorder_ref,
                ).all()
                regenerated_specs.extend(
                    build_transfer_custody_event_specs_for_recorder(
                        db,
                        recorder_type="Document_ПеремещениеЗапасов",
                        recorder_ref=recorder_ref,
                        stock_ledger_entries=recorder_rows,
                    )
                )
            candidate_custody_specs = tuple(
                replace(spec, virtual_ordinal=ordinal)
                for ordinal, spec in enumerate(sorted(
                    regenerated_specs,
                    key=lambda spec: (
                        spec.effective_at,
                        0 if spec.source_kind == "issue_created" else 1,
                        str(spec.source_ref2c or ""),
                        str(spec.physical_line_no or ""),
                        spec.idempotency_key,
                    ),
                ), start=1)
            )
            latest_manifest = db.get(
                models.ProductionMaterialCustodyProjectionManifest,
                int(parent.id),
            )
            latest_hwm = int(latest_manifest.source_event_high_watermark_id or 0)
            latest_rows = {
                (
                    int(row.product_id), int(row.component_item_id),
                    str(row.location_kind), str(row.warehouse_ref1c or ""),
                ): float(row.reserved_qty)
                for row in db.query(models.ProductionMaterialCustodyProjection).filter(
                    models.ProductionMaterialCustodyProjection.is_current.is_(True)
                ).all()
            }
            candidate_custody_rows = fold_candidate_custody_event_specs(
                db,
                generation=target,
                baseline_generation_id=int(parent.id),
                baseline_high_watermark_id=latest_hwm,
                baseline_cutoff=target.cutoff,
                baseline_rows=latest_rows,
                candidate_events=(
                    tuple(event for event in persisted_candidate_events if int(event.id) > latest_hwm or int(event.id) in newly_visible_persisted_event_ids)
                    + candidate_custody_specs
                ),
            )
            terminal_specs = tuple(
                replace(
                    spec,
                    virtual_ordinal=len(candidate_custody_specs) + ordinal,
                )
                for ordinal, spec in enumerate(
                    build_terminal_custody_event_specs(
                        db, generation=target, cells=candidate_custody_rows,
                    ), start=1,
                )
            )
            if terminal_specs:
                candidate_custody_rows = fold_candidate_custody_event_specs(
                    db,
                    generation=target,
                    baseline_generation_id=int(parent.id),
                    baseline_high_watermark_id=latest_hwm,
                    baseline_cutoff=target.cutoff,
                    baseline_rows=latest_rows,
                    candidate_events=(
                        tuple(event for event in persisted_candidate_events if int(event.id) > latest_hwm or int(event.id) in newly_visible_persisted_event_ids)
                        + candidate_custody_specs + terminal_specs
                    ),
                )
            candidate_custody_state = material_custody_state_from_values(
                candidate_custody_rows
            )
            production_payload = build_compact_current_production_control_payload(
                db,
                target_generation_id=int(target.id),
                parent_generation_id=int(parent.id),
                assembly_payload=assembly_payload,
                drum_payload=drum_payload,
                shelf_payload=shelf_payload,
                accepted_run_ids=run_ids,
                custody_override=candidate_custody_state,
                use_target_material_context=True,
                use_current_stock_bins=True,
                reservation_views_override=merged_reservation_views,
                affected_item_ids=tuple(sorted(
                    base_production_affected_item_ids
                    | set(mutation_tail.item_ids)
                    | {int(spec.component_item_id) for spec in terminal_specs}
                )),
            )
        try:
            target_rebase_payload = build_compact_current_production_control_payload(
                db, target_generation_id=int(target.id),
                parent_generation_id=int(parent.id),
                assembly_payload=assembly_payload, drum_payload=drum_payload,
                shelf_payload=shelf_payload, accepted_run_ids=run_ids,
                custody_override=candidate_custody_state,
                use_target_material_context=True,
                use_current_stock_bins=True,
                reservation_views_override=merged_reservation_views,
                affected_item_ids=tuple(sorted(
                    base_production_affected_item_ids
                    | set(mutation_tail.item_ids)
                    | {int(spec.component_item_id) for spec in terminal_specs}
                )),
            )
            production_payload = rebase_production_payload_for_accepted_mutations(
                db,
                production_payload,
                parent_generation_id=int(parent.id),
                product_ids=mutation_tail.product_ids,
                business_identities=mutation_tail.business_identities,
                target_payload=target_rebase_payload,
            )
        except RuntimeError as exc:
            raise ForwardPhysicalRefreshUnavailable(str(exc)) from exc
        marks["accepted_production_mutation_epoch"] = int(
            mutation_tail.through_epoch
        )
        target.source_watermarks = marks
    if _phase_tracker is not None:
        _phase_tracker.complete("production_payload")
    start_phase("purchase_payload")
    purchase_payload = build_compact_current_purchase_control_payload(
        db,
        target_generation_id=int(target.id),
        parent_generation_id=int(parent.id),
        accepted_run_ids=run_ids,
        # The current writer requires a complete payload.  Reuse unchanged
        # parent rows/cards and recompute only the stable BUY scopes touched
        # by this physical delta; an empty set is a true current-manifest
        # reuse and does not traverse purchase/custody history.  A supplier
        # order changed in 1C moves no stock, so its scopes join the delta
        # scopes - otherwise the reused row keeps hiding the new order and the
        # demand is offered for purchase a second time.
        affected_scopes=tuple(sorted(set(buy_scopes) | set(supplier_scopes))),
        reuse_parent_current=True,
        # The supplier contour this generation just captured is its own
        # BUILDING staging; the accepted current owner still describes the
        # parent until the pointer moves at the end of this publication.
        future_supply_generation_id=int(target.id),
    )
    if _phase_tracker is not None:
        _phase_tracker.complete("purchase_payload")
    # Build the obligation view payloads while the pointer still names the
    # parent: their canonical builders read the current manifests, which are
    # only coherent before this publication starts advancing them.
    start_phase("obligation_view_payload")
    mrp_payloads, period_payloads = _build_obligation_view_payloads(
        db, generation_id=int(target.id), run_ids=run_ids,
        allow_stale_parent=True,
    )
    if _phase_tracker is not None:
        _phase_tracker.complete("obligation_view_payload")
    phase("payloads")

    replayed_rows = (
        len(scoped_rows)
        + int(custody_event_rows)
        + int(getattr(prepared_make, "scope_history_rows", 0) or 0)
        + int(getattr(prepared_buy, "scope_replay_rows", 0) or 0)
        + int(getattr(output, "metrics", {}).get("replayed_fact_rows", 0) or 0)
    )
    # Acceptance status is unpublished staging until the pointer-last CAS.
    # Mark it now so canonical current-scope preparation can validate source
    # provenance outside the final pointer lock.
    target.status = "accepted"
    target.accepted_at = target.accepted_at or datetime.now(timezone.utc)
    target.capabilities = {
        **dict(parent.capabilities or {}),
        **dict(target.capabilities or {}),
        "physical_ledger": True,
    }
    db.flush()
    prepared_production_scope = prepare_current_production_control_from_payload(
        db, int(target.id), production_payload,
    )

    start_phase("provenance")
    # Future supply is no longer rebound as technical provenance: this
    # generation captured its own supplier contour above and publishes it as
    # the current owner after the pointer switch.  Custody keeps the bounded
    # provenance handoff.
    # Global publisher lock order is MRP advisory -> pointer -> epoch.
    _serialize_publication(db)
    # Install non-command-overlapping current owners before the pointer lock.
    # Their payloads are fully prebuilt; production/custody remain final-CAS
    # owners because accepted commands mutate those exact rows.
    prepared_compact_views = prepare_compact_current_execution_views(
        db, generation_id=int(target.id),
        source_revision=f"physical:g{target.id}:{revision}",
        assembly_payload=assembly_payload, drum_payload=drum_payload,
        shelf_payload=shelf_payload,
    )
    prepared_obligation_views = prepare_current_obligation_views_from_generation(
        db, int(target.id), purchase_payload=purchase_payload,
        production_payload=production_payload, mrp_payloads=mrp_payloads,
        period_payloads=period_payloads, period_run_ids=run_ids,
        publish_production=False,
    )
    uncovered = lost_supplier_receipt_provenance_sle_ids(
        db, ledger_generation_id=int(target.id), rows=rows,
        contour=planning_pool_by_warehouse, limit=9,
    )
    if uncovered:
        raise ForwardPhysicalRefreshUnavailable(
            f"generation {int(target.id)} does not own supplier receipt provenance; "
            f"first uncovered sle_ids={list(uncovered[:8])}"
        )
    unallocatable = _untyped_buy_owned_receipt_ids(
        rows, current_owners=current_owners,
        planning_pool_by_warehouse=planning_pool_by_warehouse,
        typed_sle_ids=_typed_supplier_sle_ids(db, int(target.id), rows),
    )
    if unallocatable:
        raise ForwardPhysicalRefreshUnavailable(
            f"generation {int(target.id)} leaves supplier receipts untyped; "
            f"first sle_ids={list(unallocatable[:8])}"
        )
    published_make_scopes = set(make_scopes)
    unscoped = tuple(
        int(row.id) for row in rows
        if _text(row.movement_kind) == "assembly_in"
        and _text(row.warehouse_ref1c)
        and _text(planning_pool_by_warehouse.get(_text(row.warehouse_ref1c)))
        and _make_scopes_for_assembly_row(row, current_owners)
        and not (
            set(_make_scopes_for_assembly_row(row, current_owners))
            & published_make_scopes
        )
    )
    if unscoped:
        raise ForwardPhysicalRefreshUnavailable(
            f"generation {int(target.id)} leaves assembly outputs outside MAKE scope; "
            f"first sle_ids={list(unscoped[:8])}"
        )
    publish_current_future_supply(
        db, int(target.id), expected_parent_id=int(parent.id),
    )
    final_savepoint = None
    for _final_attempt in range(3):
        final_savepoint = db.begin_nested()
        try:
            _locked_pointer, _mutation_state, _publication_epoch = lock_publication_epoch(
                db, generation=target, expected_parent_id=int(parent.id),
            )
        except RuntimeError as exc:
            final_savepoint.rollback()
            db.expire_all()
            pointer_now = db.get(models.PlanningTruthState, 1)
            if int(pointer_now.current_generation_id or 0) != int(parent.id):
                raise ForwardPhysicalRefreshUnavailable(
                    "physical refresh parent is no longer current"
                ) from exc
            target = db.get(models.LedgerGeneration, int(target_generation_id))
            caught_epoch = int(
                (target.source_watermarks or {}).get(
                    "accepted_production_mutation_epoch", -1,
                )
            )
            late_tail = accepted_mutation_tail(db, after_epoch=caught_epoch)
            if late_tail.full_scope:
                raise ForwardPhysicalRefreshUnavailable(
                    "full dependency changed during final retry"
                ) from exc
            if late_tail.through_epoch == caught_epoch:
                raise ForwardPhysicalRefreshUnavailable(str(exc)) from exc
            refresh_prepared_reservation_views()
            if late_tail.item_ids:
                recorder_refs = sorted({
                    str(spec.source_ref2c) for spec in candidate_custody_specs
                    if spec.source_ref2c
                })
                regenerated = []
                for recorder_ref in recorder_refs:
                    recorder_rows = visible_sle_query(
                        db,
                        physical_import_batch_id=int(target.physical_import_batch_id),
                        cutoff=target.cutoff,
                    ).filter(
                        models.StockLedgerEntry.recorder_type
                        == "Document_ПеремещениеЗапасов",
                        models.StockLedgerEntry.recorder_ref == recorder_ref,
                    ).populate_existing().all()
                    regenerated.extend(build_transfer_custody_event_specs_for_recorder(
                        db, recorder_type="Document_ПеремещениеЗапасов",
                        recorder_ref=recorder_ref,
                        stock_ledger_entries=recorder_rows,
                    ))
                candidate_custody_specs = tuple(
                    replace(spec, virtual_ordinal=ordinal)
                    for ordinal, spec in enumerate(regenerated, start=1)
                )
                latest_manifest = (
                    db.query(models.ProductionMaterialCustodyProjectionManifest)
                    .filter_by(ledger_generation_id=int(parent.id))
                    .populate_existing().one()
                )
                latest_rows = {
                    (
                        int(row.product_id), int(row.component_item_id),
                        str(row.location_kind), str(row.warehouse_ref1c or ""),
                    ): float(row.reserved_qty)
                    for row in db.query(models.ProductionMaterialCustodyProjection)
                    .filter_by(is_current=True).populate_existing().all()
                }
                latest_hwm = int(latest_manifest.source_event_high_watermark_id or 0)
                candidate_custody_rows = fold_candidate_custody_event_specs(
                    db, generation=target,
                    baseline_generation_id=int(parent.id),
                    baseline_high_watermark_id=latest_hwm,
                    baseline_cutoff=target.cutoff,
                    baseline_rows=latest_rows,
                    candidate_events=(
                        tuple(event for event in persisted_candidate_events if int(event.id) > latest_hwm or int(event.id) in newly_visible_persisted_event_ids)
                        + candidate_custody_specs
                    ),
                )
                terminal_specs = tuple(
                    replace(spec, virtual_ordinal=len(candidate_custody_specs) + ordinal)
                    for ordinal, spec in enumerate(
                        build_terminal_custody_event_specs(
                            db, generation=target, cells=candidate_custody_rows,
                        ), start=1,
                    )
                )
                if terminal_specs:
                    candidate_custody_rows = fold_candidate_custody_event_specs(
                        db, generation=target,
                        baseline_generation_id=int(parent.id),
                        baseline_high_watermark_id=latest_hwm,
                        baseline_cutoff=target.cutoff,
                        baseline_rows=latest_rows,
                        candidate_events=(
                            tuple(event for event in persisted_candidate_events if int(event.id) > latest_hwm or int(event.id) in newly_visible_persisted_event_ids)
                            + candidate_custody_specs + terminal_specs
                        ),
                    )
                candidate_custody_state = material_custody_state_from_values(
                    candidate_custody_rows
                )
                production_payload = build_compact_current_production_control_payload(
                    db, target_generation_id=int(target.id),
                    parent_generation_id=int(parent.id),
                    assembly_payload=assembly_payload, drum_payload=drum_payload,
                    shelf_payload=shelf_payload, accepted_run_ids=run_ids,
                    custody_override=candidate_custody_state,
                    use_target_material_context=True,
                    use_current_stock_bins=True,
                    reservation_views_override=merged_reservation_views,
                    affected_item_ids=tuple(sorted(
                        base_production_affected_item_ids
                        | set(late_tail.item_ids)
                        | {int(spec.component_item_id) for spec in terminal_specs}
                    )),
                )
            target_rebase_payload = build_compact_current_production_control_payload(
                db, target_generation_id=int(target.id),
                parent_generation_id=int(parent.id),
                assembly_payload=assembly_payload, drum_payload=drum_payload,
                shelf_payload=shelf_payload, accepted_run_ids=run_ids,
                custody_override=candidate_custody_state,
                use_target_material_context=True,
                use_current_stock_bins=True,
                reservation_views_override=merged_reservation_views,
                affected_item_ids=tuple(sorted(
                    base_production_affected_item_ids
                    | set(late_tail.item_ids)
                    | {int(spec.component_item_id) for spec in terminal_specs}
                )),
            )
            production_payload = rebase_production_payload_for_accepted_mutations(
                db, production_payload,
                parent_generation_id=int(parent.id),
                product_ids=late_tail.product_ids,
                business_identities=late_tail.business_identities,
                target_payload=target_rebase_payload,
            )
            target.source_watermarks = {
                **dict(target.source_watermarks or {}),
                "accepted_production_mutation_epoch": int(late_tail.through_epoch),
            }
            prepared_production_scope = prepare_current_production_control_from_payload(
                db, int(target.id), production_payload,
            )
            continue
        break
    else:
        raise ForwardPhysicalRefreshUnavailable(
            "accepted commands outran physical final retries"
        )
    all_materialized_specs = candidate_custody_specs + terminal_specs
    final_custody_source_ids = tuple(dict.fromkeys(
        physical_custody_ids
        + tuple(
            int(spec.source_sle_id)
            for spec in candidate_custody_specs
            if spec.source_sle_id is not None
        )
    ))
    if all_materialized_specs:
        materialize_candidate_custody_event_specs(
            db,
            specs=all_materialized_specs,
            invalidate_current=False,
            visibility_generation_id=int(target.id),
        )
    affected_custody_keys = {
        (
            int(event.product_id), int(event.component_item_id),
            str(event.location_kind), str(event.warehouse_ref1c or ""),
        )
        for event in (
            tuple(persisted_candidate_events) + all_materialized_specs
        )
    }
    actual_custody_hwm = int(
        db.query(func.coalesce(func.max(models.ProductionMaterialCustodyEvent.id), 0))
        .scalar() or 0
    )
    install_precomputed_current_material_custody(
        db,
        parent_generation_id=int(parent.id),
        rows=candidate_custody_rows,
        affected_keys=affected_custody_keys,
        source_event_high_watermark_id=actual_custody_hwm,
    )
    actual_custody_rows = {
        (
            int(row.product_id), int(row.component_item_id),
            str(row.location_kind), str(row.warehouse_ref1c or ""),
        ): float(row.reserved_qty)
        for row in db.query(models.ProductionMaterialCustodyProjection).filter(
            models.ProductionMaterialCustodyProjection.is_current.is_(True)
        ).all()
    }
    for key in affected_custody_keys:
        if abs(actual_custody_rows.get(key, 0.0) - candidate_custody_rows.get(key, 0.0)) > 1e-9:
            raise ForwardPhysicalRefreshUnavailable(
                "materialized custody differs from simulated candidate"
            )
    marks = dict(target.source_watermarks or {})
    marks.pop(DEFERRED_CUSTODY_SPECS_KEY, None)
    target.source_watermarks = marks
    install_verified_material_custody_handoff(
        db, parent_generation_id=int(parent.id),
        target_generation_id=int(target.id),
        expected_watermark=actual_custody_hwm,
    )
    phase("provenance")

    start_phase("accepted")
    target.capabilities = {
        **dict(parent.capabilities or {}),
        **dict(target.capabilities or {}),
        "physical_ledger": True,
    }
    target.source_watermarks = {
        **dict(target.source_watermarks or {}),
        "physical_refresh_delta": {
            "input_delta_rows": len(physical_rows),
            "replayed_rows": replayed_rows,
            "affected_scopes": [":".join(str(part) for part in scope) for scope in scopes],
            "backdate_from": (
                _comparable(backdate_from).isoformat()
                if backdate_from is not None else None
            ),
            "superseded_facts": len(basis_rows),
            "standalone_supplier_repaired_sles": len(standalone_repair_rows),
        },
    }
    target.status = "accepted"
    target.accepted_at = target.accepted_at or datetime.now(timezone.utc)
    target.reason = None
    db.flush()
    phase("accepted")

    try:
        # Reservation owners are prepared against the unpublished BUILDING
        # generation. Current-execution payloads were prepared while the same
        # target was temporarily marked accepted for strict source validation;
        # install R11/R4 first under their exact BUILDING basis, then restore
        # accepted status before installing accepted current scopes.
        target.status = "building"
        db.flush()
        installed_reservations = install_prepared_current_reservations(
            db,
            prepared_current_reservations,
            retire_closed_allocations=False,
        )
        make_result = (
            install_prepared_bounded_make_replenishment(
                db,
                prepared_make,
                reservation_owner_ids=installed_reservations.owner_id_by_identity,
                closed_reservation_identities=installed_reservations.closed_identities,
            )
            if prepared_make is not None else None
        )
        buy_result = (
            install_prepared_bounded_buy_replenishment(
                db,
                prepared_buy,
                reservation_owner_ids=installed_reservations.owner_id_by_identity,
                closed_reservation_identities=installed_reservations.closed_identities,
            )
            if prepared_buy is not None else None
        )
        retire_prepared_closed_owner_allocations(
            db, generation_id=int(target.id),
        )
        target.status = "accepted"
        db.flush()
        production_result = install_prepared_current_execution_scope(
            db, prepared_production_scope,
        )
        obligation_results = install_prepared_current_obligation_views(
            db, prepared_obligation_views,
        )
        compact_results = install_prepared_compact_current_execution_views(
            db, prepared_compact_views,
        )
        queue_changed = int(compact_results["assembly_queue"].changed_rows)
        readiness_changed = int(compact_results["assembly_readiness"].changed_rows)
        purchase_result = obligation_results["purchase_control_journal"]
    except (
        CurrentExecutionPreparedBasisConflict,
        PreparedCurrentReservationsBasisConflict,
        PreparedCurrentReplenishmentBasisConflict,
    ) as exc:
        raise ForwardPhysicalRefreshUnavailable(
            "production current basis changed inside final publication: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    # CAS pointer switch is deliberately the last business mutation.
    start_phase("pointer")
    publish_generation(db, target, expected_parent_id=int(parent.id))
    final_savepoint.commit()
    phase("pointer")
    return PhysicalRefreshCurrentPublishResult(
        target_generation_id=int(target.id),
        parent_generation_id=int(parent.id),
        affected_scopes=tuple(":".join(str(part) for part in scope) for scope in scopes),
        input_delta_rows=len(physical_rows),
        replayed_rows=replayed_rows,
        queue_changed_rows=queue_changed,
        readiness_changed_rows=readiness_changed,
        production_changed_rows=int(production_result.changed_rows),
        purchase_changed_rows=int(purchase_result.changed_rows),
    )


# The complete set of compact current scopes owned by one accepted pointer.
CURRENT_EXECUTION_SCOPE_KEYS: tuple[tuple[str, str], ...] = (
    ("assembly_queue", "assembly:all-live-plans"),
    ("assembly_readiness", "assembly:all-live-plans"),
    ("drum_schedule", "drum:all-live-plans"),
    ("drum_slot", "drum:all-live-plans"),
    ("drum_gap", "drum:all-live-plans"),
    ("drum_excluded", "drum:all-live-plans"),
    ("shelf_projection", "shelf:all-live-mrps"),
    ("production_control_journal", "production:all-live-orders"),
    ("purchase_control_journal", "purchase:all-live-plans"),
    ("mrp_result", "mrp:all-live-plans"),
    ("period_plan_execution", "period-plan:all-live-plans"),
)


@dataclass(frozen=True)
class CurrentExecutionScopeRepairResult:
    pointer_generation_id: int
    repaired_scopes: tuple[str, ...]
    changed_rows: int
    closed_rows: int


def current_execution_scopes_needing_repair(
    db: Session,
    *,
    pointer_generation_id: int,
) -> tuple[str, ...]:
    """Name every current scope a reader would reject for the accepted pointer.

    Reference writers (specification import, calendar, rates, resources,
    custody) deliberately invalidate their manifests and rely on the worker to
    republish.  A refresh that publishes nothing therefore has to answer this
    question itself, otherwise an invalidated scope stays fail-closed until the
    next semantic physical delta happens to arrive.
    """
    stale: list[str] = []
    for entity_kind, scope_key in CURRENT_EXECUTION_SCOPE_KEYS:
        manifest = get_current_execution_scope(
            db, entity_kind=entity_kind, scope_key=scope_key,
        )
        if manifest is None:
            # Never published in this contour; a repair cannot invent the
            # missing publication history, so leave it fail-closed.
            continue
        if (
            not bool(manifest.result_ready)
            or int(manifest.source_generation_id or 0) != int(pointer_generation_id)
        ):
            stale.append(f"{entity_kind}:{scope_key}")
    return tuple(stale)


def repair_current_execution_scopes_from_pointer(
    db: Session,
    *,
    pointer_generation_id: int,
    payload_boundary_generation_id: int,
    source_revision: int | str,
    rebuild_purchase: bool = False,
) -> CurrentExecutionScopeRepairResult | None:
    """Republish stale/not-ready current scopes from the accepted pointer.

    This is the no-op refresh counterpart of the bounded publisher: the exact
    same compact payload builders and the same canonical publishers, run
    against the accepted pointer generation instead of a new one.  Nothing is
    accepted, no generation is created and the pointer is not moved, so an
    unchanged result is a true no-op for rows and audit.

    ``payload_boundary_generation_id`` is the technical BUILDING candidate the
    refresh already forked.  It contributes only the ``as_of`` cutoff that
    readiness, drum and shelf evaluate against; it is never published and the
    caller discards it as usual.  The legacy per-generation publisher must not
    be used here: a bounded candidate has no staged queue/readiness/drum/shelf
    rows, so that reader would publish an empty scope and close every current
    row.
    """
    with publication_context():
        return _repair_current_execution_scopes_from_pointer(
            db,
            pointer_generation_id=int(pointer_generation_id),
            payload_boundary_generation_id=int(payload_boundary_generation_id),
            source_revision=source_revision,
            rebuild_purchase=bool(rebuild_purchase),
        )


def _repair_current_execution_scopes_from_pointer(
    db: Session,
    *,
    pointer_generation_id: int,
    payload_boundary_generation_id: int,
    source_revision: int | str,
    rebuild_purchase: bool = False,
) -> CurrentExecutionScopeRepairResult | None:
    pointer = db.get(models.PlanningTruthState, 1)
    generation = db.get(models.LedgerGeneration, int(pointer_generation_id))
    if pointer is None or int(pointer.current_generation_id or -1) != int(pointer_generation_id):
        raise ForwardPhysicalRefreshUnavailable(
            "current execution repair requires the accepted truth pointer"
        )
    if generation is None or _text(generation.status) != "accepted":
        raise ForwardPhysicalRefreshUnavailable(
            "current execution repair requires an accepted pointer generation"
        )
    stale = current_execution_scopes_needing_repair(
        db, pointer_generation_id=int(generation.id),
    )
    if not stale:
        return None
    # R4 invalidates the purchase scope when an accepted-pointer correction
    # changes BUY fulfillment.  Its rows can no longer be copied from the
    # parent; the no-op repair must rebuild them from current reservations.
    rebuild_purchase = bool(rebuild_purchase) or (
        "purchase_control_journal:purchase:all-live-plans" in stale
    )
    boundary = db.get(models.LedgerGeneration, int(payload_boundary_generation_id))
    if boundary is None or _text(boundary.status) != "building":
        raise ForwardPhysicalRefreshUnavailable(
            "current execution repair requires a BUILDING payload boundary"
        )
    if (
        boundary.cutoff is None
        or generation.cutoff is None
        or _comparable(boundary.cutoff) < _comparable(generation.cutoff)
    ):
        raise ForwardPhysicalRefreshUnavailable(
            "current execution repair boundary is invalid"
        )
    if int(boundary.id) == int(generation.id):
        raise ForwardPhysicalRefreshUnavailable(
            "current execution repair boundary must differ from the pointer"
        )

    lock_current_custody_marker(db)
    run_ids = _fixed_run_ids(db)
    assembly_payload = build_compact_current_assembly_payload(
        db,
        target_generation_id=int(boundary.id),
        parent_generation_id=int(generation.id),
        affected_physical_keys=(),
    )
    drum_payload = build_compact_current_drum_payload(
        db,
        target_generation_id=int(boundary.id),
        parent_generation_id=int(generation.id),
        assembly_payload=assembly_payload,
    )
    shelf_payload = build_compact_current_shelf_payload(
        db,
        target_generation_id=int(boundary.id),
        parent_generation_id=int(generation.id),
        drum_payload=drum_payload,
    )
    production_payload = build_compact_current_production_control_payload(
        db,
        target_generation_id=int(boundary.id),
        parent_generation_id=int(generation.id),
        assembly_payload=assembly_payload,
        drum_payload=drum_payload,
        shelf_payload=shelf_payload,
        accepted_run_ids=run_ids,
        affected_item_ids=(),
    )
    # Unrelated repairs reuse purchase rows.  A stale purchase scope, or a
    # caller that just rewrote BUY replenishment, needs a complete rebuild.
    purchase_payload = build_compact_current_purchase_control_payload(
        db,
        target_generation_id=int(boundary.id),
        parent_generation_id=int(generation.id),
        accepted_run_ids=run_ids,
        affected_scopes=None if rebuild_purchase else (),
        reuse_parent_current=not rebuild_purchase,
    )
    mrp_payloads, period_payloads = _build_obligation_view_payloads(
        db, generation_id=int(generation.id), run_ids=run_ids,
        allow_stale_parent=True,
    )

    revision = f"repair:g{int(generation.id)}:{source_revision}"
    changed = 0
    closed = 0
    queue_changed, readiness_changed = _publish_assembly_current(
        db,
        target_id=int(generation.id),
        assembly_payload=assembly_payload,
        revision=revision,
    )
    changed += int(queue_changed) + int(readiness_changed)
    drum_rows = resolve_compact_queue_owner_ids(
        db, tuple(_member(drum_payload, "rows") or ())
    )
    drum_result = publish_current_execution_scope(
        db,
        source_revision=revision,
        source_generation_id=int(generation.id),
        scope_key="drum:all-live-plans",
        rows=drum_rows,
        entity_kinds=("drum_schedule", "drum_slot", "drum_gap", "drum_excluded"),
        summary=dict(_member(drum_payload, "metrics", {}) or {}),
    )
    shelf_result = publish_current_execution_scope(
        db,
        source_revision=revision,
        source_generation_id=int(generation.id),
        scope_key="shelf:all-live-mrps",
        rows=tuple(_member(shelf_payload, "rows") or ()),
        entity_kinds=("shelf_projection",),
        summary=dict(_member(shelf_payload, "metrics", {}) or {}),
    )
    obligation_results = publish_current_obligation_views_from_generation(
        db,
        int(generation.id),
        purchase_payload=purchase_payload,
        production_payload=production_payload,
        mrp_payloads=mrp_payloads,
        period_payloads=period_payloads,
        period_run_ids=run_ids,
    )
    for result in (drum_result, shelf_result, *obligation_results.values()):
        changed += int(result.changed_rows)
        closed += int(result.closed_rows)
    return CurrentExecutionScopeRepairResult(
        pointer_generation_id=int(generation.id),
        repaired_scopes=stale,
        changed_rows=changed,
        closed_rows=closed,
    )


__all__ = [
    "CURRENT_EXECUTION_SCOPE_KEYS",
    "CurrentExecutionScopeRepairResult",
    "all_current_make_scopes",
    "ForwardPhysicalRefreshUnavailable",
    "PhysicalRefreshCurrentPublishResult",
    "current_execution_scopes_needing_repair",
    "physical_refresh_last_failure_status",
    "physical_refresh_phase_status",
    "publish_forward_physical_refresh_current",
    "repair_current_execution_scopes_from_pointer",
]
