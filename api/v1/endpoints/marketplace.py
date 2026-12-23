"""Global Platform Marketplace API – cross-organization public catalog, map, reviews & indexing."""
import math
import time
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime
from fastapi import APIRouter, HTTPException, Query, Depends, Response
from beanie import PydanticObjectId
from core.rate_limiter import rate_limit

from models.organization import Organization, OrganizationStatus
from models.storefront_config import StorefrontConfig
from models.location import Location, LocationStatus, LocationType
from models.product import Product
from models.product_review import ProductReview
from models.platform_settings import PlatformSettings
from schemas.product_review import ReviewCreate

router = APIRouter()

# Lightweight in-process TTL cache to cut repeat MongoDB aggregation latency.
_CACHE_TTL_SECONDS = 30.0
_CACHE: Dict[str, Tuple[float, Any]] = {}
_CACHE_VERSION = 1


def _cache_get(key: str) -> Optional[Any]:
    entry = _CACHE.get(f"v{_CACHE_VERSION}:{key}")
    if not entry:
        return None
    expires_at, value = entry
    if time.monotonic() > expires_at:
        _CACHE.pop(f"v{_CACHE_VERSION}:{key}", None)
        return None
    return value


def _cache_set(key: str, value: Any, ttl: float = _CACHE_TTL_SECONDS) -> None:
    if len(_CACHE) > 256:
        # Evict oldest entries to bound memory
        now = time.monotonic()
        stale = [k for k, (exp, _) in _CACHE.items() if now > exp]
        for k in stale:
            _CACHE.pop(k, None)
        if len(_CACHE) > 256:
            _CACHE.clear()
    _CACHE[f"v{_CACHE_VERSION}:{key}"] = (time.monotonic() + ttl, value)


def invalidate_marketplace_cache() -> None:
    global _CACHE_VERSION
    _CACHE_VERSION += 1
    _CACHE.clear()


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return round(r * c, 1)


