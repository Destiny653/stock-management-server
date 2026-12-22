"""MongoDB database initialization"""
from motor.motor_asyncio import AsyncIOMotorClient
from beanie import init_beanie
import certifi
from core.config import settings

# Import all models
from models.organization import Organization
from models.user import User
from models.product import Product
from models.supplier import Supplier
from models.vendor import Vendor
from models.warehouse import Warehouse
from models.purchase_order import PurchaseOrder
from models.sale import Sale
from models.stock_movement import StockMovement
from models.alert import Alert
from models.vendor_payment import VendorPayment
from models.location import Location
from models.organization_payment import OrganizationPayment
from models.subscription_plan import SubscriptionPlan
from models.auth_request import PasswordResetRequest
from models.category import Category
from models.storefront_config import StorefrontConfig
from models.product_review import ProductReview
from models.storefront_order import StorefrontOrder


from models.platform_settings import PlatformSettings
from models.audit_log import AuditLog
from models.stock_count import StockCount
from models.customer import Customer
from models.customer_return import CustomerReturn
from models.supplier_return import SupplierReturn
from models.service_product import ServiceProduct
from models.maintenance_contract import MaintenanceContract
from models.commercial_invoice import CommercialInvoice
from models.commercial_payment import CommercialPayment
from models.commercial_billing_settings import CommercialBillingSettings
from models.location_stock import LocationStock
from models.pos_terminal import POSTerminal
from models.stock_transfer import StockTransfer
from models.store_push_subscription import StorePushSubscription

# Global database objects
client = None
db = None

async def init_db():
    """Initialize MongoDB connection and Beanie ODM"""
    global client, db
    
    kwargs = {
        "serverSelectionTimeoutMS": 60000,
        "connectTimeoutMS": 60000,
        "socketTimeoutMS": 60000,
    }
    
    if not settings.VALIDATE_CERTS:
        kwargs["tlsAllowInvalidCertificates"] = True
    else:
        kwargs["tlsCAFile"] = certifi.where()

    client = AsyncIOMotorClient(
        settings.MONGODB_URL,
        **kwargs
    )
    db = client[settings.MONGODB_DB_NAME]

    await init_beanie(
        database=db,
        document_models=[
            Organization,
            User,
            Product,
            Supplier,
            Vendor,
            Warehouse,
            PurchaseOrder,
            Sale,
            StockMovement,
            Alert,
            VendorPayment,
            OrganizationPayment,
            Location,
            SubscriptionPlan,
            PasswordResetRequest,
            Category,
            StorefrontConfig,
            ProductReview,
            StorefrontOrder,
            PlatformSettings,
            AuditLog,
            StockCount,
            Customer,
            CustomerReturn,
            SupplierReturn,
            ServiceProduct,
            MaintenanceContract,
            CommercialInvoice,
            CommercialPayment,
            CommercialBillingSettings,
            LocationStock,
            POSTerminal,
            StockTransfer,
            StorePushSubscription,
        ]
    )
    await ensure_marketplace_indexes(db)


async def ensure_marketplace_indexes(database) -> None:
    """Create compound, geo-lookup, and text indexes powering fast global marketplace queries."""
    index_specs = [
        ("products", [("status", 1), ("category", 1), ("created_at", -1)], {"name": "idx_mp_products_status_cat_created"}),
        ("products", [("organization_id", 1), ("status", 1), ("created_at", -1)], {"name": "idx_mp_products_org_status_created"}),
        ("products", [("is_on_promotion", 1), ("status", 1), ("updated_at", -1)], {"name": "idx_mp_products_promo_status_updated"}),
        ("products", [("location_id", 1), ("status", 1)], {"name": "idx_mp_products_loc_status"}),
        (
            "products",
            [("name", "text"), ("description", "text"), ("category", "text"), ("brand", "text")],
            {"name": "idx_mp_products_text"},
        ),
        ("product_reviews", [("product_id", 1), ("is_approved", 1), ("created_at", -1)], {"name": "idx_mp_reviews_prod_approved_created"}),
        ("product_reviews", [("organization_id", 1), ("is_approved", 1)], {"name": "idx_mp_reviews_org_approved"}),
        ("locations", [("organization_id", 1), ("status", 1), ("city", 1)], {"name": "idx_mp_locations_org_status_city"}),
        ("locations", [("latitude", 1), ("longitude", 1)], {"name": "idx_mp_locations_lat_lng"}),
        ("organizations", [("status", 1), ("city", 1)], {"name": "idx_mp_orgs_status_city"}),
    ]
    for collection_name, keys, opts in index_specs:
        try:
            await database[collection_name].create_index(keys, background=True, **opts)
        except Exception:
            # Skip conflicting or unsupported index definitions without blocking startup
            continue

