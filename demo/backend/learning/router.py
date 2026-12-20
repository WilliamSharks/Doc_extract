# -*- coding: utf-8 -*-
from __future__ import annotations

from pathlib import Path
from tempfile import NamedTemporaryFile
from backend import storage_cleanup
from backend.file_storage import SOURCE_TYPES, copy_upload, validate_upload

from fastapi import APIRouter, UploadFile, File, Form, Body, HTTPException

from .service import LearningService, LearningError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
learning_service = LearningService(PROJECT_ROOT)
router = APIRouter(prefix="/learning", tags=["system-learning"])


def _public_sample(item: dict, include_text: bool = False, include_all_provenance: bool = False) -> dict:
    data = dict(item or {})
    source = dict(data.get("source") or {})
    source.pop("stored_file", None)
    if isinstance(data.get("target_file"), dict):
        data["target_file"] = {key: value for key, value in data["target_file"].items() if key != "stored_file"}
    text = str(source.get("text") or "")
    if include_text:
        source["text"] = text
    else:
        source["text_excerpt"] = text[:900]
        source.pop("text", None)
    data["source"] = source
    if not include_all_provenance:
        provenance = data.get("provenance") or []
        data["provenance"] = provenance[:30]
    return data


def _save_upload_temp(upload: UploadFile, allowed) -> Path:
    suffix = Path(validate_upload(upload, allowed)).suffix
    temp_path = None
    try:
        with NamedTemporaryFile(dir=storage_cleanup.temp_dir(), prefix="a23_learning_",
                                suffix=suffix, delete=False) as temp:
            temp_path = Path(temp.name)
            copy_upload(upload, temp)
        return temp_path
    except BaseException:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


@router.get("/settings")
async def get_learning_settings():
    try:
        return learning_service.settings()
    except (LearningError, ValueError, TypeError, OverflowError, OSError):
        raise HTTPException(400, "Invalid reference settings.") from None


@router.post("/settings")
async def save_learning_settings(payload: dict = Body(...)):
    try:
        return learning_service.update_settings(payload or {})
    except (LearningError, ValueError, TypeError, OverflowError):
        raise HTTPException(400, "Invalid reference settings.") from None
    except OSError:
        raise HTTPException(500, "Could not save the reference sample.") from None


@router.get("/stats")
async def learning_stats():
    return learning_service.stats()


@router.get("/samples")
async def list_learning_samples():
    return {"items": [_public_sample(x, include_text=False) for x in learning_service.list_samples()]}


@router.get("/samples/{sample_id}")
async def get_learning_sample(sample_id: str):
    try:
        return _public_sample(learning_service.get_sample(sample_id), include_text=True, include_all_provenance=True)
    except LearningError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/samples/{sample_id}/review")
async def get_learning_sample_review(sample_id: str):
    try:
        item = learning_service.get_sample(sample_id)
        return {
            "sample_id": item.get("sample_id"),
            "name": item.get("name"),
            "status": item.get("status"),
            "target": item.get("target") or {},
            "review": item.get("review") or {},
            "quality": item.get("quality") or {},
            "provenance": item.get("provenance") or [],
        }
    except LearningError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/samples")
def create_learning_sample(
    source_file: UploadFile = File(...),
    target_file: UploadFile = File(...),
    sample_name: str = Form(""),
    task_type: str = Form("General structured extraction"),
    schema_name: str = Form("Default schema"),
    note: str = Form(""),
    status: str = Form("candidate"),
):
    source_tmp = target_tmp = None
    try:
        source_tmp = _save_upload_temp(source_file, SOURCE_TYPES)
        target_tmp = _save_upload_temp(target_file, {".docx", ".xlsx", ".csv", ".json"})
        with storage_cleanup.active_temps(source_tmp, target_tmp):
            sample = learning_service.create_sample_from_paths(
                source_tmp,
                target_tmp,
                source_name=source_file.filename or source_tmp.name,
                target_name=target_file.filename or target_tmp.name,
                sample_name=sample_name,
                task_type=task_type,
                schema_name=schema_name,
                note=note,
                status=status,
            )
        return _public_sample(sample, include_text=False, include_all_provenance=True)
    except HTTPException:
        raise
    except LearningError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Could not save the reference sample.") from exc
    finally:
        for path in (source_tmp, target_tmp):
            if path:
                try:
                    Path(path).unlink(missing_ok=True)
                except Exception:
                    pass


@router.post("/samples/{sample_id}/status")
async def set_learning_sample_status(sample_id: str, payload: dict = Body(...)):
    try:
        return _public_sample(learning_service.set_status(sample_id, payload.get("status", "")), include_text=False)
    except LearningError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/samples/{sample_id}/enabled")
async def set_learning_sample_enabled(sample_id: str, payload: dict = Body(...)):
    try:
        return _public_sample(learning_service.set_enabled(sample_id, bool(payload.get("enabled", True))), include_text=False)
    except LearningError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/samples/{sample_id}/evidence/review")
async def review_learning_evidence(sample_id: str, payload: dict = Body(...)):
    try:
        item = learning_service.review_evidence(
            sample_id,
            row_index=int(payload.get("row_index", -1)),
            field=str(payload.get("field") or ""),
            action=str(payload.get("action") or "confirm"),
            source_text=str(payload.get("source_text") or ""),
            source_block=str(payload.get("source_block") or ""),
            review_note=str(payload.get("review_note") or ""),
            candidate_index=(int(payload["candidate_index"]) if payload.get("candidate_index") is not None else None),
        )
        return _public_sample(item, include_text=False, include_all_provenance=True)
    except LearningError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(400, "Invalid review parameters.") from None


@router.post("/samples/{sample_id}/review/complete")
async def complete_learning_review(sample_id: str, payload: dict = Body(default={})):
    try:
        item = learning_service.complete_review(sample_id, set_verified=bool((payload or {}).get("set_verified", True)))
        return _public_sample(item, include_text=False, include_all_provenance=True)
    except LearningError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/samples/{sample_id}")
async def delete_learning_sample(sample_id: str):
    try:
        learning_service.delete_sample(sample_id)
        return {"ok": True, "sample_id": sample_id}
    except LearningError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
