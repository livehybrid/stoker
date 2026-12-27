"""Operator API (``/api``): targets, packs, specs, runs.

Unauthenticated behind the Traefik LAN allowlist this stage (users/roles arrive
in stage 3). Every endpoint from the contract is present here with its correct
path, method and pydantic types. Bodies delegate to :mod:`server.bundles`,
:mod:`server.lifecycle` and the model layer.

Response models never include secret fields (a test asserts no token leaks in
any GET body): a target's HEC token lives only in ``token_encrypted`` (Fernet
ciphertext) and is decrypted transiently for ``/targets/{id}/test`` and when a
run is provisioned; it is never serialised and never logged.
"""

from __future__ import annotations

import configparser
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import (APIRouter, Depends, File, Form, HTTPException, Query,
                     Request, Response, UploadFile)
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import (bundles, catrust, crypto, gitsync, lifecycle, packexport, packrename, progress,
                packsource, packupload, preview)
from ..config import get_settings
from ..db import get_db
from ..drivers.base import DriverError
from ..engines import ceilings, sharding
from ..models import (
    Fleet,
    MetricSample,
    Pack,
    Repo,
    Run,
    RunEvent,
    Spec,
    Target,
    Trigger,
    WorkerLease,
    utcnow,
)
from ..schemas import (
    BackfillEstimate,
    BackfillEstimateRequest,
    FleetOut,
    MetricSampleOut,
    MetricsOut,
    PackCreate,
    PackOut,
    PackPreview,
    PackPreviewRun,
    PackPublishResult,
    PackRename,
    PackRenameOut,
    PackSourceInfo,
    RepoCreate,
    RepoCreated,
    RepoOut,
    RepoSyncResult,
    RescaleRequest,
    RunCreated,
    RunDetail,
    RunEventOut,
    RunLaunch,
    RunLogsOut,
    RunProgressOut,
    RunOut,
    ScaleRequest,
    SpecCreate,
    SpecEstimate,
    SpecLastRun,
    SpecOut,
    SpecUpdate,
    StopRequest,
    TargetCreate,
    TargetOut,
    TargetTestResult,
    TargetUpdate,
)

log = logging.getLogger("stoker.routes.api")

router = APIRouter(prefix="/api", tags=["operator"])

# HTTP timeout for the on-demand target probe (short; this is a liveness check,
# not a data path). The background health loop is deferred (contract).
_PROBE_TIMEOUT_S = 8.0

# Health-state values mirrored onto the target row from a probe outcome.
_HEALTH_GREEN = "green"
_HEALTH_AMBER = "amber"
_HEALTH_RED = "red"


# --------------------------------------------------------------------------- #
# Targets
# --------------------------------------------------------------------------- #

@router.post("/targets", response_model=TargetOut, status_code=201)
def create_target(body: TargetCreate, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Create a target; the HEC token is Fernet-encrypted at rest, never echoed."""
    existing = db.execute(
        select(Target).where(Target.name == body.name)
    ).scalars().first()
    if existing is not None:
        raise HTTPException(status_code=409, detail="a target named %r already exists" % body.name)
    try:
        token_ct = crypto.encrypt(body.token)
    except crypto.CryptoError as exc:
        # Do not surface the token; only that encryption failed.
        raise HTTPException(status_code=500, detail="could not encrypt target token: %s" % exc)
    target = Target(
        name=body.name,
        hec_url=body.hec_url.rstrip("/"),
        token_encrypted=token_ct,
        default_index=body.default_index,
        env_tag=body.env_tag,
        max_concurrent_gb_day=body.max_concurrent_gb_day,
        verify_tls=body.verify_tls,
        health_state="unknown",
    )
    db.add(target)
    db.commit()
    db.refresh(target)
    log.info("created target %s (id=%s) -> %s", target.name, target.id, target.hec_url)
    return target


@router.get("/targets", response_model=List[TargetOut])
def list_targets(db: Session = Depends(get_db)):
    # type: (...) -> Any
    """List targets (no token fields by construction)."""
    return list(db.execute(select(Target).order_by(Target.id)).scalars().all())


@router.get("/targets/{target_id}", response_model=TargetOut)
def get_target(target_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="unknown target")
    return target


@router.patch("/targets/{target_id}", response_model=TargetOut)
def update_target(target_id: int, body: TargetUpdate, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Partially update a target. Only fields present in the body change. The HEC
    token is re-encrypted when a non-empty value is supplied (write-only, never
    echoed); an omitted or empty token keeps the stored one. Changing the
    endpoint, token or TLS setting resets health to ``unknown`` (re-run /test)."""
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="unknown target")

    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return target

    new_name = fields.get("name")
    if new_name is not None and new_name != target.name:
        clash = db.execute(
            select(Target).where(Target.name == new_name, Target.id != target_id)
        ).scalars().first()
        if clash is not None:
            raise HTTPException(
                status_code=409, detail="a target named %r already exists" % new_name)
        target.name = new_name

    conn_changed = False
    if fields.get("hec_url"):
        target.hec_url = fields["hec_url"].rstrip("/")
        conn_changed = True
    if "token" in fields and fields["token"]:  # non-empty -> rotate; empty -> keep
        try:
            target.token_encrypted = crypto.encrypt(fields["token"])
        except crypto.CryptoError as exc:
            raise HTTPException(
                status_code=500, detail="could not encrypt target token: %s" % exc)
        conn_changed = True
    if "default_index" in fields:
        target.default_index = fields["default_index"]
    if fields.get("env_tag"):
        target.env_tag = fields["env_tag"]
    if "max_concurrent_gb_day" in fields:
        target.max_concurrent_gb_day = fields["max_concurrent_gb_day"]
    if "verify_tls" in fields and fields["verify_tls"] is not None:
        target.verify_tls = fields["verify_tls"]
        conn_changed = True

    if conn_changed:
        target.health_state = "unknown"
        target.health_detail = None

    db.commit()
    db.refresh(target)
    log.info("updated target %s (id=%s)", target.name, target.id)
    return target


@router.post("/targets/{target_id}/test", response_model=TargetTestResult)
def test_target(target_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Probe ``/services/collector/health`` + an auth ping; update health_state."""
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="unknown target")

    token = None  # type: Optional[str]
    if target.token_encrypted:
        try:
            token = crypto.decrypt(target.token_encrypted)
        except crypto.CryptoError as exc:
            # Cannot decrypt (e.g. master key rotated) -> red, but never echo it.
            _apply_health(target, _HEALTH_RED, "cannot decrypt stored token: %s" % exc)
            db.commit()
            return TargetTestResult(ok=False, detail="stored token could not be decrypted")

    result = _probe_target(target.hec_url, token, target.verify_tls)
    new_state = _health_from_probe(result)
    _apply_health(target, new_state, result.detail)
    db.commit()
    return result


@router.delete("/targets/{target_id}", status_code=204)
def delete_target(target_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Delete a target (guarded when referenced by a spec)."""
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="unknown target")
    ref = db.execute(
        select(Spec.id).where(Spec.target_id == target_id).limit(1)
    ).scalars().first()
    if ref is not None:
        raise HTTPException(
            status_code=409,
            detail="target %s is referenced by one or more specs; delete those first" % target_id,
        )
    used_by = db.execute(
        select(Trigger.name).where(Trigger.target_id == target_id).limit(1)
    ).scalars().first()
    if used_by is not None:
        raise HTTPException(
            status_code=409,
            detail="target %s is used by trigger %r; delete or repoint it first"
            % (target_id, used_by),
        )
    db.delete(target)
    db.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# Repos (git repo sync for sample packs)
# --------------------------------------------------------------------------- #

_REPO_AUTH_KINDS = ("none", "pat", "deploy_key")


@router.post("/repos", response_model=RepoCreated, status_code=201)
def create_repo(body: RepoCreate, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Register a git repo; the credential is Fernet-encrypted, never echoed.

    ``auth_kind`` selects how the credential is applied (none | pat | deploy_key).
    A per-repo ``webhook_secret`` is generated and returned once so the operator
    can configure the GitHub push webhook; it is not returned on later GETs.
    """
    if body.auth_kind not in _REPO_AUTH_KINDS:
        raise HTTPException(
            status_code=422,
            detail="auth_kind must be one of %s" % ", ".join(_REPO_AUTH_KINDS))
    if body.auth_kind in ("pat", "deploy_key") and not body.secret:
        raise HTTPException(
            status_code=422,
            detail="auth_kind %r requires a secret (write-only credential)" % body.auth_kind)

    secret_ct = None  # type: Optional[str]
    if body.secret:
        try:
            secret_ct = crypto.encrypt(body.secret)
        except crypto.CryptoError as exc:
            # Never surface the secret; only that encryption failed.
            raise HTTPException(
                status_code=500, detail="could not encrypt repo credential: %s" % exc)

    webhook_secret = secrets.token_hex(32)
    repo = Repo(
        url=body.url.strip(),
        auth_kind=body.auth_kind,
        secret_encrypted=secret_ct,
        default_ref=(body.default_ref or "main").strip() or "main",
        webhook_secret=webhook_secret,
        trusted_code=bool(body.trusted_code),
    )
    db.add(repo)
    db.commit()
    db.refresh(repo)
    log.info("registered repo %s (id=%s) auth=%s trusted_code=%s",
             repo.url, repo.id, repo.auth_kind, repo.trusted_code)
    out = _repo_view(repo, RepoCreated)
    out.webhook_secret = webhook_secret
    return out


@router.get("/repos", response_model=List[RepoOut])
def list_repos(db: Session = Depends(get_db)):
    # type: (...) -> Any
    """List repos (no credential fields by construction)."""
    repos = list(db.execute(select(Repo).order_by(Repo.id)).scalars().all())
    return [_repo_view(r, RepoOut) for r in repos]


@router.get("/repos/{repo_id}", response_model=RepoOut)
def get_repo(repo_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    repo = db.get(Repo, repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="unknown repo")
    return _repo_view(repo, RepoOut)


@router.delete("/repos/{repo_id}", status_code=204)
def delete_repo(repo_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Delete a repo (guarded when a pack it indexed is referenced by a spec).

    Packs indexed from the repo are removed with it, but only if none of them is
    referenced by a spec; otherwise the delete is refused so a running/defined
    job never loses its pack out from under it.
    """
    repo = db.get(Repo, repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="unknown repo")

    pack_ids = list(db.execute(
        select(Pack.id).where(Pack.repo_id == repo_id)).scalars().all())
    if pack_ids:
        ref = db.execute(
            select(Spec.id).where(Spec.pack_id.in_(pack_ids)).limit(1)
        ).scalars().first()
        if ref is None and _spec_referencing_extra_packs(db, pack_ids) is not None:
            ref = True  # referenced as a multi-pack extra: same guard applies
        if ref is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "repo %s has packs referenced by one or more specs; delete "
                    "those specs first" % repo_id),
            )
        trig = db.execute(
            select(Trigger.name).where(Trigger.pack_id.in_(pack_ids)).limit(1)
        ).scalars().first()
        if trig is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "repo %s has a pack used by trigger %r; delete or repoint "
                    "it first" % (repo_id, trig)),
            )
        for pack in db.execute(
                select(Pack).where(Pack.id.in_(pack_ids))).scalars().all():
            db.delete(pack)
    db.delete(repo)
    db.commit()
    return Response(status_code=204)


