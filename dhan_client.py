from dhanhq import DhanContext, dhanhq

class DhanGateway:
    def __init__(self, client_id, access_token):
        self.context = DhanContext(client_id, access_token)
        self.api = dhanhq(self.context)
        self._expiry = {}

    def expiry_list(self, security_id, segment):
        key = (security_id, segment)
        result = self.api.expiry_list(
            under_security_id=security_id,
            under_exchange_segment=segment
        )
        if not isinstance(result, dict) or result.get("status") != "success":
            raise RuntimeError(f"Expiry list failed: {result}")
        dates = result.get("data") or []
        if not dates:
            return []
        self._expiry[key] = sorted(dates)
        return self._expiry[key]

    def option_chain(self, security_id, segment, expiry):
        result = self.api.option_chain(
            under_security_id=security_id,
            under_exchange_segment=segment,
            expiry=expiry
        )
        if not isinstance(result, dict) or result.get("status") != "success":
            raise RuntimeError(f"Option chain failed: {result}")
        return result
