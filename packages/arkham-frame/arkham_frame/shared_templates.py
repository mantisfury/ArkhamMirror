"""In-process access to the optional Templates shard for authenticated document routes."""

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request
from pydantic import BaseModel

if TYPE_CHECKING:
    from arkham_shard_templates.models import Template
    from arkham_shard_templates.shard import TemplatesShard


class SharedTemplateInfo(BaseModel):
    id: str
    name: str
    description: str
    template_type: str
    content: str
    placeholders: list[dict[str, Any]]
    created_at: str
    updated_at: str


class SharedTemplatesResponse(BaseModel):
    templates: list[SharedTemplateInfo]
    count: int
    source: str = "templates-shard"


def _templates(request: Request) -> "TemplatesShard":
    shard = getattr(request.app.state, "templates_shard", None)
    if shard is None:
        raise HTTPException(status_code=503, detail="Templates shard not available")
    return shard


async def list_shared_templates(request: Request, template_type: str, limit: int) -> SharedTemplatesResponse:
    shard = _templates(request)
    from arkham_shard_templates.models import TemplateFilter

    templates, _ = await shard.list_templates(
        page_size=limit,
        filters=TemplateFilter(template_type=template_type, is_active=True),
    )
    items = [SharedTemplateInfo.model_validate(t.model_dump(mode="json")) for t in templates]
    return SharedTemplatesResponse(templates=items, count=len(items))


async def get_shared_template(request: Request, template_id: str) -> "Template":
    template = await _templates(request).get_template(template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return template


async def render_shared_template(
    request: Request, template_id: str, values: dict[str, Any]
) -> tuple[str, str]:
    template = await get_shared_template(request, template_id)
    from arkham_shard_templates.models import TemplateRenderRequest

    try:
        result = await _templates(request).render_template(
            template_id, TemplateRenderRequest(data=values)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Template could not be rendered") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return template.name, result.rendered_content
