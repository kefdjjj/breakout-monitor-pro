
from datetime import date
from dhanhq import DhanContext, dhanhq


def _extract_expiry_dates(response):
    """Handle both documented Dhan response and nested SDK/proxy wrappers."""
    if not isinstance(response, dict):
        raise RuntimeError(f"Unexpected expiry-list response type: {type(response).__name__}")

    if response.get("status") == "failure":
        raise RuntimeError(f"Dhan expiry-list API failure: {response.get('remarks') or response}")

    payload = response.get("data", response)

    # Some wrappers return {"data": {"data": [...]}}. Never sort dict keys:
    # that caused the UI to show the literal option 'data'.
    for _ in range(5):
        if isinstance(payload, list):
            valid = []
            for item in payload:
                try:
                    valid.append(date.fromisoformat(str(item)[:10]).isoformat())
                except (TypeError, ValueError):
                    continue
            if valid:
                return sorted(set(valid))
            raise RuntimeError(f"Expiry response contained no YYYY-MM-DD dates: {payload!r}")

        if isinstance(payload, dict):
            if payload.get("status") == "failure":
                raise RuntimeError(f"Dhan expiry-list API failure: {payload.get('remarks') or payload}")
            if "data" in payload:
                payload = payload["data"]
                continue
            # Support common named list keys without accepting arbitrary dict keys.
            found = None
            for key in ("expiries", "expiry_dates", "expiryDates", "expiry_list"):
                if isinstance(payload.get(key), list):
                    found = payload[key]
                    break
            if found is not None:
                payload = found
                continue
            raise RuntimeError(
                "Could not find expiry date list in Dhan response. "
                f"Returned keys: {list(payload.keys())}"
            )

        raise RuntimeError(f"Unexpected expiry payload: {payload!r}")

    raise RuntimeError("Expiry response was nested too deeply to parse.")


def _unwrap_option_chain(response):
    """Return the object containing last_price and oc, supporting nested data wrappers."""
    if not isinstance(response, dict):
        raise RuntimeError(f"Unexpected option-chain response type: {type(response).__name__}")
    if response.get("status") == "failure":
        raise RuntimeError(f"Dhan option-chain API failure: {response.get('remarks') or response}")

    payload = response
    for _ in range(5):
        if isinstance(payload, dict) and "last_price" in payload and "oc" in payload:
            return payload
        if isinstance(payload, dict) and "data" in payload:
            payload = payload["data"]
            continue
        break
    raise RuntimeError(
        "Dhan option-chain response did not contain last_price and oc. "
        f"Top-level keys: {list(response.keys())}"
    )


class DhanGateway:
    def __init__(self, client_id, access_token):
        self.context = DhanContext(client_id, access_token)
        self.api = dhanhq(self.context)

    def expiry_list(self, security_id, segment):
        result = self.api.expiry_list(
            under_security_id=security_id,
            under_exchange_segment=segment
        )
        return _extract_expiry_dates(result)

    def option_chain(self, security_id, segment, expiry):
        result = self.api.option_chain(
            under_security_id=security_id,
            under_exchange_segment=segment,
            expiry=expiry
        )
        return _unwrap_option_chain(result)
