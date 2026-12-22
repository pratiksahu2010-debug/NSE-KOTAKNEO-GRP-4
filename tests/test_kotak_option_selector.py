from datetime import date, timedelta

import pytest

from bot.kotak_option_selector import KotakOptionSelector, OptionChainResponseError


class FakeClient:
    def __init__(self, chain):
        self.chain = chain
        self.calls = 0

    def option_chain(self, **kwargs):
        self.calls += 1
        return self.chain


def make_selector(chain):
    expiry = (date.today() + timedelta(days=7)).isoformat()
    client = FakeClient(chain)
    selector = KotakOptionSelector(
        "consumer-key",
        "token",
        {"NSE:TEST-EQ": {"underlying": "TEST"}},
        {},
        expiry_by_underlying={"NSE:TEST-EQ": [expiry]},
        client=client,
        min_api_interval=0,
    )
    return selector, client, expiry


def test_option_chain_accepts_documented_kotak_response():
    payload = {
        "stat": "Ok",
        "stCode": 200,
        "data": {
            "common_data": {"mktLot": "25", "unlSymbol": "TEST"},
            "call": [{"instrument": {"symbol": "TESTCE"}}],
            "put": [],
        },
    }
    selector, client, expiry = make_selector(payload)

    result = selector._chain("NSE:TEST-EQ", expiry)

    assert result["common_data"]["mktLot"] == "25"
    assert len(result["call"]) == 1
    assert result["put"] == []
    assert client.calls == 1


def test_option_chain_accepts_direct_documented_data_object():
    payload = {
        "common_data": {"mktLot": "25"},
        "call": [],
        "put": [],
    }
    selector, _client, expiry = make_selector(payload)

    assert selector._chain("NSE:TEST-EQ", expiry) == payload


def test_option_chain_classifies_broker_no_data_response():
    payload = {
        "stat": "Not_Ok",
        "stCode": 5203,
        "errMsg": "No Data",
        "desc": "data not found",
    }
    selector, _client, expiry = make_selector(payload)

    with pytest.raises(OptionChainResponseError, match="No Data") as error:
        selector._chain("NSE:TEST-EQ", expiry)

    assert error.value.category == "empty_chain_response"
    assert error.value.code == 5203


def test_option_chain_rejects_unknown_shape_with_response_keys():
    payload = {"stat": "Ok", "stCode": 200, "payload": []}
    selector, _client, expiry = make_selector(payload)

    with pytest.raises(OptionChainResponseError) as error:
        selector._chain("NSE:TEST-EQ", expiry)

    assert error.value.category == "invalid_chain_response"
    assert "payload" in error.value.response_keys


def test_option_chain_rejects_malformed_side_instead_of_treating_as_empty():
    payload = {
        "data": {
            "common_data": {"mktLot": "25"},
            "call": {},
            "put": [],
        }
    }
    selector, _client, expiry = make_selector(payload)

    with pytest.raises(OptionChainResponseError) as error:
        selector._chain("NSE:TEST-EQ", expiry)

    assert error.value.category == "invalid_chain_side"