@router.post("/repos/{repo_id}/sync", response_model=RepoSyncResult)
def sync_repo_endpoint(repo_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Clone/fetch the repo and index its packs; returns the sync counts.

    Rejections: ``404`` unknown repo, ``502 sync_failed`` when git or indexing
    fails (the secret-free reason is stored on ``repo.sync_error`` and returned).
    """
    repo = db.get(Repo, repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="unknown repo")
    try:
        result = gitsync.sync_repo(db, repo)
    except gitsync.GitSyncError as exc:
        db.commit()  # persist repo.sync_error recorded by sync_repo
        raise HTTPException(
            status_code=502,
            detail={"error": "sync_failed", "detail": str(exc)})
    db.commit()
    return RepoSyncResult(**result)


@router.post("/hooks/github")
async def github_webhook(request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """GitHub push webhook: HMAC-verified, then resync the matching repo.

    Unauthenticated (no forward-auth): GitHub cannot present a LAN credential, so
    trust rests entirely on the per-repo HMAC signature over the raw body. The
    matching repo is found by ``webhook_secret`` (each repo has its own), and its
    delivery must carry a valid ``X-Hub-Signature-256``. A ``push`` event triggers
    a resync; other events are acknowledged and ignored. Never reveals whether a
    given secret exists (constant-time compare, uniform responses).
    """
    raw = await request.body()
    sig = request.headers.get("X-Hub-Signature-256", "")
    event = request.headers.get("X-GitHub-Event", "")

    repo = _match_webhook_repo(db, raw, sig)
    if repo is None:
        # Uniform 401 regardless of whether the signature was malformed or just
        # matched no repo: no oracle for probing secrets.
        raise HTTPException(status_code=401, detail="invalid or unrecognised signature")

    if event and event != "push":
        return {"ok": True, "ignored": event}

    try:
        result = gitsync.sync_repo(db, repo)
    except gitsync.GitSyncError as exc:
        db.commit()
        # 200 with an error field: the webhook was authentic; the sync failed.
        return {"ok": False, "repo_id": repo.id, "error": str(exc)}
    db.commit()
    log.info("webhook resynced repo %s at %s (%d packs)",
             repo.id, (result.get("head_sha") or "")[:12], result.get("packs_indexed", 0))
    return {"ok": True, "repo_id": repo.id, **result}


# --------------------------------------------------------------------------- #
# Packs
# --------------------------------------------------------------------------- #

@router.post("/packs", response_model=PackOut, status_code=201)
def register_pack(body: PackCreate, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Register and lint a local pack directory; set verified/lint_status."""
    source_path = body.source_path
    lint = bundles.lint_pack(source_path)
    pack = Pack(
        name=body.name,
        source_path=source_path,
        description=body.description,
        tags_json=[],
        engines_json=lint.engines,
        # A directory metric pack's validated metricgen becomes its builder config
        # (same downstream path as a UI-authored metric pack); None for others.
        builder_config_json=lint.metricgen,
        sourcetypes_json=lint.sourcetypes,
        stanza_count=lint.stanza_count,
        est_bytes_per_event=lint.est_bytes_per_event,
        declared_per_day_gb=lint.declared_per_day_gb,
        verified=lint.ok,
        lint_status="ok" if lint.ok else "error",
        lint_errors_json=lint.errors,
    )
    db.add(pack)
    db.commit()
    db.refresh(pack)
    log.info("registered pack %s (id=%s) lint=%s stanzas=%d",
             pack.name, pack.id, pack.lint_status, lint.stanza_count)
    return pack


@router.post("/packs/upload", response_model=PackOut, status_code=201)
async def upload_pack(
    file: UploadFile = File(...),
    name: Optional[str] = Form(default=None),
    description: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Upload a pack as a tarball/zip and register it like a directory pack.

    The no-git path: the archive (``.tar.gz``/``.tgz``/``.tar`` or ``.zip``,
    detected by content, not filename) is extracted with every guard in
    :mod:`server.packupload` — traversal, link, special-member and
    extraction-bomb defences, caps from the ``PACK_UPLOAD_*`` settings — into a
    persistent directory under ``PACK_UPLOAD_DIR``. The archive may be rooted at
    the pack itself or wrap it in a single top-level directory (how a customer
    tars a folder). The extracted directory then registers through the SAME
    path as ``POST /api/packs``: linted by ``bundles.lint_pack``, stored as a
    local Pack row whose ``source_path`` is the extracted directory, flowing
    into specs/bundles/runs identically.

    A pack that extracts cleanly but FAILS LINT is still registered
    (``lint_status=error``, run submits stay blocked — the same behaviour as
    ``POST /api/packs`` and the builtin-pack seeding) so the operator can read
    the lint errors in the response and on the pack card, rather than losing
    them to a 400. A structurally-bad upload — not an archive, a hostile
    member, over a cap, no recognisable pack root — is ``400
    pack_upload_rejected`` (or ``413`` for an oversized body) with an
    operator-facing reason, and leaves nothing on disk.

    Mutating, so the auth middleware requires operator+ (a viewer cannot write
    to the control-plane disk). ``name``/``description`` are optional form
    fields; a pack.yaml ``name``/``description`` fills whichever is omitted
    (falling back to the archive's directory name).
    """
    settings = get_settings()
    data = await _read_upload_capped(file, settings.pack_upload_max_archive_bytes)
    try:
        pack_dir = packupload.store_uploaded_pack(
            data, settings.pack_upload_dir,
            packupload.UploadLimits.from_settings(settings),
            name_hint=(name or "").strip() or None)
    except packupload.PackUploadError as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": "pack_upload_rejected", "detail": str(exc)})

    # Metadata + lint. Unlike register_pack (whose source_path an operator
    # already vetted), this content is untrusted: an unreadable pack.yaml /
    # stoker.json raises BundleError from the readers before the linter can
    # collect it as a lint error, so catch it here — remove the extracted
    # directory and reject with the reason, rather than 500ing and stranding
    # the files on disk.
    try:
        meta = gitsync.local_pack_metadata(pack_dir)
        lint = bundles.lint_pack(pack_dir)
    except bundles.BundleError as exc:
        _remove_uploaded_pack_dir(pack_dir)
        raise HTTPException(
            status_code=400,
            detail={"error": "pack_upload_rejected",
                    "detail": "pack metadata unreadable: %s" % exc})
    pack = Pack(
        name=(name or "").strip() or meta["name"],
        source_path=pack_dir,
        description=(description or "").strip() or meta["description"],
        tags_json=meta["tags"] or [],
        engines_json=lint.engines,
        # A directory metric pack's validated metricgen becomes its builder
        # config, exactly as in register_pack; None for others.
        builder_config_json=lint.metricgen,
        sourcetypes_json=lint.sourcetypes,
        stanza_count=lint.stanza_count,
        est_bytes_per_event=lint.est_bytes_per_event,
        declared_per_day_gb=lint.declared_per_day_gb,
        verified=lint.ok,
        lint_status="ok" if lint.ok else "error",
        lint_errors_json=lint.errors,
    )
    db.add(pack)
    db.commit()
    db.refresh(pack)
    log.info("uploaded pack %s (id=%s) -> %s lint=%s stanzas=%d",
             pack.name, pack.id, pack_dir, pack.lint_status, lint.stanza_count)
    # Mirror to the pack source when one is configured for writing, so a pack
    # uploaded here reaches the other instances pulling from it. Best effort:
    # a refused write must not fail the upload.
    packsource.publish_pack(pack, settings)
    return pack


@router.get("/pack-source", response_model=PackSourceInfo)
def get_pack_source():
    # type: (...) -> Any
    """Where packs are mirrored to and from, so the UI can say so.

    Mirroring already happened on every pack save when ``STOKER_PACK_SOURCE``
    and ``STOKER_PACK_SOURCE_WRITE`` were both set, but nothing in the product
    reported it, so an operator had no way to tell a configured push from a
    silent no-op. Read-only and credential-free (see
    :func:`server.packsource.describe`).
    """
    return PackSourceInfo(**packsource.describe())


@router.post("/packs/{pack_id}/publish", response_model=PackPublishResult)
def publish_pack_to_source(pack_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Push one pack to the configured pack source, now.

    The same export the Download button produces, under the same filename, so a
    key in the bucket and a file on an operator's disk are one artefact. Packs
    are already mirrored automatically when they are saved; this exists because
    "did that reach the bucket?" and "push this one again" had no answer in the
    UI, and because a pack that predates the source being configured would
    otherwise never be mirrored at all.

    ``409`` when no source is configured, or when it is configured read-only:
    both are configuration the operator must change, not a transient failure,
    and saying so is more use than a silent success.
    """
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="unknown pack")
    info = packsource.describe()
    if not info["configured"]:
        raise HTTPException(
            status_code=409,
            detail="no pack source is configured (set STOKER_PACK_SOURCE)")
    if info.get("error"):
        raise HTTPException(status_code=409, detail=info["error"])
    if not info["writable"]:
        raise HTTPException(
            status_code=409,
            detail="the pack source is read-only (set STOKER_PACK_SOURCE_WRITE=1)")
    key = packsource.publish_pack(pack, get_settings())
    if key is None:
        # publish_pack never raises, so an operator-initiated push has to turn
        # its None back into something the page can show.
        raise HTTPException(
            status_code=502,
            detail="the pack source refused the write; see the control-plane log")
    return PackPublishResult(published=True, key=key, location=info["location"])


@router.delete("/packs/{pack_id}", status_code=204)
def delete_pack(
    pack_id: int,
    remote: bool = Query(default=False, description=(
        "also remove the pack's archive from the pack source (STOKER_PACK_SOURCE); "
        "needs STOKER_PACK_SOURCE_WRITE=1")),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Delete a locally-registered pack (guarded when referenced by a spec).

    Exists primarily so an uploaded pack can be removed again. Follows the
    ``delete_repo`` guard: a pack referenced by any spec is refused (409) so a
    defined/running job never loses its pack out from under it. A repo-indexed
    pack is also refused — its lifecycle belongs to the repo (delete or resync
    the repo instead).

    The extracted directory is removed from disk ONLY when it lives inside the
    configured ``PACK_UPLOAD_DIR`` (checked by realpath containment). Any other
    ``source_path`` — an operator-registered directory, the builtin packs dir —
    is data this API never owned, so the row is deleted but the directory is
    left untouched (and a builtin pack simply re-registers at next boot).
    Already-built bundles are content-addressed and shared, so they stay.

    A builtin pack (one that lives under ``STOKER_BUILTIN_PACKS_DIR``) is
    refused too: it ships with the image and is re-registered at every boot,
    so a delete would only appear to work.

    ``?remote=true`` also removes ``<name>.tar.gz`` from the pack source.
    Without it a pack deleted here that is in the bucket comes straight back
    on the next boot, because the boot sync imports whatever is missing. The
    remote delete runs after the guards and BEFORE the local one, and a remote
    failure (502) leaves the local pack in place, so the two cannot drift
    apart in the direction that resurrects it. A source that is unset or
    read-only is a 409: configuration, not a transient failure. The response
    is then 200 with ``{"remote_key", "remote_existed"}`` so the page can say
    whether the archive was actually there.
    """
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="unknown pack")
    if pack.repo_id is not None:
        raise HTTPException(
            status_code=409,
            detail=("pack %s was indexed from repo %s; delete or resync that "
                    "repo instead" % (pack_id, pack.repo_id)),
        )
    ref = db.execute(
        select(Spec.id).where(Spec.pack_id == pack_id).limit(1)
    ).scalars().first()
    if ref is None and _spec_referencing_extra_packs(db, [pack_id]) is not None:
        ref = True  # referenced as a multi-pack extra: same guard applies
    if ref is not None:
        raise HTTPException(
            status_code=409,
            detail="pack %s is referenced by one or more specs; delete those first" % pack_id,
        )
    used_by = db.execute(
        select(Trigger.name).where(Trigger.pack_id == pack_id).limit(1)
    ).scalars().first()
    if used_by is not None:
        raise HTTPException(
            status_code=409,
            detail="pack %s is used by trigger %r; delete or repoint it first"
            % (pack_id, used_by),
        )
    if _is_builtin_pack(pack):
        raise HTTPException(
            status_code=409,
            detail=("pack %s ships with the image and is re-registered at every "
                    "boot, so it cannot be deleted" % pack_id),
        )
    result = None
    if remote:
        info = packsource.describe()
        if not info["configured"]:
            raise HTTPException(
                status_code=409,
                detail="no pack source is configured (set STOKER_PACK_SOURCE)")
        if info.get("error"):
            raise HTTPException(status_code=409, detail=info["error"])
        if not info["writable"]:
            raise HTTPException(
                status_code=409,
                detail="the pack source is read-only (set STOKER_PACK_SOURCE_WRITE=1)")
        try:
            key, existed = packsource.unpublish_pack(pack)
        except packsource.PackSourceError as exc:
            raise HTTPException(
                status_code=502,
                detail="%s; the local pack was kept" % exc)
        result = {"remote_key": key, "remote_existed": existed}
    _remove_uploaded_pack_dir(pack.source_path)
    db.delete(pack)
    db.commit()
    if result is not None:
        return JSONResponse(status_code=200, content=result)
    return Response(status_code=204)


@router.patch("/packs/{pack_id}", response_model=PackRenameOut)
def rename_pack(pack_id: int, body: PackRename, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Rename a pack. Its id, specs, runs and bundles are unchanged.

    Refused (409) for a repo pack (its name comes from the repo and returns on
    the next sync) and a builtin (re-registered from the image at boot), and
    when another pack already has the name. For a pack whose directory is in
    ``PACK_UPLOAD_DIR`` the name in ``pack.yaml`` and ``stoker-builder.json``
    is rewritten too, so a download or a bucket import carries the new name.

    When the pack source is writable the archive is republished under the new
    name and the old key removed (new first, so the pack is never missing
    from the bucket). A bucket that cannot follow does not undo the rename;
    the response's ``warning`` says what is left behind.
    """
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="unknown pack")
    if pack.repo_id is not None:
        raise HTTPException(
            status_code=409,
            detail=("pack %s was indexed from repo %s and takes its name from "
                    "there; rename it in the repo" % (pack_id, pack.repo_id)))
    if _is_builtin_pack(pack):
        raise HTTPException(
            status_code=409,
            detail=("pack %s ships with the image and is re-registered under its "
                    "own name at every boot, so it cannot be renamed" % pack_id))
    try:
        name = packrename.clean_name(body.name)
    except packrename.RenameError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    old_name = pack.name
    if name == old_name:
        return PackRenameOut(**_pack_out(pack).model_dump(), old_name=old_name)
    clash = db.execute(
        select(Pack.id).where(Pack.name == name, Pack.id != pack.id).limit(1)
    ).scalars().first()
    if clash is not None:
        raise HTTPException(
            status_code=409, detail="a pack named %r already exists (id %s)" % (name, clash))

    settings = get_settings()
    if packrename.owns_directory(pack, settings.pack_upload_dir):
        try:
            packrename.rewrite_pack_yaml(pack.source_path, name)
            packrename.rewrite_builder_config(pack.source_path, name)
        except (OSError, ValueError) as exc:
            db.rollback()
            raise HTTPException(
                status_code=500, detail="could not rewrite the pack's files: %s" % exc)
    pack.name = name
    db.commit()
    db.refresh(pack)
    log.info("renamed pack %s: %r -> %r", pack.id, old_name, name)
    remote = packrename.swap_remote(pack, old_name, settings)
    return PackRenameOut(**_pack_out(pack).model_dump(), old_name=old_name, **remote)


def _is_builtin_pack(pack):
    # type: (Pack) -> bool
    """True when the pack's directory is inside ``STOKER_BUILTIN_PACKS_DIR``."""
    root = (get_settings().builtin_packs_dir or "").strip()
    if not root or not pack.source_path or pack.repo_id is not None:
        return False
    root = os.path.realpath(root)
    real = os.path.realpath(pack.source_path)
    return real == root or real.startswith(root + os.sep)


async def _read_upload_capped(file, max_bytes):
    # type: (UploadFile, int) -> bytes
    """Read the upload body, refusing once it exceeds ``max_bytes`` (413).

    Reads in chunks and stops the moment the cap is crossed rather than
    trusting a Content-Length header (which a client can omit or understate),
    so an oversized body is bounded by the cap plus one chunk, never fully
    buffered. An empty body is a 400 (nothing to extract).
    """
    chunks = []  # type: List[bytes]
    total = 0
    while True:
        chunk = await file.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail={
                    "error": "pack_upload_too_large",
                    "detail": ("upload exceeds the %d-byte archive limit "
                               "(PACK_UPLOAD_MAX_ARCHIVE_BYTES)" % max_bytes),
                })
        chunks.append(chunk)
    if total == 0:
        raise HTTPException(
            status_code=400,
            detail={"error": "pack_upload_rejected", "detail": "empty upload"})
    return b"".join(chunks)


def _remove_uploaded_pack_dir(source_path):
    # type: (Optional[str]) -> None
    """Remove a pack directory from disk iff it is an uploaded one.

    Containment by realpath: only a directory strictly INSIDE the configured
    ``PACK_UPLOAD_DIR`` is removed (never the upload dir itself, never a path
    merely symlinked to look like one). Everything else — builtin packs,
    operator-registered directories, a metric pack's ``builder://`` sentinel —
    is not this API's to delete. Best-effort: a failed rmtree logs and moves on
    (the row delete still proceeds; a leftover directory is inert).
    """
    if not source_path:
        return
    upload_root = os.path.realpath(get_settings().pack_upload_dir)
    real = os.path.realpath(source_path)
    if not real.startswith(upload_root + os.sep):
        return
    if os.path.isdir(real):
        try:
            shutil.rmtree(real)
        except OSError as exc:  # pragma: no cover - defensive
            log.warning("could not remove uploaded pack dir %s: %s", real, exc)


@router.get("/packs", response_model=List[PackOut])
def list_packs(
    repo: Optional[int] = Query(default=None, description="filter to packs indexed from this repo id"),
    repo_id: Optional[int] = Query(default=None, description="alias of 'repo'"),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """List packs, optionally filtered to those indexed from a given repo.

    The filter accepts either ``?repo=<id>`` or its alias ``?repo_id=<id>``
    (``repo`` wins when both are supplied).
    """
    filter_repo = repo if repo is not None else repo_id
    stmt = select(Pack)
    if filter_repo is not None:
        stmt = stmt.where(Pack.repo_id == filter_repo)
    stmt = stmt.order_by(Pack.id)
    return [_pack_out(p) for p in db.execute(stmt).scalars().all()]


def _pack_out(pack):
    # type: (Pack) -> PackOut
    """A pack as the API shows it, flagged builtin so the UI can hide Delete."""
    return PackOut.model_validate(pack).model_copy(
        update={"builtin": _is_builtin_pack(pack),
                "replay_stanzas": _pack_replay_stanzas(pack.source_path)})


@router.get("/packs/{pack_id}", response_model=PackOut)
def get_pack(pack_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="unknown pack")
    return _pack_out(pack)


@router.get("/packs/{pack_id}/export")
def export_pack(
    pack_id: int,
    include_dataset: bool = Query(
        default=True,
        description="embed a rawreplay dataset_url payload so the export needs no "
                    "network on the receiving instance"),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Download a pack as a ``.tar.gz`` that another instance can upload.

    The mirror of ``POST /api/packs/upload``: the archive is rooted at a single
    directory named after the pack and carries its source files (``pack.yaml``,
    ``default/eventgen.conf``, ``samples/``, ``stoker.json``, a rawreplay
    dataset and — so a builder pack stays editable on the far side —
    ``stoker-builder.json``). Reproducible, so re-exporting an unchanged pack
    gives identical bytes.

    Works for every kind of pack: a local or uploaded directory, a repo-synced
    pack (materialised at its pinned SHA, so the export matches what its runs
    use, not the branch head) and a UI-authored metric pack (whose archive is
    synthesised from its builder config, since it has no directory).

    ``include_dataset`` (default true) fetches a rawreplay ``dataset_url`` here
    and embeds it, which is what makes such a pack replay on an air-gapped
    instance; ``false`` skips the fetch for a quick metadata-only copy. A pack
    whose dataset is already a local file always carries it either way. The
    response headers report the outcome (``X-Stoker-Pack-Name``,
    ``X-Stoker-Export-Members``, ``X-Stoker-Dataset-Embedded``).

    Read-only, so the auth gate allows viewer+. ``409 pack_export_failed`` when
    the pack has no directory on this control plane (a repo pack whose clone is
    gone), its dataset cannot be fetched, or the export would exceed the
    ``PACK_UPLOAD_MAX_*`` limits the receiving instance enforces.
    """
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="unknown pack")
    settings = get_settings()
    try:
        pack_dir = _resolve_pack_dir_for_export(pack)
        if pack_dir is None:
            result = packexport.export_metric_pack_bytes(
                pack.name, pack.builder_config_json or {},
                description=pack.description,
                tags=pack.tags_json if isinstance(pack.tags_json, list) else None,
                settings=settings)
        else:
            result = packexport.export_pack_bytes(
                pack_dir, pack.name, include_dataset=include_dataset, settings=settings)
    except (packexport.PackExportError, gitsync.GitSyncError) as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "pack_export_failed", "detail": str(exc)})
    return Response(
        content=result.data,
        media_type="application/gzip",
        headers={
            "Content-Disposition": 'attachment; filename="%s"' % result.filename,
            "Content-Length": str(len(result.data)),
            "X-Stoker-Pack-Name": packexport.safe_basename(pack.name),
            "X-Stoker-Export-Members": str(result.members),
            "X-Stoker-Dataset-Embedded": "true" if result.dataset_embedded else "false",
        },
    )


def _resolve_pack_dir_for_export(pack):
    # type: (Pack) -> Optional[str]
    """The pack's directory for export, or None for a directory-less metric pack.

    A repo-synced pack is materialised at its pinned ``indexed_sha`` (the same
    tree its bundles are built from). A metric pack authored in the UI has only
    a ``builder://`` sentinel path and its builder config, so it has no
    directory and the caller synthesises the archive instead.
    """
    if pack.repo_id is not None and pack.repo is not None:
        return gitsync.resolve_pack_dir(pack.repo, pack)
    if pack.source_path and os.path.isdir(pack.source_path):
        return pack.source_path
    if pack.builder_config_json is not None:
        return None
    raise packexport.PackExportError(
        "the pack directory %r is not on this control plane; nothing to export"
        % (pack.source_path or ""))


@router.get("/packs/{pack_id}/preview", response_model=PackPreview)
def preview_pack(pack_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Return stanza names plus the first 10 sample lines per stanza."""
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="unknown pack")
    # A metric pack (UI-authored builder config) has no eventgen source directory
    # and no stanzas/samples; the metric builder owns its own preview. Return an
    # empty, ok preview rather than linting a non-existent directory.
    if pack.builder_config_json is not None:
        errors = bundles.lint_metrics_config(pack.builder_config_json)
        return PackPreview(stanzas=[], sample_lines={},
                           lint_status="ok" if not errors else "error",
                           lint_errors=errors)
    lint = bundles.lint_pack(pack.source_path)
    sample_lines = _preview_sample_lines(pack.source_path, lint.stanzas)
    return PackPreview(
        stanzas=lint.stanzas,
        sample_lines=sample_lines,
        lint_status="ok" if lint.ok else "error",
        lint_errors=lint.errors,
    )


@router.get("/packs/{pack_id}/preview_run", response_model=PackPreviewRun)
def preview_run_pack(
    pack_id: int,
    n: int = Query(default=preview.PREVIEW_N_DEFAULT, description="events to render"),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Render ``n`` sample events from a pack in-process (no fleet, no HEC).

    A lightweight preview for pack authoring and the wizard: cycles the pack's
    sample lines and applies the common token replacements (timestamp / ipv4 /
    integer) the worker's engine would. Side-effect-free (no network, no
    subprocess); ``n`` is clamped to a sane maximum. Reads only inside the pack
    directory (a sample/mvfile token that would escape the pack root is refused).
    """
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="unknown pack")
    # Metric packs have no eventgen samples to render; use the metric builder's
    # own preview (/api/metric-packs/preview) instead of this eventgen renderer.
    if pack.builder_config_json is not None:
        return PackPreviewRun(events=[])
    events = preview.preview_pack(pack.source_path, n=n)
    return PackPreviewRun(events=events)


# --------------------------------------------------------------------------- #
# Fleets
# --------------------------------------------------------------------------- #

# The only config_json keys a GET may expose: addressing, never credentials.
# The EKS fleet design stores (Fernet-encrypted) access keys in config_json;
# even ciphertext stays server-side, so this is an allowlist, not a denylist.
_FLEET_CONFIG_PUBLIC_KEYS = (
    "namespace", "kube_context", "context", "in_cluster", "node_selector",
    "tolerations",  # placement, not a credential: operators should see it
    "resources",    # worker pod sizing: plain quantities, never credentials
    "portainer_endpoint", "portainer_host", "verify_tls",
    # Per-fleet ceiling overrides: plain numbers, never credentials, and the
    # wizard benefits from seeing that a fleet carries its own bounds.
    "max_eps_per_worker", "max_gb_day_per_worker",
)


@router.get("/fleets", response_model=List[FleetOut])
def list_fleets(db: Session = Depends(get_db)):
    # type: (...) -> Any
    """List registered fleets (the names a spec's ``fleet`` field resolves to).

    The UI feeds its fleet picker from this, so the choices always match what
    the control plane can actually launch on. ``config`` is redacted to the
    addressing allowlist. ``ceilings`` is each engine's EFFECTIVE per-worker
    ceiling on this fleet (built-in table + env config + the fleet's own
    override), so the wizard's live arithmetic uses the same numbers the
    submit guard will enforce.
    """
    settings = get_settings()
    fleets = db.execute(select(Fleet).order_by(Fleet.id)).scalars().all()
    out = []
    for fleet in fleets:
        cfg = {k: v for k, v in (fleet.config_json or {}).items()
               if k in _FLEET_CONFIG_PUBLIC_KEYS and v is not None}
        effective = {
            engine: ceilings.resolve_ceilings(
                engine, settings=settings, fleet_config=fleet.config_json or {})
            for engine in ceilings.CEILINGS
        }
        out.append(FleetOut(
            id=fleet.id, name=fleet.name, driver=fleet.driver,
            config=cfg or None, ceilings=effective, created_at=fleet.created_at))
    return out


# --------------------------------------------------------------------------- #
# Specs
# --------------------------------------------------------------------------- #

@router.post("/specs", response_model=SpecOut, status_code=201)
def create_spec(body: SpecCreate, db: Session = Depends(get_db)):
    # type: (...) -> Any
    primary = _require_pack(db, body.pack_id)
    _require_target(db, body.target_id)
    _validate_rate(body.rate_mode, body.rate_value)
    if body.workers < 1:
        raise HTTPException(status_code=422, detail="workers must be >= 1")
    # Multi-pack: normalise the extra ids (dedupe, drop the primary, every id
    # must exist) and gate the merge up front — only eventgen packs merge, so
    # the operator learns at save time, not at launch. Submit re-checks (pack
    # contents can change under a repo resync between save and run).
    extra_pack_ids = _clean_extra_pack_ids(db, body.pack_id, body.extra_pack_ids)
    if extra_pack_ids:
        _multi_pack_guard(db, body.engine, [primary]
                          + [db.get(Pack, pid) for pid in extra_pack_ids])
    spec = Spec(
        name=body.name,
        pack_id=body.pack_id,
        extra_pack_ids_json=extra_pack_ids,
        target_id=body.target_id,
        ref=body.ref,
        engine=body.engine,
        overrides_json=body.overrides or None,
        rate_mode=body.rate_mode,
        rate_value=body.rate_value,
        interval_s=body.interval_s,
        workers=body.workers,
        duration_s=body.duration_s,
        fleet=body.fleet,
        strict_release=body.strict_release,
        driver_opts_json=body.driver_opts or None,
        eventgen_impl=body.eventgen_impl,
        fast_envelope=body.fast_envelope,
        rate_shape=body.rate_shape,
    )
    db.add(spec)
    db.commit()
    db.refresh(spec)
    log.info("created spec %s (id=%s) pack=%s target=%s workers=%d",
             spec.name, spec.id, spec.pack_id, spec.target_id, spec.workers)
    return spec


@router.get("/specs", response_model=List[SpecOut])
def list_specs(db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Every spec, each with how many runs it has and its latest run."""
    specs = list(db.execute(select(Spec).order_by(Spec.id)).scalars().all())
    return _with_run_summary(db, specs)


def _with_run_summary(db, specs):
    # type: (Session, List[Spec]) -> List[SpecOut]
    """``SpecOut`` for each spec with ``run_count`` and ``last_run`` filled.

    Two queries however many specs (a count per spec, then the newest run per
    spec), not one per row. Run ids only increase, so the highest id is the
    most recently launched run.
    """
    ids = [s.id for s in specs]
    if not ids:
        return []
    counts = dict(db.execute(
        select(Run.spec_id, func.count(Run.id))
        .where(Run.spec_id.in_(ids)).group_by(Run.spec_id)).all())
    newest = select(Run.spec_id, func.max(Run.id).label("rid")) \
        .where(Run.spec_id.in_(ids)).group_by(Run.spec_id).subquery()
    latest = {r.spec_id: r for r in db.execute(
        select(Run).join(newest, Run.id == newest.c.rid)).scalars().all()}
    out = []
    for spec in specs:
        item = SpecOut.model_validate(spec)
        item.run_count = int(counts.get(spec.id, 0))
        run = latest.get(spec.id)
        if run is not None:
            item.last_run = SpecLastRun.model_validate(run, from_attributes=True)
        out.append(item)
    return out


@router.get("/specs/{spec_id}", response_model=SpecOut)
def get_spec(spec_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    spec = db.get(Spec, spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown spec")
    return _with_run_summary(db, [spec])[0]


@router.get("/specs/{spec_id}/export")
def export_spec(spec_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Export a spec as a reproducible ``POST /api/specs`` request, for CI/CD.

    Returns three things: ``spec`` (exactly a ``SpecCreate`` body that recreates
    this spec, minimal — None fields dropped so the endpoint's own defaults
    apply), ``references`` (the pack and target by id **and** name, so the body
    can be remapped when replaying into another Stoker where ids differ), and
    ``curl`` (a ready-to-run command using ``$STOKER_URL`` / ``$STOKER_TOKEN``).
    No secrets: the target's HEC token stays server-side, so recreate the target
    separately (``POST /api/targets``) and map its id.
    """
    spec = db.get(Spec, spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown spec")

    body = {
        "name": spec.name,
        "pack_id": spec.pack_id,
        "target_id": spec.target_id,
        "ref": spec.ref,
        "engine": spec.engine,
        "rate_mode": spec.rate_mode,
        "rate_value": spec.rate_value,
        "interval_s": spec.interval_s,
        "workers": spec.workers,
        "duration_s": spec.duration_s,
        "fleet": spec.fleet,
        "strict_release": spec.strict_release,
        "extra_pack_ids": spec.extra_pack_ids_json or None,
        "overrides": spec.overrides_json or None,
        "driver_opts": spec.driver_opts_json or None,
        "eventgen_impl": spec.eventgen_impl,
        "fast_envelope": spec.fast_envelope,
        "rate_shape": spec.rate_shape,
    }
    body = {k: v for k, v in body.items() if v is not None}

    pack = db.get(Pack, spec.pack_id)
    target = db.get(Target, spec.target_id)
    references = {
        "pack": {"id": spec.pack_id, "name": pack.name if pack else None},
        "target": {"id": spec.target_id, "name": target.name if target else None},
    }
    if spec.extra_pack_ids_json:
        references["extra_packs"] = [
            {"id": pid, "name": (p.name if (p := db.get(Pack, pid)) else None)}
            for pid in spec.extra_pack_ids_json]

    payload = json.dumps(body, separators=(",", ":"))
    curl = (
        'curl -sS -X POST "$STOKER_URL/api/specs" '
        '-H "Authorization: Bearer $STOKER_TOKEN" '
        '-H "Content-Type: application/json" '
        "-d '%s'" % payload.replace("'", "'\\''")
    )
    return {"spec": body, "references": references, "curl": curl}


@router.get("/specs/{spec_id}/estimate", response_model=SpecEstimate)
def estimate_spec(spec_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Per-worker share, pct of ceiling, approx eps/gb and an ok bool.

    The ceilings are resolved exactly as the submit guard resolves them
    (engine table + env config + the spec's fleet override), so what this
    view shows is what ``POST /specs/{id}/run`` will enforce.
    """
    spec = db.get(Spec, spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown spec")
    pack = db.get(Pack, spec.pack_id)
    # A multi-pack spec estimates against the MERGED bytes/event (the same
    # number the submit guard uses), so the view and the gate never disagree.
    bytes_per_event = _spec_bytes_per_event(db, spec, pack)
    fleet_row = db.execute(
        select(Fleet).where(Fleet.name == spec.fleet)).scalars().first()
    resolved = ceilings.resolve_ceilings(
        spec.engine, settings=get_settings(),
        fleet_config=fleet_row.config_json if fleet_row is not None else None,
        impl=spec.eventgen_impl)
    return _estimate(spec, bytes_per_event, resolved)


@router.post("/specs/{spec_id}/backfill_estimate", response_model=BackfillEstimate)
def backfill_estimate(spec_id: int, body: BackfillEstimateRequest,
                      db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Size a would-be backfill run (events, ~time, bytes) without launching it."""
    spec = db.get(Spec, spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown spec")
    pack = db.get(Pack, spec.pack_id)
    series = 0
    pack_res = None
    if pack is not None and pack.builder_config_json is not None:
        series = bundles.metrics_series_count(pack.builder_config_json)
        pack_res = (pack.builder_config_json or {}).get("resolution_s")
    bpe = _spec_bytes_per_event(db, spec, pack)
    live_eps = lifecycle.backfill_density_eps(spec.rate_mode, spec.rate_value, bpe)
    res = body.resolution_s or pack_res
    try:
        plan = lifecycle.plan_backfill(spec.engine, series, live_eps, body.window_s,
                                       res, body.cap_eps, time.time(),
                                       settings=get_settings(),
                                       start_s=body.start_s, end_s=body.end_s)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={
            "error": "bad_backfill_window", "detail": str(exc)})
    skipped = []  # type: List[str]
    if pack is not None and spec.engine != "metrics":
        skipped = _backfill_replay_check(spec, pack)
    return BackfillEstimate(
        engine=spec.engine,
        skipped_stanzas=skipped,
        events=plan["events"],
        bytes=int(plan["events"] * bpe) if bpe else None,
        seconds=round(plan["seconds"], 1),
        cap_eps=plan["cap_eps"],
        deliver_eps=plan["deliver_eps"],
        series=series if spec.engine == "metrics" else None,
        warning=("Re-running a backfill appends duplicate points; mstats will "
                 "double-count. Run once, or clear the window first."),
        density_eps=round(plan["density_eps"], 3),
        detail=(None if live_eps is not None or spec.engine == "metrics"
                or spec.rate_mode == "count_interval" else
                "this pack's bytes per event is unknown, so the GB/day rate cannot "
                "be turned into a density: the history is written at the delivery "
                "rate instead"),
    )


@router.put("/specs/{spec_id}", response_model=SpecOut)
def update_spec(spec_id: int, body: SpecUpdate, db: Session = Depends(get_db)):
    # type: (...) -> Any
    spec = db.get(Spec, spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown spec")
    data = body.model_dump(exclude_unset=True)
    if "pack_id" in data and data["pack_id"] is not None:
        _require_pack(db, data["pack_id"])
    if "target_id" in data and data["target_id"] is not None:
        _require_target(db, data["target_id"])
    # Resolve the effective rate mode/value after the patch for validation.
    new_mode = data.get("rate_mode", spec.rate_mode)
    new_value = data.get("rate_value", spec.rate_value)
    _validate_rate(new_mode, new_value)
    if "workers" in data and data["workers"] is not None and data["workers"] < 1:
        raise HTTPException(status_code=422, detail="workers must be >= 1")

    # Multi-pack: normalise a supplied extra list against the EFFECTIVE primary
    # (the patched pack_id when the same request changes it) and re-gate the
    # merge against the effective engine. ``[]`` clears back to single-pack;
    # an omitted field leaves the stored set unchanged.
    effective_primary = data.get("pack_id") or spec.pack_id
    if "extra_pack_ids" in data:
        data["extra_pack_ids"] = _clean_extra_pack_ids(
            db, effective_primary, data["extra_pack_ids"])
    elif "pack_id" in data and spec.extra_pack_ids_json:
        # The primary changed under a stored extra list: re-normalise so the
        # new primary is never also listed as an extra (a double-merge).
        data["extra_pack_ids"] = _clean_extra_pack_ids(
            db, effective_primary, spec.extra_pack_ids_json)
    effective_extras = data.get("extra_pack_ids", spec.extra_pack_ids_json)
    if effective_extras:
        _multi_pack_guard(db, data.get("engine", spec.engine),
                          [db.get(Pack, effective_primary)]
                          + [_require_pack(db, pid) for pid in effective_extras])

    # Map schema field names to their ORM ``*_json`` columns where they differ.
    column_aliases = {
        "overrides": "overrides_json",
        "driver_opts": "driver_opts_json",
        "extra_pack_ids": "extra_pack_ids_json",
    }
    for key, value in data.items():
        setattr(spec, column_aliases.get(key, key), value)
    db.commit()
    db.refresh(spec)
    return _with_run_summary(db, [spec])[0]


@router.delete("/specs/{spec_id}", status_code=204)
def delete_spec(spec_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    spec = db.get(Spec, spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown spec")
    ref = db.execute(
        select(Run.id).where(Run.spec_id == spec_id).limit(1)
    ).scalars().first()
    if ref is not None:
        raise HTTPException(
            status_code=409,
            detail="spec %s has runs; delete or retain them (runs reference the spec)" % spec_id,
        )
    db.delete(spec)
    db.commit()
    return Response(status_code=204)


def _actor(request):
    # type: (Request) -> str
    """The resolved caller for the audit trail (a username or 'token:<name>',
    stashed by the auth middleware). Falls back to 'operator' when absent (the
    bootstrap window or STOKER_AUTH_DISABLED), so attribution degrades safely."""
    return getattr(request.state, "actor", None) or "operator"


@router.post("/specs/{spec_id}/run", response_model=RunCreated, status_code=201)
def run_spec(spec_id: int, body: RunLaunch, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Validate + snapshot + bundle + apportion + provision a spec into a run.

    Rejections per the contract:
    ``422 slice_exceeds_ceiling{suggested_workers}``,
    ``422 multi_pack_engine_unsupported`` (a multi-pack spec whose packs
    cannot merge — only eventgen packs can),
    ``409 target_unhealthy``, ``409 target_cap_exceeded{headroom_gb_day}``,
    ``409 replay_single_worker``. On success ``201 {run_id, state}``.
    """
    spec = db.get(Spec, spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown spec")
    target = db.get(Target, spec.target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="spec target no longer exists")
    pack = db.get(Pack, spec.pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="spec pack no longer exists")
    # Multi-pack spec: load every extra pack (the run merges them with the
    # primary into one bundle). A vanished extra is the same operator problem
    # as a vanished primary, so it gets the same 404 shape.
    extra_packs = []  # type: List[Pack]
    for extra_id in (spec.extra_pack_ids_json or []):
        extra = db.get(Pack, extra_id)
        if extra is None:
            raise HTTPException(
                status_code=404,
                detail="spec extra pack %s no longer exists" % extra_id)
        extra_packs.append(extra)
    all_packs = [pack] + extra_packs

    bytes_per_event = pack.est_bytes_per_event

    # --- Submit-time validation gates (order: cheap/local first) ----------- #

    # 1. Lint ok: every referenced pack must currently lint clean (a stale/
    #    broken pack is a hard stop; 422 with the lint errors so the operator
    #    can fix it). A UI-authored metrics pack has no source directory; lint
    #    its stored config. Extra packs' errors are labelled per pack.
    if pack.builder_config_json is not None:
        lint_errors = bundles.lint_metrics_config(pack.builder_config_json)
    else:
        lint_errors = bundles.lint_pack(pack.source_path).errors
    for extra in extra_packs:
        if extra.builder_config_json is not None:
            extra_errors = bundles.lint_metrics_config(extra.builder_config_json)
        else:
            extra_errors = bundles.lint_pack(extra.source_path).errors
        lint_errors.extend("pack %r: %s" % (extra.name, e) for e in extra_errors)
    if lint_errors:
        raise HTTPException(
            status_code=422,
            detail={"error": "pack_lint_failed", "errors": lint_errors},
        )

    # 1b. Engine/pack consistency: a rawreplay spec needs a rawreplay pack (its
    #     bundle must carry the replay config the worker reads); running the
    #     rawreplay engine against a plain eventgen pack would fail at the worker.
    #     An eventgen spec against a rawreplay pack that ships an eventgen-fallback
    #     conf is allowed (the pack lints as eventgen-runnable too).
    if (spec.engine or "").strip() == bundles.RAWREPLAY_ENGINE \
            and not bundles.is_rawreplay_pack(pack.source_path):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "engine_pack_mismatch",
                "detail": (
                    "spec engine is 'rawreplay' but pack %s is not a rawreplay "
                    "pack (no replay config); use a pack that declares "
                    "engine: rawreplay with a dataset" % pack.id),
            },
        )

    # 1c. Metrics engine/pack consistency. A metrics pack (UI-authored builder
    #     config) must run under the metrics engine (its bundle ships only a stub
    #     eventgen.conf), and the metrics engine needs a metrics pack (it reads a
    #     metricgen config). The metrics engine is also engine-paced, so it
    #     requires count_interval pacing (an eps/per_day_gb bucket would throttle
    #     the fixed-resolution grid).
    is_metrics_pack = pack.builder_config_json is not None
    is_metrics_spec = (spec.engine or "").strip() == bundles.METRICS_ENGINE
    if is_metrics_spec and not is_metrics_pack:
        raise HTTPException(
            status_code=422,
            detail={"error": "engine_pack_mismatch",
                    "detail": "spec engine is 'metrics' but pack %s is not a "
                              "metrics pack (no metricgen config)" % pack.id})
    if is_metrics_pack and not is_metrics_spec:
        raise HTTPException(
            status_code=422,
            detail={"error": "engine_pack_mismatch",
                    "detail": "pack %s is a metrics pack; the spec engine must be "
                              "'metrics'" % pack.id})
    if is_metrics_spec and spec.rate_mode != "count_interval":
        raise HTTPException(
            status_code=422,
            detail={"error": "metrics_rate_mode",
                    "detail": "the metrics engine is engine-paced; use "
                              "rate_mode 'count_interval' (interval = resolution)"})

    # 1c2. Multi-pack merge guard: only eventgen packs merge into one bundle.
    #      rawreplay is a single dataset forced to one worker, metrics packs
    #      are synthesised from a builder config, and a `mode = replay` stanza
    #      is engine-paced — none of them has a mergeable stanza+samples shape.
    #      Re-checked here (not just at spec save) because a repo resync can
    #      change a pack's engine between save and launch. With the merge
    #      admitted, the merged bytes/event estimate replaces the primary
    #      pack's for the ceiling and target-cap arithmetic below.
    if extra_packs:
        _multi_pack_guard(db, spec.engine, all_packs)
        merged_bpe = bundles.merged_est_bytes_per_event(
            [p.source_path for p in all_packs])
        if merged_bpe is not None:
            bytes_per_event = merged_bpe

    # 1d. In-process fleet constraints. Workers on an ``inprocess`` fleet run
    #     INSIDE the control-plane container (no isolation), so two extra gates
    #     apply: a hard worker cap (they share the control plane's CPU/memory)
    #     and an unconditional custom-code deny — a pack shipping ``bin/`` or a
    #     ``generator =`` stanza would execute arbitrary Python in the control
    #     plane itself, so ``trusted_code`` does NOT override here. The fleet
    #     row is fetched once and reused for the resolve error shape below.
    fleet_row = db.execute(
        select(Fleet).where(Fleet.name == spec.fleet)).scalars().first()
    if fleet_row is not None and fleet_row.driver == "inprocess":
        cfg = fleet_row.config_json or {}
        settings = get_settings()
        max_workers = int(cfg.get("max_workers") or settings.inprocess_max_workers)
        if spec.workers > max_workers:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "inprocess_worker_cap",
                    "max_workers": max_workers,
                    "detail": (
                        "the in-process fleet runs workers inside the control-"
                        "plane container and is capped at %d worker(s); use at "
                        "most %d, or a swarm/k8s fleet for larger runs"
                        % (max_workers, max_workers)),
                },
            )
        code_errors = []  # type: List[str]
        for code_pack in all_packs:
            if code_pack.builder_config_json is None:
                code_errors.extend(
                    gitsync.custom_code_errors(code_pack.source_path))
        if code_errors:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "inprocess_custom_code_denied",
                    "errors": code_errors,
                    "detail": (
                        "this pack carries custom code, which never runs on "
                        "the in-process fleet (it would execute inside the "
                        "control plane, trusted_code or not); use a "
                        "container-isolated fleet (swarm/k8s)"),
                },
            )

    # 2. replay-single-worker: replay is engine-paced and the control plane
    #    guarantees workers = 1. This covers an eventgen pack with a
    #    ``mode = replay`` stanza AND a rawreplay (Piston) spec/pack, which
    #    replays a whole dataset and cannot be rate-sharded.
    if _is_replay_run(spec, pack) and spec.workers != 1:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "replay_single_worker",
                "detail": (
                    "this is a replay run (rawreplay engine or a replay stanza); "
                    "replay runs must use exactly 1 worker"),
                "workers": spec.workers,
            },
        )

    # 3. Ceiling: apportion the rate across workers and check the per-worker
    #    share against the RESOLVED engine ceiling (built-in table + env config
    #    + this fleet's config_json override — the same resolution the estimate
    #    view uses, so the wizard and this guard can never disagree). Over ->
    #    422 with suggested_workers.
    per_worker = _per_worker_share(spec.rate_mode, spec.rate_value, spec.workers)
    resolved_ceilings = ceilings.resolve_ceilings(
        spec.engine, settings=get_settings(),
        fleet_config=fleet_row.config_json if fleet_row is not None else None,
        impl=spec.eventgen_impl)
    check = ceilings.check_slice(
        spec.rate_mode, per_worker, bytes_per_event=bytes_per_event,
        engine=spec.engine, ceilings=resolved_ceilings)
    if not check.ok:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "slice_exceeds_ceiling",
                "suggested_workers": check.suggested_workers,
                "limiting_factor": check.limiting_factor,
                "detail": check.detail,
            },
        )

    # 3b. Sharding: every requested worker must actually receive work. The
    #     metrics series stride and the count_interval largest-remainder split
    #     both leave surplus workers with nothing (healthy, heartbeating,
    #     0 EPS forever), so an over-provisioned fleet is rejected up front.
    shard = sharding.check_sharding(
        spec.engine, spec.rate_mode, spec.workers,
        metrics_config=pack.builder_config_json,
        pack_dir=pack.source_path if pack.builder_config_json is None else None,
        # A multi-pack run merges the stanza sets, so the count_interval
        # prediction must scan the union of the packs' declared counts.
        pack_dirs=[p.source_path for p in all_packs] if extra_packs else None)
    if not shard.ok:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "workers_exceed_shardable_work",
                "suggested_workers": shard.suggested_workers,
                "active_workers": shard.active_workers,
                "limiting_factor": shard.limiting_factor,
                "detail": shard.detail,
            },
        )

    # 4. Per-target concurrent-GB cap: the sum of this run's GB/day plus the
    #    GB/day of the target's already-active runs must fit under the cap.
    headroom = _target_headroom_gb_day(db, target, spec, bytes_per_event)
    if headroom is not None and headroom < 0:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "target_cap_exceeded",
                "headroom_gb_day": round(headroom, 3),
                "detail": (
                    "target %s concurrent GB/day cap of %.3f would be exceeded"
                    % (target.name, target.max_concurrent_gb_day)
                ),
            },
        )

    # 5. Target health: a red target blocks (unknown/amber pass; the operator
    #    can pre-flight with /targets/{id}/test). This is last so cheaper local
    #    rejections happen first.
    if target.health_state == _HEALTH_RED:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "target_unhealthy",
                "health_state": target.health_state,
                "detail": target.health_detail or "target last probed unhealthy",
            },
        )

    # --- Provision (delegates to the Core lifecycle) ----------------------- #
    backfill = None
    _has_range = (body.backfill_start_s is not None
                  and body.backfill_end_s is not None)
    backfill_skipped = []  # type: List[str]
    if (body.backfill_window_s and body.backfill_window_s > 0) or _has_range:
        if spec.engine != "metrics":
            backfill_skipped = _backfill_replay_check(spec, pack)
        backfill = {"window_s": body.backfill_window_s,
                    "start_s": body.backfill_start_s,
                    "end_s": body.backfill_end_s,
                    "resolution_s": body.backfill_resolution_s,
                    "cap_eps": body.backfill_cap_eps,
                    # How a GB/day spec's rate becomes the history's density.
                    "bytes_per_event": bytes_per_event}
        # A backfill does NOT deliver at the spec's rate, so the ceiling check
        # above (which uses spec.rate_value) says nothing about it. Check the
        # rate it will actually send at, which is what lets the delivery cap be
        # raised above its default for a fleet that can take it.
        deliver_eps = float(
            body.backfill_cap_eps
            or getattr(get_settings(), "backfill_cap_eps", None)
            or lifecycle.DEFAULT_BACKFILL_CAP_EPS)
        bf_check = ceilings.check_slice(
            "eps", _per_worker_share("eps", deliver_eps, spec.workers),
            bytes_per_event=bytes_per_event, engine=spec.engine,
            ceilings=resolved_ceilings)
        if not bf_check.ok:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "backfill_exceeds_ceiling",
                    "detail": ("a backfill delivering %g eps across %d worker(s) "
                               "exceeds this engine's per-worker ceiling; lower "
                               "backfill_cap_eps or add workers"
                               % (deliver_eps, spec.workers)),
                    "deliver_eps": deliver_eps,
                    "suggested_workers": bf_check.suggested_workers,
                    "limiting_factor": bf_check.limiting_factor,
                },
            )

    # Resolve the spec's fleet NAME through the fleets table (falling back to a
    # cache-registered or bare driver name), so named fleets ("swarm-local",
    # "k8s-local", "eks") launch with their configured driver. A failure here is
    # the operator's to fix -> 422: "unknown_fleet" when no such fleet exists,
    # "fleet_unavailable" when the fleet exists but its driver refuses to build
    # (e.g. the in-process fleet disabled, or its worker source missing).
    try:
        driver = lifecycle.resolve_fleet_driver(db, spec.fleet)
    except DriverError as exc:
        code = "fleet_unavailable" if fleet_row is not None else "unknown_fleet"
        raise HTTPException(
            status_code=422,
            detail={"error": code, "fleet": spec.fleet, "detail": str(exc)},
        )
    try:
        run = lifecycle.provision_run(
            db, spec, driver, overrides=body.overrides,
            started_by=_actor(request), backfill=backfill)
    except DriverError as exc:
        # The fleet could not be materialised (e.g. Portainer unreachable / a
        # swarm fleet with no PORTAINER_HOST). provision_run has already moved the
        # run to FAILED (end_reason=provision-failed); COMMIT so that failed run
        # and its audit trail survive. Rolling back would erase the attempt
        # entirely — losing the operator-visible record and the failed-run marker
        # boot reconciliation's stray sweep uses to reap any half-created fleet.
        try:
            db.commit()
        except Exception:  # pragma: no cover - defensive: fall back to a clean slate
            db.rollback()
        log.error("provision failed for spec %s on fleet %s: %s", spec_id, spec.fleet, exc)
        raise HTTPException(
            status_code=502,
            detail={"error": "provision_failed", "detail": str(exc)},
        )
    db.commit()
    db.refresh(run)
    log.info("provisioned run %s from spec %s (state=%s)", run.id, spec_id, run.state)
    if backfill_skipped:
        log.info("backfill run %s leaves out replay stanza(s) %s", run.id,
                 ", ".join(backfill_skipped))
    return RunCreated(run_id=run.id, state=run.state,
                      backfill_skipped_stanzas=backfill_skipped)


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #

