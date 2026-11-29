"""Tests for the OpenFIGI adapter with mocked HTTP. Nothing here touches the network."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from lythonic.compose import Method
from lythonic.universe import Universe
from tornado.httpclient import HTTPClientError

from cointoss.instrument import FigiResolution, ReferenceKind
from cointoss.sources.openfigi import (
    ANONYMOUS_BATCH,
    API_KEY_ENV,
    RATE_LIMIT_RETRIES,
    RATE_LIMIT_WINDOW,
    MappingJob,
    OpenFigiClient,
)

GOOG_RECORD = {
    "figi": "BBG009S3NB21",
    "name": "ALPHABET INC-CL C",
    "ticker": "GOOG",
    "exchCode": "US",
    "compositeFIGI": "BBG009S3NB30",
    "shareClassFIGI": "BBG009S3NB21",
    "securityType": "Common Stock",
    "marketSector": "Equity",
}


@pytest.fixture(autouse=True)
def waits() -> Iterator[list[float]]:
    """The client's pauses, recorded rather than slept."""
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    with patch("cointoss.sources.openfigi.asyncio.sleep", side_effect=sleep):
        yield slept


def _mock_client(bodies: list[Any]) -> MagicMock:
    """Mock AsyncHTTPClient returning each body in turn, recording the requests made."""
    responses = []
    for body in bodies:
        response = MagicMock()
        response.body = json.dumps(body).encode()
        responses.append(response)
    client = MagicMock()
    client.fetch = AsyncMock(side_effect=responses)
    return client


async def test_batches_requests_and_sends_the_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Jobs are chunked to the anonymous limit; a key raises the limit and rides in a header."""
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    jobs = [MappingJob(idType="TICKER", idValue=f"T{i}", exchCode="US") for i in range(12)]
    client = _mock_client(
        [[{"warning": "No identifier found."}] * 10, [{"data": [GOOG_RECORD]}] * 2]
    )
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        results = await OpenFigiClient().map_identifiers(jobs)
    assert len(results) == len(jobs)
    sent = [json.loads(call.kwargs["body"]) for call in client.fetch.call_args_list]
    assert [len(batch) for batch in sent] == [ANONYMOUS_BATCH, 2]
    assert sent[0][0] == {"idType": "TICKER", "idValue": "T0", "exchCode": "US"}
    assert "X-OPENFIGI-APIKEY" not in client.fetch.call_args_list[0].kwargs["headers"]

    keyed = _mock_client([[{"data": [GOOG_RECORD]}] * 12])
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=keyed):
        await OpenFigiClient(api_key="secret").map_identifiers(jobs)
    assert keyed.fetch.call_count == 1
    assert keyed.fetch.call_args.kwargs["headers"]["X-OPENFIGI-APIKEY"] == "secret"


async def test_parses_records_into_identity_references(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hit yields the composite FIGI as anchor and the share class FIGI as a secondary."""
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    client = _mock_client([[{"data": [GOOG_RECORD]}, {"warning": "No identifier found."}]])
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        results = await OpenFigiClient().map_tickers(["GOOG", "NOSUCH"])
    hit, miss = results
    assert hit.resolution is FigiResolution.RESOLVED
    refs = hit.data[0].equity_references()
    assert [(r.kind, r.value) for r in refs] == [
        (ReferenceKind.COMPOSITE_FIGI, "BBG009S3NB30"),
        (ReferenceKind.SHARE_CLASS_FIGI, "BBG009S3NB21"),
    ]
    assert hit.data[0].crypto_references()[0].kind is ReferenceKind.ASSET_FIGI
    assert miss.resolution is FigiResolution.NOT_FOUND
    assert miss.data == []


async def test_failures_degrade_to_not_attempted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rate limits and transport errors must not raise; ingestion continues unresolved.

    By default a rate-limited request is not sent again, so nobody waits on it.
    """
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    jobs = [MappingJob(idType="TICKER", idValue=f"T{i}") for i in range(3)]
    failing = MagicMock()
    failing.fetch = AsyncMock(side_effect=HTTPClientError(429, "Too Many Requests"))
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=failing):
        results = await OpenFigiClient().map_identifiers(jobs)
    assert [r.resolution for r in results] == [FigiResolution.NOT_ATTEMPTED] * 3
    assert all(r.error for r in results)


async def test_short_response_still_lines_up_with_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A truncated response must not silently shift results onto the wrong jobs."""
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    jobs = [MappingJob(idType="TICKER", idValue=t) for t in ("A", "B", "C")]
    client = _mock_client([[{"data": [GOOG_RECORD]}]])
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        results = await OpenFigiClient().map_identifiers(jobs)
    assert [r.resolution for r in results] == [
        FigiResolution.RESOLVED,
        FigiResolution.NOT_ATTEMPTED,
        FigiResolution.NOT_ATTEMPTED,
    ]


