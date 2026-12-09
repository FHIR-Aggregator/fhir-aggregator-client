"""A query that cannot be retrieved completely must fail, never return partial results as complete."""

import asyncio
import json
import pathlib

import httpx
import pytest
from click.testing import CliRunner
from pytest_httpx import HTTPXMock

from fhir_aggregator_client import GraphDefinitionRunner, IncompleteResultsError
from fhir_aggregator_client.cli import cli

BASE = "http://testserver"
PAGE1 = f"{BASE}/Specimen?subject=Patient/1&_count=2"
PAGE2 = f"{BASE}/Specimen?subject=Patient/1&_count=2&page=2"
PAGE3 = f"{BASE}/Specimen?subject=Patient/1&_count=2&page=3"


def bundle(ids, next_url=None):
    b = {"resourceType": "Bundle", "type": "searchset", "entry": [{"resource": {"resourceType": "Specimen", "id": i}} for i in ids]}
    if next_url:
        b["link"] = [{"relation": "next", "url": next_url}]
    return b


def runner(tmp_path, max_retry=3):
    r = GraphDefinitionRunner(fhir_base_url=BASE, db_path=str(tmp_path / "db.sqlite"))
    r.max_retry, r.retry_wait = max_retry, 0
    return r


def test_all_pages_followed(httpx_mock: HTTPXMock, tmp_path) -> None:
    httpx_mock.add_response(url=PAGE1, json=bundle(["S1", "S2"], PAGE2))
    httpx_mock.add_response(url=PAGE2, json=bundle(["S3", "S4"], PAGE3))
    httpx_mock.add_response(url=PAGE3, json=bundle(["S5"]))
    out = asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert [r["id"] for r in out] == ["S1", "S2", "S3", "S4", "S5"]


def test_total_is_not_used_to_stop(httpx_mock: HTTPXMock, tmp_path) -> None:
    """An underestimated Bundle.total must not end paging early."""
    first = bundle(["S1", "S2"], PAGE2)
    first["total"] = 2
    httpx_mock.add_response(url=PAGE1, json=first)
    httpx_mock.add_response(url=PAGE2, json=bundle(["S3"]))
    out = asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert len(out) == 3


@pytest.mark.parametrize("status", [500, 502, 503, 504, 429])
def test_transient_status_retried_then_succeeds(httpx_mock: HTTPXMock, tmp_path, status) -> None:
    httpx_mock.add_response(url=PAGE1, status_code=status)
    httpx_mock.add_response(url=PAGE1, json=bundle(["S1"]))
    out = asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert [r["id"] for r in out] == ["S1"]


@pytest.mark.parametrize("status", [500, 504])
def test_http_5xx_exhausted_raises(httpx_mock: HTTPXMock, tmp_path, status) -> None:
    for _ in range(3):
        httpx_mock.add_response(url=PAGE1, status_code=status)
    with pytest.raises(IncompleteResultsError) as e:
        asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert f"HTTP {status}" in str(e.value)
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.parametrize("status", [500, 503])
def test_5xx_with_bundle_body_is_not_returned(httpx_mock: HTTPXMock, tmp_path, status) -> None:
    """A 5xx response is retried even when its body parses as a Bundle."""
    httpx_mock.add_response(url=PAGE1, status_code=status, json=bundle(["BAD"]))
    httpx_mock.add_response(url=PAGE1, json=bundle(["S1"]))
    out = asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert [r["id"] for r in out] == ["S1"]
    assert len(httpx_mock.get_requests()) == 2


def test_5xx_with_bundle_body_exhausted_raises(httpx_mock: HTTPXMock, tmp_path) -> None:
    for _ in range(3):
        httpx_mock.add_response(url=PAGE1, status_code=500, json=bundle(["BAD"]))
    with pytest.raises(IncompleteResultsError) as e:
        asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert "HTTP 500" in str(e.value) and "after 3 attempts" in str(e.value)


def test_retry_exhaustion_on_timeouts_raises(httpx_mock: HTTPXMock, tmp_path) -> None:
    for _ in range(3):
        httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=PAGE1)
    with pytest.raises(IncompleteResultsError) as e:
        asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert "ReadTimeout" in str(e.value) and "after 3 attempts" in str(e.value)


def test_interrupted_pagination_raises(httpx_mock: HTTPXMock, tmp_path) -> None:
    """Page 1 succeeds, page 2 keeps failing: the query must fail, not return page 1 alone."""
    httpx_mock.add_response(url=PAGE1, json=bundle(["S1", "S2"], PAGE2))
    for _ in range(3):
        httpx_mock.add_response(url=PAGE2, status_code=504)
    with pytest.raises(IncompleteResultsError) as e:
        asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert "page 2" in str(e.value)


def test_interrupted_pagination_by_connection_error_raises(httpx_mock: HTTPXMock, tmp_path) -> None:
    httpx_mock.add_response(url=PAGE1, json=bundle(["S1", "S2"], PAGE2))
    for _ in range(3):
        httpx_mock.add_exception(httpx.RemoteProtocolError("connection closed"), url=PAGE2)
    with pytest.raises(IncompleteResultsError):
        asyncio.run(runner(tmp_path).execute_query(PAGE1))


def test_non_retryable_status_raises_immediately(httpx_mock: HTTPXMock, tmp_path) -> None:
    httpx_mock.add_response(url=PAGE1, status_code=400, json={"error": "bad request"})
    with pytest.raises(IncompleteResultsError) as e:
        asyncio.run(runner(tmp_path).execute_query(PAGE1))
    assert "HTTP 400" in str(e.value)
    assert len(httpx_mock.get_requests()) == 1


GRAPH = {
    "resourceType": "GraphDefinition",
    "id": "test-graph",
    "name": "TestGraph",
    "status": "active",
    "link": [{"sourceId": "Patient", "targetId": "Specimen", "path": "Patient.id", "params": "subject={ref}&_count=2"}],
}


@pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
def test_cli_run_exits_nonzero_on_incomplete(httpx_mock: HTTPXMock, tmp_path, monkeypatch) -> None:
    """`fq run` must exit non-zero and say the results are partial."""
    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps(GRAPH))
    httpx_mock.add_response(
        url=f"{BASE}/Patient?_id=1",
        json={"resourceType": "Bundle", "entry": [{"resource": {"resourceType": "Patient", "id": "1"}}]},
    )
    first = f"{BASE}/Specimen?subject=Patient/1&_count=2"
    httpx_mock.add_response(url=first, json=bundle(["S1", "S2"], PAGE2))
    for _ in range(5):
        httpx_mock.add_response(url=PAGE2, status_code=500)
    import fhir_aggregator_client as fac

    orig = fac.GraphDefinitionRunner.__init__

    def fast_init(self, *a, **k):
        orig(self, *a, **k)
        self.retry_wait = 0

    monkeypatch.setattr(fac.GraphDefinitionRunner, "__init__", fast_init)
    result = CliRunner().invoke(
        cli,
        [
            "run",
            str(graph),
            "/Patient?_id=1",
            "--fhir-base-url",
            BASE,
            "--db-path",
            str(tmp_path / "db.sqlite"),
            "--log-file",
            str(tmp_path / "fq.log"),
        ],
    )
    assert result.exit_code == 1, result.output
    assert "partial results" in result.output
    assert pathlib.Path(tmp_path / "db.sqlite").exists()
