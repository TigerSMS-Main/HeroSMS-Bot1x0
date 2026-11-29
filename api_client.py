"""
api_client.py — HeroSMS client, fixed to the official doc.
===========================================================
Doc: https://hero-sms.com/api  (OpenAPI 3.2.0, 47 paths)

Legacy API used here:
  GET https://hero-sms.com/stubs/handler_api.php
      ?api_key=...&action=getBalance            -> "ACCESS_BALANCE:100.5"
      ?action=getNumber      -> "ACCESS_NUMBER:<id>:<phone>"  (text)
      ?action=getNumberV2    -> JSON {activationId, phoneNumber,
                               activationCost, currency, countryCode,
                               activationOperator, activationTime,
                               activationEndTime, canGetAnotherSms, ...}
      ?action=getStatus      -> "STATUS_WAIT_CODE" | "STATUS_OK:123456"
                               | "STATUS_WAIT_RETRY:..." | "STATUS_WAIT_RESEND"
                               | "STATUS_CANCEL"
      ?action=getStatusV2    -> JSON {verificationType, data:{code, text, ...}}
      ?action=setStatus&id=..&status=3|6|8
                             -> "ACCESS_RETRY_GET" (3)
                               "ACCESS_ACTIVATION" (6)
                               "ACCESS_CANCEL" (8)
                               409 on early cancel
      ?action=getActiveActivations -> {"status":"success","data":[...]}
      ?action=getCountries / getOperators / getServicesList
  getPrices / getTopCountriesByService are DEPRECATED in the doc —
  use GET /api/v1/activations/offers/sms instead (see get_offers()).

Fixes vs the original:
* ONE shared aiohttp session (was: a new session per request).
* HTTP status is checked — 401/402/404/409/422 are no longer silently
  returned as “success” JSON. `last_error` holds a readable code.
* get_number() uses getNumberV2 and NORMALISES the result, so callers
  get `activationCost` (not a made-up `cost`) and `canGetAnotherSms`.
* get_status() NORMALISES text AND V2 JSON to one dict:
  {kind: wait|ok|cancel|wait_retry|wait_resend|error, code, raw}
* No hard-coded checker credentials. The Telegram checker URL/auth/key
  come from env vars CHECKER_URL / CHECKER_AUTH / CHECKER_API_KEY.
  If they are not set, the checker is skipped (returns CHECK_FAILED)
  instead of leaking a secret in source code.
* Checker is async aiohttp now (was: blocking requests/urllib in a thread).
"""
import asyncio
import json
import logging
import os
import re

import aiohttp

BASE_URL = "https://hero-sms.com/stubs/handler_api.php"
V1_BASE = "https://hero-sms.com/api/v1"