def test_no_method_claims_a_cache_it_cannot_have() -> None:
    """A cached callable's parameters become its cache primary key, so each must be a
    `simple_type` KnownType. Both entry points take a collection, and no collection type
    qualifies. This would otherwise fail at namespace mount, which no other test reaches."""
    client = OpenFigiClient(api_key="k")
    for name in ("map_identifiers", "map_tickers"):
        method = getattr(client, name)
        assert not getattr(method, "_require_cache", False), (
            f"{name} claims @require_cache but its parameters cannot form a cache key"
        )
        with pytest.raises(ValueError, match="not a registered KnownType"):
            Method(method).validate_simple_type_args()


async def test_map_tickers_rejects_duplicates_and_keeps_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Universe axis is ordered and duplicate-free; a repeated ticker is a caller mistake."""
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    client = _mock_client([[{"data": [GOOG_RECORD]}, {"data": [GOOG_RECORD]}]])
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        await OpenFigiClient().map_tickers(Universe(["GOOG", "GOOGL"]))
    sent = json.loads(client.fetch.await_args.kwargs["body"])
    assert [job["idValue"] for job in sent] == ["GOOG", "GOOGL"]

    with pytest.raises(ValueError, match="duplicate keys in universe"):
        await OpenFigiClient().map_tickers(["GOOG", "GOOG"])


def _rate_limited(retry_after: str | None) -> HTTPClientError:
    response = MagicMock()
    response.headers = {} if retry_after is None else {"retry-after": retry_after}
    return HTTPClientError(429, "Too Many Requests", response)


async def test_requests_are_paced_to_the_rate_limit(
    monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    """25 requests a minute anonymously: a second batch waits out the rest of 2.4 seconds."""
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    jobs = [MappingJob(idType="TICKER", idValue=f"T{i}") for i in range(25)]
    client = _mock_client([[{"data": [GOOG_RECORD]}] * 10] * 2 + [[{"data": [GOOG_RECORD]}] * 5])
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        figi = OpenFigiClient()
        await figi.map_identifiers(jobs)
    assert figi.interval == pytest.approx(2.4)
    assert len(waits) == 2
    assert all(0 < w <= 2.4 for w in waits)
    assert OpenFigiClient(api_key="k").interval == pytest.approx(0.24)


async def test_a_rate_limited_request_is_sent_again_after_the_wait_it_names(
    monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    answer = MagicMock()
    answer.body = json.dumps([{"data": [GOOG_RECORD]}]).encode()
    client = MagicMock()
    client.fetch = AsyncMock(side_effect=[_rate_limited("7"), _rate_limited(None), answer])
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        figi = OpenFigiClient(interval=0, rate_limit_retries=RATE_LIMIT_RETRIES)
        (result,) = await figi.map_identifiers([MappingJob(idType="TICKER", idValue="GOOG")])
    assert result.resolution is FigiResolution.RESOLVED
    assert waits == [7.0, RATE_LIMIT_WINDOW]


async def test_a_request_still_rate_limited_after_its_retries_degrades(
    monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    client = MagicMock()
    client.fetch = AsyncMock(side_effect=_rate_limited("1"))
    with patch("cointoss.sources.openfigi.AsyncHTTPClient", return_value=client):
        figi = OpenFigiClient(interval=0, rate_limit_retries=RATE_LIMIT_RETRIES)
        (result,) = await figi.map_identifiers([MappingJob(idType="TICKER", idValue="GOOG")])
    assert result.resolution is FigiResolution.NOT_ATTEMPTED
    assert client.fetch.call_count == RATE_LIMIT_RETRIES + 1
    assert waits == [1.0] * RATE_LIMIT_RETRIES