@router.get("/runs", response_model=List[RunOut])
def list_runs(db: Session = Depends(get_db)):
    # type: (...) -> Any
    runs = list(db.execute(select(Run).order_by(Run.id.desc())).scalars().all())
    totals = lifecycle.live_totals(db, runs)
    return [
        RunOut.model_validate(run).model_copy(update={"totals_json": totals[run.id]})
        for run in runs
    ]


@router.get("/runs/{run_id}", response_model=RunDetail)
def get_run(run_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Run detail: state, snapshot, totals, lease roster and event log."""
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    # Totals from the latest heartbeats too, or a running fleet shows nothing
    # until it drains.
    totals = lifecycle.live_totals(db, [run])[run.id]
    return RunDetail.model_validate(run).model_copy(update={"totals_json": totals})


@router.get("/runs/{run_id}/metrics", response_model=MetricsOut)
def run_metrics(
    run_id: int,
    res: str = Query(default="5s"),
    window: str = Query(default="15m"),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Metric samples for a run within ``window`` at resolution ``res``.

    Raw 5 s inserts are returned as-is this stage (rollup/downsampling by ``res``
    is deferred per the contract; ``res`` is echoed back for the UI). ``window``
    bounds how far back to read from ``now``.
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    since = _window_start(window)
    stmt = select(MetricSample).where(MetricSample.run_id == run_id)
    if since is not None:
        stmt = stmt.where(MetricSample.ts >= since)
    stmt = stmt.order_by(MetricSample.ts, MetricSample.slot)
    samples = list(db.execute(stmt).scalars().all())
    return MetricsOut(
        run_id=run_id,
        resolution=res,
        window=window,
        samples=[MetricSampleOut.model_validate(s) for s in samples],
    )


@router.get("/runs/{run_id}/progress", response_model=RunProgressOut)
def run_progress(
    run_id: int,
    points: int = Query(default=progress.DEFAULT_POINTS),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Progress and estimated finish, with a burn-down series of ``points``."""
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    return progress.run_progress(db, run, points=max(2, min(int(points), 1000)))


@router.get("/runs/{run_id}/logs", response_model=RunLogsOut)
def run_logs(
    run_id: int,
    slot: Optional[int] = Query(default=None),
    tail: int = Query(default=200),
    db: Session = Depends(get_db),
):
    # type: (...) -> Any
    """Recent worker log lines (whole fleet when ``slot`` omitted).

    Pulls live logs from the run's driver when it is provisioned; falls back to
    a lease's stored ``final_log_tail`` (captured at final) for a finished run
    whose workload is gone.
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    tail = max(1, min(int(tail), 5000))
    lines = _run_logs(db, run, slot, tail)
    return RunLogsOut(run_id=run_id, slot=slot, tail=tail, lines=lines)


@router.get("/runs/{run_id}/events", response_model=List[RunEventOut])
def run_events(run_id: int, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """The run's append-only audit trail (every state transition + action)."""
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    stmt = select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.ts, RunEvent.id)
    return list(db.execute(stmt).scalars().all())


