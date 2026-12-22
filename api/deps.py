"""API dependencies"""
from typing import Optional
from datetime import datetime
import calendar
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from jose import jwt, JWTError
from pydantic import ValidationError
from core.config import settings
from models.user import User, UserRole
from schemas.token import TokenPayload
from models.organization import Organization, OrganizationStatus
from models.organization_payment import OrganizationPayment
from services.subscription_notifications import create_subscription_expiry_alert

reusable_oauth2 = OAuth2PasswordBearer(
    tokenUrl=f"{settings.API_V1_STR}/auth/login/access-token",
    auto_error=False
)


async def get_current_user(
    request: Request,
    token: Optional[str] = Depends(reusable_oauth2)
) -> User:
    """Get current user from JWT token"""
    if not token:
        token = request.cookies.get("access_token")
    
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
        )
        token_data = TokenPayload(**payload)
    except (JWTError, ValidationError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Could not validate credentials",
        )
    
    user = await User.get(token_data.sub)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Get current active user"""
    if not current_user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    return current_user


async def get_current_active_superuser(
    current_user: User = Depends(get_current_user),
) -> User:
    """Get current active superuser (platform-staff with admin role)"""
    if current_user.user_type != "platform-staff" or current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="The user doesn't have enough privileges"
        )
    return current_user


async def get_organization_id(
    request: Request,
    organization_id: Optional[str] = None,
    current_user: User = Depends(get_current_active_user),
) -> Optional[str]:
    """
    Get organization ID - either from query param or from user's organization.
    Enforces that business-staff can only access their own organization.
    Platform-staff can access any organization.
    """
    # Platform staff can access any organization
    if current_user.user_type == "platform-staff":
        return organization_id

    # For non-superadmins, they MUST have an organization_id
    if not current_user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is not assigned to any organization"
        )
    
    # If they provided an organization_id, it MUST match their own
    if organization_id and organization_id != current_user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this organization's data"
        )

    org_id = current_user.organization_id

    # Always allow read-only access to alerts and customer orders so expired orgs
    # are never locked out from viewing incoming orders or billing notices.
    req_path = (request.url.path if request and request.url else "") or ""
    if req_path.startswith(f"{settings.API_V1_STR}/alerts"):
        return org_id
    if request and request.method == "GET" and (
        req_path.startswith(f"{settings.API_V1_STR}/storefront-admin/orders")
        or req_path.startswith(f"{settings.API_V1_STR}/marketplace/orders")
        or req_path.startswith(f"{settings.API_V1_STR}/marketplace/subscription-status")
    ):
        return org_id

    sub_state = await evaluate_org_subscription(org_id)
    if sub_state.get("pending_approval"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization is awaiting approval",
        )
    if sub_state["active"]:
        return org_id

    raise HTTPException(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        detail={
            "code": "SUBSCRIPTION_REQUIRED",
            "message": "Your subscription plan has expired. You can still view incoming customer orders, but processing orders requires an active monthly subscription.",
            "monthly_fee": sub_state["monthly_fee"],
            "currency": sub_state["currency"],
            "plan": sub_state["plan"],
            "expires_at": sub_state["expires_at"],
        },
    )


async def evaluate_org_subscription(org_id: str) -> dict:
    """Evaluate an organization's subscription/trial status without logging users out or mutating access."""
    from models.subscription_plan import SubscriptionPlan

    org = await Organization.get(org_id)
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")

    now = datetime.utcnow()
    plan_code = org.subscription_plan or org.subscription_plan_id or "starter"
    plan_doc = await SubscriptionPlan.find_one({"code": plan_code})
    monthly_fee = float(plan_doc.price_monthly) if plan_doc else 12000.0
    currency = (plan_doc.currency if plan_doc else org.currency) or "XAF"

    if org.status == OrganizationStatus.PENDING:
        return {
            "active": False,
            "pending_approval": True,
            "status": "pending",
            "plan": plan_code,
            "billing_cycle": org.billing_cycle or "monthly",
            "expires_at": None,
            "days_left": 0,
            "monthly_fee": monthly_fee,
            "currency": currency,
            "can_process_orders": False,
            "can_view_orders": True,
        }

    if getattr(org, "subscription_manually_expired", False):
        return {
            "active": False,
            "pending_approval": False,
            "status": "expired",
            "plan": plan_code,
            "billing_cycle": org.billing_cycle or "monthly",
            "expires_at": now.isoformat(),
            "days_left": 0,
            "monthly_fee": monthly_fee,
            "currency": currency,
            "can_process_orders": False,
            "can_view_orders": True,
        }

    # Check active trial
    trial_expiry = org.trial_ends_at
    if trial_expiry and now <= trial_expiry:
        days_left = max(0, (trial_expiry.date() - now.date()).days)
        if days_left <= 7:
            await create_subscription_expiry_alert(
                organization=org,
                expiry_date=trial_expiry,
                days_left=days_left,
                action_url=f"OrganizationMembers?id={org.id}",
            )
        return {
            "active": True,
            "pending_approval": False,
            "status": "trial",
            "plan": plan_code,
            "billing_cycle": org.billing_cycle or "monthly",
            "expires_at": trial_expiry.isoformat(),
            "days_left": days_left,
            "monthly_fee": monthly_fee,
            "currency": currency,
            "can_process_orders": True,
            "can_view_orders": True,
        }

    # Check latest completed payment
    last_completed = await OrganizationPayment.find(
        {"organization_id": org_id, "status": "completed"}
    ).sort("-created_at").limit(1).to_list()

    subscription_expiry: Optional[datetime] = None
    if last_completed:
        last_payment = last_completed[0]
        base_date = last_payment.payment_date or last_payment.created_at
        if org.billing_cycle == "yearly":
            year = base_date.year + 1
            day = min(base_date.day, calendar.monthrange(year, base_date.month)[1])
            next_billing_date = base_date.replace(year=year, day=day)
        else:
            month_index = base_date.month
            year = base_date.year + month_index // 12
            month = (month_index % 12) + 1
            day = min(base_date.day, calendar.monthrange(year, month)[1])
            next_billing_date = base_date.replace(year=year, month=month, day=day)

        subscription_expiry = next_billing_date
        if now <= next_billing_date:
            days_left = max(0, (next_billing_date.date() - now.date()).days)
            if days_left <= 7:
                await create_subscription_expiry_alert(
                    organization=org,
                    expiry_date=next_billing_date,
                    days_left=days_left,
                    action_url=f"OrganizationMembers?id={org.id}",
                )
            return {
                "active": True,
                "pending_approval": False,
                "status": "active",
                "plan": plan_code,
                "billing_cycle": org.billing_cycle or "monthly",
                "expires_at": next_billing_date.isoformat(),
                "days_left": days_left,
                "monthly_fee": monthly_fee,
                "currency": currency,
                "can_process_orders": True,
                "can_view_orders": True,
            }

    expiry_for_alert = subscription_expiry or trial_expiry
    if expiry_for_alert:
        await create_subscription_expiry_alert(
            organization=org,
            expiry_date=expiry_for_alert,
            days_left=0,
            action_url=f"OrganizationMembers?id={org.id}",
        )

    return {
        "active": False,
        "pending_approval": False,
        "status": "expired",
        "plan": plan_code,
        "billing_cycle": org.billing_cycle or "monthly",
        "expires_at": expiry_for_alert.isoformat() if expiry_for_alert else None,
        "days_left": 0,
        "monthly_fee": monthly_fee,
        "currency": currency,
        "can_process_orders": False,
        "can_view_orders": True,
    }


