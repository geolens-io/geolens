"""Link-preview HTML that nginx serves to unfurl crawlers on ``/datasets/<id>``."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db
from app.core.public_urls import get_shareable_app_url, join_public_url
from app.modules.catalog.authorization import check_dataset_access_or_anonymous
from app.modules.catalog.datasets.domain.service import get_dataset
from app.modules.catalog.link_preview import (
    link_preview_response,
    preview_description,
    site_card_image_url,
)

router = APIRouter(prefix="/datasets", include_in_schema=False)


@router.get("/{dataset_id}/link-preview", response_class=HTMLResponse)
async def dataset_link_preview_endpoint(
    dataset_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Open Graph and Twitter tags for a dataset an anonymous caller may read.

    Crawlers are treated as anonymous whatever credentials the request
    carries. A dataset they can't read answers 404 with the same body as a
    missing one, as does a deployment without a verified public app origin;
    nginx serves the SPA shell for any 404.
    """
    dataset = await get_dataset(db, dataset_id)
    app_url = await get_shareable_app_url(db, request=request)
    if dataset is None or app_url is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
        )
    await check_dataset_access_or_anonymous(db, dataset, dataset_id, None)

    return link_preview_response(
        page_url=join_public_url(app_url, f"/datasets/{dataset.id}"),
        image_url=await site_card_image_url(db, request),
        title=dataset.record.title,
        description=preview_description(
            dataset.record.summary, "View this dataset on GeoLens"
        ),
    )
