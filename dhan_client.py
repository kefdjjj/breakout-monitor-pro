from datetime import date, datetime
from dhanhq import DhanContext, dhanhq


def _unwrap_data(response, label):
    if not isinstance(response, dict):
        raise RuntimeError(f"{label}: unexpected response type {type(response).__name__}")
    if response.get("status") == "failure":
        raise RuntimeError(f"{label}: {response.get('remarks') or response}")
    payload = response.get("data", response)
    for _ in range(5):
        if isinstance(payload, dict) and payload.get("status") == "failure":
            raise RuntimeError(f"{label}: {payload.get('remarks') or payload}")
        if isinstance(payload, dict) and "data" in payload and not any(
            k in payload for k in ("open", "oc", "last_price", "timestamp", "start_Time")
        ):
            payload = payload["data"]
            continue
        return payload
    return payload


def _extract_expiry_dates(response):
    payload = _unwrap_data(response, "Dhan expiry-list API")
    if isinstance(payload, dict):
        for key in ("expiries", "expiry_dates", "expiryDates", "expiry_list"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
    if not isinstance(payload, list):
        raise RuntimeError(f"Expiry response did not contain a date list: {type(payload).__name__}")
    valid = []
    for item in payload:
        try:
            value = date.fromisoformat(str(item)[:10])
            if value >= date.today():
                valid.append(value.isoformat())
        except (TypeError, ValueError):
            continue
    if not valid:
        raise RuntimeError(f"Dhan returned no valid future expiry dates: {payload!r}")
    return sorted(set(valid))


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
        payload = _unwrap_data(result, "Dhan option-chain API")
        if not isinstance(payload, dict) or "oc" not in payload:
            raise RuntimeError(
                "Dhan option-chain response is missing 'oc'. "
                f"Top-level keys: {list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__}"
            )
        return payload

    def historical_intraday(self, security_id, segment, instrument_type, from_date, to_date, interval=1):
        """
        Dhan intraday minute API. Dhan documents 1-minute data for the recent
        five trading days; this is sufficient to seed a 200-bar EMA warm-up.
        """
        result = self.api.intraday_minute_data(
            security_id=str(security_id),
            exchange_segment=segment,
            instrument_type=instrument_type,
            from_date=from_date,
            to_date=to_date,
            interval=interval,
            oi=False,
        )
        payload = _unwrap_data(result, "Dhan historical intraday API")
        if not isinstance(payload, dict):
            raise RuntimeError(f"Historical response data is not an object: {type(payload).__name__}")
        return payload