CHECKER_URL = os.getenv("CHECKER_URL", "")
CHECKER_AUTH = os.getenv("CHECKER_AUTH", "")
CHECKER_API_KEY = os.getenv("CHECKER_API_KEY", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

# Human-readable errors for the common HeroSMS text codes
FRIENDLY_ERRORS = {
    "NO_NUMBERS": "No numbers available right now — try again in a moment.",
    "NO_BALANCE": "Insufficient HeroSMS balance — please recharge.",
    "BAD_ACTION": "HeroSMS rejected the request (bad action).",
    "BAD_KEY": "Invalid HeroSMS API key.",
    "BAD_STATUS": "Invalid activation status for this action.",
    "NO_ACTIVATION": "Activation not found — it may have expired.",
    "EARLY_CANCEL_DENIED": "Cannot cancel within the first 2 minutes.",
    "BANNED": "This HeroSMS account is banned.",
}


class HeroSMSError(Exception):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail or FRIENDLY_ERRORS.get(code, code)
        super().__init__(f"{code}: {self.detail}")


# ---------------------------------------------------------------- checker
async def check_telegram_numbers(phone_numbers: list) -> dict:
    """Return {phone: status-string}. Never raises — returns CHECK_FAILED."""
    if not phone_numbers:
        return {}
    unique = []
    seen = set()
    for p in phone_numbers:
        clean = re.sub(r"[^\d]", "", str(p))
        if 7 <= len(clean) <= 16:
            f = f"+{clean}"
            if f not in seen:
                seen.add(f)
                unique.append(f)
    if not unique:
        return {}
    if not CHECKER_URL or not CHECKER_API_KEY:
        logging.warning("Telegram checker not configured (CHECKER_URL/API_KEY missing)")
        return {n: "CHECK_FAILED" for n in unique}

    out: dict = {}
    for i in range(0, len(unique), 10):
        chunk = unique[i:i + 10]
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.post(
                    CHECKER_URL,
                    json={"auth": CHECKER_AUTH, "api_key": CHECKER_API_KEY,
                          "phone_numbers": chunk},
                    headers={"Content-Type": "application/json"},
                ) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status == 200 and str(data.get("status")) == "200":
                        res_obj = data.get("result_obj") or {}
                    else:
                        res_obj = {}
                    for num in chunk:
                        out[num] = res_obj.get(num, f"API_ERROR: {data.get('msg') or data}")
        except Exception as e:  # noqa: BLE001 — checker must never break a buy
            logging.warning(f"Telegram checker failed: {e}")
            for num in chunk:
                out[num] = "CHECK_FAILED"
        await asyncio.sleep(0.1)
    # also index by bare / +-less forms, like the original did
    expanded = dict(out)
    for k, v in out.items():
        clean = re.sub(r"[^\d]", "", str(k))
        expanded[clean] = v
        expanded[f"+{clean}"] = v
    return expanded


# ---------------------------------------------------------------- client
class HeroSMSClient:
    def __init__(self, api_key: str):
        self.api_key = api_key.strip().strip("\"'").strip() if api_key else ""
        self.last_error: str | None = None
        self._session: aiohttp.ClientSession | None = None

    async def _session_get(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers=HEADERS, timeout=aiohttp.ClientTimeout(total=15))
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _get(self, action: str, **kwargs):
        """Return parsed JSON, plain text, or None. Sets last_error."""
        self.last_error = None
        params = {"api_key": self.api_key, "action": action}
        params.update({k: v for k, v in kwargs.items() if v is not None})
        try:
            session = await self._session_get()
            async with session.get(BASE_URL, params=params) as resp:
                text = await resp.text()
                if resp.status in (401, 403):
                    self.last_error = "BAD_KEY"
                    return None
                if resp.status == 402:
                    self.last_error = "NO_BALANCE"
                    return None
                if resp.status == 409:
                    self.last_error = "EARLY_CANCEL_DENIED"
                    return None
                if resp.status >= 400:
                    # V2 errors are JSON {title, details, info}
                    try:
                        d = json.loads(text)
                        self.last_error = str(d.get("title") or d.get("details") or text)[:120]
                    except Exception:
                        self.last_error = text.strip()[:120] or f"HTTP_{resp.status}"
                    return None
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        except asyncio.TimeoutError:
            self.last_error = "TIMEOUT"
            logging.warning(f"HeroSMS timeout ({action})")
            return None
        except Exception as e:  # noqa: BLE001
            self.last_error = "NETWORK_ERROR"
            logging.error(f"HeroSMS API error ({action}): {e}")
            return None

    # ------------------------------------------------------------ balance
    async def get_balance(self) -> float | None:
        res = await self._get("getBalance")
        if isinstance(res, str):
            s = res.strip()
            if s.startswith("ACCESS_BALANCE:"):
                try:
                    return float(s.split(":", 1)[1].strip())
                except ValueError:
                    return None
            if s in FRIENDLY_ERRORS:
                self.last_error = s
                return None
            try:
                return float(s)
            except ValueError:
                self.last_error = s[:80]
                return None
        if isinstance(res, dict):
            for key in ("balance",):
                if key in res:
                    try:
                        return float(res[key])
                    except (TypeError, ValueError):
                        pass
            if isinstance(res.get("data"), dict) and "balance" in res["data"]:
                try:
                    return float(res["data"]["balance"])
                except (TypeError, ValueError):
                    pass
            self.last_error = str(res.get("title") or res)[:120]
        return None

    # ------------------------------------------------------------ numbers
    async def get_number(self, service: str, country: int,
                         max_price: float | None = None,
                         phone_exception: str | None = None,
                         operator: str | None = None) -> dict | None:
        """Uses getNumberV2 (JSON). Returns a NORMALISED dict or None."""
        params: dict = {"service": service, "country": country}
        if max_price:
            params["maxPrice"] = max_price
        if phone_exception:
            params["phoneException"] = phone_exception
        if operator and str(operator).lower() != "any":
            params["operator"] = operator
        res = await self._get("getNumberV2", **params)
        if isinstance(res, str):
            # e.g. "NO_NUMBERS" / "NO_BALANCE" (plain-text error)
            self.last_error = res.strip()
            return None
        if not isinstance(res, dict) or "activationId" not in res:
            if isinstance(res, dict):
                self.last_error = str(res.get("title") or res.get("details") or "NO_NUMBERS")
            return None
        return {
            "activationId": str(res["activationId"]),
            "phoneNumber": str(res.get("phoneNumber", "")),
            # Doc field name is activationCost — keep it, and also expose cost.
            "activationCost": res.get("activationCost"),
            "cost": res.get("activationCost"),
            "currency": res.get("currency"),
            "country": res.get("countryCode", res.get("country")),
            "service": res.get("serviceCode", res.get("service", service)),
            "activationOperator": res.get("activationOperator"),
            "activationTime": res.get("activationTime"),
            "activationEndTime": res.get("activationEndTime"),
            "canGetAnotherSms": bool(res.get("canGetAnotherSms", False)),
        }

    async def get_prices(self, country: int | None = None, service: str | None = None):
        """DEPRECATED in the doc — kept for compat. Prefer get_offers()."""
        params: dict = {}
        if country:
            params["country"] = country
        if service:
            params["service"] = service
        return await self._get("getPrices", **params)

    async def get_offers(self, verification_type: str = "sms",
                         services: str | None = None,
                         countries: str | None = None):
        """New v1 API: GET /api/v1/activations/offers/{verificationType}"""
        url = f"{V1_BASE}/activations/offers/{verification_type}"
        params: dict = {}
        if services:
            params["services"] = services
        if countries:
            params["countries"] = countries
        try:
            session = await self._session_get()
            async with session.get(
                url, params=params,
                headers={"Authorization": f"ApiKey {self.api_key}"},
            ) as resp:
                if resp.status != 200:
                    self.last_error = f"HTTP_{resp.status}"
                    return None
                return await resp.json(content_type=None)
        except Exception as e:  # noqa: BLE001
            self.last_error = "NETWORK_ERROR"
            logging.error(f"HeroSMS offers error: {e}")
            return None

    async def get_countries(self):
        return await self._get("getCountries")

    async def get_operators(self, country: int):
        return await self._get("getOperators", country=country)

    async def get_services_list(self, country: int | None = None):
        params: dict = {}
        if country:
            params["country"] = country
        return await self._get("getServicesList", **params)

    # ------------------------------------------------------------ status
    @staticmethod
    def _parse_status_text(raw: str) -> dict:
        s = (raw or "").strip()
        if s.startswith("STATUS_OK:"):
            return {"kind": "ok", "code": s.split(":", 1)[1].strip(), "raw": s}
        if s.startswith("STATUS_WAIT_RETRY:"):
            return {"kind": "wait_retry", "code": s.split(":", 1)[1].strip(), "raw": s}
        if s == "STATUS_WAIT_RETRY":
            return {"kind": "wait_retry", "code": None, "raw": s}
        if s == "STATUS_WAIT_RESEND":
            return {"kind": "wait_resend", "code": None, "raw": s}
        if s == "STATUS_WAIT_CODE":
            return {"kind": "wait", "code": None, "raw": s}
        if s == "STATUS_CANCEL":
            return {"kind": "cancel", "code": None, "raw": s}
        if s in FRIENDLY_ERRORS:
            return {"kind": "error", "code": None, "raw": s, "error": s}
        return {"kind": "unknown", "code": None, "raw": s}

    async def get_status(self, activation_id: str) -> dict | None:
        """Normalised: {kind, code, raw} — works for text AND V2 JSON."""
        res = await self._get("getStatus", id=activation_id)
        if res is None:
            return None
        if isinstance(res, str):
            return self._parse_status_text(res)
        if isinstance(res, dict):
            data = res.get("data") or res
            code = data.get("code") or data.get("smsCode")
            if code:
                return {"kind": "ok", "code": str(code), "raw": json.dumps(res)}
            return {"kind": "wait", "code": None, "raw": json.dumps(res)}
        return {"kind": "unknown", "code": None, "raw": str(res)}

    async def get_status_v2(self, activation_id: str):
        return await self._get("getStatusV2", id=activation_id)

    async def set_status(self, activation_id: str, status: int) -> str | None:
        """status: 3=resend, 6=finish, 8=cancel. Returns ACCESS_* text or None."""
        if status not in (3, 6, 8):
            raise ValueError("setStatus only allows 3, 6 or 8 (HeroSMS doc)")
        res = await self._get("setStatus", id=str(activation_id), status=status)
        if isinstance(res, str):
            return res.strip()
        if isinstance(res, dict):
            return str(res.get("title") or res.get("status") or "")
        return None

    async def finish_activation(self, activation_id: str):
        return await self._get("finishActivation", id=activation_id)

    async def cancel_activation(self, activation_id: str):
        return await self._get("cancelActivation", id=activation_id)

    async def get_active_activations(self) -> dict | None:
        res = await self._get("getActiveActivations")
        if isinstance(res, dict):
            return res
        if isinstance(res, str):
            self.last_error = res.strip()
        return None