@router.delete("/runs/{run_id}", status_code=204)
def delete_run(run_id: int, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Delete a finished run and everything it recorded.

    For clearing failed, duplicate and test runs out of the list. Only a
    terminal run (completed, stopped, failed) can go: deleting a live one
    would orphan its workers' leases mid-flight, so that is a 409 and the
    operator stops it first. Leases, metric samples and events cascade with
    the row. The spec and the bundle are left alone: other runs share them.

    A terminal run whose fleet the reaper has not destroyed yet still has a
    workload behind it, and once the row is gone nothing would ever find it
    again, so the fleet is destroyed here first (best effort; boot
    reconciliation's stray sweep is the backstop, as it is for the reaper).
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    if run.state not in lifecycle.TERMINAL_STATES:
        raise HTTPException(
            status_code=409,
            detail="run %s is %s; stop it before deleting it" % (run_id, run.state),
        )
    driver = _resolve_driver_quiet(db, run)
    ref = lifecycle.driver_ref_of(run)
    if driver is not None and ref is not None and not db.execute(
            select(RunEvent.id).where(RunEvent.run_id == run.id,
                                      RunEvent.kind == "fleet_destroyed").limit(1)
    ).first():
        try:
            driver.destroy(ref)
        except Exception as exc:  # noqa: BLE001 - the delete must still go ahead
            log.warning("run %s: destroy before delete failed: %s", run_id, exc)
    log.info("run %s (%s) deleted by %s", run_id, run.state, _actor(request))
    db.delete(run)
    db.commit()
    return Response(status_code=204)


@router.post("/runs/{run_id}/stop", response_model=RunOut)
def stop_run_endpoint(run_id: int, body: StopRequest, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Drain a run (``force`` destroys immediately)."""
    run = _load_active_run(db, run_id)
    driver = _run_driver(db, run)
    try:
        run = lifecycle.stop_run(db, run, driver, force=body.force, actor=_actor(request))
    except DriverError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail={"error": "stop_failed", "detail": str(exc)})
    db.commit()
    db.refresh(run)
    return run


@router.post("/runs/{run_id}/pause", response_model=RunOut)
def pause_run_endpoint(run_id: int, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Pause a running run: workers hold output; a bounded run's end moves out."""
    run = _load_active_run(db, run_id)
    if run.state != lifecycle.STATE_RUNNING:
        raise HTTPException(status_code=409, detail={
            "error": "not_running",
            "detail": "only a running run can be paused (run %s is %s)" % (run_id, run.state),
        })
    if (run.spec_snapshot_json or {}).get("rate_mode") == "count_interval":
        # count_interval (and cadence replay) is paced by the engine, which
        # stamps and spaces events itself; holding its output would shift every
        # later event into the past, so these runs cannot be paused.
        raise HTTPException(status_code=409, detail={
            "error": "pause_unsupported",
            "detail": ("run %s is engine-paced (count_interval); only rate-paced "
                       "runs (eps, per_day_gb) can be paused" % run_id),
        })
    run = lifecycle.pause_run(db, run, _resolve_driver_quiet(db, run), actor=_actor(request))
    db.commit()
    db.refresh(run)
    return run


@router.post("/runs/{run_id}/resume", response_model=RunOut)
def resume_run_endpoint(run_id: int, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Resume a paused run."""
    run = _load_active_run(db, run_id)
    if run.state != lifecycle.STATE_PAUSED:
        raise HTTPException(status_code=409, detail={
            "error": "not_paused",
            "detail": "run %s is %s, not paused" % (run_id, run.state),
        })
    run = lifecycle.resume_run(db, run, _resolve_driver_quiet(db, run), actor=_actor(request))
    db.commit()
    db.refresh(run)
    return run


def _reject_if_paused(run):
    # type: (Run) -> None
    """Scale and rescale wait for a resume: a paused fleet is not delivering."""
    if run.state == lifecycle.STATE_PAUSED:
        raise HTTPException(status_code=409, detail={
            "error": "run_paused",
            "detail": "run %s is paused; resume it before changing its size or rate" % run.id,
        })


@router.post("/runs/{run_id}/scale", response_model=RunOut)
def scale_run_endpoint(run_id: int, body: ScaleRequest, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Change worker count; re-apportion and push ``retarget`` shares."""
    if body.workers < 1:
        raise HTTPException(status_code=422, detail="workers must be >= 1")
    run = _load_active_run(db, run_id)
    _reject_if_paused(run)
    # Replay (rawreplay/Piston) is single-worker: scaling would duplicate the
    # dataset stream N times, so reject a grow with the same 409 the submit guard
    # uses (lifecycle.scale_run also clamps defensively).
    engine = (run.spec_snapshot_json or {}).get("engine")
    if lifecycle.effective_workers(engine, body.workers) != body.workers:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "replay_single_worker",
                "detail": (
                    "this is a replay run (%s engine); replay replays a fixed "
                    "dataset on exactly 1 worker and cannot be scaled"
                    % (engine or "rawreplay")),
                "workers": body.workers,
            },
        )
    snap = run.spec_snapshot_json or {}
    rotation = lifecycle.rotation_pins_fleet(snap)
    if rotation and body.workers != (snap.get("workers") or body.workers):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "rotation_fixed_fleet",
                "detail": (
                    "this run rotates %s per replay, and the identity includes "
                    "the worker's slot out of the fleet, so changing the worker "
                    "count would re-mint identities already sent to Splunk. Stop "
                    "the run and start a new one at the size you want, or build "
                    "the pack with rotation aligned across sourcetypes, which "
                    "does not depend on the fleet and can be scaled."
                    % (", ".join(rotation.get("fields") or []) or "identities")),
                "workers": body.workers,
            },
        )
    # Same per-worker ceiling the submit guard applies: scaling DOWN spreads the
    # same rate over fewer slots, which can exceed a ceiling the run cleared.
    _guard_run_ceiling(db, run, snap.get("rate_mode") or "eps",
                       snap.get("rate_value"), body.workers)
    driver = _run_driver(db, run)
    try:
        run = lifecycle.scale_run(db, run, driver, body.workers, actor=_actor(request))
    except DriverError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail={"error": "scale_failed", "detail": str(exc)})
    db.commit()
    db.refresh(run)
    return run