async def _load_org_directory() -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Load active organizations enriched with storefront slug, primary coordinates, and counts."""
    cached = _cache_get("org_directory")
    if cached is not None:
        return cached

    orgs = await Organization.find({"status": OrganizationStatus.ACTIVE}).to_list()
    org_ids = [str(o.id) for o in orgs]
    if not org_ids:
        empty: Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]] = ({}, [])
        _cache_set("org_directory", empty)
        return empty

    configs = await StorefrontConfig.find({"organization_id": {"$in": org_ids}}).to_list()
    config_by_org = {c.organization_id: c for c in configs}

    locations = await Location.find(
        {
            "organization_id": {"$in": org_ids},
            "status": LocationStatus.ACTIVE,
            "type": {"$ne": LocationType.WAREHOUSE},
        }
    ).to_list()
    locs_by_org: Dict[str, List[Location]] = {}
    for loc in locations:
        loc_type = str(loc.type.value if hasattr(loc.type, "value") else loc.type).lower()
        if loc_type == "warehouse":
            continue
        locs_by_org.setdefault(loc.organization_id, []).append(loc)

    # Single aggregation for product counts & categories per org
    prod_rows = await Product.aggregate([
        {
            "$match": {
                "organization_id": {"$in": org_ids},
                "status": {"$ne": "discontinued"},
            }
        },
        {
            "$group": {
                "_id": "$organization_id",
                "product_count": {"$sum": 1},
                "categories": {"$addToSet": "$category"},
            }
        },
    ]).to_list()
    prod_stats_by_org = {
        row["_id"]: {
            "product_count": int(row.get("product_count") or 0),
            "categories": sorted([c for c in (row.get("categories") or []) if c]),
        }
        for row in prod_rows
        if row.get("_id")
    }

    # Single aggregation for approved review stats per org
    rev_rows = await ProductReview.aggregate([
        {"$match": {"organization_id": {"$in": org_ids}, "is_approved": True}},
        {
            "$group": {
                "_id": "$organization_id",
                "avg_rating": {"$avg": "$rating"},
                "review_count": {"$sum": 1},
            }
        },
    ]).to_list()
    rev_stats_by_org = {
        row["_id"]: {
            "avg_rating": round(float(row.get("avg_rating") or 0.0), 1),
            "review_count": int(row.get("review_count") or 0),
        }
        for row in rev_rows
        if row.get("_id")
    }

    by_id: Dict[str, Dict[str, Any]] = {}
    directory: List[Dict[str, Any]] = []

    for org in orgs:
        oid = str(org.id)
        cfg = config_by_org.get(oid)
        org_locs = locs_by_org.get(oid, [])
        # Prefer active STORE location with pinned coordinates (never a warehouse)
        def _loc_rank(l: Location) -> Tuple[int, int, int]:
            ltype = str(l.type.value if hasattr(l.type, "value") else l.type).lower()
            has_coords = 1 if (l.latitude is not None and l.longitude is not None) else 0
            is_store = 1 if ltype == "store" else 0
            is_hub = 1 if l.is_central_hub else 0
            return (has_coords, is_store, is_hub)

        ranked_locs = sorted(org_locs, key=_loc_rank, reverse=True)
        primary_loc = ranked_locs[0] if ranked_locs else None
        has_store_location = bool(
            primary_loc and primary_loc.latitude is not None and primary_loc.longitude is not None
        )
        store_locations_by_id = {
            str(l.id): {
                "id": str(l.id),
                "name": l.name,
                "city": l.city or "",
                "country": l.country or "Cameroon",
                "address": l.address or "",
                "latitude": l.latitude,
                "longitude": l.longitude,
            }
            for l in ranked_locs
        }

        lat = primary_loc.latitude if primary_loc else None
        lng = primary_loc.longitude if primary_loc else None
        city = (primary_loc.city if primary_loc and primary_loc.city else None) or org.city or ""
        country = (primary_loc.country if primary_loc and primary_loc.country else None) or org.country or "Cameroon"
        address = (primary_loc.address if primary_loc and primary_loc.address else None) or (cfg.address if cfg else None) or ""
        pstats = prod_stats_by_org.get(oid, {"product_count": 0, "categories": []})
        rstats = rev_stats_by_org.get(oid, {"avg_rating": 0.0, "review_count": 0})
        slug = cfg.slug if cfg else org.code.lower()
        store_name = (cfg.store_name if cfg and cfg.store_name else org.name)
        logo_url = (cfg.logo_url if cfg and cfg.logo_url else None) or org.logo_url

        entry = {
            "id": oid,
            "slug": slug,
            "name": store_name,
            "tagline": (cfg.tagline if cfg else None) or org.description,
            "logo_url": logo_url,
            "location_id": str(primary_loc.id) if primary_loc else None,
            "location_name": primary_loc.name if primary_loc else None,
            "has_store_location": has_store_location,
            "store_locations_by_id": store_locations_by_id,
            "city": city,
            "country": country,
            "address": address,
            "latitude": lat,
            "longitude": lng,
            "location_count": len(org_locs),
            "product_count": pstats["product_count"],
            "categories": pstats["categories"],
            "avg_rating": rstats["avg_rating"],
            "review_count": rstats["review_count"],
            "currency": (cfg.currency if cfg and cfg.currency else org.currency) or "CFAF",
            "has_storefront": bool(cfg),
        }
        by_id[oid] = entry
        directory.append(entry)

    payload = (by_id, directory)
    _cache_set("org_directory", payload)
    return payload


def _public_org_view(entry: Dict[str, Any], distance_km: Optional[float] = None) -> Dict[str, Any]:
    """Strip internal fields before exposing org metadata on public routes."""
    return {
        "slug": entry["slug"],
        "name": entry["name"],
        "tagline": entry.get("tagline"),
        "logo_url": entry.get("logo_url"),
        "location_id": entry.get("location_id"),
        "location_name": entry.get("location_name"),
        "has_store_location": bool(entry.get("has_store_location")),
        "city": entry.get("city") or "",
        "country": entry.get("country") or "",
        "address": entry.get("address") or "",
        "latitude": entry.get("latitude"),
        "longitude": entry.get("longitude"),
        "location_count": entry.get("location_count", 0),
        "product_count": entry.get("product_count", 0),
        "categories": entry.get("categories", []),
        "avg_rating": entry.get("avg_rating", 0.0),
        "review_count": entry.get("review_count", 0),
        "currency": entry.get("currency", "CFAF"),
        "has_storefront": bool(entry.get("has_storefront")),
        "distance_km": distance_km,
    }


def _serialize_product(
    p: Product,
    org_entry: Dict[str, Any],
    rating: Tuple[float, int],
    distance_km: Optional[float] = None,
    include_full_description: bool = False,
) -> Dict[str, Any]:
    is_on_promotion = bool(getattr(p, "is_on_promotion", False))
    original_price = min((v.unit_price for v in p.variants), default=0) if p.variants else float(p.selling_price or 0)
    variants_dump = []
    for v in (p.variants or []):
        unit_price = float(v.unit_price)
        vd: Dict[str, Any] = {
            "sku": v.sku,
            "attributes": v.attributes,
            "unit_price": unit_price,
            "stock": int(v.stock),
            "image_url": v.image_url,
        }
        if is_on_promotion and v.promotion_price is not None:
            vd["original_price"] = unit_price
            vd["unit_price"] = float(v.promotion_price)
        variants_dump.append(vd)

    lowest_price = (
        min((v["unit_price"] for v in variants_dump), default=0)
        if variants_dump
        else float(p.selling_price or 0)
    )
    total_stock = (
        sum(v["stock"] for v in variants_dump)
        if variants_dump
        else int(getattr(p, "total_stock", 0) or 0)
    )
    desc = (p.description or "").strip()
    if not include_full_description and len(desc) > 180:
        desc = desc[:180] + "…"

    # Always trace posted product to its owning STORE location (never a warehouse)
    store_locs = org_entry.get("store_locations_by_id") or {}
    product_loc = store_locs.get(str(p.location_id)) if getattr(p, "location_id", None) else None
    resolved_lat = product_loc.get("latitude") if product_loc and product_loc.get("latitude") is not None else org_entry.get("latitude")
    resolved_lng = product_loc.get("longitude") if product_loc and product_loc.get("longitude") is not None else org_entry.get("longitude")
    resolved_city = (product_loc.get("city") if product_loc and product_loc.get("city") else None) or org_entry.get("city", "")
    resolved_country = (product_loc.get("country") if product_loc and product_loc.get("country") else None) or org_entry.get("country", "")
    resolved_address = (product_loc.get("address") if product_loc and product_loc.get("address") else None) or org_entry.get("address", "")
    resolved_loc_id = (product_loc.get("id") if product_loc else None) or org_entry.get("location_id")
    resolved_loc_name = (product_loc.get("name") if product_loc else None) or org_entry.get("location_name") or org_entry.get("name")

    return {
        "id": str(p.id),
        "name": p.name,
        "category": p.category,
        "brand": p.brand,
        "description": desc or None,
        "image_url": p.image_url,
        "status": str(p.status.value if hasattr(p.status, "value") else p.status),
        "variants": variants_dump,
        "total_stock": total_stock,
        "lowest_price": lowest_price,
        "original_price": original_price if original_price > lowest_price else None,
        "avg_rating": rating[0],
        "review_count": rating[1],
        "is_on_promotion": is_on_promotion,
        "currency": org_entry.get("currency", "CFAF"),
        "city": resolved_city,
        "country": resolved_country,
        "address": resolved_address,
        "latitude": resolved_lat,
        "longitude": resolved_lng,
        "distance_km": distance_km,
        "store_location_id": resolved_loc_id,
        "store_location_name": resolved_loc_name,
        "has_pinned_location": bool(resolved_lat is not None and resolved_lng is not None),
        "store_slug": org_entry.get("slug"),
        "store_name": org_entry.get("name"),
        "store_logo_url": org_entry.get("logo_url"),
        "has_storefront": bool(org_entry.get("has_storefront")),
        "created_at": p.created_at.isoformat(),
    }


@router.get("/bootstrap")
async def marketplace_bootstrap(
    response: Response,
    lat: Optional[float] = Query(default=None, ge=-90, le=90),
    lng: Optional[float] = Query(default=None, ge=-180, le=180),
) -> Any:
    """Single batched call returning org map directory, categories, cities, and summary stats."""
    response.headers["Cache-Control"] = "public, max-age=30, stale-while-revalidate=120"
    by_id, directory = await _load_org_directory()
    active_org_ids = list(by_id.keys())

    platform_settings = await PlatformSettings.find_one()
    currency = (platform_settings.default_currency if platform_settings else None) or "CFAF"

    orgs_out = []
    for entry in directory:
        dist = None
        if lat is not None and lng is not None and entry["latitude"] is not None and entry["longitude"] is not None:
            dist = _haversine_km(lat, lng, entry["latitude"], entry["longitude"])
        orgs_out.append(_public_org_view(entry, dist))

    if lat is not None and lng is not None:
        orgs_out.sort(key=lambda o: (o["distance_km"] is None, o["distance_km"] if o["distance_km"] is not None else 1e9))
    else:
        orgs_out.sort(key=lambda o: o["product_count"], reverse=True)

    cat_rows: List[Dict[str, Any]] = []
    if active_org_ids:
        cat_rows = await Product.aggregate([
            {"$match": {"organization_id": {"$in": active_org_ids}, "status": {"$ne": "discontinued"}}},
            {"$group": {"_id": "$category", "product_count": {"$sum": 1}}},
            {"$sort": {"product_count": -1, "_id": 1}},
        ]).to_list()

    categories = [
        {"name": r["_id"], "product_count": int(r["product_count"])}
        for r in cat_rows
        if r.get("_id")
    ]
    cities = sorted({o["city"] for o in orgs_out if o["city"]})
    total_products = sum(o["product_count"] for o in orgs_out)
    total_reviews = sum(o["review_count"] for o in orgs_out)

    return {
        "platform_name": (platform_settings.platform_name if platform_settings else None) or "StockFlow",
        "currency": currency,
        "total_products": total_products,
        "total_organizations": len(orgs_out),
        "total_reviews": total_reviews,
        "cities": cities,
        "categories": categories,
        "organizations": orgs_out,
        "mode": "live",
    }


@router.get("/organizations")
async def marketplace_organizations(
    response: Response,
    search: Optional[str] = None,
    city: Optional[str] = None,
    lat: Optional[float] = Query(default=None, ge=-90, le=90),
    lng: Optional[float] = Query(default=None, ge=-180, le=180),
    radius_km: Optional[float] = Query(default=None, gt=0, le=5000),
    has_coords: bool = False,
) -> Any:
    """List organizations with location coordinates and product metrics for map overview."""
    response.headers["Cache-Control"] = "public, max-age=30, stale-while-revalidate=120"
    _, directory = await _load_org_directory()

    results = []
    q = (search or "").strip().lower()
    city_filter = (city or "").strip().lower()

    for entry in directory:
        if has_coords and (entry["latitude"] is None or entry["longitude"] is None):
            continue
        if city_filter and (entry["city"] or "").lower() != city_filter:
            continue
        if q and q not in (entry["name"] or "").lower() and q not in (entry["city"] or "").lower():
            continue

        dist = None
        if lat is not None and lng is not None and entry["latitude"] is not None and entry["longitude"] is not None:
            dist = _haversine_km(lat, lng, entry["latitude"], entry["longitude"])
            if radius_km is not None and dist > radius_km:
                continue

        results.append(_public_org_view(entry, dist))

    if lat is not None and lng is not None:
        results.sort(key=lambda o: (o["distance_km"] is None, o["distance_km"] if o["distance_km"] is not None else 1e9))
    else:
        results.sort(key=lambda o: o["product_count"], reverse=True)

    return {"organizations": results, "total": len(results)}


@router.get("/categories")
async def marketplace_categories(response: Response) -> Any:
    """Aggregated categories across all active organizations."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=180"
    cached = _cache_get("categories")
    if cached is not None:
        return cached

    by_id, _ = await _load_org_directory()
    active_org_ids = list(by_id.keys())
    if not active_org_ids:
        return {"categories": []}

    rows = await Product.aggregate([
        {"$match": {"organization_id": {"$in": active_org_ids}, "status": {"$ne": "discontinued"}}},
        {"$group": {"_id": "$category", "product_count": {"$sum": 1}}},
        {"$sort": {"product_count": -1, "_id": 1}},
    ]).to_list()
    payload = {
        "categories": [
            {"name": r["_id"], "product_count": int(r["product_count"])}
            for r in rows
            if r.get("_id")
        ]
    }
    _cache_set("categories", payload, ttl=60.0)
    return payload


