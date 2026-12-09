"""Optimistic concurrency on PUT/PATCH /api/data/ — the X-Expected-Version /
X-Data-Version header pair. Two invariants matter most:
  1. Fully backward-compatible: a client that never sends X-Expected-Version
     (old frontend, or any other API caller) must see EXACTLY the old
     behavior — no 409s ever, last write wins, nothing breaks.
  2. A client that DOES send it gets real protection: if someone else saved
     in between, the second save is rejected (409) instead of silently
     overwriting the first person's change.
"""
from .conftest import register_and_login


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_get_returns_version_header(client):
    token, _ = register_and_login(client, as_owner=True)
    r = client.get("/api/data/", headers=_auth(token))
    assert r.status_code == 200
    assert "x-data-version" in r.headers
    # register() already creates an initial (empty-shaped) TenantData row, so
    # this starts at 1, not 0 — confirms a version is always present from the
    # very first GET, not just after the first manual save.
    assert int(r.headers["x-data-version"]) == 1


def test_put_without_version_header_behaves_exactly_as_before(client):
    """The core backward-compatibility guarantee: omit the header entirely,
    exactly like every existing (unmodified) frontend does today."""
    token, _ = register_and_login(client, as_owner=True)
    r1 = client.put("/api/data/", json={"drivers": [{"id": "d1"}]}, headers=_auth(token))
    assert r1.status_code == 200
    r2 = client.put("/api/data/", json={"drivers": [{"id": "d1"}, {"id": "d2"}]}, headers=_auth(token))
    assert r2.status_code == 200  # never a 409 when the header isn't sent
    r3 = client.put("/api/data/", json={"drivers": []}, headers=_auth(token))
    assert r3.status_code == 200  # still fine — last write wins, same as always


def test_put_version_increments_on_each_save(client):
    token, _ = register_and_login(client, as_owner=True)
    r1 = client.put("/api/data/", json={"drivers": []}, headers=_auth(token))
    v1 = int(r1.headers["x-data-version"])
    r2 = client.put("/api/data/", json={"drivers": [{"id": "d1"}]}, headers=_auth(token))
    v2 = int(r2.headers["x-data-version"])
    assert v2 == v1 + 1


def test_put_with_correct_expected_version_succeeds(client):
    token, _ = register_and_login(client, as_owner=True)
    r1 = client.put("/api/data/", json={"drivers": []}, headers=_auth(token))
    v1 = r1.headers["x-data-version"]

    r2 = client.put(
        "/api/data/", json={"drivers": [{"id": "d1"}]},
        headers={**_auth(token), "X-Expected-Version": v1},
    )
    assert r2.status_code == 200


def test_put_with_stale_expected_version_is_rejected_with_409(client):
    """The main scenario: two tabs load the same data (version N), tab 1
    saves (version becomes N+1), tab 2 then tries to save still believing
    it's at version N — must be rejected, not silently accepted."""
    token, _ = register_and_login(client, as_owner=True)
    r0 = client.get("/api/data/", headers=_auth(token))
    v_loaded_by_both_tabs = r0.headers["x-data-version"]

    # "Tab 1" saves first
    r1 = client.put(
        "/api/data/", json={"drivers": [{"id": "from-tab-1"}]},
        headers={**_auth(token), "X-Expected-Version": v_loaded_by_both_tabs},
    )
    assert r1.status_code == 200

    # "Tab 2" still thinks the version is the original one it loaded
    r2 = client.put(
        "/api/data/", json={"drivers": [{"id": "from-tab-2"}]},
        headers={**_auth(token), "X-Expected-Version": v_loaded_by_both_tabs},
    )
    assert r2.status_code == 409
    assert "x-data-version" in r2.headers  # tells the client the real current version

    # Tab 1's data must be the one that's actually saved — tab 2 never overwrote it
    final = client.get("/api/data/", headers=_auth(token)).json()
    assert final["drivers"] == [{"id": "from-tab-1"}]


def test_patch_also_enforces_version_when_provided(client):
    token, _ = register_and_login(client, as_owner=True)
    r0 = client.put("/api/data/", json={"drivers": [], "mcs": []}, headers=_auth(token))
    v = r0.headers["x-data-version"]

    # Someone else patches first
    client.patch("/api/data/", json={"mcs": [{"id": "m1"}]}, headers=_auth(token))

    # Stale patch attempt with the old version should be rejected
    r = client.patch(
        "/api/data/", json={"mcs": [{"id": "m-stale"}]},
        headers={**_auth(token), "X-Expected-Version": v},
    )
    assert r.status_code == 409

    final = client.get("/api/data/", headers=_auth(token)).json()
    assert final["mcs"] == [{"id": "m1"}]  # the stale patch never applied


def test_patch_without_version_header_behaves_exactly_as_before(client):
    token, _ = register_and_login(client, as_owner=True)
    client.put("/api/data/", json={"drivers": []}, headers=_auth(token))
    r = client.patch("/api/data/", json={"drivers": [{"id": "d1"}]}, headers=_auth(token))
    assert r.status_code == 200
