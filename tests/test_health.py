def test_health_reports_ok(client):
    _, response = client.get("/health")

    assert response.status_code == 200
    assert response.json["status"] == "ok"


def test_health_is_not_a_protected_path(client):
    # Kubernetes probes cannot send credentials, so the probe must stay open.
    _, response = client.get("/era5/health-probe-check", follow_redirects=False)

    assert response.status_code != 401
