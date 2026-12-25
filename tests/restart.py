"""Destructive to active demo sessions: stops only the three store processes in Compose.
Run from project root on a dedicated local test instance with zero fees."""

import subprocess
from uuid import uuid4

import httpx
from test_http import BASE, MOCK, create, dashboard, request, resolve, until


def check(stop, start):
    with (
        httpx.Client(base_url=BASE, trust_env=False) as c,
        httpx.Client(base_url=MOCK, trust_env=False) as m,
    ):
        request(
            c,
            "/api/auth/register",
            dict(email=f"restart-{uuid4()}@example.org", password=str(uuid4())),
        )
        p = create(c, 7589)
        try:
            stop()
            try:
                result = c.get("/api/health")
                assert not result.is_success
            except httpx.TransportError:
                pass
            snap = resolve(m, p, "dropped")
            assert snap["status"] == "succeeded"
            print("Store offline, provider confirmed, webhook dropped")
        finally:
            start()

        def read():
            try:
                if c.get("/api/health").is_success:
                    return dashboard(c)
            except httpx.TransportError:
                pass
            return {}

        state = until(read, lambda d: d and d["wallet"]["balance_cents"] == 7589, "restart repair")
        assert (
            len(state["ledger"]) == 1 and state["payments"][0]["credit_source"] == "reconciliation"
        )
        print("OK session, reconciliation, one credit, 7589 cents")


if __name__ == "__main__":

    def control(action):
        subprocess.run(["docker", "compose", action, "api", "worker", "scheduler"], check=True)

    check(lambda: control("stop"), lambda: control("start"))