@router.get("/products")
async def marketplace_products(
    response: Response,
    search: Optional[str] = None,
    category: Optional[str] = None,
    org_slug: Optional[str] = None,
    city: Optional[str] = None,
    lat: Optional[float] = Query(default=None, ge=-90, le=90),
    lng: Optional[float] = Query(default=None, ge=-180, le=180),
    radius_km: Optional[float] = Query(default=None, gt=0, le=5000),
    min_price: Optional[float] = Query(default=None, ge=0),
    max_price: Optional[float] = Query(default=None, ge=0),
    min_rating: Optional[float] = Query(default=None, ge=0, le=5),
    in_stock: bool = False,
    on_promotion: Optional[bool] = None,
    ids: Optional[str] = None,
    sort: str = Query(
        default="popular",
        pattern="^(popular|nearest|rating|newest|price_asc|price_desc|name_asc)$",
    ),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=24, ge=1, le=48),
) -> Any:
    """Indexed, cross-organization product listing with distance & facet filtering."""
    response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=60"
    by_id, directory = await _load_org_directory()

    allowed_org_ids: List[str] = []
    distance_by_org: Dict[str, Optional[float]] = {}
    city_filter = (city or "").strip().lower()
    slug_filter = (org_slug or "").strip().lower()

    for entry in directory:
        if slug_filter and (entry["slug"] or "").lower() != slug_filter:
            continue
        if city_filter and (entry["city"] or "").lower() != city_filter:
            continue

        dist = None
        if lat is not None and lng is not None and entry["latitude"] is not None and entry["longitude"] is not None:
            dist = _haversine_km(lat, lng, entry["latitude"], entry["longitude"])
            if radius_km is not None and dist > radius_km:
                continue
        elif radius_km is not None and lat is not None and lng is not None:
            continue

        allowed_org_ids.append(entry["id"])
        distance_by_org[entry["id"]] = dist

    if not allowed_org_ids:
        return {
            "products": [],
            "total": 0,
            "skip": skip,
            "limit": limit,
            "has_more": False,
            "facets": {"categories": [], "cities": []},
            "mode": "live",
        }

    query: Dict[str, Any] = {
        "organization_id": {"$in": allowed_org_ids},
        "status": {"$ne": "discontinued"},
    }

    if in_stock:
        query["status"] = {"$in": ["active", "low_stock"]}

    id_list: List[str] = []
    if ids:
        id_list = [i.strip() for i in ids.split(",") if i.strip()]
        obj_ids = []
        for i in id_list:
            try:
                obj_ids.append(PydanticObjectId(i))
            except Exception:
                continue
        if not obj_ids:
            return {
                "products": [],
                "total": 0,
                "skip": skip,
                "limit": limit,
                "has_more": False,
                "facets": {"categories": [], "cities": []},
                "mode": "live",
            }
        query["_id"] = {"$in": obj_ids}

    if category and category.lower() != "all":
        query["category"] = category

    if on_promotion is True:
        query["is_on_promotion"] = True

    if search and search.strip():
        s = search.strip()
        query["$or"] = [
            {"name": {"$regex": s, "$options": "i"}},
            {"description": {"$regex": s, "$options": "i"}},
            {"brand": {"$regex": s, "$options": "i"}},
            {"category": {"$regex": s, "$options": "i"}},
        ]

    # Single bounded fetch window when computing distance/price/rating sort
    window = 240 if sort in ("nearest", "rating", "popular", "price_asc", "price_desc") or min_price is not None or max_price is not None or min_rating is not None else (skip + limit)
    cursor = Product.find(query)
    if sort == "newest":
        cursor = cursor.sort("-created_at")
    elif sort == "name_asc":
        cursor = cursor.sort("+name")
    else:
        cursor = cursor.sort("-created_at")

    raw_products = await cursor.limit(window).to_list()
    product_ids = [str(p.id) for p in raw_products]

    rating_map: Dict[str, Tuple[float, int]] = {}
    if product_ids:
        rating_rows = await ProductReview.aggregate([
            {"$match": {"product_id": {"$in": product_ids}, "is_approved": True}},
            {"$group": {"_id": "$product_id", "avg": {"$avg": "$rating"}, "count": {"$sum": 1}}},
        ]).to_list()
        for row in rating_rows:
            pid = row.get("_id")
            if pid:
                rating_map[pid] = (round(float(row.get("avg") or 0.0), 1), int(row.get("count") or 0))

    items: List[Dict[str, Any]] = []
    cat_counts: Dict[str, int] = {}
    city_counts: Dict[str, int] = {}

    for p in raw_products:
        org_entry = by_id.get(p.organization_id)
        if not org_entry:
            continue
        rating = rating_map.get(str(p.id), (0.0, 0))
        dist = distance_by_org.get(p.organization_id)
        serialized = _serialize_product(p, org_entry, rating, dist)

        if in_stock and serialized["total_stock"] <= 0:
            continue
        if min_price is not None and serialized["lowest_price"] < min_price:
            continue
        if max_price is not None and serialized["lowest_price"] > max_price:
            continue
        if min_rating is not None and serialized["avg_rating"] < min_rating:
            continue

        cat_counts[serialized["category"]] = cat_counts.get(serialized["category"], 0) + 1
        if serialized["city"]:
            city_counts[serialized["city"]] = city_counts.get(serialized["city"], 0) + 1
        items.append(serialized)

    if sort == "nearest" and lat is not None and lng is not None:
        items.sort(key=lambda x: (x["distance_km"] is None, x["distance_km"] if x["distance_km"] is not None else 1e9, -x["review_count"]))
    elif sort == "rating":
        items.sort(key=lambda x: (x["avg_rating"], x["review_count"]), reverse=True)
    elif sort == "popular":
        items.sort(key=lambda x: (x["review_count"], x["avg_rating"], 1 if x["is_on_promotion"] else 0), reverse=True)
    elif sort == "price_asc":
        items.sort(key=lambda x: x["lowest_price"])
    elif sort == "price_desc":
        items.sort(key=lambda x: x["lowest_price"], reverse=True)
    elif sort == "name_asc":
        items.sort(key=lambda x: (x["name"] or "").lower())
    elif sort == "newest":
        items.sort(key=lambda x: x["created_at"], reverse=True)

    if id_list:
        order = {pid: idx for idx, pid in enumerate(id_list)}
        items.sort(key=lambda x: order.get(x["id"], 9999))

    total = len(items)
    page_items = items[skip : skip + limit] if not id_list else items

    return {
        "products": page_items,
        "total": total,
        "skip": skip,
        "limit": limit,
        "has_more": skip + len(page_items) < total,
        "facets": {
            "categories": sorted(
                [{"name": k, "product_count": v} for k, v in cat_counts.items()],
                key=lambda x: (-x["product_count"], x["name"]),
            ),
            "cities": sorted(
                [{"name": k, "product_count": v} for k, v in city_counts.items()],
                key=lambda x: (-x["product_count"], x["name"]),
            ),
        },
        "mode": "live",
    }


@router.get("/products/{product_id}")
async def marketplace_product_detail(
    product_id: str,
    response: Response,
    lat: Optional[float] = Query(default=None, ge=-90, le=90),
    lng: Optional[float] = Query(default=None, ge=-180, le=180),
) -> Any:
    """Single product detail with variant pricing, rating breakdown, reviews, and storefront route."""
    response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=60"
    try:
        obj_id = PydanticObjectId(product_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product ID")

    product = await Product.get(obj_id)
    if not product or str(product.status) == "discontinued":
        raise HTTPException(status_code=404, detail="Product not found")

    by_id, _ = await _load_org_directory()
    org_entry = by_id.get(product.organization_id)
    if not org_entry:
        raise HTTPException(status_code=404, detail="Store unavailable")

    reviews = await ProductReview.find(
        {"product_id": product_id, "is_approved": True}
    ).sort("-created_at").limit(50).to_list()

    breakdown = {str(star): 0 for star in range(1, 6)}
    for r in reviews:
        key = str(max(1, min(5, int(r.rating))))
        breakdown[key] += 1
    avg_rating = round(sum(r.rating for r in reviews) / len(reviews), 1) if reviews else 0.0

    dist = None
    if lat is not None and lng is not None and org_entry["latitude"] is not None and org_entry["longitude"] is not None:
        dist = _haversine_km(lat, lng, org_entry["latitude"], org_entry["longitude"])

    data = _serialize_product(
        product,
        org_entry,
        (avg_rating, len(reviews)),
        distance_km=dist,
        include_full_description=True,
    )
    data["rating_breakdown"] = breakdown
    data["reviews"] = [
        {
            "id": str(r.id),
            "reviewer_name": r.reviewer_name,
            "rating": r.rating,
            "title": r.title,
            "comment": r.comment,
            "created_at": r.created_at.isoformat(),
        }
        for r in reviews
    ]
    return data


@router.get("/reviews/{product_id}")
async def marketplace_get_reviews(
    product_id: str,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=50),
) -> Any:
    """List approved reviews for a product."""
    reviews = await ProductReview.find(
        {"product_id": product_id, "is_approved": True}
    ).sort("-created_at").skip(skip).limit(limit).to_list()
    return {
        "reviews": [
            {
                "id": str(r.id),
                "reviewer_name": r.reviewer_name,
                "rating": r.rating,
                "title": r.title,
                "comment": r.comment,
                "created_at": r.created_at.isoformat(),
            }
            for r in reviews
        ]
    }


