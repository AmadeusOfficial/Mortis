"""会社详情接口：读聚合结果、改显示名/别名/官网/图标。"""

from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from mortis.api.deps import ServicesDep, SessionDep
from mortis.api.routes.items import WallItem
from mortis.items import companies as company_service

router = APIRouter(prefix="/api")


class CompanyDetailOut(BaseModel):
    id: str
    name: str
    aliases: list[str]
    website: str | None = None
    logo_url: str | None = None
    work_count: int
    year_start: int | None = None
    year_end: int | None = None
    library_id: int | None = None
    data_type_id: str | None = None
    backdrop_url: str | None = None
    works: list[WallItem]


class CompanyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    aliases: list[str] = []
    website: str | None = None
    logo_url: str | None = None


def _check_url(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail=f"{label}要填 http:// 或 https:// 开头的地址")
    return cleaned


@router.get("/companies/{company_id}", response_model=CompanyDetailOut)
def read_company(
    company_id: str, session: SessionDep, services: ServicesDep
) -> dict[str, Any]:
    detail = company_service.company_detail(session, company_id, services.data_dir)
    if detail is None:
        raise HTTPException(status_code=404, detail="没有这个会社")
    return detail


@router.put("/companies/{company_id}", response_model=CompanyDetailOut)
def update_company(
    company_id: str,
    body: CompanyUpdate,
    session: SessionDep,
    services: ServicesDep,
) -> dict[str, Any]:
    company = company_service.profile_for_update(session, company_id, services.data_dir)
    if company is None:
        raise HTTPException(status_code=404, detail="没有这个会社")
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="显示名称不能为空")
    aliases: list[str] = []
    seen: set[str] = set()
    for alias in body.aliases:
        cleaned = alias.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            aliases.append(cleaned)
    website = _check_url(body.website, "官网")
    logo_url = _check_url(body.logo_url, "图标地址")
    company_service.save_profile(
        services.data_dir,
        company_id,
        name=name,
        aliases=aliases,
        website=website,
        logo_url=logo_url,
        match_keys=company.tokens,
    )
    detail = company_service.company_detail(session, company_id, services.data_dir)
    if detail is None:
        raise HTTPException(status_code=404, detail="没有这个会社")
    return detail