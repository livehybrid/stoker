"""Triggers API (``/api/triggers``): saved one-shots, fired on demand.

A trigger is addressed by id **or by name** everywhere a path takes one, so a
pipeline can say ``POST /api/triggers/ssh-brute-force/fire`` without knowing an
id that differs between instances. Names are URL-safe and never all digits
(:func:`server.schemas._validate_trigger_name`), so the two cannot collide.

Roles follow the rest of the operator API (the app.py middleware): reading
needs a viewer, everything else - creating, editing, previewing an unsaved
trigger and firing - needs an operator. Firing writes real events to a real
index, so it is not a viewer's action.

``POST .../fire`` answers **200** when every event was accepted and **502**
when HEC refused or could not be reached, with the same body either way, so
``curl --fail`` in a pipeline stops on a fire that did not land while the body
still says how far it got. A fire that could not be attempted at all (the pack
is gone, the payload is over the cap) is a 4xx with a ``detail`` and records
nothing.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import triggers
from ..db import get_db
from ..models import Pack, Target, Trigger, TriggerFire
from ..schemas import (
    TriggerCreate,
    TriggerFireOut,
    TriggerFireRequest,
    TriggerOptions,
    TriggerOut,
    TriggerPreviewOut,
    TriggerPreviewRequest,
    TriggerUpdate,
)

log = logging.getLogger("stoker.routes.triggers")

router = APIRouter(prefix="/api/triggers", tags=["triggers"])


def _actor(request):
    # type: (Request) -> str
    return getattr(request.state, "actor", None) or "operator"


def _raise(exc):
    # type: (triggers.TriggerError) -> None
    raise HTTPException(status_code=exc.status_code,
                        detail={"error": exc.code, "detail": str(exc)})


def _resolve(db, ref):
    # type: (Session, str) -> Trigger
    """A trigger by id (an all-digit segment) or by name, else 404."""
    trigger = None  # type: Optional[Trigger]
    if ref.isdigit():
        trigger = db.get(Trigger, int(ref))
    else:
        trigger = db.execute(
            select(Trigger).where(Trigger.name == ref)).scalars().first()
    if trigger is None:
        raise HTTPException(status_code=404, detail="unknown trigger %r" % ref)
    return trigger


def _require_refs(db, body):
    # type: (Session, Any) -> tuple
    """The body's target and pack rows, or a 422 naming what is wrong."""
    problem = body.payload_error()
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    target = db.get(Target, body.target_id)
    if target is None:
        raise HTTPException(status_code=422,
                            detail="unknown target_id %s" % body.target_id)
    pack = None
    if body.pack_id is not None:
        pack = db.get(Pack, body.pack_id)
        if pack is None:
            raise HTTPException(status_code=422,
                                detail="unknown pack_id %s" % body.pack_id)
    return target, pack


def fire_out(row, trigger):
    # type: (TriggerFire, Trigger) -> TriggerFireOut
    detail = row.detail_json or {}
    meta = detail.get("meta") or {}
    return TriggerFireOut(
        fire_id=row.fire_id,
        trigger_id=trigger.id,
        trigger=trigger.name,
        ok=row.status == triggers.STATUS_OK,
        status=row.status,
        fired_at=row.fired_at,
        fired_by=row.fired_by,
        events_total=row.events_total,
        events_sent=row.events_sent,
        bytes_sent=row.bytes_sent,
        earliest_s=row.earliest_s,
        latest_s=row.latest_s,
        duration_ms=row.duration_ms,
        http_status=row.http_status,
        error=row.error,
        kind=detail.get("kind"),
        payload=detail.get("payload"),
        target_id=detail.get("target_id"),
        target=detail.get("target"),
        index=meta.get("index"),
        sourcetype=meta.get("sourcetype"),
        source=meta.get("source"),
        host=meta.get("host"),
        tagged=bool(detail.get("tagged")),
        search=detail.get("search"),
    )


