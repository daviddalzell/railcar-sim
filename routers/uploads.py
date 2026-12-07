# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

import storage
from database import get_db
from models import Car, CarType
from schemas import DeleteUploadRequest, DeleteUploadsRequest

UPLOADS_DIR = Path("uploads")

router = APIRouter(prefix="/api", tags=["uploads"])


def _tenant_folder(request: Request) -> str:
    """Return the storage folder for the current tenant (schema name, or 'uploads' fallback)."""
    tenant = getattr(request.state, "tenant", None)
    schema = getattr(tenant, "schema_name", None) if tenant else None
    return schema if schema else "uploads"


@router.get("/uploads")
def list_uploads(request: Request, db: Session = Depends(get_db)):
    folder = _tenant_folder(request)
    assigned = {car.photo_path for car in db.query(Car).all() if car.photo_path}
    for ct in db.query(CarType).all():
        if ct.default_photo_path:
            assigned.add(ct.default_photo_path)
    files = []
    seen_paths = set()
    for item in storage.list_uploaded_files(folder):
        files.append({
            "path": item["path"],
            "url": item["url"],
            "assigned": item["path"] in assigned,
            "is_default": False,
        })
        seen_paths.add(item["path"])
    # Include photos assigned to cars/car-types that aren't in the tenant storage
    # folder — these come from imported data and have paths pointing elsewhere.
    static_prefix = "static/"
    for path in assigned:
        if path in seen_paths:
            continue
        if path.startswith(static_prefix) or path.startswith("/" + static_prefix):
            continue
        files.append({
            "path": path,
            "url": storage.photo_url(path),
            "assigned": True,
            "is_default": False,
        })
        seen_paths.add(path)
    static_car_dir = Path("static/images/car-types")
    if static_car_dir.exists():
        for f in sorted(static_car_dir.iterdir(), key=lambda x: x.name):
            if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"):
                files.append({
                    "path": str(f),
                    "url": "/" + str(f),
                    "assigned": str(f) in assigned,
                    "is_default": True,
                })
    return files


@router.post("/uploads/purge")
def purge_uploads(request: Request, db: Session = Depends(get_db)):
    folder = _tenant_folder(request)
    assigned = {car.photo_path for car in db.query(Car).all() if car.photo_path}
    for ct in db.query(CarType).all():
        if ct.default_photo_path:
            assigned.add(ct.default_photo_path)
    deleted = 0
    for item in storage.list_uploaded_files(folder):
        if item["path"] not in assigned:
            storage.delete(item["path"])
            deleted += 1
    return {"deleted": deleted}


@router.post("/uploads/delete", status_code=204)
def delete_upload(data: DeleteUploadRequest):
    path = data.path
    # Safety check: only allow deleting stylized images via this endpoint
    filename = path.split("/")[-1]
    if not filename.endswith("_stylized.png"):
        raise HTTPException(400, "Only stylized images may be deleted this way")
    storage.delete(path)


@router.post("/uploads/delete-many", status_code=200)
def delete_uploads(request: Request, data: DeleteUploadsRequest, db: Session = Depends(get_db)):
    folder = _tenant_folder(request)
    assigned = {car.photo_path for car in db.query(Car).all() if car.photo_path}
    for ct in db.query(CarType).all():
        if ct.default_photo_path:
            assigned.add(ct.default_photo_path)
    deleted = 0
    protected = 0
    for path_str in data.paths:
        if path_str in assigned:
            protected += 1
            continue
        # Extra guard: only delete files within this tenant's folder
        if folder not in path_str:
            protected += 1
            continue
        storage.delete(path_str)
        deleted += 1
    return {"deleted": deleted, "protected": protected}
