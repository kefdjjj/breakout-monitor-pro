from datetime import date, datetime, timedelta
import json
import threading
import time

import requests


class DhanAPIError(RuntimeError):
    """Sanitized Dhan API error with HTTP status and response details."""


class DhanGateway:
    BASE_URL = "https://api.dhan.co/v2"
    _option_lock = threading.Lock()
    _last_option_request = 0.0
    _option_gap_seconds = 3.2  # Dhan option-chain endpoint: one unique request / 3 seconds.

    def __init__(self, client_id, access_token, timeout=20):
        self.client_id = str(client_id).strip()
        self.access_token = str(access_token).strip()
        self.timeout = timeout
        try:
            from dhanhq import DhanContext, dhanhq
        except ImportError as exc:
            raise DhanAPIError("The dhanhq package is not installed. Run: pip install -r requirements.txt") from exc
        self.context = DhanContext(self.client_id, self.access_token)
        self.api = dhanhq(self.context)
        self.http = requests.Session()
        self.http.headers.update({
            "access-token": self.access_token,
            "client-id": self.client_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self._expiry_cache = {}

    @staticmethod
    def _safe_body(response):
        try:
            body = response.json()
        except ValueError:
            body = response.text
        if isinstance(body, (dict, list)):
            rendered = json.dumps(body, ensure_ascii=False, default=str)
        else:
            rendered = str(body)
        return rendered[:1800]

    def _post_json(self, path, payload, label):
        url = f"{self.BASE_URL}{path}"
        try:
            response = self.http.post(url, json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise DhanAPIError(
                f"{label}: network error ({type(exc).__name__}): {exc}. "
                "Check Streamlit server internet access and Dhan API availability."
            ) from exc

        body_text = self._safe_body(response)
        if not response.ok:
            hint = ""
            if response.status_code in (401, 403):
                hint = " Check that the access token is current, the Client ID matches it, and Data API access is enabled."
            elif response.status_code == 429:
                hint = " Dhan rate limit reached; wait before the next option-chain request."
            raise DhanAPIError(
                f"{label}: HTTP {response.status_code}. Response: {body_text}.{hint}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise DhanAPIError(
                f"{label}: HTTP {response.status_code} returned non-JSON content: {body_text}"
            ) from exc
        if not isinstance(data, dict):
            raise DhanAPIError(f"{label}: expected JSON object, received {type(data).__name__}: {body_text}")
        if str(data.get("status", "")).lower() == "failure":
            code = data.get("errorCode") or data.get("error_code") or data.get("errorType") or "not supplied"
            message = data.get("remarks") or data.get("errorMessage") or data.get("error_message") or body_text
            raise DhanAPIError(f"{label}: Dhan status=failure; code={code}; message={message}")
        return data

    def _rate_limited_option_post(self, path, payload, label):
        # Shared class lock spaces requests across both NIFTY and SENSEX gateways.
        with self._option_lock:
            elapsed = time.monotonic() - DhanGateway._last_option_request
            wait_for = DhanGateway._option_gap_seconds - elapsed
            if wait_for > 0:
                time.sleep(wait_for)
            DhanGateway._last_option_request = time.monotonic()
            return self._post_json(path, payload, label)

    def expiry_list(self, security_id, segment):
        cache_key = (int(security_id), str(segment))
        cached = self._expiry_cache.get(cache_key)
        if cached and (datetime.now() - cached[0]).total_seconds() < 900:
            return list(cached[1])
        # Keep the official SDK method for expiry list; its successful response
        # was already observed in the user's dashboard. Cache avoids rerun spam.
        try:
            result = self.api.expiry_list(
                under_security_id=int(security_id),
                under_exchange_segment=str(segment),
            )
        except Exception as exc:
            raise DhanAPIError(f"Dhan expiry-list API: {type(exc).__name__}: {exc}") from exc
        if not isinstance(result, dict):
            raise DhanAPIError(f"Dhan expiry-list API: unexpected response type {type(result).__name__}")
        if str(result.get("status", "")).lower() == "failure":
            raise DhanAPIError(
                "Dhan expiry-list API failure: "
                f"code={result.get('errorCode') or result.get('error_code')}; "
                f"message={result.get('remarks') or result.get('errorMessage') or result}"
            )
        # Dhan/SDK responses may be wrapped more than once, e.g.
        # {"status":"success","data":{"data":[...],"status":"success"}}.
        # Walk only documented wrapper keys; never treat dict keys as expiry values.
        payload = result
        for _ in range(6):
            if isinstance(payload, list):
                break
            if not isinstance(payload, dict):
                break
            if str(payload.get("status", "")).lower() == "failure":
                raise DhanAPIError(
                    "Dhan expiry-list API failure: "
                    f"code={payload.get('errorCode') or payload.get('error_code') or payload.get('errorType')}; "
                    f"message={payload.get('remarks') or payload.get('errorMessage') or payload.get('error_message') or payload}"
                )
            found = None
            for key in ("expiries", "expiry_dates", "expiryDates", "expiry_list"):
                if isinstance(payload.get(key), list):
                    found = payload[key]
                    break
            if found is not None:
                payload = found
                continue
            nested = payload.get("data")
            if isinstance(nested, (dict, list)):
                payload = nested
                continue
            break
        if not isinstance(payload, list):
            raise DhanAPIError(
                "Dhan expiry-list API returned no date list after unwrapping response. "
                f"Response: {str(result)[:1400]}"
            )
        valid = []
        for item in payload:
            try:
                d = date.fromisoformat(str(item)[:10])
                if d >= date.today():
                    valid.append(d.isoformat())
            except (TypeError, ValueError):
                continue
        valid = sorted(set(valid))
        if not valid:
            raise DhanAPIError(f"Dhan expiry-list API returned no valid future dates: {str(result)[:1000]}")
        self._expiry_cache[cache_key] = (datetime.now(), valid)
        return list(valid)

    def option_chain(self, security_id, segment, expiry):
        try:
            expiry_value = date.fromisoformat(str(expiry)[:10]).isoformat()
        except ValueError as exc:
            raise DhanAPIError(f"Invalid expiry '{expiry}'. Expected YYYY-MM-DD.") from exc
        payload = {
            "UnderlyingScrip": int(security_id),
            "UnderlyingSeg": str(segment),
            "Expiry": expiry_value,
        }
        result = self._rate_limited_option_post("/optionchain", payload, "Dhan option-chain API")
        # Accept the normal response and SDK/proxy nested data wrappers.
        data = result
        for _ in range(6):
            if isinstance(data, dict) and "last_price" in data and "oc" in data:
                break
            if isinstance(data, dict) and str(data.get("status", "")).lower() == "failure":
                raise DhanAPIError(
                    "Dhan option-chain API nested failure: "
                    f"code={data.get('errorCode') or data.get('error_code')}; "
                    f"message={data.get('remarks') or data.get('errorMessage') or data}"
                )
            if isinstance(data, dict) and isinstance(data.get("data"), (dict, list)):
                data = data["data"]
                continue
            break
        if not isinstance(data, dict):
            raise DhanAPIError(
                f"Dhan option-chain API: response 'data' is {type(data).__name__}, not an object. "
                f"Response: {self._safe_dict(result)}"
            )
        if not isinstance(data.get("oc"), dict) or not data.get("oc"):
            raise DhanAPIError(
                "Dhan option-chain API returned no strike map ('oc'). "
                f"Returned data keys: {list(data.keys())}; response: {self._safe_dict(result)}"
            )
        try:
            last_price = float(data.get("last_price") or 0)
        except (TypeError, ValueError):
            last_price = 0
        if last_price <= 0:
            raise DhanAPIError(
                "Dhan option-chain API returned a strike map but invalid last_price. "
                f"Returned data keys: {list(data.keys())}"
            )
        return data

    @staticmethod
    def _safe_dict(value):
        return json.dumps(value, ensure_ascii=False, default=str)[:1800]

    def historical_intraday(self, security_id, segment, instrument_type, from_date, to_date, interval=1):
        try:
            result = self.api.intraday_minute_data(
                security_id=str(security_id),
                exchange_segment=segment,
                instrument_type=instrument_type,
                from_date=from_date,
                to_date=to_date,
                interval=interval,
                oi=False,
            )
        except Exception as exc:
            raise DhanAPIError(f"Dhan historical intraday API: {type(exc).__name__}: {exc}") from exc
        if not isinstance(result, dict):
            raise DhanAPIError(f"Historical response is {type(result).__name__}, not an object")
        if str(result.get("status", "")).lower() == "failure":
            raise DhanAPIError(f"Dhan historical intraday API failure: {result.get('remarks') or result}")
        payload = result.get("data", result)
        if not isinstance(payload, dict):
            raise DhanAPIError(f"Historical response data is {type(payload).__name__}, not an object")
        return payload