@router.post("/runs/{run_id}/rescale", response_model=RunOut)
def rescale_run_endpoint(run_id: int, body: RescaleRequest, request: Request, db: Session = Depends(get_db)):
    # type: (...) -> Any
    """Change total rate at the same worker count; push ``retarget`` shares."""
    run = _load_active_run(db, run_id)
    _reject_if_paused(run)
    if body.rate_value <= 0:
        raise HTTPException(status_code=422, detail="rate_value must be > 0")
    # Same per-worker ceiling the submit guard applies: a rescale raises the rate
    # at the SAME worker count, so it can push the slice past the ceiling.
    snap = run.spec_snapshot_json or {}
    _guard_run_ceiling(db, run, snap.get("rate_mode") or "eps", body.rate_value,
                       int(snap.get("workers") or 1))
    driver = _run_driver(db, run)
    try:
        run = lifecycle.rescale_run(db, run, driver, body.rate_value, actor=_actor(request))
    except DriverError as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail={"error": "rescale_failed", "detail": str(exc)})
    db.commit()
    db.refresh(run)
    return run


# --------------------------------------------------------------------------- #
# Helpers (module-private; no secret material is ever logged or returned).
# --------------------------------------------------------------------------- #

def _repo_view(repo, model):
    # type: (Repo, Any) -> Any
    """Build a repo response model with the computed ``has_secret`` flag.

    The credential ciphertext is never read back out; only its presence is
    reported. ``webhook_secret`` is left unset here (the create route sets it
    once on the response).
    """
    return model(
        id=repo.id,
        url=repo.url,
        auth_kind=repo.auth_kind,
        has_secret=bool(repo.secret_encrypted),
        default_ref=repo.default_ref,
        head_sha=repo.head_sha,
        last_synced_at=repo.last_synced_at,
        sync_error=repo.sync_error,
        trusted_code=repo.trusted_code,
        created_at=repo.created_at,
    )


