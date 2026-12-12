import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from tools import load


class AbruptLoadAbort(BaseException):
    pass


class FakeStream:
    status_code = 200

    def __init__(self, fail=False, cancel=False):
        self.fail = fail
        self.cancel = cancel

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    async def aiter_lines(self):
        for event in [
            {"event": "request", "request_id": "fixture"},
            {"event": "delta", "text": "ok"},
        ]:
            await asyncio.sleep(0)
            yield "data: " + json.dumps(event)
        if self.fail:
            raise httpx.ReadError("fixture stream disconnected")
        if self.cancel:
            raise asyncio.CancelledError()
        yield "data: " + json.dumps({"event": "done", "state": "completed"})


class FakeClient:
    """Never creates a socket; failures are injected after five warm-up sessions."""

    def __init__(self, failure):
        self.failure = failure
        self.sessions = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def post(self, path, **kwargs):
        status, body = 200, {}
        if path == "/sessions":
            self.sessions += 1
            number = self.sessions
            if number == 7:
                if self.failure == "setup":
                    status = 503
                elif self.failure == "cancel":
                    raise asyncio.CancelledError()
                elif self.failure == "abort":
                    raise AbruptLoadAbort()
            body = {"session_id": "s" + str(number)}
        elif self.failure == "namespace":
            status = 503
        await asyncio.sleep(0)
        return httpx.Response(status, json=body, request=httpx.Request("POST", "http://fixture" + path))

    def stream(self, method, path, **kwargs):
        return FakeStream(
            fail=self.failure == "stream" and path == "/sessions/s7/messages",
            cancel=self.failure == "stream_cancel" and path == "/sessions/s7/messages",
        )

    async def get(self, path):
        return httpx.Response(200, json={"status": "ok"}, request=httpx.Request("GET", "http://fixture" + path))


def configure(monkeypatch, tmp_path, failure):
    client = FakeClient(failure)
    monkeypatch.setattr(load, "ROOT", tmp_path)
    monkeypatch.setattr(load, "headers", lambda *args: {})
    monkeypatch.setattr(load, "configuration", lambda config: {"version": config})
    monkeypatch.setattr(load.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("ADMIN_TOKEN", "fixture")
    return SimpleNamespace(config="baseline", concurrency=4)


def saved(tmp_path):
    directory = next((tmp_path / "artifacts/load").iterdir())
    return json.loads((directory / "requests.json").read_text()), json.loads((directory / "summary.json").read_text())


@pytest.mark.parametrize("failure", ["setup", "stream"])
async def test_dependency_failure_preserves_thirty_terminal_rows(monkeypatch, tmp_path, failure):
    args = configure(monkeypatch, tmp_path, failure)
    await load.main_async(args)
    rows, summary = saved(tmp_path)
    warmup = [row for row in rows if row["warmup"]]
    measured = [row for row in rows if not row["warmup"]]
    assert len(warmup) == 5
    assert len(measured) == 30
    assert {row["index"] for row in measured} == set(range(30))
    assert summary["run_complete"] and summary["measured_requests"] == 30
    assert summary["successes"] == 29 and summary["errors"] == 1
    failed = next(row for row in measured if not row["success"])
    assert failed["state"] == "failed"
    if failure == "setup":
        assert failed["setup_http_status"] == 503
        assert failed["duration_scope"] == "session_setup_failure"
        assert failed["request_id"] is None
    else:
        assert failed["duration_scope"] == "message"
        assert "ReadError" in failed["error"]


@pytest.mark.parametrize("failure,exception", [("cancel", asyncio.CancelledError), ("abort", AbruptLoadAbort)])
async def test_interruption_saves_partial_rows_without_claiming_thirty(monkeypatch, tmp_path, failure, exception):
    args = configure(monkeypatch, tmp_path, failure)
    args.concurrency = 1
    with pytest.raises(exception):
        await load.main_async(args)
    rows, summary = saved(tmp_path)
    assert sum(row["warmup"] for row in rows) == 5
    assert summary["measured_requests"] == 2
    assert summary["successes"] == 1 and summary["errors"] == 1
    assert summary["run_complete"] is False
    assert summary["interruption"]["type"] == exception.__name__
    assert any(row["state"] == "cancelled" for row in rows)


async def test_namespace_setup_failure_still_saves_an_incomplete_run(monkeypatch, tmp_path):
    args = configure(monkeypatch, tmp_path, "namespace")
    with pytest.raises(httpx.HTTPStatusError):
        await load.main_async(args)
    rows, summary = saved(tmp_path)
    assert rows == []
    assert summary["measured_requests"] == 0 and summary["run_complete"] is False
    assert summary["interruption"]["phase"] == "namespace_setup"
    assert summary["success_rate"] is None


async def test_midstream_cancellation_finalizes_active_workers_without_draining_queue(monkeypatch, tmp_path):
    args = configure(monkeypatch, tmp_path, "stream_cancel")
    with pytest.raises(asyncio.CancelledError):
        await load.main_async(args)
    rows, summary = saved(tmp_path)
    measured = [row for row in rows if not row["warmup"]]
    assert 1 <= len(measured) < 30
    assert summary["measured_requests"] == len(measured)
    assert summary["run_complete"] is False
    assert all(row["state"] != "running" for row in measured)
    assert any(row["state"] == "cancelled" and row["answer"] == "ok" for row in measured)
