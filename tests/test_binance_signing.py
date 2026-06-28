"""Binance USD-M adapter: signing, filter parsing, order params, error mapping.

All mocked — no network is touched (mirrors tests/test_binance_parse.py).
"""
import hashlib
import hmac
import json
import urllib.parse

import pytest

from breakq.domain.execution.orders import (
    AuthError, OrderRejected, OrderRequest, OrderRole, OrderSide, OrderType,
    TransientBrokerError,
)
from breakq.infrastructure.broker.binance_futures import (
    BinanceFuturesBroker, LIVE_BASE, TESTNET_BASE,
)


class _Resp:
    def __init__(self, status, payload, headers=None):
        self.status_code = status
        self._p = payload
        self.headers = headers or {}
        self.text = json.dumps(payload)

    def json(self):
        return self._p


class _Session:
    def __init__(self):
        self.headers = {}
        self.calls = []
        self.queue = []

    def request(self, method, url, params=None, timeout=None):
        self.calls.append((method, url, params))
        return self.queue.pop(0)


def _broker():
    s = _Session()
    s.queue.append(_Resp(200, {"serverTime": 1_700_000_000_000}))  # sync_time()
    b = BinanceFuturesBroker("KEY", "SECRET", testnet=True, session=s,
                             backoff_base=0.0)
    return b, s


def test_requires_credentials():
    with pytest.raises(AuthError):
        BinanceFuturesBroker("", "", testnet=True)


def test_testnet_vs_mainnet_base_and_is_live():
    b, _ = _broker()
    assert b.base == TESTNET_BASE and b.is_live is False


def test_signature_is_hmac_sha256_of_query():
    b, _ = _broker()
    signed = b._sign({"symbol": "BTCUSDT", "a": "1"})
    query = urllib.parse.urlencode({"symbol": "BTCUSDT", "a": "1"})
    expect = hmac.new(b"SECRET", query.encode(), hashlib.sha256).hexdigest()
    assert signed == f"{query}&signature={expect}"


def test_api_key_header_set():
    b, s = _broker()
    assert s.headers["X-MBX-APIKEY"] == "KEY"


def test_exchange_info_filter_parsing():
    b, s = _broker()
    s.queue.append(_Resp(200, {"symbols": [{
        "symbol": "BTCUSDT",
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001",
             "maxQty": "1000"},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
        ],
    }]}))
    f = b.exchange_filters("BTCUSDT")
    assert float(f.tick_size) == 0.10
    assert float(f.step_size) == 0.001
    assert float(f.min_notional) == 5.0
    # cached: second call makes no new HTTP request
    n = len(s.calls)
    b.exchange_filters("BTCUSDT")
    assert len(s.calls) == n


def test_place_order_builds_correct_params():
    b, s = _broker()
    # exchangeInfo (place_order fetches filters) then the order response
    s.queue.append(_Resp(200, {"symbols": [{"symbol": "BTCUSDT", "filters": [
        {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
        {"filterType": "MIN_NOTIONAL", "notional": "5"}]}]}))
    s.queue.append(_Resp(200, {"symbol": "BTCUSDT", "orderId": 7,
                               "clientOrderId": "bq-x-S", "side": "SELL",
                               "type": "STOP_MARKET", "status": "NEW",
                               "origQty": "0", "executedQty": "0", "avgPrice": "0",
                               "stopPrice": "26460.0", "closePosition": True}))
    req = OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.STOP_MARKET,
                       stop_price=26_460.04, close_position=True,
                       client_order_id="bq-x-S", role=OrderRole.STOP)
    rep = b.place_order(req)
    _, url, _ = s.calls[-1]
    assert "closePosition=true" in url
    assert "reduceOnly" not in url            # mutually exclusive with closePosition
    assert "stopPrice=26460" in url            # quantized to tick, no float noise
    assert "workingType=MARK_PRICE" in url
    assert "newClientOrderId=bq-x-S" in url
    assert rep.status.value == "NEW" and rep.close_position is True


@pytest.mark.parametrize("code,klass", [
    (-2019, OrderRejected),   # insufficient margin
    (-1111, OrderRejected),   # precision
    (-2021, OrderRejected),   # would immediately trigger
    (-1022, AuthError),       # bad signature
    (-2015, AuthError),       # invalid api key / permissions
    (-1021, TransientBrokerError),  # timestamp -> retry
])
def test_error_code_classification(code, klass):
    b, s = _broker()
    # enough responses to exhaust retries for the transient case
    for _ in range(6):
        s.queue.append(_Resp(400, {"code": code, "msg": "x"}))
    with pytest.raises(klass):
        b._request("GET", "/fapi/v1/x", signed=False)


def test_http_500_is_transient_and_retried():
    b, s = _broker()
    for _ in range(6):
        s.queue.append(_Resp(500, {}))
    with pytest.raises(TransientBrokerError):
        b._request("GET", "/fapi/v1/x", signed=False)
    # it retried max_retries (3) + 1 initial = 4 attempts
    assert len([c for c in s.calls if c[1].endswith("/fapi/v1/x")]) == 4


def test_cancel_unknown_order_is_not_fatal():
    b, s = _broker()
    s.queue.append(_Resp(400, {"code": -2011, "msg": "Unknown order sent."}))
    rep = b.cancel_order("BTCUSDT", "gone")
    assert rep.status.value == "CANCELED"


def test_account_snapshot_parsing():
    b, s = _broker()
    s.queue.append(_Resp(200, {"totalWalletBalance": "10000",
                               "totalUnrealizedProfit": "150",
                               "availableBalance": "8000"}))
    s.queue.append(_Resp(200, [{"symbol": "BTCUSDT", "positionAmt": "0.5",
                                "entryPrice": "27000", "markPrice": "27300",
                                "leverage": "5", "unRealizedProfit": "150",
                                "liquidationPrice": "22000"},
                               {"symbol": "ETHUSDT", "positionAmt": "0"}]))
    s.queue.append(_Resp(200, []))
    snap = b.account_snapshot()
    assert snap.equity == pytest.approx(10_150)
    assert snap.available_balance == pytest.approx(8_000)
    assert set(snap.live_positions()) == {"BTCUSDT"}
    assert snap.position("BTCUSDT").qty == pytest.approx(0.5)


def test_stale_timestamp_resyncs_and_retries():
    b, s = _broker()
    s.queue.append(_Resp(400, {"code": -1021, "msg": "timestamp"}))  # signed attempt 1
    s.queue.append(_Resp(200, {"serverTime": 1_700_000_100_000}))    # sync_time on retry
    s.queue.append(_Resp(200, {"ok": True}))                          # retry succeeds
    out = b._request("GET", "/fapi/v1/account", {"x": 1}, signed=True)
    assert out == {"ok": True}
