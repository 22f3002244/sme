import base64
import hashlib
import hmac
import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx


API_VERSION = "2026-01-01"
IST = timezone(timedelta(hours=5, minutes=30))


class CashfreeError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"Cashfree {status}: {body[:300]}")
        self.status = status


def _idempotency_key(*parts: object) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, ":".join(map(str, parts))))


def _rupees(paise: int) -> float:
    return round(paise / 100, 2)


class Cashfree:
    def __init__(self, client_id: str | None = None, secret: str | None = None,
                 production: bool | None = None):
        self.client_id = client_id or os.environ["CASHFREE_CLIENT_ID"]
        self.secret = secret or os.environ["CASHFREE_CLIENT_SECRET"]
        if production is None:
            production = os.getenv("CASHFREE_ENV", "sandbox").lower() == "production"
        self.base = "https://api.cashfree.com/pg" if production else "https://sandbox.cashfree.com/pg"
        api_host = "https://api.cashfree.com" if production else "https://test.cashfree.com"
        self.v2 = api_host + "/api/v2"
        self.http = httpx.Client(timeout=15)

    def _call(self, method: str, url: str, body: dict | None = None,
              key: str | None = None) -> dict:
        headers = {
            "x-client-id": self.client_id,
            "x-client-secret": self.secret,
            "x-api-version": API_VERSION,
        }
        if key:
            headers["x-idempotency-key"] = key
        response = self.http.request(method, url, json=body, headers=headers)
        if response.status_code >= 300:
            raise CashfreeError(response.status_code, response.text)
        return response.json()

    def create_order(self, order_id: str, amount_paise: int, customer: dict,
                     return_url: str, notify_url: str) -> dict:
        expiry = (datetime.now(IST) + timedelta(minutes=16)).isoformat(timespec="seconds")
        return self._call("POST", f"{self.base}/orders", key=_idempotency_key("order", order_id),
                          body={
                              "order_id": order_id,
                              "order_amount": _rupees(amount_paise),
                              "order_currency": "INR",
                              "customer_details": customer,
                              "order_expiry_time": expiry,
                              "order_meta": {"return_url": return_url, "notify_url": notify_url},
                          })

    def get_payments(self, order_id: str) -> list[dict]:
        return self._call("GET", f"{self.base}/orders/{order_id}/payments")

    def refund(self, order_id: str, refund_id: str, amount_paise: int) -> dict:
        return self._call("POST", f"{self.base}/orders/{order_id}/refunds",
                          key=_idempotency_key("refund", refund_id),
                          body={"refund_id": refund_id, "refund_amount": _rupees(amount_paise),
                                "refund_note": "SortMyEntries refund"})

    def create_vendor(self, vendor_id: str, name: str, email: str, phone: str,
                      upi_id: str, pan: str, business_type: str) -> dict:
        return self._call("POST", f"{self.base}/easy-split/vendors",
                          key=_idempotency_key("vendor", vendor_id),
                          body={
                              "vendor_id": vendor_id,
                              "status": "ACTIVE",
                              "name": name,
                              "email": email,
                              "phone": phone,
                              "verify_account": True,
                              "dashboard_access": False,
                              "upi": {"vpa": upi_id, "account_holder": name},
                              "kyc_details": {
                                  "account_type": "INDIVIDUAL",
                                  "business_type": business_type,
                                  "pan": pan,
                              },
                          })

    def split_after_payment(self, order_id: str, vendor_id: str, amount_paise: int) -> dict | None:
        try:
            return self._call("POST", f"{self.base}/easy-split/orders/{order_id}/split",
                              key=_idempotency_key("split", order_id),
                              body={"split": [{"vendor_id": vendor_id, "amount": _rupees(amount_paise)}],
                                    "disable_split": True})
        except CashfreeError as exc:
            if exc.status != 409:
                raise
            return None

    def make_eligible_now(self, order_id: str, vendor_id: str) -> dict:
        when = (datetime.now(IST) + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        body = self._call(
            "PUT",
            f"{self.v2}/easy-split/orders/{order_id}/settlement-eligibility/vendors/{vendor_id}",
            body={"settlementEligibilityDateUpdate": when},
        )
        if body.get("status") != "OK":
            raise CashfreeError(200, str(body))
        return body

    def verify_webhook(self, raw_body: bytes, timestamp: str, signature: str) -> bool:
        digest = hmac.new(self.secret.encode(), timestamp.encode() + raw_body, hashlib.sha256).digest()
        return hmac.compare_digest(base64.b64encode(digest).decode(), signature)