def _match_webhook_repo(db, raw_body, signature_header):
    # type: (Session, bytes, str) -> Optional[Repo]
    """Return the repo whose webhook secret validates ``signature_header``.

    ``signature_header`` is GitHub's ``sha256=<hex>``. Each repo has its own
    secret, so we compute the expected HMAC per repo and compare in constant
    time. Returns the first match, or ``None`` when the header is malformed or no
    repo matches (the caller returns a uniform 401, giving no probing oracle).
    """
    if not signature_header or not signature_header.startswith("sha256="):
        return None
    provided = signature_header.split("=", 1)[1].strip()
    if not provided:
        return None
    repos = db.execute(
        select(Repo).where(Repo.webhook_secret.is_not(None))
    ).scalars().all()
    for repo in repos:
        secret = repo.webhook_secret or ""
        expected = hmac.new(
            secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, provided):
            return repo
    return None


def _require_pack(db, pack_id):
    # type: (Session, int) -> Pack
    pack = db.get(Pack, pack_id)
    if pack is None:
        raise HTTPException(status_code=422, detail="unknown pack_id %s" % pack_id)
    return pack


def _require_target(db, target_id):
    # type: (Session, int) -> Target
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(status_code=422, detail="unknown target_id %s" % target_id)
    return target


def _clean_extra_pack_ids(db, primary_id, extra_ids):
    # type: (Session, int, Optional[List[int]]) -> Optional[List[int]]
    """Normalise a spec's extra pack ids: dedupe, drop the primary, verify each.

    Selection order does not matter downstream (the merge sorts by namespace),
    but the stored list keeps the caller's order for display. Returns ``None``
    for an empty/absent list so a cleared multi-pack spec stores NULL — the
    classic single-pack shape.
    """
    if not extra_ids:
        return None
    out = []  # type: List[int]
    for pack_id in extra_ids:
        if pack_id == primary_id or pack_id in out:
            continue
        _require_pack(db, pack_id)
        out.append(pack_id)
    return out or None


