"""Porter delivery integration for physical ticket handoffs."""
import os
import uuid

import httpx


class PorterError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"Porter {status}: {body[:300]}")
        self.status = status


class PorterClient:
    def __init__(self, api_key: str | None = None, production: bool | None = None):
        self.api_key = api_key or os.getenv("PORTER_API_KEY", "").strip()
        if production is None:
            production = os.getenv("PORTER_ENV", "sandbox").lower() == "production"
        self.base = "https://pfe-apigw.porter.in" if production else "https://pfe-apigw-uat.porter.in"
        self.http = httpx.Client(timeout=15)

    def create_booking(self, request_id: str, pickup_name: str, pickup_phone: str,
                       pickup_address: str, drop_name: str, drop_phone: str,
                       drop_address: str, estimated_fee_paise: int = 15000) -> dict:
        if not self.api_key:
            if os.getenv("APP_ENV", "development").lower() == "production":
                raise PorterError(503, "PORTER_API_KEY is not configured")
            porter_order_id = f"PRT-{request_id[:8].upper()}"
            return {
                "order_id": porter_order_id,
                "tracking_url": f"https://porter.in/track/{porter_order_id}",
                "estimated_fare_details": {"minor_amount": estimated_fee_paise},
                "simulated": True,
            }

        payload = {
            "request_id": request_id,
            "delivery_instructions": {
                "instructions_list": [{"type": "text", "description": "Physical event ticket envelope"}]
            },
            "pickup_details": {
                "address": {
                    "apartment_address": "",
                    "street_address1": pickup_address[:200],
                    "contact_details": {"name": pickup_name[:80], "phone_number": pickup_phone},
                }
            },
            "drop_details": {
                "address": {
                    "apartment_address": "",
                    "street_address1": drop_address[:200],
                    "contact_details": {"name": drop_name[:80], "phone_number": drop_phone},
                }
            },
        }
        response = self.http.post(
            f"{self.base}/v1/orders/create",
            json=payload,
            headers={"x-api-key": self.api_key, "Content-Type": "application/json"},
        )
        if response.status_code >= 300:
            raise PorterError(response.status_code, response.text)
        data = response.json()
        return {
            "order_id": data.get("order_id") or f"PRT-{uuid.uuid4().hex[:8].upper()}",
            "tracking_url": data.get("tracking_url"),
            "estimated_fare_details": data.get("estimated_fare_details", {}),
        }
