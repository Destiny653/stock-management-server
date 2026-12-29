"""Storefront admin API – authenticated endpoints for org admins to manage their store"""
from typing import List, Any, Optional
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query

from api import deps
from core.uploads import get_upload_dir
from models.user import User
from models.platform_settings import PlatformSettings
from models.storefront_config import StorefrontConfig, ThemeConfig, HeroSlide, SocialLinks
from models.product_review import ProductReview
from models.storefront_order import StorefrontOrder, StorefrontOrderStatus
from schemas.storefront_config import StorefrontConfigCreate, StorefrontConfigUpdate
from services.stripe import StripeService

router = APIRouter()


@router.get("/config")
async def get_storefront_config(
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """Get own organization's storefront config."""
    import json
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    config = await StorefrontConfig.find_one({"organization_id": org_id})
    platform_settings = await PlatformSettings.find_one()
    platform_allowed = platform_settings.allowed_payment_methods if platform_settings else ["mtn", "orange"]
    # Stripe temporarily disabled platform-wide
    platform_allowed = [m for m in (platform_allowed or []) if m != "stripe"]

    if not config:
        return {"platform_allowed_payment_methods": platform_allowed}

    # Use model_dump_json to safely serialize ObjectId/_id fields, then parse back to dict
    config_dict = json.loads(config.model_dump_json())
    config_dict["platform_allowed_payment_methods"] = platform_allowed
    return config_dict


@router.put("/config")
async def update_storefront_config(
    config_in: StorefrontConfigUpdate,
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """Create or update storefront config for the user's organization."""
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    if current_user.role not in ["admin", "administrator", "owner", "manager", "store_manager"]:
        raise HTTPException(status_code=403, detail="Only admins/managers can manage storefront")

    config = await StorefrontConfig.find_one({"organization_id": org_id})

    if config:
        # Update existing
        update_data = config_in.model_dump(exclude_unset=True)

        platform_settings = await PlatformSettings.find_one()
        if not platform_settings:
            platform_settings = PlatformSettings()
        allowed_methods = platform_settings.allowed_payment_methods or []

        if "accepted_payment_methods" in update_data and update_data["accepted_payment_methods"] is not None and allowed_methods:
            invalid = [m for m in update_data["accepted_payment_methods"] if m not in allowed_methods]
            if invalid:
                raise HTTPException(
                    status_code=400,
                    detail=f"Selected payment methods are not allowed by the platform: {', '.join(invalid)}"
                )

        # Handle nested theme update (merge, don't replace)
        if "theme" in update_data and update_data["theme"]:
            existing_theme = config.theme.model_dump() if config.theme else {}
            for k, v in update_data["theme"].items():
                if v is not None:
                    existing_theme[k] = v
            update_data["theme"] = existing_theme

        # Handle nested social_links update (merge)
        if "social_links" in update_data and update_data["social_links"]:
            existing_social = config.social_links.model_dump() if config.social_links else {}
            for k, v in update_data["social_links"].items():
                if v is not None:
                    existing_social[k] = v
            update_data["social_links"] = existing_social

        # Clean up removed hero slides
        if "hero_slides" in update_data and update_data["hero_slides"] is not None:
            old_images = [slide.image_url for slide in (config.hero_slides or []) if slide.image_url]
            new_images = [slide["image_url"] for slide in update_data["hero_slides"] if slide.get("image_url")]
            from core.uploads import delete_upload
            for img in old_images:
                if img not in new_images:
                    await delete_upload(img)

        update_data["updated_at"] = datetime.utcnow()

        # Slug uniqueness check
        if "slug" in update_data and update_data["slug"] != config.slug:
            existing = await StorefrontConfig.find_one({"slug": update_data["slug"]})
            if existing:
                raise HTTPException(status_code=400, detail="This slug is already taken")

        await config.update({"$set": update_data})
        # Keep Organization.logo_url in sync so marketplace cards/icons reflect logo changes
        if "logo_url" in update_data:
            try:
                from beanie import PydanticObjectId
                from models.organization import Organization
                org = await Organization.get(PydanticObjectId(org_id))
                if org:
                    org.logo_url = update_data.get("logo_url") or None
                    await org.save()
            except Exception:
                pass
        # Fetch the updated config to return the latest state
        updated_config = await StorefrontConfig.get(config.id)
        return updated_config
    else:
        # Create new
        data = config_in.model_dump(exclude_unset=True)
        if "slug" not in data or not data["slug"]:
            raise HTTPException(status_code=400, detail="slug is required for initial setup")
        if "store_name" not in data or not data["store_name"]:
            raise HTTPException(status_code=400, detail="store_name is required for initial setup")

        # Slug uniqueness check
        existing = await StorefrontConfig.find_one({"slug": data["slug"]})
        if existing:
            raise HTTPException(status_code=400, detail="This slug is already taken")

        platform_settings = await PlatformSettings.find_one()
        if not platform_settings:
            platform_settings = PlatformSettings()
        allowed_methods = platform_settings.allowed_payment_methods or []

        if "accepted_payment_methods" in data and data["accepted_payment_methods"] is not None and allowed_methods:
            invalid = [m for m in data["accepted_payment_methods"] if m not in allowed_methods]
            if invalid:
                raise HTTPException(
                    status_code=400,
                    detail=f"Selected payment methods are not allowed by the platform: {', '.join(invalid)}"
                )

        # Build theme
        theme_data = data.pop("theme", None) or {}
        theme = ThemeConfig(**theme_data)

        # Build social links
        social_data = data.pop("social_links", None) or {}
        social = SocialLinks(**social_data)

        # Build hero slides
        hero_data = data.pop("hero_slides", [])
        hero_slides = [HeroSlide(**s) for s in hero_data]

        config = StorefrontConfig(
            organization_id=org_id,
            theme=theme,
            social_links=social,
            hero_slides=hero_slides,
            **data,
        )
        await config.create()
        if data.get("logo_url"):
            try:
                from beanie import PydanticObjectId
                from models.organization import Organization
                org = await Organization.get(PydanticObjectId(org_id))
                if org:
                    org.logo_url = data.get("logo_url")
                    await org.save()
            except Exception:
                pass
        return config


@router.post("/config/stripe/connect")
async def connect_stripe_account(
    return_url: str = Query(..., description="URL to redirect to after onboarding"),
    refresh_url: str = Query(..., description="URL to redirect to if onboarding fails/expires"),
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """Generate a Stripe Connect onboarding link for the organization."""
    raise HTTPException(
        status_code=503,
        detail="Stripe Connect is temporarily disabled. Card payments will be available later.",
    )


@router.get("/config/stripe/status")
async def check_stripe_status(
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """Check the Stripe Connect onboarding status and update config."""
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    config = await StorefrontConfig.find_one({"organization_id": org_id})
    if not config or not config.stripe_account_id:
        return {"stripe_charges_enabled": False}

    is_enabled = StripeService.check_account_status(config.stripe_account_id)
    if is_enabled != config.stripe_charges_enabled:
        config.stripe_charges_enabled = is_enabled
        await config.save()

    return {
        "stripe_account_id": config.stripe_account_id,
        "stripe_charges_enabled": config.stripe_charges_enabled
    }


@router.post("/config/upload-image")
async def upload_storefront_image(
    file: UploadFile = File(...),
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """Upload a storefront image (hero, logo, banner). Accepts HEIC/HEIF."""
    if current_user.role not in ["admin", "administrator", "owner", "manager", "store_manager"]:
        raise HTTPException(status_code=403, detail="Only admins/managers can upload images")

    from core.image_upload import prepare_image_upload
    from core.uploads import upload_to_gridfs

    try:
        get_upload_dir("storefront")
    except Exception:
        pass

    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Empty file")

    prepared_bytes, filename, content_type = prepare_image_upload(
        file_bytes, file.filename, file.content_type
    )
    try:
        url = await upload_to_gridfs(
            prepared_bytes, filename, bucket_name="storefront", content_type=content_type
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save image to storage: {exc}")
    return {"url": url}


@router.get("/reviews")
async def list_reviews(
    is_approved: Optional[bool] = None,
    skip: int = 0,
    limit: int = 50,
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """List all reviews for the organization (for moderation)."""
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    query = {"organization_id": org_id}
    if is_approved is not None:
        query["is_approved"] = is_approved

    reviews = await ProductReview.find(query).sort("-created_at").skip(skip).limit(limit).to_list()
    return reviews


@router.put("/reviews/{review_id}/approve")
async def approve_review(
    review_id: str,
    approve: bool = True,
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """Approve or reject a review."""
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    if current_user.role not in ["admin", "administrator", "owner", "manager", "store_manager"]:
        raise HTTPException(status_code=403, detail="Only admins/managers can moderate reviews")

    try:
        from beanie import PydanticObjectId
        obj_id = PydanticObjectId(review_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid review ID")

    review = await ProductReview.find_one({"_id": obj_id, "organization_id": org_id})
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")

    review.is_approved = approve
    await review.save()

    return {"message": f"Review {'approved' if approve else 'rejected'}", "id": str(review.id)}


@router.delete("/reviews/{review_id}")
async def delete_review(
    review_id: str,
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """Delete a review."""
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    try:
        from beanie import PydanticObjectId
        obj_id = PydanticObjectId(review_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid review ID")

    review = await ProductReview.find_one({"_id": obj_id, "organization_id": org_id})
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")

    await review.delete()
    return {"message": "Review deleted"}


@router.get("/orders")
async def list_storefront_orders(
    status: Optional[str] = None,
    skip: int = 0,
    limit: int = 50,
    current_user: User = Depends(deps.get_current_active_user),
) -> Any:
    """List storefront orders for the organization."""
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    query = {"organization_id": org_id}
    if status:
        query["status"] = status

    orders = await StorefrontOrder.find(query).sort("-created_at").skip(skip).limit(limit).to_list()
    return orders


@router.put("/orders/{order_id}/status")
async def update_order_status(
    order_id: str,
    new_status: str = Query(..., pattern="^(pending|confirmed|processing|completed|paid|cancelled)$"),
    current_user: User = Depends(deps.get_current_active_user),
    _: None = Depends(deps.require_active_subscription),
) -> Any:
    """Update storefront order status (requires active monthly subscription; notifies platform)."""
    from models.alert import Alert, AlertType, AlertPriority

    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="No organization associated with user")

    try:
        from beanie import PydanticObjectId
        obj_id = PydanticObjectId(order_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid order ID")

    order = await StorefrontOrder.find_one({"_id": obj_id, "organization_id": org_id})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    prev_status = str(order.status.value if hasattr(order.status, "value") else order.status)
    order.status = StorefrontOrderStatus(new_status)
    order.updated_at = datetime.utcnow()
    history = list(order.status_history or [])
    history.append({
        "from_status": prev_status,
        "to_status": new_status,
        "updated_by": current_user.full_name or current_user.email,
        "at": order.updated_at.isoformat(),
    })
    order.status_history = history
    await order.save()

    # Notify platform owner on global marketplace order progress
    try:
        await Alert(
            organization_id="platform",
            type=AlertType.STOREFRONT_ORDER,
            priority=AlertPriority.MEDIUM,
            title=f"Order {order.order_ref} → {new_status.title()}",
            message=f"{order.org_name or 'Organization'} updated order {order.order_ref} from {prev_status} to {new_status}.",
            action_url=f"/platform-store-management?ref={order.order_ref}",
        ).create()
    except Exception:
        pass

    return {"message": f"Order status updated to {new_status}", "order_ref": order.order_ref, "status": new_status}