def _multi_pack_guard(db, engine, packs):
    # type: (Session, Optional[str], List[Pack]) -> None
    """Refuse a multi-pack spec/run whose packs cannot merge (422).

    Only eventgen packs merge into one synthesised bundle: a metrics pack is
    built from a ``metricgen`` builder config (no stanzas/samples to merge), a
    rawreplay pack replays a single dataset on exactly one worker, and a
    ``mode = replay`` stanza is engine-paced with no rate share to apportion.
    Follows the established submit-gate error-body convention
    (``error`` slug + ``detail``).
    """
    def _refuse(detail):
        # type: (str) -> None
        raise HTTPException(
            status_code=422,
            detail={"error": "multi_pack_engine_unsupported", "detail": detail})

    if (engine or "eventgen").strip() != "eventgen":
        _refuse("multiple packs can only merge under the eventgen engine; "
                "this spec's engine is %r" % engine)
    for pack in packs:
        if pack is None:
            continue  # existence is the caller's gate; this one is about engines
        if pack.builder_config_json is not None:
            _refuse("pack %s (%r) is a metrics pack; metrics packs are "
                    "synthesised from a builder config and cannot merge with "
                    "other packs" % (pack.id, pack.name))
        if bundles.is_rawreplay_pack(pack.source_path):
            _refuse("pack %s (%r) is a rawreplay pack; rawreplay replays a "
                    "single dataset on exactly 1 worker and cannot merge with "
                    "other packs" % (pack.id, pack.name))
        if _pack_has_replay(pack.source_path):
            _refuse("pack %s (%r) declares a mode = replay stanza; replay is "
                    "engine-paced and single-worker and cannot merge with "
                    "other packs" % (pack.id, pack.name))


def _spec_referencing_extra_packs(db, pack_ids):
    # type: (Session, List[int]) -> Optional[Spec]
    """The first spec whose ``extra_pack_ids_json`` references any of ``pack_ids``.

    ``Spec.pack_id`` referential guards are a plain SQL filter; the extra ids
    live in a JSON list, so this scans the (small) set of multi-pack specs in
    Python rather than fighting dialect-specific JSON containment operators.
    """
    wanted = set(pack_ids)
    stmt = select(Spec).where(Spec.extra_pack_ids_json.is_not(None))
    for spec in db.execute(stmt).scalars().all():
        if wanted.intersection(spec.extra_pack_ids_json or []):
            return spec
    return None


def _spec_bytes_per_event(db, spec, pack):
    # type: (Session, Spec, Optional[Pack]) -> Optional[float]
    """The spec's effective bytes/event estimate (merged for a multi-pack spec).

    A single-pack spec keeps the pack row's stored estimate. A multi-pack spec
    uses the weighted merged estimate (the same arithmetic the merged bundle's
    manifest carries), falling back to the primary's estimate when the merge
    cannot be evaluated — the estimate views must degrade, never 500.
    """
    base = pack.est_bytes_per_event if pack is not None else None
    extra_ids = list(spec.extra_pack_ids_json or []) if spec is not None else []
    if not extra_ids or pack is None or pack.builder_config_json is not None:
        return base
    dirs = [pack.source_path]
    for pack_id in extra_ids:
        extra = db.get(Pack, pack_id)
        if extra is None or extra.builder_config_json is not None:
            return base
        dirs.append(extra.source_path)
    merged = bundles.merged_est_bytes_per_event(dirs)
    return merged if merged is not None else base


def _validate_rate(rate_mode, rate_value):
    # type: (str, Optional[float]) -> None
    """Reject an inconsistent rate mode / value at spec write time (422)."""
    if rate_mode not in ("eps", "per_day_gb", "count_interval"):
        raise HTTPException(status_code=422, detail="unknown rate_mode %r" % rate_mode)
    if rate_mode in ("eps", "per_day_gb"):
        if rate_value is None or rate_value <= 0:
            raise HTTPException(
                status_code=422,
                detail="%s mode requires rate_value > 0" % rate_mode,
            )


def _guard_run_ceiling(db, run, rate_mode, rate_value, workers):
    # type: (Session, Any, str, Optional[float], int) -> None
    """Re-check the per-worker ceiling for a live scale/rescale.

    Without this, scale and rescale are a straight bypass of the submit guard: a
    run admitted inside the ceiling can be scaled DOWN in workers (same rate over
    fewer slots) or rescaled UP in rate (same slots, bigger share) into a
    per-worker share that :func:`run_spec` would have refused with 422. Resolve
    the ceiling exactly as submit does (built-in table + env + the run's fleet
    config) so the two can never disagree, and raise the same error shape.
    """
    per_worker = _per_worker_share(rate_mode, rate_value, workers)
    if per_worker is None:
        return  # count_interval (or no rate): no rate ceiling applies
    snap = run.spec_snapshot_json or {}
    spec = db.get(Spec, run.spec_id)
    engine = snap.get("engine") or (spec.engine if spec is not None else "eventgen")
    fleet_name = snap.get("fleet") or (spec.fleet if spec is not None else None)
    fleet_row = None
    if fleet_name:
        fleet_row = db.execute(
            select(Fleet).where(Fleet.name == fleet_name)).scalars().first()
    bytes_per_event = None
    if spec is not None:
        bytes_per_event = _spec_bytes_per_event(db, spec, db.get(Pack, spec.pack_id))
    check = ceilings.check_slice(
        rate_mode, per_worker, bytes_per_event=bytes_per_event, engine=engine,
        ceilings=ceilings.resolve_ceilings(
            engine, settings=get_settings(),
            fleet_config=fleet_row.config_json if fleet_row is not None else None,
            impl=snap.get("eventgen_impl") or (spec.eventgen_impl if spec is not None else None)))
    if not check.ok:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "slice_exceeds_ceiling",
                "suggested_workers": check.suggested_workers,
                "limiting_factor": check.limiting_factor,
                "detail": check.detail,
            },
        )


def _per_worker_share(rate_mode, rate_value, workers):
    # type: (str, Optional[float], int) -> Optional[float]
    """The largest single-worker share for this run (the ceiling binds on it).

    Uses the same apportioner the provisioner and worker use; the max slot share
    is what the ceiling must clear. ``count_interval`` has no rate ceiling, so
    ``None`` is returned (the ceiling check treats it as always-ok).
    """
    if rate_mode == "count_interval":
        return None
    if rate_value is None or rate_value <= 0:
        return None
    workers = max(1, int(workers))
    shares = lifecycle.build_share_list(rate_mode, rate_value, workers)
    key = "eps" if rate_mode == "eps" else "per_day_gb"
    return max((s.get(key, 0.0) for s in shares), default=0.0)


def _estimate(spec, bytes_per_event, resolved_ceilings=None):
    # type: (Spec, Optional[float], Optional[Dict[str, Optional[float]]]) -> SpecEstimate
    """Build the estimate view for a spec (per-worker share + ceiling headroom).

    For a single-worker engine (rawreplay) the worker count is clamped to 1 so
    the estimate reflects what the run will actually do (the control plane forces
    workers = 1 for a replay run regardless of the spec's requested count).

    ``resolved_ceilings`` is the effective table from
    :func:`~server.engines.ceilings.resolve_ceilings` (env + fleet overrides
    applied); the caller resolves it once so this view and the submit guard use
    the same numbers. ``None`` falls back to resolving the built-in defaults
    (an unknown engine then has no table and everything passes). A disabled
    bound (``None`` inside the table) yields no limit and no percentage.
    """
    if resolved_ceilings is None:
        resolved_ceilings = ceilings.resolve_ceilings(spec.engine, impl=spec.eventgen_impl)
    workers = lifecycle.effective_workers(spec.engine, max(1, int(spec.workers)))
    per_worker = _per_worker_share(spec.rate_mode, spec.rate_value, workers)
    check = ceilings.check_slice(
        spec.rate_mode, per_worker, bytes_per_event=bytes_per_event,
        engine=spec.engine, ceilings=resolved_ceilings)

    per_worker_eps = None  # type: Optional[float]
    per_worker_gb = None  # type: Optional[float]
    ceiling_limit = None  # type: Optional[float]
    ceiling_pct = None  # type: Optional[float]
    limiting = None  # type: Optional[str]

    table = resolved_ceilings if resolved_ceilings is not None else {}
    max_eps = table.get("max_eps_per_worker")
    max_gb = table.get("max_gb_day_per_worker")

    if spec.rate_mode == "eps":
        per_worker_eps = per_worker
        per_worker_gb = ceilings.eps_to_gb_day(per_worker, bytes_per_event) if per_worker else None
        ceiling_limit = max_eps
        limiting = "eps"
        if per_worker and max_eps:
            ceiling_pct = round(100.0 * per_worker / max_eps, 2)
    elif spec.rate_mode == "per_day_gb":
        per_worker_gb = per_worker
        per_worker_eps = ceilings.gb_day_to_eps(per_worker, bytes_per_event) if per_worker else None
        ceiling_limit = max_gb
        limiting = "gb_day"
        if per_worker and max_gb:
            ceiling_pct = round(100.0 * per_worker / max_gb, 2)
    else:  # count_interval: engine-paced, no rate ceiling
        limiting = None

    # When the check flags a different binding factor (e.g. eps mode limited by
    # gb/day), reflect that in the reported limiting factor.
    if not check.ok and check.limiting_factor:
        limiting = check.limiting_factor

    return SpecEstimate(
        workers=workers,
        rate_mode=spec.rate_mode,
        per_worker_share=per_worker,
        per_worker_eps=round(per_worker_eps, 3) if per_worker_eps is not None else None,
        per_worker_gb_day=round(per_worker_gb, 4) if per_worker_gb is not None else None,
        ceiling_pct=ceiling_pct,
        ceiling_limit=ceiling_limit,
        limiting_factor=limiting,
        ok=check.ok,
        suggested_workers=check.suggested_workers,
        detail=check.detail,
        ceilings=resolved_ceilings,
    )


def _run_gb_day(spec, bytes_per_event):
    # type: (Spec, Optional[float]) -> Optional[float]
    """Approximate total GB/day this whole run would push to its target.

    ``per_day_gb`` mode is the value directly. ``eps`` mode converts via
    bytes/event when known. ``count_interval`` is engine-paced and open-ended, so
    the volume is unknown (``None``) and the per-target cap cannot bind on it.
    """
    if spec.rate_mode == "per_day_gb":
        return float(spec.rate_value) if spec.rate_value else None
    if spec.rate_mode == "eps":
        if not spec.rate_value:
            return None
        return ceilings.eps_to_gb_day(float(spec.rate_value), bytes_per_event)
    return None


def _target_headroom_gb_day(db, target, spec, bytes_per_event):
    # type: (Session, Target, Spec, Optional[float]) -> Optional[float]
    """Remaining GB/day headroom on the target after admitting this run.

    ``None`` when the target has no cap or the run's volume is unknowable
    (``count_interval`` / no bytes-per-event). Otherwise:
    ``cap - active_runs_gb_day - this_run_gb_day``. A negative result means the
    run does not fit (the caller raises ``409 target_cap_exceeded``).
    """
    cap = target.max_concurrent_gb_day
    if not cap or cap <= 0:
        return None
    this_run = _run_gb_day(spec, bytes_per_event)
    if this_run is None:
        # Unknowable volume: the cap cannot bind on this run.
        return None
    active = _active_gb_day_for_target(db, target.id)
    return float(cap) - active - this_run


def _active_gb_day_for_target(db, target_id):
    # type: (Session, int) -> float
    """Sum the estimated GB/day of the target's currently-active runs.

    Reads each active run's frozen snapshot (rate_mode/value) plus the pack's
    bytes/event estimate; unknowable-volume runs contribute 0 to the sum.
    """
    active_states = (
        lifecycle.STATE_PENDING, lifecycle.STATE_PREPARING, lifecycle.STATE_PROVISIONING,
        lifecycle.STATE_RELEASING, lifecycle.STATE_RUNNING, lifecycle.STATE_PAUSED,
        lifecycle.STATE_DRAINING,
    )
    stmt = (
        select(Run)
        .join(Spec, Run.spec_id == Spec.id)
        .where(Spec.target_id == target_id, Run.state.in_(active_states))
    )
    total = 0.0
    for run in db.execute(stmt).scalars().all():
        snap = run.spec_snapshot_json or {}
        rate_mode = snap.get("rate_mode")
        rate_value = snap.get("rate_value")
        bpe = None
        pack_id = _snapshot_pack_id(run)
        if pack_id is not None:
            pack = db.get(Pack, pack_id)
            if pack is not None:
                bpe = pack.est_bytes_per_event
        gb = _rate_to_gb_day(rate_mode, rate_value, bpe)
        if gb:
            total += gb
    return total


def _rate_to_gb_day(rate_mode, rate_value, bytes_per_event):
    # type: (Optional[str], Optional[float], Optional[float]) -> Optional[float]
    if not rate_value:
        return None
    if rate_mode == "per_day_gb":
        return float(rate_value)
    if rate_mode == "eps":
        return ceilings.eps_to_gb_day(float(rate_value), bytes_per_event)
    return None


def _snapshot_pack_id(run):
    # type: (Run) -> Optional[int]
    """Best-effort pack id for an active run via its spec relationship."""
    spec = getattr(run, "spec", None)
    if spec is not None:
        return spec.pack_id
    return None