def test_option_chain_retries_one_transient_server_error(monkeypatch):
    payload = {
        "data": {"common_data": {"mktLot": "25"}, "call": [], "put": []}
    }

    class RetryClient:
        def __init__(self):
            self.calls = 0

        def option_chain(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {"stat": "Not_Ok", "stCode": 503, "emsg": "temporary outage"}
            return payload

    client = RetryClient()
    selector = KotakOptionSelector(
        "consumer-key", "token", {"NSE:TEST-EQ": {"underlying": "TEST"}}, {},
        expiry_by_underlying={"NSE:TEST-EQ": ["2026-12-31"]},
        client=client, min_api_interval=0,
    )
    monkeypatch.setattr("bot.kotak_option_selector.time.sleep", lambda _seconds: None)

    result = selector._chain("NSE:TEST-EQ", "2026-12-31")

    assert result["common_data"]["mktLot"] == "25"
    assert client.calls == 2


def test_option_chain_does_not_retry_broker_no_data():
    payload = {"stat": "Not_Ok", "stCode": 5203, "errMsg": "No Data"}

    class NoDataClient:
        def __init__(self):
            self.calls = 0

        def option_chain(self, **kwargs):
            self.calls += 1
            return payload

    client = NoDataClient()
    selector = KotakOptionSelector(
        "consumer-key", "token", {"NSE:TEST-EQ": {"underlying": "TEST"}}, {},
        expiry_by_underlying={"NSE:TEST-EQ": ["2026-12-31"]},
        client=client, min_api_interval=0,
    )

    with pytest.raises(OptionChainResponseError) as error:
        selector._chain("NSE:TEST-EQ", "2026-12-31")

    assert error.value.category == "empty_chain_response"
    assert client.calls == 1


def test_option_chain_retries_one_transport_timeout(monkeypatch):
    payload = {
        "data": {"common_data": {"mktLot": "25"}, "call": [], "put": []}
    }

    class TimeoutClient:
        def __init__(self):
            self.calls = 0

        def option_chain(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("temporary timeout")
            return payload

    client = TimeoutClient()
    selector = KotakOptionSelector(
        "consumer-key", "token", {"NSE:TEST-EQ": {"underlying": "TEST"}}, {},
        expiry_by_underlying={"NSE:TEST-EQ": ["2026-12-31"]},
        client=client, min_api_interval=0,
    )
    monkeypatch.setattr("bot.kotak_option_selector.time.sleep", lambda _seconds: None)

    result = selector._chain("NSE:TEST-EQ", "2026-12-31")

    assert result["common_data"]["mktLot"] == "25"
    assert client.calls == 2


def test_select_classifies_missing_instrument_without_generic_contract_guessing():
    expiry = (date.today() + timedelta(days=7)).isoformat()

    class MalformedClient:
        def option_chain(self, **kwargs):
            return {"data": {"common_data": {"mktLot": "25"},
                             "call": [{"quote": {}, "openInterest": {}}], "put": []}}

    selector = KotakOptionSelector(
        "consumer-key", "token", {"NSE:TEST-EQ": {"underlying": "TEST"}}, {},
        expiry_by_underlying={"NSE:TEST-EQ": [expiry]}, client=MalformedClient(), min_api_interval=0,
    )
    assert selector.select("NSE:TEST-EQ", "LONG", 100.0) is None
    assert selector.last_rejections["malformed_contract"] == 1
    assert selector.last_rejections["malformed_instrument_missing_or_invalid"] == 1


def test_select_classifies_missing_neo_symbol():
    expiry = (date.today() + timedelta(days=7)).isoformat()

    class MalformedClient:
        def option_chain(self, **kwargs):
            return {"data": {"common_data": {"mktLot": "25"},
                             "call": [{"instrument": {"strikePrice": "100"},
                                       "quote": {}, "openInterest": {}}], "put": []}}

    selector = KotakOptionSelector(
        "consumer-key", "token", {"NSE:TEST-EQ": {"underlying": "TEST"}}, {},
        expiry_by_underlying={"NSE:TEST-EQ": [expiry]}, client=MalformedClient(), min_api_interval=0,
    )
    assert selector.select("NSE:TEST-EQ", "LONG", 100.0) is None
    assert selector.last_rejections["malformed_neo_symbol_missing"] == 1


def test_select_accepts_compact_inst_and_oi_option_chain_aliases():
    expiry = (date.today() + timedelta(days=7)).isoformat()

    class CompactSchemaClient:
        def option_chain(self, **kwargs):
            return {
                "data": {
                    "common_data": {"mktLot": "25"},
                    "call": [{
                        "inst": {
                            "neoSymbol": "nse_fo|123",
                            "symbol": "TEST26JAN100CE",
                            "strikePrice": "100",
                        },
                        "quote": {"ltp": "10.00", "volume": 5000},
                        "oi": {"cur": 12000},
                    }],
                    "put": [],
                },
            }

        def quotes(self, **kwargs):
            return [{
                "exchange_token": "123",
                "ltp": "10.00",
                "depth": {
                    "buy": [{"price": "9.95"}],
                    "sell": [{"price": "10.05"}],
                },
            }]

    selector = KotakOptionSelector(
        "consumer-key",
        "token",
        {"NSE:TEST-EQ": {"underlying": "TEST"}},
        {},
        expiry_by_underlying={"NSE:TEST-EQ": [expiry]},
        client=CompactSchemaClient(),
        min_api_interval=0,
    )

    selected = selector.select("NSE:TEST-EQ", "LONG", 100.0)

    assert selected is not None
    assert selected.security_id == "123"
    assert selected.symbol == "TEST26JAN100CE"
    assert selected.volume == 5000
    assert selected.oi == 12000
    assert selected.lot_size == 25