@router.post("/reviews/{product_id}", dependencies=[Depends(rate_limit(5, 60, name="marketplace_review"))])
async def marketplace_submit_review(product_id: str, review_in: ReviewCreate) -> Any:
    """Submit a review from the global marketplace (rate-limited, moderated)."""
    try:
        obj_id = PydanticObjectId(product_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product ID")

    product = await Product.get(obj_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    review = ProductReview(
        organization_id=product.organization_id,
        product_id=product_id,
        reviewer_name=review_in.reviewer_name.strip(),
        reviewer_email=review_in.reviewer_email,
        rating=review_in.rating,
        title=(review_in.title or "").strip() or None,
        comment=(review_in.comment or "").strip() or None,
        is_approved=False,
    )
    await review.create()
    invalidate_marketplace_cache()

    return {
        "message": "Review submitted for moderation",
        "id": str(review.id),
        "review": {
            "id": str(review.id),
            "reviewer_name": review.reviewer_name,
            "rating": review.rating,
            "title": review.title,
            "comment": review.comment,
            "created_at": review.created_at.isoformat(),
            "pending": True,
        },
    }


# ─── Global Checkout, Orders, Bidirectional Notifications & Operations ───────

@router.post("/checkout", dependencies=[Depends(rate_limit(10, 60, name="marketplace_checkout"))])
async def marketplace_checkout(payload: dict) -> Any:
    """Direct checkout from the Global Platform Store. Splits items per owning organization,
    creates StorefrontOrders recorded on the platform dashboard, notifies each owning org,
    and notifies the platform owner."""
    import uuid
    from models.storefront_order import StorefrontOrder, StorefrontOrderItem, StorefrontOrderStatus
    from models.alert import Alert, AlertType, AlertPriority

    customer_name = str(payload.get("customer_name") or "").strip()
    customer_phone = str(payload.get("customer_phone") or "").strip()
    customer_email = str(payload.get("customer_email") or "").strip() or None
    payment_method = str(payload.get("payment_method") or "mtn").strip().lower()
    notes = str(payload.get("notes") or "").strip() or None
    items_in = payload.get("items") or []

    import re
    if not customer_name or not customer_phone or not isinstance(items_in, list) or len(items_in) == 0:
        raise HTTPException(
            status_code=400,
            detail="Customer name, WhatsApp phone number, and at least one item are required.",
        )
    phone_digits = re.sub(r"\D", "", customer_phone)
    if len(phone_digits) < 8 or len(phone_digits) > 15:
        raise HTTPException(
            status_code=400,
            detail="Please provide a valid WhatsApp phone number (8 to 15 digits).",
        )
    if customer_email and not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", customer_email):
        raise HTTPException(
            status_code=400,
            detail="Please enter a valid email address or leave it blank.",
        )

    by_id, _ = await _load_org_directory()
    grouped: Dict[str, List[StorefrontOrderItem]] = {}
    currency_by_org: Dict[str, str] = {}

    for raw_item in items_in:
        pid = str(raw_item.get("product_id") or "").strip()
        qty = int(raw_item.get("quantity") or 0)
        sku = str(raw_item.get("sku") or "").strip() or None
        if not pid or qty < 1:
            continue
        try:
            obj_id = PydanticObjectId(pid)
        except Exception:
            continue
        product = await Product.get(obj_id)
        if not product:
            continue
        org_entry = by_id.get(product.organization_id)
        if not org_entry:
            continue

        # Always compute unit price server-side from product variants
        unit_price = float(product.selling_price or 0.0)
        variant_label = None
        if product.variants:
            matched = next((v for v in product.variants if sku and v.sku == sku), product.variants[0])
            unit_price = float(matched.promotion_price if product.is_on_promotion and matched.promotion_price is not None else matched.unit_price)
            variant_label = " · ".join(v for v in (matched.attributes or {}).values() if v) or matched.sku

        order_item = StorefrontOrderItem(
            product_id=str(product.id),
            product_name=product.name,
            sku=sku,
            variant_label=variant_label,
            quantity=qty,
            unit_price=unit_price,
            total=round(unit_price * qty, 2),
            image_url=product.image_url,
        )
        grouped.setdefault(product.organization_id, []).append(order_item)
        currency_by_org[product.organization_id] = org_entry.get("currency", "CFAF")

    if not grouped:
        raise HTTPException(status_code=400, detail="No valid products found in checkout request.")

    platform_ref = f"GM-{uuid.uuid4().hex[:6].upper()}"
    created_orders = []
    grand_total = 0.0

    for org_id, order_items in grouped.items():
        org_entry = by_id[org_id]
        subtotal = sum(i.total for i in order_items)
        grand_total += subtotal
        order_ref = f"{platform_ref}-{uuid.uuid4().hex[:3].upper()}"
        now = datetime.utcnow()

        order = StorefrontOrder(
            organization_id=org_id,
            order_ref=order_ref,
            platform_checkout_ref=platform_ref,
            source="global_marketplace",
            org_name=org_entry["name"],
            store_slug=org_entry["slug"],
            location_name=org_entry.get("city"),
            customer_name=customer_name,
            customer_email=customer_email,
            customer_phone=customer_phone,
            items=order_items,
            subtotal=subtotal,
            total=subtotal,
            payment_method=payment_method,
            status=StorefrontOrderStatus.PENDING,
            status_history=[{
                "from_status": None,
                "to_status": "pending",
                "updated_by": "Global Store Checkout",
                "at": now.isoformat(),
            }],
            notes=notes,
        )
        await order.create()

        # Notify owning organization
        try:
            await Alert(
                organization_id=org_id,
                type=AlertType.STOREFRONT_ORDER,
                priority=AlertPriority.HIGH,
                title=f"New Global Store Order {order_ref}",
                message=f"{customer_name} ordered {len(order_items)} item(s) totaling {int(subtotal):,} {currency_by_org[org_id]} via the Global Store.",
                action_url=f"/platform-store-management?ref={order_ref}",
            ).create()
        except Exception:
            pass

        # Notify platform owner
        try:
            await Alert(
                organization_id="platform",
                type=AlertType.STOREFRONT_ORDER,
                priority=AlertPriority.MEDIUM,
                title=f"Platform Order Recorded ({order_ref})",
                message=f"Routed {len(order_items)} item(s) to {org_entry['name']} ({org_entry.get('city', '')}) — awaiting processing.",
                action_url=f"/platform-store-management?ref={order_ref}",
            ).create()
        except Exception:
            pass

        created_orders.append({
            "id": str(order.id),
            "order_ref": order_ref,
            "org_name": org_entry["name"],
            "store_slug": org_entry["slug"],
            "city": org_entry.get("city", ""),
            "subtotal": subtotal,
            "currency": currency_by_org[org_id],
            "status": "pending",
            "item_count": len(order_items),
        })

    return {
        "platform_checkout_ref": platform_ref,
        "grand_total": grand_total,
        "orders": created_orders,
        "message": f"Order {platform_ref} received and routed to {len(created_orders)} store(s).",
    }


@router.get("/orders")
async def marketplace_list_orders(
    status: Optional[str] = None,
    org_slug: Optional[str] = None,
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """List global store orders. Always readable even when an organization's plan has expired."""
    from models.storefront_order import StorefrontOrder
    from api.deps import evaluate_org_subscription

    query: Dict[str, Any] = {}
    sub_state = None
    if current_user.user_type != "platform-staff":
        if not current_user.organization_id:
            raise HTTPException(status_code=403, detail="No organization assigned")
        query["organization_id"] = current_user.organization_id
        sub_state = await evaluate_org_subscription(current_user.organization_id)
    elif org_slug:
        query["store_slug"] = org_slug

    if status and status != "all":
        query["status"] = status

    orders = await StorefrontOrder.find(query).sort("-created_at").limit(100).to_list()
    by_id, _ = await _load_org_directory()

    subscriptions_map: Dict[str, Any] = {}
    if current_user.user_type == "platform-staff":
        for oid, entry in by_id.items():
            slug = entry.get("slug") or oid
            try:
                subscriptions_map[slug] = await evaluate_org_subscription(oid)
            except Exception:
                continue
    elif current_user.organization_id and sub_state is not None:
        own_entry = by_id.get(current_user.organization_id, {})
        slug = own_entry.get("slug") or current_user.organization_id
        subscriptions_map[slug] = sub_state

    return {
        "orders": [
            {
                "id": str(o.id),
                "order_ref": o.order_ref,
                "platform_checkout_ref": getattr(o, "platform_checkout_ref", None) or o.order_ref,
                "source": getattr(o, "source", "storefront"),
                "store_slug": getattr(o, "store_slug", None),
                "org_name": getattr(o, "org_name", None),
                "location_name": getattr(o, "location_name", None),
                "customer_name": o.customer_name,
                "customer_phone": o.customer_phone,
                "customer_email": o.customer_email,
                "items": [i.model_dump() for i in (o.items or [])],
                "total": o.total,
                "currency": by_id.get(getattr(o, "organization_id", "") or "", {}).get("currency", "CFAF"),
                "payment_method": o.payment_method,
                "status": str(o.status.value if hasattr(o.status, "value") else o.status),
                "status_history": getattr(o, "status_history", []) or [],
                "created_at": o.created_at.isoformat(),
                "updated_at": o.updated_at.isoformat(),
            }
            for o in orders
        ],
        "subscription": sub_state,
        "subscriptions": subscriptions_map,
    }


@router.put("/orders/{order_ref}/status")
async def marketplace_update_order_status(
    order_ref: str,
    new_status: str = Query(..., pattern="^(pending|confirmed|processing|completed|paid|cancelled)$"),
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
    _: None = Depends(__import__("api.deps", fromlist=["require_active_subscription"]).require_active_subscription),
) -> Any:
    """Process/advance a global store order (subscription-gated with HTTP 402; notifies platform)."""
    from models.storefront_order import StorefrontOrder, StorefrontOrderStatus
    from models.alert import Alert, AlertType, AlertPriority

    query: Dict[str, Any] = {"order_ref": order_ref}
    if current_user.user_type != "platform-staff":
        query["organization_id"] = current_user.organization_id

    order = await StorefrontOrder.find_one(query)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    prev = str(order.status.value if hasattr(order.status, "value") else order.status)
    order.status = StorefrontOrderStatus(new_status)
    order.updated_at = datetime.utcnow()
    history = list(getattr(order, "status_history", []) or [])
    history.append({
        "from_status": prev,
        "to_status": new_status,
        "updated_by": current_user.full_name or current_user.email,
        "at": order.updated_at.isoformat(),
    })
    order.status_history = history
    await order.save()

    try:
        await Alert(
            organization_id="platform",
            type=AlertType.STOREFRONT_ORDER,
            priority=AlertPriority.MEDIUM,
            title=f"Status Update: {order.order_ref} → {new_status.title()}",
            message=f"{order.org_name or 'Store'} updated order {order.order_ref} from {prev} to {new_status}.",
            action_url=f"/platform-store-management?ref={order.order_ref}",
        ).create()
    except Exception:
        pass

    return {"order_ref": order.order_ref, "status": new_status, "updated_at": order.updated_at.isoformat()}


@router.get("/subscription-status")
async def marketplace_subscription_status(
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Return current org's subscription state so UI can warn gently without logging out."""
    from api.deps import evaluate_org_subscription

    if current_user.user_type == "platform-staff" or not current_user.organization_id:
        return {
            "active": True,
            "status": "platform_owner",
            "plan": "enterprise",
            "billing_cycle": "monthly",
            "days_left": 999,
            "monthly_fee": 0,
            "currency": "CFAF",
            "can_process_orders": True,
            "can_view_orders": True,
        }
    return await evaluate_org_subscription(current_user.organization_id)


@router.post("/subscription/update")
async def marketplace_update_subscription(
    payload: dict,
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Activate or expire an organization's marketplace order-processing subscription (Platform Staff only)."""
    from datetime import timedelta
    from api.deps import evaluate_org_subscription
    from models.alert import Alert, AlertType, AlertPriority
    from models.organization_payment import OrganizationPayment, OPStatus, OPaymentMethod, OPaymentType

    if current_user.user_type != "platform-staff":
        raise HTTPException(
            status_code=403,
            detail="Only platform staff can change an organization's subscription status.",
        )

    store_slug = str(payload.get("store_slug") or "").strip()
    if not store_slug:
        raise HTTPException(status_code=400, detail="store_slug is required.")
    if not isinstance(payload.get("active"), bool):
        raise HTTPException(status_code=400, detail="active must be a boolean.")
    next_active: bool = payload["active"]

    sf_cfg = await StorefrontConfig.find_one({"slug": store_slug})
    org: Optional[Organization] = None
    if sf_cfg:
        org = await Organization.get(sf_cfg.organization_id)
    if not org:
        org = await Organization.find_one({"code": store_slug})
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found for store_slug.")

    now = datetime.utcnow()
    if next_active:
        org.subscription_manually_expired = False
        if org.status == OrganizationStatus.PENDING:
            org.status = OrganizationStatus.ACTIVE
        org.updated_at = now
        await org.save()

        sub_check = await evaluate_org_subscription(str(org.id))
        if not sub_check.get("active"):
            await OrganizationPayment(
                organization_id=str(org.id),
                subscription_plan_id=org.subscription_plan or org.subscription_plan_id or "starter",
                amount=float(sub_check.get("monthly_fee") or 12000.0),
                currency=str(sub_check.get("currency") or org.currency or "XAF"),
                payment_method=OPaymentMethod.OTHER,
                payment_type=OPaymentType.RENEWAL,
                billing_period=org.billing_cycle or "monthly",
                status=OPStatus.COMPLETED,
                payment_date=now,
                next_billing_date=now + timedelta(days=30),
                notes=f"Subscription activated via Platform Store Management by {current_user.email}.",
            ).create()
    else:
        org.subscription_manually_expired = True
        org.updated_at = now
        await org.save()

    updated_sub = await evaluate_org_subscription(str(org.id))
    invalidate_marketplace_cache()

    try:
        await Alert(
            organization_id=str(org.id),
            type=AlertType.STOREFRONT_ORDER,
            priority=AlertPriority.MEDIUM if next_active else AlertPriority.HIGH,
            title=(
                f"Subscription Activated: {org.name}"
                if next_active
                else f"Subscription Expired: {org.name}"
            ),
            message=(
                f"Order processing has been unlocked for {org.name}."
                if next_active
                else f"Order processing is gated for {org.name}. Existing orders remain readable."
            ),
            action_url="/platform-store-management",
        ).create()
    except Exception:
        pass

    return {"store_slug": store_slug, "subscription": updated_sub}


@router.get("/operations")
async def marketplace_operations(
    org_slug: Optional[str] = None,
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Multi-store, warehouse performance, and location-specific staff assignment overview."""
    from models.user import User as StaffUser
    from models.storefront_order import StorefrontOrder

    by_id, directory = await _load_org_directory()
    target_org_ids = list(by_id.keys())
    if current_user.user_type != "platform-staff":
        target_org_ids = [current_user.organization_id] if current_user.organization_id else []
    elif org_slug:
        matched = next((e["id"] for e in directory if e["slug"] == org_slug), None)
        target_org_ids = [matched] if matched else []

    if not target_org_ids:
        return {"locations": [], "staff": []}

    locs = await Location.find({"organization_id": {"$in": target_org_ids}}).to_list()
    staff_docs = await StaffUser.find({"organization_id": {"$in": target_org_ids}}).to_list()
    orders = await StorefrontOrder.find({"organization_id": {"$in": target_org_ids}}).to_list()
    prods = await Product.find({"organization_id": {"$in": target_org_ids}, "status": {"$ne": "discontinued"}}).to_list()

    loc_out = []
    for loc in locs:
        lid = str(loc.id)
        org_entry = by_id.get(loc.organization_id, {})
        loc_prods = [p for p in prods if p.location_id == lid or p.warehouse_id == lid]
        loc_orders = [o for o in orders if getattr(o, "location_id", None) == lid]
        completed = [o for o in loc_orders if str(o.status) in ("completed", "paid", "StorefrontOrderStatus.COMPLETED", "StorefrontOrderStatus.PAID")]
        pending = [o for o in loc_orders if str(o.status) in ("pending", "StorefrontOrderStatus.PENDING")]
        assigned = [
            str(s.id) for s in staff_docs
            if lid in (s.location_access or []) or lid in (s.warehouse_access or [])
        ]
        revenue = sum(float(o.total or 0) for o in completed)
        stock_units = sum(int(p.total_stock or 0) for p in loc_prods)
        low_stock = sum(1 for p in loc_prods if int(p.total_stock or 0) <= int(p.reorder_point or 5))
        rate = round((len(completed) / len(loc_orders)) * 100, 1) if loc_orders else 100.0

        loc_out.append({
            "id": lid,
            "name": loc.name,
            "type": str(loc.type.value if hasattr(loc.type, "value") else loc.type),
            "city": loc.city,
            "address": loc.address,
            "status": str(loc.status.value if hasattr(loc.status, "value") else loc.status),
            "org_name": org_entry.get("name", ""),
            "store_slug": org_entry.get("slug", ""),
            "currency": org_entry.get("currency", "CFAF"),
            "revenue": revenue,
            "orders_fulfilled": len(completed),
            "pending_orders": len(pending),
            "stock_units": stock_units,
            "low_stock_skus": low_stock,
            "fulfillment_rate": rate,
            "staff_count": len(assigned),
            "staff_ids": assigned,
        })

    staff_out = [
        {
            "id": str(s.id),
            "name": s.full_name or s.username,
            "email": s.email,
            "role": str(s.role.value if hasattr(s.role, "value") else s.role),
            "org_name": by_id.get(s.organization_id or "", {}).get("name", ""),
            "store_slug": by_id.get(s.organization_id or "", {}).get("slug", ""),
            "location_ids": list(set((s.location_access or []) + (s.warehouse_access or []))),
            "status": str(s.status.value if hasattr(s.status, "value") else s.status),
        }
        for s in staff_docs
    ]

    return {"locations": loc_out, "staff": staff_out}


@router.post("/operations/locations", status_code=201)
async def marketplace_create_location(
    payload: dict,
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Create a real store, warehouse, fulfillment center, or branch location in MongoDB."""
    from models.location import LocationType

    name = str(payload.get("name") or "").strip()
    city = str(payload.get("city") or "").strip()
    address = str(payload.get("address") or "").strip()
    type_raw = str(payload.get("type") or "store").strip().lower()
    store_slug = str(payload.get("store_slug") or "").strip()

    allowed_types = {
        "store": LocationType.STORE,
        "warehouse": LocationType.WAREHOUSE,
        "fulfillment_center": LocationType.FULFILLMENT_CENTER,
        "branch": LocationType.BRANCH,
    }
    if not name or len(name) > 120:
        raise HTTPException(status_code=400, detail="Location name is required (max 120 chars).")
    if not city or len(city) > 100:
        raise HTTPException(status_code=400, detail="City is required (max 100 chars).")
    if len(address) > 250:
        raise HTTPException(status_code=400, detail="Address is too long (max 250 chars).")
    if type_raw not in allowed_types:
        raise HTTPException(status_code=400, detail="Invalid location type.")

    org: Optional[Organization] = None
    if current_user.user_type == "platform-staff":
        if store_slug:
            sf_cfg = await StorefrontConfig.find_one({"slug": store_slug})
            if sf_cfg:
                org = await Organization.get(sf_cfg.organization_id)
            if not org:
                org = await Organization.find_one({"code": store_slug})
        if not org:
            raise HTTPException(status_code=404, detail="Target organization not found.")
    else:
        if not current_user.organization_id:
            raise HTTPException(status_code=403, detail="No organization assigned.")
        org = await Organization.get(current_user.organization_id)
        if not org:
            raise HTTPException(status_code=404, detail="Organization not found.")

    org_id = str(org.id)
    if not store_slug:
        cfg = await StorefrontConfig.find_one({"organization_id": org_id})
        store_slug = cfg.slug if cfg else org.code

    loc = Location(
        organization_id=org_id,
        name=name,
        type=allowed_types[type_raw],
        status=LocationStatus.ACTIVE,
        city=city,
        address=address,
        country=org.country or "Cameroon",
        allow_pos=type_raw in ("store", "branch"),
    )
    await loc.create()
    invalidate_marketplace_cache()

    return {
        "location": {
            "id": str(loc.id),
            "name": loc.name,
            "type": type_raw,
            "city": loc.city,
            "address": loc.address,
            "status": "active",
            "org_name": org.name,
            "store_slug": store_slug,
            "currency": org.currency or "CFAF",
            "revenue": 0.0,
            "orders_fulfilled": 0,
            "pending_orders": 0,
            "stock_units": 0,
            "low_stock_skus": 0,
            "fulfillment_rate": 100.0,
            "staff_count": 0,
            "staff_ids": [],
        }
    }


@router.put("/operations/staff/{staff_id}/locations")
async def marketplace_assign_staff_locations(
    staff_id: str,
    payload: dict,
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Assign a staff member to specific stores/warehouses under their organization."""
    from models.user import User as StaffUser

    try:
        obj_id = PydanticObjectId(staff_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid staff ID")

    staff = await StaffUser.get(obj_id)
    if not staff:
        raise HTTPException(status_code=404, detail="Staff member not found")

    if current_user.user_type != "platform-staff":
        if staff.organization_id != current_user.organization_id:
            raise HTTPException(status_code=403, detail="Cannot modify staff outside your organization")

    location_ids = [str(lid).strip() for lid in (payload.get("location_ids") or []) if str(lid).strip()]
    staff.location_access = location_ids
    staff.warehouse_access = location_ids
    staff.updated_at = datetime.utcnow()
    await staff.save()
    return {"id": str(staff.id), "location_ids": location_ids}


# ─── Email Subscriptions & Buyer Accounts (WhatsApp + PIN/Password) ──────────

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from fastapi import Header

_BUYER_SECRET_KEY = (
    os.environ.get("BUYER_SESSION_SECRET", "").strip().encode("utf-8")
    or secrets.token_bytes(32)
)
_BUYER_LOGIN_ATTEMPTS: Dict[str, Tuple[int, float]] = {}


def _normalize_phone(raw: str) -> str:
    return re.sub(r"\D", "", str(raw or ""))


def _is_valid_email(raw: str) -> bool:
    return bool(re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", str(raw or "").strip()))


def _hash_buyer_secret(secret: str, salt_hex: str) -> str:
    return hashlib.scrypt(
        secret.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        n=16384,
        r=8,
        p=1,
        dklen=64,
    ).hex()


def _sign_buyer_token(buyer_id: str) -> str:
    exp = int(time.time()) + 7 * 24 * 3600
    payload_bytes = json.dumps({"sub": buyer_id, "exp": exp}).encode("utf-8")
    payload = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    sig = base64.urlsafe_b64encode(
        hmac.new(_BUYER_SECRET_KEY, payload.encode("ascii"), hashlib.sha256).digest()
    ).decode("ascii").rstrip("=")
    return f"{payload}.{sig}"


def _verify_buyer_token(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    token = auth_header[7:].strip()
    parts = token.split(".")
    if len(parts) != 2:
        return None
    payload, sig = parts
    expected = base64.urlsafe_b64encode(
        hmac.new(_BUYER_SECRET_KEY, payload.encode("ascii"), hashlib.sha256).digest()
    ).decode("ascii").rstrip("=")
    if not hmac.compare_digest(sig, expected):
        return None
    padded = payload + "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if not data.get("sub") or time.time() > float(data.get("exp") or 0):
            return None
        return str(data["sub"])
    except Exception:
        return None


def _serialize_buyer_order(o: Any) -> Dict[str, Any]:
    return {
        "id": str(o.id),
        "order_ref": o.order_ref,
        "platform_checkout_ref": getattr(o, "platform_checkout_ref", None) or o.order_ref,
        "source": getattr(o, "source", "global_marketplace"),
        "store_slug": getattr(o, "store_slug", "") or "",
        "org_name": getattr(o, "org_name", "") or "Partner Store",
        "location_name": getattr(o, "location_name", "") or "",
        "customer_name": o.customer_name,
        "customer_phone": o.customer_phone,
        "customer_email": o.customer_email,
        "items": [
            {
                "product_id": i.product_id,
                "product_name": i.product_name,
                "sku": i.sku,
                "variant_label": i.variant_label,
                "quantity": i.quantity,
                "unit_price": float(i.unit_price),
                "total": float(i.total),
                "image_url": i.image_url,
            }
            for i in (o.items or [])
        ],
        "total": float(o.total or 0),
        "currency": "CFAF",
        "payment_method": o.payment_method,
        "status": str(o.status.value if hasattr(o.status, "value") else o.status),
        "status_history": getattr(o, "status_history", []) or [],
        "notes": o.notes,
        "created_at": o.created_at.isoformat(),
        "updated_at": o.updated_at.isoformat(),
    }


@router.post("/subscribe-email", dependencies=[Depends(rate_limit(10, 60, name="mp_email_sub"))])
async def marketplace_subscribe_email(payload: dict) -> Any:
    """Subscribe an email address for order updates, promotions, and new arrivals."""
    email = str(payload.get("email") or "").strip().lower()
    if not _is_valid_email(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    name = str(payload.get("name") or "").strip() or None
    whatsapp_phone = str(payload.get("whatsapp_phone") or "").strip() or None
    prefs_in = payload.get("preferences") or {}
    preferences = {
        "order_updates": bool(prefs_in.get("order_updates", True)),
        "promotions": bool(prefs_in.get("promotions", True)),
        "new_arrivals": bool(prefs_in.get("new_arrivals", True)),
    }
    db = Product.get_motor_collection().database
    coll = db["marketplace_email_subscribers"]
    existing = await coll.find_one({"email": email})
    now_iso = datetime.utcnow().isoformat()
    if existing:
        await coll.update_one(
            {"_id": existing["_id"]},
            {"$set": {"name": name or existing.get("name"), "whatsapp_phone": whatsapp_phone or existing.get("whatsapp_phone"), "preferences": preferences, "updated_at": now_iso}},
        )
        return {
            "already_subscribed": True,
            "message": "Your email alert preferences have been updated.",
            "subscriber": {
                "id": str(existing["_id"]),
                "email": email,
                "name": name or existing.get("name"),
                "whatsapp_phone": whatsapp_phone or existing.get("whatsapp_phone"),
                "preferences": preferences,
                "created_at": existing.get("created_at", now_iso),
            },
        }
    res = await coll.insert_one({
        "email": email,
        "name": name,
        "whatsapp_phone": whatsapp_phone,
        "preferences": preferences,
        "created_at": now_iso,
    })
    return {
        "already_subscribed": False,
        "message": "Subscribed! You will receive email updates for orders and deals.",
        "subscriber": {
            "id": str(res.inserted_id),
            "email": email,
            "name": name,
            "whatsapp_phone": whatsapp_phone,
            "preferences": preferences,
            "created_at": now_iso,
        },
    }


@router.get("/email-subscribers")
async def marketplace_list_email_subscribers(
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """List marketplace email alert subscribers from MongoDB (Platform Staff only)."""
    if current_user.user_type != "platform-staff":
        raise HTTPException(
            status_code=403,
            detail="Only platform staff can view email subscribers.",
        )
    db = Product.get_motor_collection().database
    docs = await db["marketplace_email_subscribers"].find({}).sort("created_at", -1).limit(500).to_list(length=500)
    subscribers = [
        {
            "id": str(d["_id"]),
            "email": d.get("email", ""),
            "name": d.get("name"),
            "whatsapp_phone": d.get("whatsapp_phone"),
            "preferences": d.get("preferences") or {
                "order_updates": True,
                "promotions": True,
                "new_arrivals": True,
            },
            "created_at": d.get("created_at", ""),
        }
        for d in docs
    ]
    return {"subscribers": subscribers, "total": len(subscribers)}


@router.post("/buyer/register", dependencies=[Depends(rate_limit(10, 60, name="mp_buyer_reg"))])
async def marketplace_buyer_register(payload: dict) -> Any:
    """Create a buyer tracking account keyed by WhatsApp phone with a hashed PIN or password."""
    from models.storefront_order import StorefrontOrder

    full_name = str(payload.get("full_name") or "").strip() or "Shopper"
    whatsapp_phone = str(payload.get("whatsapp_phone") or "").strip()
    phone_norm = _normalize_phone(whatsapp_phone)
    email = str(payload.get("email") or "").strip().lower() or None
    auth_mode = "password" if payload.get("auth_mode") == "password" else "pin"
    secret = str(payload.get("secret") or "")

    if len(phone_norm) < 8 or len(phone_norm) > 15:
        raise HTTPException(status_code=400, detail="Please enter a valid WhatsApp phone number (8 to 15 digits).")
    if email and not _is_valid_email(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address or leave it blank.")
    if auth_mode == "pin" and not re.match(r"^\d{4,6}$", secret):
        raise HTTPException(status_code=400, detail="Your PIN code must be 4 to 6 digits.")
    if auth_mode == "password" and len(secret) < 8:
        raise HTTPException(status_code=400, detail="Your password must be at least 8 characters long.")

    db = Product.get_motor_collection().database
    coll = db["marketplace_buyers"]
    existing = await coll.find_one({"whatsapp_normalized": phone_norm})
    if existing:
        raise HTTPException(
            status_code=409,
            detail="An account already exists for this WhatsApp number. Please sign in with your PIN or password.",
        )

    salt_hex = secrets.token_hex(16)
    secret_hash = _hash_buyer_secret(secret, salt_hex)
    now_iso = datetime.utcnow().isoformat()
    res = await coll.insert_one({
        "full_name": full_name,
        "whatsapp_phone": whatsapp_phone,
        "whatsapp_normalized": phone_norm,
        "email": email,
        "auth_mode": auth_mode,
        "salt": salt_hex,
        "secret_hash": secret_hash,
        "created_at": now_iso,
    })
    buyer_id = str(res.inserted_id)

    all_orders = await StorefrontOrder.find_all().sort(-StorefrontOrder.created_at).limit(200).to_list()
    matched = [_serialize_buyer_order(o) for o in all_orders if _normalize_phone(o.customer_phone) == phone_norm]

    token = _sign_buyer_token(buyer_id)
    return {
        "token": token,
        "buyer": {
            "id": buyer_id,
            "full_name": full_name,
            "whatsapp_phone": whatsapp_phone,
            "email": email,
            "auth_mode": auth_mode,
            "order_count": len(matched),
            "created_at": now_iso,
        },
        "orders": matched,
    }


@router.post("/buyer/login", dependencies=[Depends(rate_limit(12, 60, name="mp_buyer_login"))])
async def marketplace_buyer_login(payload: dict) -> Any:
    """Sign in a buyer with their WhatsApp phone number and PIN/password."""
    from models.storefront_order import StorefrontOrder

    whatsapp_phone = str(payload.get("whatsapp_phone") or "").strip()
    phone_norm = _normalize_phone(whatsapp_phone)
    secret = str(payload.get("secret") or "")
    if len(phone_norm) < 8 or len(phone_norm) > 15:
        raise HTTPException(status_code=400, detail="Enter a valid WhatsApp phone number.")

    now = time.monotonic()
    count, reset_at = _BUYER_LOGIN_ATTEMPTS.get(phone_norm, (0, 0.0))
    if now < reset_at and count >= 5:
        raise HTTPException(status_code=429, detail="Too many failed attempts. Please wait 5 minutes.")

    db = Product.get_motor_collection().database
    coll = db["marketplace_buyers"]
    doc = await coll.find_one({"whatsapp_normalized": phone_norm})
    valid = bool(doc) and hmac.compare_digest(
        _hash_buyer_secret(secret, doc["salt"]),
        doc["secret_hash"],
    )
    if not valid:
        if now >= reset_at:
            _BUYER_LOGIN_ATTEMPTS[phone_norm] = (1, now + 300.0)
        else:
            _BUYER_LOGIN_ATTEMPTS[phone_norm] = (count + 1, reset_at)
        raise HTTPException(status_code=401, detail="Invalid WhatsApp number or PIN/password.")

    _BUYER_LOGIN_ATTEMPTS.pop(phone_norm, None)
    buyer_id = str(doc["_id"])
    all_orders = await StorefrontOrder.find_all().sort(-StorefrontOrder.created_at).limit(200).to_list()
    matched = [_serialize_buyer_order(o) for o in all_orders if _normalize_phone(o.customer_phone) == phone_norm]

    token = _sign_buyer_token(buyer_id)
    return {
        "token": token,
        "buyer": {
            "id": buyer_id,
            "full_name": doc.get("full_name", "Shopper"),
            "whatsapp_phone": doc.get("whatsapp_phone", whatsapp_phone),
            "email": doc.get("email"),
            "auth_mode": doc.get("auth_mode", "pin"),
            "order_count": len(matched),
            "created_at": doc.get("created_at", ""),
        },
        "orders": matched,
    }


@router.get("/buyer/orders")
async def marketplace_buyer_orders(authorization: Optional[str] = Header(default=None)) -> Any:
    """Return order history for the authenticated buyer."""
    from models.storefront_order import StorefrontOrder

    buyer_id = _verify_buyer_token(authorization)
    if not buyer_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    db = Product.get_motor_collection().database
    try:
        oid = PydanticObjectId(buyer_id)
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")
    doc = await db["marketplace_buyers"].find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=401, detail="Unauthorized")
    phone_norm = doc["whatsapp_normalized"]
    all_orders = await StorefrontOrder.find_all().sort(-StorefrontOrder.created_at).limit(200).to_list()
    matched = [_serialize_buyer_order(o) for o in all_orders if _normalize_phone(o.customer_phone) == phone_norm]
    return {"orders": matched}


@router.get("/buyer/me")
async def marketplace_buyer_me(authorization: Optional[str] = Header(default=None)) -> Any:
    """Return profile and order history for the authenticated buyer."""
    from models.storefront_order import StorefrontOrder

    buyer_id = _verify_buyer_token(authorization)
    if not buyer_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    db = Product.get_motor_collection().database
    try:
        oid = PydanticObjectId(buyer_id)
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")
    doc = await db["marketplace_buyers"].find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=401, detail="Unauthorized")
    phone_norm = doc["whatsapp_normalized"]
    all_orders = await StorefrontOrder.find_all().sort(-StorefrontOrder.created_at).limit(200).to_list()
    matched = [_serialize_buyer_order(o) for o in all_orders if _normalize_phone(o.customer_phone) == phone_norm]
    return {
        "buyer": {
            "id": str(doc["_id"]),
            "full_name": doc.get("full_name", "Shopper"),
            "whatsapp_phone": doc.get("whatsapp_phone", ""),
            "email": doc.get("email"),
            "auth_mode": doc.get("auth_mode", "pin"),
            "order_count": len(matched),
            "created_at": doc.get("created_at", ""),
        },
        "orders": matched,
    }


@router.get("/notifications")
async def marketplace_notifications(
    recipient: Optional[str] = "all",
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Return marketplace order & status notifications for platform staff or an organization."""
    from models.alert import Alert, AlertType

    is_platform = current_user.user_type == "platform-staff"
    query: dict[str, Any] = {"type": AlertType.STOREFRONT_ORDER, "is_dismissed": False}
    if not is_platform:
        if not current_user.organization_id:
            return {"notifications": [], "unread_count": 0}
        query["organization_id"] = current_user.organization_id
    elif recipient == "platform":
        query["organization_id"] = "platform"
    elif recipient == "organization":
        query["organization_id"] = {"$ne": "platform"}

    alerts = await Alert.find(query).sort(-Alert.created_at).limit(100).to_list()
    notifications = [
        {
            "id": str(a.id),
            "recipient": "platform" if a.organization_id == "platform" else "organization",
            "store_slug": None,
            "org_name": None if a.organization_id == "platform" else a.organization_id,
            "order_ref": None,
            "kind": "status_update" if "Status Update" in (a.title or "") else "order_received",
            "title": a.title or "",
            "message": a.message or "",
            "is_read": bool(a.is_read),
            "created_at": a.created_at.isoformat() if a.created_at else "",
        }
        for a in alerts
    ]
    unread_count = sum(1 for n in notifications if not n["is_read"])
    return {"notifications": notifications, "unread_count": unread_count}


@router.post("/notifications/mark-read")
async def marketplace_mark_notifications_read(
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Mark visible marketplace notifications as read."""
    from models.alert import Alert, AlertType

    is_platform = current_user.user_type == "platform-staff"
    query: dict[str, Any] = {"type": AlertType.STOREFRONT_ORDER, "is_read": False}
    if not is_platform:
        if not current_user.organization_id:
            return {"ok": True, "updated": 0}
        query["organization_id"] = current_user.organization_id

    alerts = await Alert.find(query).to_list()
    for a in alerts:
        a.is_read = True
        await a.save()
    return {"ok": True, "updated": len(alerts)}


# ── Global Marketplace Theme & Font Persistence ────────────────────────────────

_DEFAULT_MARKETPLACE_THEME: Dict[str, Any] = {
    "template_id": "default",
    "use_custom": False,
    "theme": {
        "primary_color": "#1a5d6a",
        "secondary_color": "#0f2f36",
        "accent_color": "#9bd1db",
        "background_color": "#f7f8f9",
        "text_color": "#0f172a",
        "heading_font": "Plus Jakarta Sans",
        "body_font": "Plus Jakarta Sans",
        "border_radius": "0.75rem",
        "card_color": "#FFFFFF",
    },
}

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_FONT_FAMILY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 \-]{0,59}$")
_BORDER_RADIUS_RE = re.compile(r"^\d+(?:\.\d+)?(?:px|rem|em|%)$")
_TEMPLATE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_THEME_COLOR_KEYS = (
    "primary_color",
    "secondary_color",
    "accent_color",
    "background_color",
    "text_color",
    "card_color",
)


_DEFAULT_WHATSAPP_MESSAGE = "Hello StockFlow Market, I need help with a product or order."
_WHATSAPP_PHONE_RE = re.compile(r"^[+0-9()\-\s]{7,24}$")


def _merge_with_default_theme(
    stored: Optional[Dict[str, Any]],
    fallback_whatsapp: Optional[str] = None,
) -> Dict[str, Any]:
    defaults = _DEFAULT_MARKETPLACE_THEME["theme"]
    raw_theme = stored.get("theme") if isinstance(stored, dict) and isinstance(stored.get("theme"), dict) else {}
    merged_theme = dict(defaults)
    for key in (*_THEME_COLOR_KEYS, "heading_font", "body_font", "border_radius"):
        val = raw_theme.get(key)
        if isinstance(val, str) and val.strip():
            merged_theme[key] = val.strip()
    if isinstance(stored, dict) and "whatsapp_number" in stored and isinstance(stored.get("whatsapp_number"), str):
        whatsapp_number = stored["whatsapp_number"].strip()
    elif isinstance(fallback_whatsapp, str):
        whatsapp_number = fallback_whatsapp.strip()
    else:
        whatsapp_number = ""
    raw_msg = stored.get("whatsapp_message") if isinstance(stored, dict) else None
    whatsapp_message = raw_msg.strip() if isinstance(raw_msg, str) and raw_msg.strip() else _DEFAULT_WHATSAPP_MESSAGE
    out: Dict[str, Any] = {
        "template_id": str(stored.get("template_id") or "default") if isinstance(stored, dict) else "default",
        "use_custom": bool(stored.get("use_custom", False)) if isinstance(stored, dict) else False,
        "theme": merged_theme,
        "whatsapp_number": whatsapp_number,
        "whatsapp_message": whatsapp_message,
    }
    if isinstance(stored, dict) and stored.get("updated_at"):
        out["updated_at"] = str(stored["updated_at"])
    return out


@router.get("/theme")
async def get_marketplace_theme(response: Response) -> Any:
    """Return persisted global marketplace theme & typography settings from MongoDB."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    settings = await PlatformSettings.find_one()
    stored = getattr(settings, "marketplace_theme", None) if settings else None
    fallback_wa = None
    if settings:
        fallback_wa = getattr(settings, "marketplace_whatsapp", None) or getattr(settings, "support_whatsapp", None)
    return _merge_with_default_theme(stored, fallback_whatsapp=fallback_wa)


@router.put("/theme")
async def update_marketplace_theme(
    payload: dict,
    response: Response,
    current_user=Depends(__import__("api.deps", fromlist=["get_current_active_user"]).get_current_active_user),
) -> Any:
    """Persist global marketplace theme colors & font families to MongoDB (Platform Staff only)."""
    if current_user.user_type != "platform-staff":
        raise HTTPException(
            status_code=403,
            detail="Only platform staff can update the global marketplace theme.",
        )

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    settings = await PlatformSettings.find_one()
    if not settings:
        settings = PlatformSettings()

    fallback_wa = getattr(settings, "marketplace_whatsapp", None) or getattr(settings, "support_whatsapp", None)
    current = _merge_with_default_theme(getattr(settings, "marketplace_theme", None), fallback_whatsapp=fallback_wa)
    next_theme = dict(current["theme"])
    whatsapp_number = current["whatsapp_number"]
    whatsapp_message = current["whatsapp_message"]

    template_id = current["template_id"]
    if payload.get("template_id") is not None:
        raw_tpl = str(payload.get("template_id")).strip()
        if not _TEMPLATE_ID_RE.match(raw_tpl):
            raise HTTPException(status_code=400, detail="Invalid template_id.")
        template_id = raw_tpl

    use_custom = current["use_custom"]
    if payload.get("use_custom") is not None:
        if not isinstance(payload.get("use_custom"), bool):
            raise HTTPException(status_code=400, detail="use_custom must be a boolean.")
        use_custom = payload["use_custom"]

    if "whatsapp_number" in payload and payload["whatsapp_number"] is not None:
        raw_wa = str(payload["whatsapp_number"]).strip()
        if raw_wa:
            digits = re.sub(r"\D", "", raw_wa)
            if not _WHATSAPP_PHONE_RE.match(raw_wa) or not (7 <= len(digits) <= 15):
                raise HTTPException(
                    status_code=400,
                    detail="Enter a valid WhatsApp phone number (7 to 15 digits) or leave blank to hide.",
                )
        whatsapp_number = raw_wa

    if "whatsapp_message" in payload and payload["whatsapp_message"] is not None:
        raw_msg = str(payload["whatsapp_message"]).strip()
        if len(raw_msg) > 280:
            raise HTTPException(status_code=400, detail="WhatsApp greeting message must be 280 characters or fewer.")
        whatsapp_message = raw_msg or _DEFAULT_WHATSAPP_MESSAGE

    incoming_theme = payload.get("theme")
    if incoming_theme is not None:
        if not isinstance(incoming_theme, dict):
            raise HTTPException(status_code=400, detail="theme must be an object.")
        for key in _THEME_COLOR_KEYS:
            if incoming_theme.get(key) is not None:
                val = str(incoming_theme[key]).strip()
                if not _HEX_COLOR_RE.match(val):
                    raise HTTPException(status_code=400, detail=f"Invalid hex color for {key}.")
                next_theme[key] = val
        for key in ("heading_font", "body_font"):
            if incoming_theme.get(key) is not None:
                val = str(incoming_theme[key]).strip()
                if not _FONT_FAMILY_RE.match(val):
                    raise HTTPException(status_code=400, detail=f"Invalid font family for {key}.")
                next_theme[key] = val
        if incoming_theme.get("border_radius") is not None:
            val = str(incoming_theme["border_radius"]).strip()
            if not _BORDER_RADIUS_RE.match(val):
                raise HTTPException(status_code=400, detail="Invalid border_radius.")
            next_theme["border_radius"] = val

    now = datetime.utcnow()
    saved_config: Dict[str, Any] = {
        "template_id": template_id,
        "use_custom": use_custom,
        "theme": next_theme,
        "whatsapp_number": whatsapp_number,
        "whatsapp_message": whatsapp_message,
        "updated_at": now.isoformat() + "Z",
    }
    settings.marketplace_theme = saved_config
    settings.marketplace_whatsapp = whatsapp_number
    settings.updated_at = now
    await settings.save()
    invalidate_marketplace_cache()

    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return saved_config

