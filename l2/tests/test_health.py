import httpx

from agentloop.web.app import Services, create_app
from conftest import wait_until


class _Store:
    def __init__(self, up):
        self.up = up

    async def available(self):
        return self.up


class _Tools:
    def __init__(self, status):
        self._status = status

    def status(self):
        return self._status

    def rediscover(self):
        pass


async def _health(services):
    transport = httpx.ASGITransport(app=create_app(services))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8700") as c:
        return (await c.get("/health")).json()


async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200 and set(r.json()) == {"status", "mcp", "state"}


async def test_health_without_tools_and_store_is_degraded(cfg):
    assert await _health(Services(config=cfg)) == {"status": "degraded", "mcp": {}, "state": False}


async def test_health_ok_when_state_and_all_servers_up(cfg):
    body = await _health(Services(config=cfg, store=_Store(True), tools=_Tools({"l3": True})))
    assert body == {"status": "ok", "mcp": {"l3": True}, "state": True}


async def test_health_degraded_when_a_server_is_down(cfg):
    body = await _health(Services(config=cfg, store=_Store(True), tools=_Tools({"l3": True, "x": False})))
    assert body == {"status": "degraded", "mcp": {"l3": True, "x": False}, "state": True}


async def test_health_degraded_when_state_is_down(cfg):
    body = await _health(Services(config=cfg, store=_Store(False), tools=_Tools({"l3": True})))
    assert body["status"] == "degraded" and body["state"] is False


async def test_health_sees_a_server_that_came_back(client, gateway, fake_mcp):
    """Without a run to use its tools: else L2 started before L3 would stay degraded."""
    gateway._retry_interval = 0.05
    await fake_mcp.stop()
    await gateway.call("l3__search", {"query": "x"})
    assert (await client.get("/health")).json()["mcp"] == {"l3": False}
    await fake_mcp.start()

    async def health():
        return (await client.get("/health")).json()

    await wait_until(health, lambda body: body["mcp"] == {"l3": True})