async def require_active_subscription(
    current_user: User = Depends(get_current_active_user),
) -> None:
    """Enforce active monthly subscription on order-processing actions without logging users out."""
    if current_user.user_type == "platform-staff":
        return
    if not current_user.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No organization associated with user")
    sub_state = await evaluate_org_subscription(current_user.organization_id)
    if not sub_state["active"]:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": "SUBSCRIPTION_REQUIRED",
                "message": "Your subscription plan has expired. You can still view orders, but processing requires an active monthly fee.",
                "monthly_fee": sub_state["monthly_fee"],
                "currency": sub_state["currency"],
                "plan": sub_state["plan"],
                "expires_at": sub_state["expires_at"],
            },
        )


async def get_location_scope(
    location_id: Optional[str] = None,
    current_user: User = Depends(get_current_active_user),
) -> Optional[str]:
    """
    Validates and returns the scoped location_id.

    Rules:
    - Platform-staff: no restrictions (pass-through).
    - Admins / Managers / Inventory Managers / Procurement Officers / Auditors:
        can access any location within their org (or all locations when location_id is None).
    - Store Managers / Salespersons / Cashiers:
        MUST have location_id set; it MUST be in their permitted locations list.
        They cannot access 'All Locations'.
    """
    from models.location import Location

    # Platform staff bypasses location restrictions
    if current_user.user_type == "platform-staff":
        return location_id

    # Determine unrestricted roles (can choose any location or "All Locations")
    unrestricted_roles = {"admin", "administrator", "manager", "inventory_manager",
                          "procurement_officer", "auditor"}
    role_val = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)

    if role_val in unrestricted_roles:
        # Validate location belongs to their org if provided
        if location_id:
            try:
                from beanie import PydanticObjectId
                loc = await Location.find_one({
                    "_id": PydanticObjectId(location_id),
                    "organization_id": current_user.organization_id
                })
                if not loc:
                    raise HTTPException(status_code=403, detail="Location not found in your organization")
            except Exception as e:
                if isinstance(e, HTTPException):
                    raise
        return location_id

    # Restricted roles: must be assigned to a location
    permitted = set(current_user.location_access or []) | set(current_user.warehouse_access or [])

    if not location_id:
        # Restricted users CANNOT use "All Locations" – default to first permitted location
        if permitted:
            return next(iter(permitted))
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You must be assigned to a location to access this resource",
        )

    if location_id not in permitted:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this location",
        )

    return location_id

