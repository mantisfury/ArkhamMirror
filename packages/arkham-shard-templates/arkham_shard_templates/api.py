"""
Templates Shard - FastAPI Routes

API endpoints for template management, versioning, and rendering.
"""

from typing import Optional, TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from arkham_frame.auth.dependencies import require_tenant_user
from arkham_frame.auth.models import User, UserRole
from .shard import TemplateSourceError

if TYPE_CHECKING:
    from .shard import TemplatesShard

from .models import (
    BulkActionRequest,
    BulkActionResponse,
    OutputFormat,
    Template,
    TemplateCreate,
    TemplateFilter,
    TemplateListResponse,
    TemplateRenderRequest,
    TemplateRenderResult,
    TemplateStatistics,
    TemplateType,
    TemplateTypeInfo,
    TemplateUpdate,
    TemplateVersion,
    TemplateVersionCreate,
    PlaceholderWarning,
)

async def require_template_access(request: Request, user: User = Depends(require_tenant_user)) -> User:
    if request.method not in {"GET", "HEAD"} and not UserRole.has_permission(user.role, "write"):
        raise HTTPException(status_code=403, detail="Analyst role required")
    return user


router = APIRouter(prefix="/api/templates", tags=["templates"], dependencies=[Depends(require_template_access)])


def get_shard(request: Request) -> "TemplatesShard":
    """Get the templates shard instance from app state."""
    shard = getattr(request.app.state, "templates_shard", None)
    if not shard:
        raise HTTPException(status_code=503, detail="Templates shard not available")
    return shard


# === Health & Status ===

@router.get("/health")
async def health(request: Request):
    """Health check endpoint."""
    shard = get_shard(request)
    return {
        "status": "healthy",
        "shard": "templates",
        "version": "0.1.0"
    }


@router.get("/count")
async def get_count(
    request: Request,
    active_only: bool = Query(False, description="Count only active templates")
):
    """
    Get total template count (for navigation badge).

    Args:
        request: FastAPI request
        active_only: Count only active templates

    Returns:
        Count response
    """
    shard = get_shard(request)
    count = await shard.get_count(active_only=active_only)
    return {"count": count}


@router.get("/stats", response_model=TemplateStatistics)
async def get_statistics(request: Request):
    """
    Get template statistics.

    Args:
        request: FastAPI request

    Returns:
        Template statistics including counts by type, versions, and recent templates
    """
    shard = get_shard(request)
    return await shard.get_statistics()


# === Template CRUD ===

