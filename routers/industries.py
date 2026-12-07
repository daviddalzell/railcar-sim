# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.requests import Request

from auth import require_admin
from database import get_db
from models import CommodityCarTypeMap, Industry, Waybill
from converters import industry_to_dict
from schemas import IndustryCreate, IndustrySuggestRequest, MoveRequest
from vision import get_provider

router = APIRouter(prefix="/api", tags=["industries"])


@router.get("/industries")
def list_industries(db: Session = Depends(get_db)):
    industries = db.query(Industry).order_by(
        func.coalesce(Industry.position, Industry.id), Industry.id
    ).all()
    return [industry_to_dict(i) for i in industries]


@router.post("/industries", status_code=201)
def create_industry(data: IndustryCreate, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    ind = Industry(**data.model_dump())
    db.add(ind)
    db.flush()
    ind.position = ind.id  # new industries append to the end of their track
    db.commit()
    db.refresh(ind)
    return industry_to_dict(ind)


@router.post("/industries/{ind_id}/move")
def move_industry(ind_id: int, data: MoveRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    ind = db.get(Industry, ind_id)
    if not ind:
        raise HTTPException(404, "Industry not found")
    siblings = db.query(Industry).filter(
        Industry.location_id == ind.location_id
    ).order_by(func.coalesce(Industry.position, Industry.id), Industry.id).all()
    idx = next(i for i, s in enumerate(siblings) if s.id == ind_id)
    swap = idx - 1 if data.direction == "up" else idx + 1
    if 0 <= swap < len(siblings):
        siblings[idx], siblings[swap] = siblings[swap], siblings[idx]
    for i, s in enumerate(siblings):  # normalise positions so NULLs are resolved
        s.position = i
    db.commit()
    return {"ok": True}


@router.put("/industries/{ind_id}")
def update_industry(ind_id: int, data: IndustryCreate, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    ind = db.get(Industry, ind_id)
    if not ind:
        raise HTTPException(404, "Industry not found")
    for field, value in data.model_dump().items():
        setattr(ind, field, value)
    db.commit()
    return industry_to_dict(ind)


@router.delete("/industries/{ind_id}", status_code=204)
def delete_industry(request: Request, ind_id: int, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    from auth import is_demo
    if is_demo(request):
        raise HTTPException(403, "Deleting industries is disabled in the demo")
    ind = db.get(Industry, ind_id)
    if not ind:
        raise HTTPException(404, "Industry not found")
    db.query(Waybill).filter(Waybill.industry_id == ind_id, Waybill.car_id == None).delete(synchronize_session=False)
    db.delete(ind)
    db.commit()


@router.post("/industries/suggest")
def suggest_industry_endpoint(request: Request, data: IndustrySuggestRequest, db: Session = Depends(get_db)):
    tenant = getattr(request.state, "tenant", None)
    from utils.geo import get_client_ip, is_free_tier, is_restricted_region
    if is_free_tier(tenant) and is_restricted_region(get_client_ip(request)):
        raise HTTPException(451, "Free AI tier is not available in your region (EU, UK, or Switzerland) due to privacy requirements. Add your own API key in Settings → AI.")
    if not get_provider(tenant).is_available():
        raise HTTPException(503, "No AI provider available — check your API key settings")
    existing = [r.name for r in db.query(Industry).all()]
    known_commodities = [r.commodity for r in db.query(CommodityCarTypeMap).all()]
    try:
        from vision import suggest_industry
        result = suggest_industry(data.description, existing, known_commodities, tenant)
    except Exception as e:
        raise HTTPException(500, str(e))
    return {
        "industry_role": result.get("industry_role", "consumer"),
        "inbound_commodities": result.get("inbound_commodities", result.get("commodities", "")),
        "inbound_car_types": result.get("inbound_car_types", result.get("accepted_car_types", "")),
        "outbound_commodities": result.get("outbound_commodities", ""),
        "outbound_car_types": result.get("outbound_car_types", ""),
    }