def _out(db, trigger, with_events=False, summary=None):
    # type: (Session, Trigger, bool, Optional[Dict[int, Any]]) -> TriggerOut
    if summary is None:
        summary = _fire_summary(db, [trigger.id])
    count, last = summary.get(trigger.id, (0, None))
    text = trigger.events_text or ""
    return TriggerOut(
        id=trigger.id,
        name=trigger.name,
        description=trigger.description,
        pack_id=trigger.pack_id,
        pack_name=trigger.pack.name if trigger.pack is not None else None,
        has_events=bool(text),
        events_count=len(triggers.split_events(text)) if text else 0,
        events=text if (with_events and text) else None,
        target_id=trigger.target_id,
        target_name=trigger.target.name if trigger.target is not None else None,
        overrides=triggers.clean_overrides(trigger.overrides_json),
        options=TriggerOptions(**(trigger.options_json or {})),
        created_by=trigger.created_by,
        created_at=trigger.created_at,
        fire_count=count,
        last_fire=fire_out(last, trigger) if last is not None else None,
    )


def _fire_summary(db, trigger_ids):
    # type: (Session, List[int]) -> Dict[int, Any]
    """``{trigger_id: (fire_count, latest TriggerFire)}`` in two queries, so the
    list page does not run one per row."""
    if not trigger_ids:
        return {}
    counts = dict(db.execute(
        select(TriggerFire.trigger_id, func.count(TriggerFire.id))
        .where(TriggerFire.trigger_id.in_(trigger_ids))
        .group_by(TriggerFire.trigger_id)).all())
    latest_ids = [row[0] for row in db.execute(
        select(func.max(TriggerFire.id))
        .where(TriggerFire.trigger_id.in_(trigger_ids))
        .group_by(TriggerFire.trigger_id)).all()]
    latest = {}  # type: Dict[int, TriggerFire]
    if latest_ids:
        for row in db.execute(
                select(TriggerFire).where(TriggerFire.id.in_(latest_ids))).scalars():
            latest[row.trigger_id] = row
    return {tid: (int(counts.get(tid, 0)), latest.get(tid)) for tid in trigger_ids}


def _apply(trigger, body):
    # type: (Trigger, Any) -> None
    trigger.name = body.name
    trigger.description = (body.description or "").strip() or None
    trigger.pack_id = body.pack_id
    trigger.events_text = body.events if body.pack_id is None else None
    trigger.target_id = body.target_id
    trigger.overrides_json = body.overrides or {}
    trigger.options_json = body.options.model_dump()


def _name_taken(db, name, but_not=None):
    # type: (Session, str, Optional[int]) -> bool
    query = select(Trigger.id).where(Trigger.name == name)
    if but_not is not None:
        query = query.where(Trigger.id != but_not)
    return db.execute(query.limit(1)).scalars().first() is not None


# --------------------------------------------------------------------------- #
# CRUD
# --------------------------------------------------------------------------- #

@router.get("", response_model=List[TriggerOut])
def list_triggers(db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Every trigger, newest first, each with its fire count and latest fire."""
    rows = db.execute(select(Trigger).order_by(Trigger.id.desc())).scalars().all()
    summary = _fire_summary(db, [t.id for t in rows])
    return [_out(db, t, summary=summary) for t in rows]


@router.post("", response_model=TriggerOut, status_code=201)
def create_trigger(body: TriggerCreate, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Save a trigger. 409 when the name is taken; 422 for an unknown pack or
    target, or a payload that names neither or both of a pack and events."""
    _require_refs(db, body)
    if _name_taken(db, body.name):
        raise HTTPException(status_code=409,
                            detail="a trigger named %r already exists" % body.name)
    trigger = Trigger(created_by=_actor(request))
    _apply(trigger, body)
    db.add(trigger)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409,
                            detail="a trigger named %r already exists" % body.name)
    db.refresh(trigger)
    return _out(db, trigger, with_events=True)