@router.get("/", response_model=TemplateListResponse)
async def list_templates(
    request: Request,
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    template_type: Optional[TemplateType] = Query(None, description="Filter by template type"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    name_contains: Optional[str] = Query(None, description="Search by name"),
    sort: str = Query("created_at", description="Sort field"),
    order: str = Query("desc", description="Sort order (asc/desc)"),
):
    """
    List templates with pagination and filtering.

    Args:
        request: FastAPI request
        page: Page number (1-indexed)
        page_size: Number of items per page (max 100)
        template_type: Filter by template type
        is_active: Filter by active status
        name_contains: Search templates by name
        sort: Field to sort by
        order: Sort order (asc or desc)

    Returns:
        Paginated list of templates
    """
    shard = get_shard(request)

    # Build filters
    filters = TemplateFilter(
        template_type=template_type,
        is_active=is_active,
        name_contains=name_contains,
    )

    # Get templates
    templates, total = await shard.list_templates(
        page=page,
        page_size=page_size,
        filters=filters,
        sort=sort,
        order=order,
    )

    return TemplateListResponse(
        items=templates,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/", response_model=Template, status_code=201)
async def create_template(template_data: TemplateCreate, request: Request, user: User = Depends(require_template_access)):
    """
    Create a new template.

    Args:
        template_data: Template creation data
        request: FastAPI request

    Returns:
        Created template

    Raises:
        HTTPException: If template creation fails
    """
    shard = get_shard(request)

    try:
        template = await shard.create_template(template_data, created_by=str(user.id))
        return template
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Template operation failed") from exc


@router.get("/types", response_model=list[TemplateTypeInfo])
async def get_template_types(request: Request):
    """
    Get available template types with counts.

    Args:
        request: FastAPI request

    Returns:
        List of template type information
    """
    shard = get_shard(request)
    return await shard.get_template_types()


# === Bulk Actions ===

@router.post("/batch/activate", response_model=BulkActionResponse)
async def bulk_activate(bulk_request: BulkActionRequest, request: Request, user: User = Depends(require_template_access)):
    """
    Activate multiple templates.

    Args:
        bulk_request: Bulk action request with template IDs
        request: FastAPI request

    Returns:
        Bulk action result
    """
    shard = get_shard(request)

    processed = 0
    failed = 0
    errors = []

    for template_id in bulk_request.template_ids:
        try:
            result = await shard.activate_template(template_id, activated_by=str(user.id))
            if result:
                processed += 1
            else:
                failed += 1
                errors.append(f"Template {template_id} not found")
        except Exception as e:
            failed += 1
            errors.append(f"Template {template_id}: {str(e)}")

    return BulkActionResponse(
        success=(failed == 0),
        processed=processed,
        failed=failed,
        errors=errors,
        message=f"Activated {processed} templates, {failed} failed"
    )


@router.post("/batch/deactivate", response_model=BulkActionResponse)
async def bulk_deactivate(bulk_request: BulkActionRequest, request: Request, user: User = Depends(require_template_access)):
    """
    Deactivate multiple templates.

    Args:
        bulk_request: Bulk action request with template IDs
        request: FastAPI request

    Returns:
        Bulk action result
    """
    shard = get_shard(request)

    processed = 0
    failed = 0
    errors = []

    for template_id in bulk_request.template_ids:
        try:
            result = await shard.deactivate_template(template_id, deactivated_by=str(user.id))
            if result:
                processed += 1
            else:
                failed += 1
                errors.append(f"Template {template_id} not found")
        except Exception as e:
            failed += 1
            errors.append(f"Template {template_id}: {str(e)}")

    return BulkActionResponse(
        success=(failed == 0),
        processed=processed,
        failed=failed,
        errors=errors,
        message=f"Deactivated {processed} templates, {failed} failed"
    )


@router.post("/batch/delete", response_model=BulkActionResponse)
async def bulk_delete(bulk_request: BulkActionRequest, request: Request, user: User = Depends(require_template_access)):
    """
    Delete multiple templates.

    Args:
        bulk_request: Bulk action request with template IDs
        request: FastAPI request

    Returns:
        Bulk action result
    """
    shard = get_shard(request)

    processed = 0
    failed = 0
    errors = []

    for template_id in bulk_request.template_ids:
        try:
            result = await shard.delete_template(template_id, deleted_by=str(user.id))
            if result:
                processed += 1
            else:
                failed += 1
                errors.append(f"Template {template_id} not found")
        except Exception as e:
            failed += 1
            errors.append(f"Template {template_id}: {str(e)}")

    return BulkActionResponse(
        success=(failed == 0),
        processed=processed,
        failed=failed,
        errors=errors,
        message=f"Deleted {processed} templates, {failed} failed"
    )


@router.get("/{template_id}", response_model=Template)
async def get_template(template_id: str, request: Request):
    """
    Get a template by ID.

    Args:
        template_id: Template ID
        request: FastAPI request

    Returns:
        Template details

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)
    template = await shard.get_template(template_id)

    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    return template


@router.put("/{template_id}", response_model=Template)
async def update_template(
    template_id: str,
    update_data: TemplateUpdate,
    request: Request,
    user: User = Depends(require_template_access),
    create_version: bool = Query(True, description="Create new version on content change")
):
    """
    Update an existing template.

    Args:
        template_id: Template ID
        update_data: Update data
        request: FastAPI request
        create_version: Whether to create new version on content change

    Returns:
        Updated template

    Raises:
        HTTPException: If template not found or update fails
    """
    shard = get_shard(request)

    try:
        template = await shard.update_template(
            template_id,
            update_data,
            updated_by=str(user.id),
            create_version=create_version
        )

        if not template:
            raise HTTPException(status_code=404, detail="Template not found")

        return template
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Template operation failed") from exc


@router.delete("/{template_id}")
async def delete_template(template_id: str, request: Request, user: User = Depends(require_template_access)):
    """
    Delete a template.

    Args:
        template_id: Template ID
        request: FastAPI request

    Returns:
        Success response

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)
    success = await shard.delete_template(template_id, deleted_by=str(user.id))

    if not success:
        raise HTTPException(status_code=404, detail="Template not found")

    return {"deleted": True, "template_id": template_id}


@router.post("/{template_id}/activate", response_model=Template)
async def activate_template(template_id: str, request: Request, user: User = Depends(require_template_access)):
    """
    Activate a template.

    Args:
        template_id: Template ID
        request: FastAPI request

    Returns:
        Updated template

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)
    try:
        template = await shard.activate_template(template_id, activated_by=str(user.id))
    except TemplateSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    return template


@router.post("/{template_id}/deactivate", response_model=Template)
async def deactivate_template(template_id: str, request: Request, user: User = Depends(require_template_access)):
    """
    Deactivate a template.

    Args:
        template_id: Template ID
        request: FastAPI request

    Returns:
        Updated template

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)
    template = await shard.deactivate_template(template_id, deactivated_by=str(user.id))

    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    return template


