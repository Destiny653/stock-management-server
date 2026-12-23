from typing import Any, Dict, Optional, List
from beanie import Document
from pydantic import Field
from datetime import datetime

class PlatformSettings(Document):
    support_whatsapp: Optional[str] = None
    marketplace_whatsapp: Optional[str] = None
    support_email: Optional[str] = None
    platform_name: str = "StockFlow"
    default_currency: str = "CFAF"
    default_hero_image: Optional[str] = None
    allowed_payment_methods: List[str] = Field(default_factory=lambda: [
        "mtn",
        "orange",
        "stripe",
    ])
    marketplace_theme: Optional[Dict[str, Any]] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

    class Settings:
        name = "platform_settings"