@router.post("/preview", response_model=TriggerPreviewOut)
def preview_unsaved(body: TriggerPreviewRequest, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """What an unsaved trigger would send: its totals, where the events would
    land in time, the metadata they would carry and the first events. Sends
    nothing. (A ``dataset_url`` pack's dataset is fetched if it is not kept
    yet, which is the only side effect.)"""
    target, pack = _require_refs(db, body)
    cfg = triggers.TriggerConfig(
        name="preview",
        target=target,
        pack=pack,
        events_text=body.events if pack is None else None,
        overrides=triggers.clean_overrides(body.overrides),
        options=triggers.options_from(body.options.model_dump()),
        refresh_dataset=body.refresh_dataset,
    )
    try:
        plan = triggers.build_plan(db, cfg)
    except triggers.TriggerError as exc:
        _raise(exc)
    return triggers.preview_plan(plan, limit=body.limit)


@router.get("/{ref}", response_model=TriggerOut)
def get_trigger(ref: str, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """One trigger by id or name, including its pasted events."""
    return _out(db, _resolve(db, ref), with_events=True)


@router.put("/{ref}", response_model=TriggerOut)
def update_trigger(ref: str, body: TriggerUpdate, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Replace a trigger. Its fire history stays with it."""
    trigger = _resolve(db, ref)
    _require_refs(db, body)
    if _name_taken(db, body.name, but_not=trigger.id):
        raise HTTPException(status_code=409,
                            detail="a trigger named %r already exists" % body.name)
    _apply(trigger, body)
    db.commit()
    db.refresh(trigger)
    return _out(db, trigger, with_events=True)


@router.delete("/{ref}", status_code=204)
def delete_trigger(ref: str, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Delete a trigger and its fire history. Events already sent stay in
    Splunk; nothing there is touched."""
    trigger = _resolve(db, ref)
    db.delete(trigger)
    db.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# Preview, fire, history
# --------------------------------------------------------------------------- #

@router.get("/{ref}/preview", response_model=TriggerPreviewOut)
def preview_saved(
    ref: str,
    limit: int = Query(default=20, ge=1, le=200, description="events to return"),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """What a saved trigger would send right now, without sending it."""
    trigger = _resolve(db, ref)
    try:
        plan = triggers.build_plan(db, triggers.config_for(trigger))
    except triggers.TriggerError as exc:
        _raise(exc)
    return triggers.preview_plan(plan, limit=limit)


@router.post("/{ref}/fire", response_model=TriggerFireOut,
             responses={502: {"model": TriggerFireOut,
                              "description": "HEC refused or was unreachable; "
                                             "the body reports how far the fire got"}})
def fire_trigger(
    ref: str,
    request: Request,
    body: Optional[TriggerFireRequest] = None,
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Send the trigger's events to its target now, and record the outcome.

    The body is optional: empty fires the trigger as saved, and any field in
    it applies to this fire only. 200 when every event was accepted; 502 with
    the same body when HEC refused or could not be reached (``status`` is
    ``failed`` or ``partial`` and ``error`` carries the collector's reason).
    """
    trigger = _resolve(db, ref)
    overrides = body.model_dump(exclude_unset=True) if body is not None else {}
    try:
        row = triggers.fire(db, trigger, actor=_actor(request), body=overrides)
    except triggers.TriggerError as exc:
        _raise(exc)
    out = fire_out(row, trigger)
    if not out.ok:
        return JSONResponse(status_code=502, content=out.model_dump(mode="json"))
    return out


@router.get("/{ref}/fires", response_model=List[TriggerFireOut])
def list_fires(
    ref: str,
    limit: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """A trigger's fire history, newest first."""
    trigger = _resolve(db, ref)
    rows = db.execute(
        select(TriggerFire).where(TriggerFire.trigger_id == trigger.id)
        .order_by(TriggerFire.id.desc()).limit(limit)).scalars().all()
    return [fire_out(row, trigger) for row in rows]
