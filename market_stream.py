import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

class IndexFeed:
    """DhanHQ v2 index ticker WebSocket worker. REST option-chain remains a separate data source."""
    def __init__(self, client_id, access_token, instruments):
        self.client_id = client_id
        self.access_token = access_token
        self.instruments = instruments
        self.latest_ticks = {}
        self.tick_buffers = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.error = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="dhan-index-feed")
        self._thread.start()

    def _run(self):
        try:
            from dhanhq import DhanContext, MarketFeed
            context = DhanContext(self.client_id, self.access_token)
            feed = MarketFeed(context, self.instruments, "v2")
            feed.run_forever()
            while not self._stop.is_set():
                try:
                    packet = feed.get_data()
                    if not packet:
                        continue
                    # SDK packet schemas can differ by feed packet type/version; accept known ticker/index LTP keys.
                    sid = str(packet.get("security_id") or packet.get("securityId") or "")
                    ltp = packet.get("LTP", packet.get("ltp", packet.get("last_price")))
                    if sid and ltp is not None:
                        tick = {"ltp": float(ltp), "time": datetime.now(IST)}
                        with self._lock:
                            self.latest_ticks[sid] = tick
                            self.tick_buffers.setdefault(sid, []).append(tick)
                            # Bound memory if the UI is paused for a long time.
                            self.tick_buffers[sid] = self.tick_buffers[sid][-5000:]
                except Exception as exc:
                    self.error = str(exc)
                    time.sleep(1)
        except Exception as exc:
            self.error = str(exc)

    def latest(self, security_id):
        with self._lock:
            return self.latest_ticks.get(str(security_id))

    def drain(self, security_id):
        with self._lock:
            ticks = self.tick_buffers.pop(str(security_id), [])
        return ticks

    def stop(self):
        self._stop.set()
