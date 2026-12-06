import httpx
import pytest
from fastapi.testclient import TestClient

from mem0_sidecar.config import SidecarSettings
from mem0_sidecar.http_adapter.app import create_app


@pytest.mark.parametrize("failure,retry_count", [(httpx.ConnectError, 2), (httpx.ReadTimeout, 1)])
def test_distinguish_unstarted_submission_from_unknown(tmp_path, monkeypatch, failure, retry_count):
    submissions = []
    committed = False

    def upstream(request):
        nonlocal committed
        if request.url.path == "/reviewed/submit":
            submissions.append(request.url.path)
            if len(submissions) == 1:
                raise failure("fixture", request=request)
            committed = True
            return httpx.Response(200, json={"outcome": "created"})
        assert request.url.path == "/reviewed/receipt"
        receipt = {"state": "unknown", "project": "scope", "app": "app"}
        if committed:
            receipt.update(state="committed", record={"id": "record"})
        return httpx.Response(200, json=receipt)

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_class(
        **kwargs, transport=httpx.MockTransport(upstream)))
    cfg = SidecarSettings(database_url=f"sqlite:///{tmp_path}/side.db", mem0_base_url="http://127.0.0.1:8811",
                          client_auth_enabled=True, mem0_api_key="fixture", reviewed_fixture_enabled=True, reviewed_dedicated_ingress=True)
    client = TestClient(create_app(cfg))
    def submit():
        return client.post("/reviewed/submit", headers={"X-API-Key": "rvw1_fixture"}, json={"ref": "a"*64})
    assert submit().status_code == 503
    second = submit()
    assert second.status_code == 200
    assert second.json()["state"] == ("committed" if retry_count == 2 else "unknown")
    assert len(submissions) == retry_count

    if failure is httpx.ReadTimeout:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from sqlalchemy import func, select
        from mem0_sidecar.store.models import MutationIntentTarget

        committed = True
        start = Barrier(4)
        def reconcile(_):
            start.wait(timeout=5)
            response = client.post("/reviewed/receipt", headers={"X-API-Key": "rvw1_fixture"},
                                   json={"ref": "a"*64})
            assert response.status_code == 200
            return response.json()["state"]

        with ThreadPoolExecutor(max_workers=4) as workers:
            assert list(workers.map(reconcile, range(4))) == ["committed"]*4
        with client.app.state.session_factory() as session:
            assert session.scalar(select(func.count()).select_from(MutationIntentTarget)) == 1
        assert len(submissions) == 1


@pytest.mark.parametrize(("status", "upstream_detail", "budget"), [
    (409, {"code": "growth_budget_exceeded", "retryable": False}, True),
    (409, {"code": "other", "retryable": False}, False),
    (500, {"code": "growth_budget_exceeded", "retryable": False}, False),
    (409, {"code": "growth_budget_exceeded", "retryable": 0}, False),
])
def test_budget_classification(tmp_path, monkeypatch, status, upstream_detail, budget):
    submissions = []
    def upstream(request):
        if request.url.path.endswith("/submit"):
            submissions.append(1)
            return httpx.Response(status, json={"detail": upstream_detail})
        return httpx.Response(200, json={"state": "unknown", "project": "fixture", "app": "fixture"})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_class(
        **kwargs, transport=httpx.MockTransport(upstream)))
    cfg = SidecarSettings(database_url=f"sqlite:///{tmp_path}/side.db", mem0_base_url="http://127.0.0.1:8811",
                          client_auth_enabled=True, mem0_api_key="fixture", reviewed_fixture_enabled=True, reviewed_dedicated_ingress=True)
    client = TestClient(create_app(cfg))
    def submit():
        return client.post("/reviewed/submit", headers={"X-API-Key": "rvw1_fixture"}, json={"ref": "b"*64})
    response = submit()
    assert response.status_code == (409 if status == 409 else 503)
    if budget:
        assert response.json()["detail"] == upstream_detail
        assert submit().json() == response.json()
    else:
        assert response.json()["detail"] == "Reviewed operation unavailable"
    assert len(submissions) == 1