# === Versioning ===

@router.get("/{template_id}/versions", response_model=list[TemplateVersion])
async def get_template_versions(template_id: str, request: Request):
    """
    Get all versions of a template.

    Args:
        template_id: Template ID
        request: FastAPI request

    Returns:
        List of template versions (newest first)

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)

    # Check template exists
    template = await shard.get_template(template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    versions = await shard.get_versions(template_id)
    return versions


@router.post("/{template_id}/versions", response_model=TemplateVersion, status_code=201)
async def create_template_version(
    template_id: str,
    version_data: TemplateVersionCreate,
    request: Request,
    user: User = Depends(require_template_access),
):
    """
    Create a new version of a template.

    Args:
        template_id: Template ID
        version_data: Version creation data
        request: FastAPI request

    Returns:
        Created version

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)
    try:
        version = await shard.create_version(template_id, version_data, created_by=str(user.id))
    except TemplateSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not version:
        raise HTTPException(status_code=404, detail="Template not found")

    return version


@router.get("/{template_id}/versions/{version_id}", response_model=TemplateVersion)
async def get_template_version(template_id: str, version_id: str, request: Request):
    """
    Get a specific template version.

    Args:
        template_id: Template ID
        version_id: Version ID
        request: FastAPI request

    Returns:
        Template version

    Raises:
        HTTPException: If template or version not found
    """
    shard = get_shard(request)
    version = await shard.get_version(template_id, version_id)

    if not version:
        raise HTTPException(status_code=404, detail="Version not found")

    return version


@router.post("/{template_id}/restore/{version_id}", response_model=Template)
async def restore_template_version(template_id: str, version_id: str, request: Request, user: User = Depends(require_template_access)):
    """
    Restore a template to a previous version.

    This creates a new version with the content from the specified version.

    Args:
        template_id: Template ID
        version_id: Version ID to restore
        request: FastAPI request

    Returns:
        Updated template

    Raises:
        HTTPException: If template or version not found
    """
    shard = get_shard(request)
    try:
        template = await shard.restore_version(template_id, version_id, restored_by=str(user.id))
    except TemplateSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not template:
        raise HTTPException(status_code=404, detail="Template or version not found")

    return template


# === Rendering ===

@router.post("/{template_id}/render", response_model=TemplateRenderResult)
async def render_template(template_id: str, render_request: TemplateRenderRequest, request: Request):
    """
    Render a template with provided data.

    Args:
        template_id: Template ID
        render_request: Render request with data and options
        request: FastAPI request

    Returns:
        Rendered template result

    Raises:
        HTTPException: If template not found or rendering fails
    """
    shard = get_shard(request)

    try:
        result = await shard.render_template(template_id, render_request)

        if not result:
            raise HTTPException(status_code=404, detail="Template not found")

        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Template operation failed") from exc


@router.post("/{template_id}/preview", response_model=TemplateRenderResult)
async def preview_template(
    template_id: str,
    request: Request,
    data: Optional[dict] = None
):
    """
    Preview a template with sample or provided data.

    If no data is provided, uses placeholder examples or defaults.

    Args:
        template_id: Template ID
        request: FastAPI request
        data: Optional preview data

    Returns:
        Rendered preview result

    Raises:
        HTTPException: If template not found or preview fails
    """
    shard = get_shard(request)

    try:
        result = await shard.preview_template(template_id, data)

        if not result:
            raise HTTPException(status_code=404, detail="Template not found")

        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Template operation failed") from exc


@router.post("/{template_id}/validate", response_model=list[PlaceholderWarning])
async def validate_template_data(template_id: str, data: dict, request: Request):
    """
    Validate placeholder data without rendering.

    Args:
        template_id: Template ID
        data: Data to validate against placeholders
        request: FastAPI request

    Returns:
        List of validation warnings and errors

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)

    try:
        warnings = await shard.validate_placeholders(template_id, data)
        return warnings
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Template operation failed") from exc


# === Metadata ===

@router.get("/{template_id}/placeholders", response_model=list)
async def get_template_placeholders(template_id: str, request: Request):
    """
    Get placeholder definitions for a template.

    Args:
        template_id: Template ID
        request: FastAPI request

    Returns:
        List of placeholder definitions

    Raises:
        HTTPException: If template not found
    """
    shard = get_shard(request)
    template = await shard.get_template(template_id)

    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    return template.placeholders
