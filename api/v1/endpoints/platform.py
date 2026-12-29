from typing import Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException
from models.platform_settings import PlatformSettings
from models.user import User
from api.deps import get_current_active_user
from pydantic import BaseModel

router = APIRouter()

class PlatformSettingsUpdate(BaseModel):
    support_whatsapp: Optional[str] = None
    marketplace_whatsapp: Optional[str] = None
    support_email: Optional[str] = None
    platform_name: Optional[str] = None
    default_currency: Optional[str] = None
    default_hero_image: Optional[str] = None
    allowed_payment_methods: Optional[List[str]] = None

@router.get("/settings")
async def get_platform_settings() -> Any:
    """Publicly get platform settings."""
    settings = await PlatformSettings.find_one()
    if not settings:
        # Return default if not initialized
        return {
            "support_whatsapp": "+237670000000",
            "marketplace_whatsapp": "+237670000000",
            "support_email": "support@stockflow.com",
            "platform_name": "StockFlow",
            "default_currency": "CFAF",
            "default_hero_image": None,
            "allowed_payment_methods": [
                "mtn",
                "orange",
            ],
        }
    return settings

@router.put("/settings")
async def update_platform_settings(
    settings_in: PlatformSettingsUpdate,
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """Update platform settings (Platform Staff only)."""
    if current_user.user_type != "platform-staff":
        raise HTTPException(status_code=403, detail="Not authorized to update platform settings")
    
    settings = await PlatformSettings.find_one()
    if not settings:
        settings = PlatformSettings()
    
    if settings_in.support_whatsapp is not None:
        settings.support_whatsapp = settings_in.support_whatsapp.strip()
    if settings_in.marketplace_whatsapp is not None:
        cleaned_mp = settings_in.marketplace_whatsapp.strip()
        settings.marketplace_whatsapp = cleaned_mp
        if isinstance(settings.marketplace_theme, dict):
            next_mp_theme = dict(settings.marketplace_theme)
            next_mp_theme["whatsapp_number"] = cleaned_mp
            settings.marketplace_theme = next_mp_theme
    if settings_in.support_email is not None:
        settings.support_email = settings_in.support_email
    if settings_in.platform_name is not None:
        settings.platform_name = settings_in.platform_name
    if settings_in.default_currency is not None:
        settings.default_currency = settings_in.default_currency
    if settings_in.default_hero_image is not None:
        settings.default_hero_image = settings_in.default_hero_image
    if settings_in.allowed_payment_methods is not None:
        # Stripe temporarily disabled — strip from persisted platform settings
        settings.allowed_payment_methods = [
            m for m in settings_in.allowed_payment_methods if m != "stripe"
        ]
        
    await settings.save()
    return settings

from fastapi import UploadFile, File
import uuid
import os
from core.uploads import upload_to_gridfs

@router.post("/upload-default-hero")
async def upload_default_hero(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """Upload default platform hero banner (Platform Staff only). Accepts HEIC/HEIF."""
    if current_user.user_type != "platform-staff":
        raise HTTPException(status_code=403, detail="Not authorized")

    from core.image_upload import prepare_image_upload

    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Empty file")

    prepared_bytes, filename, content_type = prepare_image_upload(
        file_bytes, file.filename, file.content_type
    )
    # Keep recognizable prefix for platform default hero
    filename = f"default-hero-{filename}"
    url = await upload_to_gridfs(
        prepared_bytes, filename, bucket_name="storefront", content_type=content_type
    )
    
    # Save directly to platform settings as well
    settings = await PlatformSettings.find_one()
    if not settings:
        settings = PlatformSettings()
    
    # Optional: Delete old default hero image if it exists
    if settings.default_hero_image:
        try:
            from motor.motor_asyncio import AsyncIOMotorGridFSBucket
            from db.mongodb import db
            fs = AsyncIOMotorGridFSBucket(db, bucket_name="storefront")
            old_filename = settings.default_hero_image.split("/")[-1]
            cursor = fs.find({"filename": old_filename})
            file_docs = await cursor.to_list(length=1)
            if file_docs:
                await fs.delete(file_docs[0]["_id"])
        except Exception as e:
            print(f"Failed to delete old default hero: {e}")
            
    settings.default_hero_image = url
    await settings.save()
    
    return {"url": url}


from models.product import Product
from models.storefront_config import StorefrontConfig
from core.uploads import UPLOAD_ROOT
from motor.motor_asyncio import AsyncIOMotorGridFSBucket
from pathlib import Path

@router.post("/cleanup-images")
async def cleanup_orphaned_images(
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """Scan and delete all orphaned images in GridFS and local storage (Platform Staff only)."""
    if current_user.user_type != "platform-staff":
        raise HTTPException(status_code=403, detail="Not authorized")

    # 1. Gather all active files referenced in DB
    active_product_files = set()
    active_storefront_files = set()

    products = await Product.find_all().to_list()
    for p in products:
        if p.image_url:
            filename = p.image_url.split("/")[-1]
            active_product_files.add(filename)
        for v in p.variants:
            if v.image_url:
                filename = v.image_url.split("/")[-1]
                active_product_files.add(filename)

    configs = await StorefrontConfig.find_all().to_list()
    for c in configs:
        if c.logo_url:
            active_storefront_files.add(c.logo_url.split("/")[-1])
        if c.banner_url:
            active_storefront_files.add(c.banner_url.split("/")[-1])
        if c.hero_slides:
            for slide in c.hero_slides:
                if slide.image_url:
                    active_storefront_files.add(slide.image_url.split("/")[-1])

    settings = await PlatformSettings.find_one()
    if settings and settings.default_hero_image:
        active_storefront_files.add(settings.default_hero_image.split("/")[-1])

    deleted_count = 0
    from db.mongodb import db

    # 2. Cleanup GridFS
    if db is not None:
        for bucket, active_set in [("products", active_product_files), ("storefront", active_storefront_files)]:
            try:
                fs = AsyncIOMotorGridFSBucket(db, bucket_name=bucket)
                cursor = fs.find({})
                file_docs = await cursor.to_list(length=10000)
                for doc in file_docs:
                    filename = doc.get("filename")
                    if filename and filename not in active_set:
                        await fs.delete(doc["_id"])
                        deleted_count += 1
            except Exception as e:
                print(f"GridFS cleanup failed for {bucket}: {e}")

    # 3. Cleanup Local Filesystem
    for subdir, active_set in [("products", active_product_files), ("storefront", active_storefront_files)]:
        local_dir = UPLOAD_ROOT / subdir
        if local_dir.exists():
            try:
                for file_path in local_dir.iterdir():
                    if file_path.is_file():
                        if file_path.name not in active_set:
                            file_path.unlink()
                            deleted_count += 1
            except Exception as e:
                print(f"Local cleanup failed for {subdir}: {e}")

    return {
        "status": "success",
        "deleted_images_count": deleted_count,
        "message": f"Successfully cleaned up {deleted_count} orphaned images."
    }


# ---------------------------------------------------------------------------
# Platform Catalog Quick-Assign (Strictly Tenant-Isolated Cloning)
# ---------------------------------------------------------------------------

from models.category import Category
from models.organization import Organization
from models.product import ProductStatus, ProductVariant


class CatalogAssignRequest(BaseModel):
    target_org_ids: List[str]
    category_ids: List[str] = []
    product_ids: List[str] = []
    include_category_products: bool = False
    initial_stock: int = 0
    copy_pricing: bool = True


def _doc_id(doc: Any) -> str:
    return str(getattr(doc, "id", ""))


@router.get("/catalog-assign/sources")
async def get_catalog_assign_sources(
    organization_id: Optional[str] = None,
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """List organizations, categories, and products available for quick-assign cloning (Platform Staff only)."""
    if current_user.user_type != "platform-staff":
        raise HTTPException(status_code=403, detail="Not authorized to manage platform catalog assignments")

    orgs = await Organization.find_all().to_list()
    org_list = [
        {
            "id": _doc_id(o),
            "name": o.name,
            "code": o.code,
            "city": o.city or "",
            "status": str(o.status.value if hasattr(o.status, "value") else o.status),
        }
        for o in orgs
    ]
    org_name_map = {o["id"]: o["name"] for o in org_list}

    cat_query = {"organization_id": organization_id} if organization_id else {}
    cats = await Category.find(cat_query).to_list()
    cat_list = [
        {
            "id": _doc_id(c),
            "organization_id": c.organization_id,
            "organization_name": org_name_map.get(c.organization_id, "Organization"),
            "name": c.name,
            "description": c.description or "",
            "color": c.color or "#3b82f6",
            "icon": c.icon or "tag",
        }
        for c in cats
    ]

    prod_query = {"organization_id": organization_id} if organization_id else {}
    prods = await Product.find(prod_query).to_list()
    prod_list = [
        {
            "id": _doc_id(p),
            "organization_id": p.organization_id,
            "organization_name": org_name_map.get(p.organization_id, "Organization"),
            "name": p.name,
            "category": p.category or "Other",
            "brand": p.brand or "",
            "sku": p.sku or (p.variants[0].sku if p.variants else ""),
            "selling_price": float(p.selling_price or (p.variants[0].unit_price if p.variants else 0)),
            "image_url": p.image_url or (p.variants[0].image_url if p.variants else None),
            "variant_count": len(p.variants or []),
        }
        for p in prods
    ]

    return {
        "organizations": org_list,
        "categories": cat_list,
        "products": prod_list,
    }


@router.post("/catalog-assign")
async def assign_catalog_to_organizations(
    payload: CatalogAssignRequest,
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """
    Quick-assign categories and/or products to target organizations as strictly isolated copies.
    Each target org receives its own independent records (new IDs, zero shared stock, orders, or data).
    """
    if current_user.user_type != "platform-staff":
        raise HTTPException(status_code=403, detail="Not authorized to assign catalog items")

    target_ids = [tid.strip() for tid in payload.target_org_ids if tid and tid.strip()]
    target_ids = list(dict.fromkeys(target_ids))
    if not target_ids:
        raise HTTPException(status_code=400, detail="Select at least one target organization")

    category_ids = list(dict.fromkeys([cid.strip() for cid in payload.category_ids if cid and cid.strip()]))
    product_ids = list(dict.fromkeys([pid.strip() for pid in payload.product_ids if pid and pid.strip()]))
    if not category_ids and not product_ids:
        raise HTTPException(status_code=400, detail="Select at least one category or product to assign")

    initial_stock = max(0, int(payload.initial_stock or 0))

    # Resolve valid target organizations
    target_orgs: List[Organization] = []
    for tid in target_ids:
        org = await Organization.get(tid)
        if org:
            target_orgs.append(org)
    if not target_orgs:
        raise HTTPException(status_code=404, detail="No valid target organizations found")

    # Fetch selected source categories
    source_categories: List[Category] = []
    for cid in category_ids:
        cat = await Category.get(cid)
        if cat:
            source_categories.append(cat)

    # Fetch selected source products
    source_products_map: dict[str, Product] = {}
    for pid in product_ids:
        prod = await Product.get(pid)
        if prod:
            source_products_map[_doc_id(prod)] = prod

    # Optionally include products belonging to the selected categories (scoped to each category's source org)
    if payload.include_category_products and source_categories:
        for cat in source_categories:
            cat_prods = await Product.find(
                {
                    "organization_id": cat.organization_id,
                    "category": cat.name,
                }
            ).to_list()
            for cp in cat_prods:
                source_products_map[_doc_id(cp)] = cp

    source_products = list(source_products_map.values())

    # Build lookup of category metadata by (org_id, lower_name) so cloned products also bring category metadata
    cat_meta_by_name: dict[str, Category] = {c.name.strip().lower(): c for c in source_categories}

    results = []
    total_cats_created = 0
    total_prods_created = 0

    for target_org in target_orgs:
        tid = _doc_id(target_org)
        org_prefix = (target_org.code or target_org.name[:4] or "ORG").upper().replace(" ", "")[:6]

        existing_cats = await Category.find({"organization_id": tid}).to_list()
        existing_cat_names = {c.name.strip().lower() for c in existing_cats}

        existing_prods = await Product.find({"organization_id": tid}).to_list()
        existing_prod_names = {p.name.strip().lower() for p in existing_prods}

        cats_created = 0
        cats_skipped = 0
        prods_created = 0
        prods_skipped = 0

        # 1. Clone explicitly selected categories (skip if source == target or name already exists)
        for cat in source_categories:
            key = cat.name.strip().lower()
            if cat.organization_id == tid or key in existing_cat_names:
                cats_skipped += 1
                continue
            new_cat = Category(
                organization_id=tid,
                name=cat.name.strip(),
                description=cat.description,
                color=cat.color or "#3b82f6",
                icon=cat.icon or "tag",
            )
            await new_cat.insert()
            existing_cat_names.add(key)
            cats_created += 1

        # 2. Clone products as strictly isolated copies belonging to target_org
        for prod in source_products:
            name_key = prod.name.strip().lower()
            if prod.organization_id == tid or name_key in existing_prod_names:
                prods_skipped += 1
                continue

            # Auto-ensure category exists in target org
            cat_name = (prod.category or "Other").strip()
            cat_key = cat_name.lower()
            if cat_key not in existing_cat_names:
                src_cat = cat_meta_by_name.get(cat_key)
                auto_cat = Category(
                    organization_id=tid,
                    name=cat_name,
                    description=src_cat.description if src_cat else None,
                    color=src_cat.color if src_cat else "#3b82f6",
                    icon=src_cat.icon if src_cat else "tag",
                )
                await auto_cat.insert()
                existing_cat_names.add(cat_key)
                cats_created += 1

            cloned_variants: List[ProductVariant] = []
            for v_idx, v in enumerate(prod.variants or []):
                base_sku = (v.sku or f"SKU-{v_idx + 1}").strip()
                scoped_sku = f"{org_prefix}-{uuid.uuid4().hex[:4].upper()}-{base_sku}"[:48]
                cloned_variants.append(
                    ProductVariant(
                        variant_id=str(uuid.uuid4()),
                        sku=scoped_sku,
                        attributes=dict(v.attributes or {}),
                        unit_price=float(v.unit_price or 0) if payload.copy_pricing else 0.0,
                        cost_price=float(v.cost_price or 0) if payload.copy_pricing else 0.0,
                        stock=initial_stock,
                        warehouse_stocks=[],
                        image_url=v.image_url,
                        barcode=None,
                        weight=v.weight,
                        dimensions=v.dimensions,
                        promotion_price=None,
                    )
                )

            if not cloned_variants:
                scoped_sku = f"{org_prefix}-{uuid.uuid4().hex[:6].upper()}"
                cloned_variants.append(
                    ProductVariant(
                        variant_id=str(uuid.uuid4()),
                        sku=scoped_sku,
                        attributes={},
                        unit_price=float(prod.selling_price or 0) if payload.copy_pricing else 0.0,
                        cost_price=float(prod.cost_price or 0) if payload.copy_pricing else 0.0,
                        stock=initial_stock,
                        warehouse_stocks=[],
                        image_url=prod.image_url,
                    )
                )

            total_stock = sum(v.stock for v in cloned_variants)
            new_prod = Product(
                organization_id=tid,
                name=prod.name.strip(),
                sku=cloned_variants[0].sku if cloned_variants else None,
                barcode=None,
                category=cat_name,
                brand=prod.brand,
                description=prod.description,
                unit_of_measure=prod.unit_of_measure or "pcs",
                cost_price=float(prod.cost_price or 0) if payload.copy_pricing else 0.0,
                selling_price=float(prod.selling_price or 0) if payload.copy_pricing else 0.0,
                tax_rate=float(prod.tax_rate or 0),
                min_stock=prod.min_stock or 0,
                max_stock=prod.max_stock,
                reorder_point=prod.reorder_point,
                reorder_quantity=prod.reorder_quantity,
                valuation_method=prod.valuation_method,
                total_stock=total_stock,
                reserved_stock=0,
                damaged_stock=0,
                location_id=None,
                warehouse_id=None,
                supplier_id=None,
                supplier_name=None,
                status=ProductStatus.ACTIVE if total_stock > 0 else ProductStatus.OUT_OF_STOCK,
                image_url=prod.image_url,
                variants=cloned_variants,
                warehouse_stocks=[],
                is_on_promotion=False,
                promotion_start=None,
                promotion_end=None,
            )
            await new_prod.insert()
            existing_prod_names.add(name_key)
            prods_created += 1

        total_cats_created += cats_created
        total_prods_created += prods_created
        results.append(
            {
                "organization_id": tid,
                "organization_name": target_org.name,
                "categories_created": cats_created,
                "categories_skipped": cats_skipped,
                "products_created": prods_created,
                "products_skipped": prods_skipped,
            }
        )

    return {
        "status": "success",
        "summary": {
            "target_organizations": len(results),
            "categories_created": total_cats_created,
            "products_created": total_prods_created,
        },
        "results": results,
        "isolation_note": "All assigned items were created as independent copies strictly owned by each target organization.",
    }