def _is_replay_run(spec, pack):
    # type: (Spec, Pack) -> bool
    """True when a run is a replay run (single-worker), for the submit guard.

    Three triggers, any one of which forces a replay run:

    * the spec's engine is ``rawreplay`` (Piston);
    * the pack is a rawreplay pack (``pack.yaml`` engine/``replay:`` section);
    * the pack's eventgen.conf declares a ``mode = replay`` stanza.

    All are engine-paced and the control plane guarantees workers = 1 for them.
    """
    if (spec.engine or "").strip() == bundles.RAWREPLAY_ENGINE:
        return True
    if bundles.is_rawreplay_pack(pack.source_path):
        return True
    return _pack_has_replay(pack.source_path)


def _pack_stanza_modes(pack_dir):
    # type: (Optional[str]) -> List[Tuple[str, str]]
    """Each stanza of the pack's eventgen.conf with its ``mode``, in order.

    Empty for a pack with no eventgen.conf (metrics, rawreplay) or one that
    does not parse. The engines skip a ``disabled`` stanza, so it is left out.
    """
    if not pack_dir:
        return []
    conf_path = os.path.join(pack_dir, bundles.CONF_RELPATH)
    if not os.path.isfile(conf_path):
        return []
    parser = configparser.RawConfigParser(
        delimiters=("=",), strict=False, allow_no_value=True, interpolation=None)
    parser.optionxform = str
    try:
        parser.read(conf_path, encoding="utf-8")
    except configparser.Error:
        return []
    out = []  # type: List[Tuple[str, str]]
    for section in parser.sections():
        if section.lower() in ("global", "default"):
            continue
        disabled = (parser.get(section, "disabled", fallback="false") or "").strip().lower()
        if disabled in ("1", "true", "yes", "on"):
            continue
        mode = (parser.get(section, "mode", fallback="sample") or "sample").strip()
        out.append((section, mode))
    return out


def _pack_replay_stanzas(pack_dir):
    # type: (Optional[str]) -> List[str]
    """The pack's ``mode = replay`` stanzas, by name."""
    return [name for name, mode in _pack_stanza_modes(pack_dir) if mode == "replay"]


def _pack_has_replay(pack_dir):
    # type: (str) -> bool
    """True when the pack's eventgen.conf declares any ``mode = replay`` stanza.

    Replay is engine-paced; the control plane guarantees a single worker for it,
    so a multi-worker spec against a replay pack is rejected at submit.
    """
    return bool(_pack_replay_stanzas(pack_dir))


def _backfill_replay_check(spec, pack):
    # type: (Spec, Pack) -> List[str]
    """Which stanzas a backfill of this spec leaves out, or refuse it.

    A replay stanza cannot be held to a past range: the engine replays its
    recording backwards from now and then carries on live, so a "July"
    backfill used to write today's events too. The worker switches replay
    stanzas off for a backfill; this says which, and refuses a backfill that
    would leave nothing to run (or a Piston replay, which has no backfill).
    """
    if (spec.engine or "").strip() == bundles.RAWREPLAY_ENGINE \
            or bundles.is_rawreplay_pack(pack.source_path):
        raise HTTPException(status_code=422, detail={
            "error": "backfill_not_supported",
            "detail": ("a rawreplay run replays a recorded dataset and cannot "
                       "backfill a period of history")})
    stanzas = _pack_stanza_modes(pack.source_path)
    replay = [name for name, mode in stanzas if mode == "replay"]
    if stanzas and len(replay) == len(stanzas):
        raise HTTPException(status_code=422, detail={
            "error": "backfill_replay_only",
            "stanzas": replay,
            "detail": ("every stanza in this pack replays a recording, and a "
                       "replay cannot be held to a past range, so there is "
                       "nothing to backfill")})
    return replay


def _preview_sample_lines(pack_dir, stanzas, limit=10):
    # type: (str, List[str], int) -> Dict[str, List[str]]
    """First ``limit`` sample lines per stanza for the operator preview.

    Resolves each stanza's sample file the way the linter does (explicit
    ``sampleFile`` or the stanza name, under ``samples/`` or the pack root).
    Missing/unreadable files yield an empty list for that stanza.
    """
    conf_path = os.path.join(pack_dir, bundles.CONF_RELPATH)
    parser = configparser.RawConfigParser(
        delimiters=("=",), strict=False, allow_no_value=True, interpolation=None)
    parser.optionxform = str
    if os.path.isfile(conf_path):
        try:
            parser.read(conf_path, encoding="utf-8")
        except configparser.Error:
            pass
    samples_dir = os.path.join(pack_dir, "samples")
    out = {}  # type: Dict[str, List[str]]
    for section in stanzas:
        sample_name = None
        if parser.has_section(section):
            sample_name = parser.get(section, "sampleFile", fallback=None)
        sample_name = sample_name or section
        lines = []  # type: List[str]
        for base in (samples_dir, pack_dir):
            # Contain the sample path inside the pack root: a pack's conf is
            # attacker-influenced (operator source_path / git-synced repos), so a
            # sampleFile of /etc/passwd or ../../secret must never be read.
            path = preview._safe_join(pack_dir, base, sample_name)
            if path is not None and os.path.isfile(path):
                lines = _read_first_lines(path, limit)
                break
        out[section] = lines
    return out


def _read_first_lines(path, limit):
    # type: (str, int) -> List[str]
    lines = []  # type: List[str]
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                stripped = raw.rstrip("\r\n")
                if not stripped:
                    continue
                lines.append(stripped)
                if len(lines) >= limit:
                    break
    except OSError:
        return []
    return lines


def _probe_target(hec_url, token, verify_tls):
    # type: (str, Optional[str], bool) -> TargetTestResult
    """Probe a HEC endpoint: the ``/health`` endpoint plus a zero-event auth ping.

    * health: ``GET /services/collector/health`` -> 200 means the collector is up.
    * auth: ``POST /services/collector/event`` with an empty body. A valid token
      yields ``400 {"code":5,"text":"No data"}`` (data required); an invalid or
      missing token yields ``401/403`` (``code`` 2/3/4). We send **no event**, so
      this never generates load. ``ok`` is health-up AND auth-accepted.

    The token, if present, rides only the ``Authorization`` header and is never
    logged or returned.
    """
    base = hec_url.rstrip("/")
    health = None  # type: Optional[str]
    auth = None  # type: Optional[str]
    detail_bits = []  # type: List[str]
    started = time.monotonic()
    # A customer's HEC behind a private CA verifies only against their bundle,
    # so the probe has to use it too: a target that reads "down" here because
    # of a certificate the deployment was told about would send the operator
    # looking for a network fault that is not there.
    verify = catrust.httpx_verify_arg(bool(verify_tls), get_settings().ca_bundle)

    try:
        with httpx.Client(timeout=_PROBE_TIMEOUT_S, verify=verify) as http:
            # 1. Health endpoint (no token required on most deployments).
            try:
                hr = http.get(base + "/services/collector/health")
                health = "up" if hr.status_code == 200 else "down"
                if hr.status_code != 200:
                    detail_bits.append("health HTTP %d" % hr.status_code)
            except httpx.HTTPError as exc:
                health = "down"
                detail_bits.append("health error: %s" % _safe_err(exc))

            # 2. Auth ping: empty event POST, token in the header only.
            headers = {}
            if token:
                headers["Authorization"] = "Splunk %s" % token
            try:
                ar = http.post(base + "/services/collector/event", headers=headers, content=b"")
                auth = _classify_auth(ar.status_code)
                if auth != "ok":
                    detail_bits.append("auth HTTP %d" % ar.status_code)
            except httpx.HTTPError as exc:
                auth = "error"
                detail_bits.append("auth error: %s" % _safe_err(exc))
    except httpx.HTTPError as exc:
        detail_bits.append("connect error: %s" % _safe_err(exc))

    latency_ms = round((time.monotonic() - started) * 1000.0, 1)
    ok = (health == "up") and (auth == "ok")
    detail = "; ".join(detail_bits) if detail_bits else None
    return TargetTestResult(ok=ok, health=health, auth=auth, latency_ms=latency_ms, detail=detail)


def _classify_auth(status_code):
    # type: (int) -> str
    """Map a HEC event-POST status to an auth verdict for the empty-event ping.

    200/201 (accepted) and 400 (valid token, but we sent no data) both mean the
    token authenticated. 401/403 mean it did not. Anything else is 'unknown'.
    """
    if status_code in (200, 201, 400):
        return "ok"
    if status_code in (401, 403):
        return "denied"
    return "unknown"


def _health_from_probe(result):
    # type: (TargetTestResult) -> str
    """Reduce a probe result to a target health_state (green/amber/red)."""
    if result.ok:
        return _HEALTH_GREEN
    if result.auth == "denied":
        # Reachable but the token is rejected: a real, actionable fault.
        return _HEALTH_RED
    if result.health == "up":
        # Collector up but the auth ping was inconclusive: amber.
        return _HEALTH_AMBER
    return _HEALTH_RED


def _apply_health(target, state, detail):
    # type: (Target, str, Optional[str]) -> None
    target.health_state = state
    target.health_detail = detail
    target.last_health_at = utcnow()


def _safe_err(exc):
    # type: (Exception) -> str
    """A concise, secret-free string for an httpx error (class + message)."""
    return "%s: %s" % (type(exc).__name__, exc)


def _window_start(window):
    # type: (str) -> Optional[Any]
    """Parse a ``window`` like ``15m`` / ``2h`` / ``30s`` into a UTC 'since' ts.

    Returns ``None`` for ``all`` / an unparseable value (no lower bound).
    """
    import datetime

    if not window or window.strip().lower() in ("all", "0"):
        return None
    seconds = _duration_to_seconds(window)
    if seconds is None:
        return None
    return datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)


def _duration_to_seconds(value):
    # type: (str) -> Optional[float]
    """Parse ``<n><unit>`` (s/m/h/d) or a bare number of seconds."""
    text = value.strip().lower()
    if not text:
        return None
    units = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    unit = text[-1]
    if unit in units:
        num = text[:-1]
        factor = units[unit]
    else:
        num = text
        factor = 1.0
    try:
        return float(num) * factor
    except ValueError:
        return None


def _run_logs(db, run, slot, tail):
    # type: (Session, Run, Optional[int], int) -> List[str]
    """Fetch a run's logs: live from the driver, else stored final_log_tail."""
    ref = lifecycle.driver_ref_of(run)
    if ref is not None and run.state not in lifecycle.TERMINAL_STATES:
        driver = _resolve_driver_quiet(db, run)
        if driver is not None:
            try:
                text = driver.logs(ref, slot, tail)
            except DriverError as exc:
                log.info("driver logs unavailable for run %s: %s", run.id, exc)
            else:
                if text:
                    return text.splitlines()[-tail:]
    # Fallback: the leases' captured final tails (whole fleet or one slot).
    return _stored_log_tail(db, run, slot, tail)


def _stored_log_tail(db, run, slot, tail):
    # type: (Session, Run, Optional[int], int) -> List[str]
    stmt = select(WorkerLease).where(WorkerLease.run_id == run.id)
    if slot is not None:
        stmt = stmt.where(WorkerLease.slot == slot)
    stmt = stmt.order_by(WorkerLease.slot)
    leases = list(db.execute(stmt).scalars().all())
    multi = slot is None and len(leases) > 1
    lines = []  # type: List[str]
    for lease in leases:
        tail_lines = lease.final_log_tail_json or []
        if not isinstance(tail_lines, list):
            continue
        if multi:
            lines.append("--- slot %d (%s) ---" % (lease.slot, lease.holder or "?"))
        lines.extend(str(x) for x in tail_lines)
    return lines[-tail:]


def _run_driver(db, run):
    # type: (Session, Run) -> Any
    """Resolve the run's execution driver or 409 when it has none (unprovisioned).

    Operator stop/scale/rescale require a provisioned run with a live fleet.
    """
    driver = _resolve_driver_quiet(db, run)
    if driver is None:
        raise HTTPException(
            status_code=409,
            detail="run %s has no resolvable driver (fleet unknown or not configured)" % run.id,
        )
    return driver


def _resolve_driver_quiet(db, run):
    # type: (Session, Run) -> Any
    """Resolve a run's driver by fleet name, returning None instead of raising."""
    fleet_name = None
    spec = getattr(run, "spec", None)
    if spec is not None:
        fleet_name = spec.fleet
    if not fleet_name:
        fleet_name = (run.spec_snapshot_json or {}).get("fleet")
    if not fleet_name:
        return None
    try:
        return lifecycle.resolve_fleet_driver(db, fleet_name)
    except DriverError as exc:
        log.info("driver for fleet %s unavailable: %s", fleet_name, exc)
        return None


def _load_active_run(db, run_id):
    # type: (Session, int) -> Run
    """Load a run and reject operations on an already-terminal one (409)."""
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    if run.state in lifecycle.TERMINAL_STATES:
        raise HTTPException(
            status_code=409,
            detail="run %s is already %s" % (run_id, run.state),
        )
    return run


__all__ = ["router"]
