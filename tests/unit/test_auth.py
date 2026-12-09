"""Endpoint-level authentication tests with a test-only identity provider (no Microsoft calls)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from runcloud_auth.testing import TestIdentityProvider, generate_untrusted_key

WHOAMI = "/v1/auth/whoami"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_valid_token_is_accepted(client: TestClient, idp: TestIdentityProvider) -> None:
    response = client.get(WHOAMI, headers=bearer(idp.issue_token(object_id="user-a")))

    assert response.status_code == 200
    assert response.json() == {
        "user_key": f"{idp.tenant_id}:user-a",
        "tenant_id": idp.tenant_id,
        "object_id": "user-a",
        "scopes": ["RunCloud.Access"],
    }


def test_missing_token_is_rejected(client: TestClient) -> None:
    response = client.get(WHOAMI)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"


def test_non_bearer_scheme_is_rejected(client: TestClient) -> None:
    response = client.get(WHOAMI, headers={"Authorization": "Basic dXNlcjpwYXNz"})

    assert response.status_code == 401


def test_expired_token_is_rejected(client: TestClient, idp: TestIdentityProvider) -> None:
    response = client.get(WHOAMI, headers=bearer(idp.issue_token(expires_in=-300)))

    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["WWW-Authenticate"]
    assert response.json()["error"]["message"] == "Token has expired."


def test_invalid_signature_is_rejected(client: TestClient, idp: TestIdentityProvider) -> None:
    token = idp.issue_token(signing_key=generate_untrusted_key())

    assert client.get(WHOAMI, headers=bearer(token)).status_code == 401


def test_wrong_issuer_is_rejected(client: TestClient, idp: TestIdentityProvider) -> None:
    token = idp.issue_token(issuer="https://login.example.com/other/v2.0")

    assert client.get(WHOAMI, headers=bearer(token)).status_code == 401


def test_wrong_audience_is_rejected(client: TestClient, idp: TestIdentityProvider) -> None:
    token = idp.issue_token(audience="00000000-0000-0000-0000-00000000beef")

    assert client.get(WHOAMI, headers=bearer(token)).status_code == 401


def test_missing_scope_is_forbidden(client: TestClient, idp: TestIdentityProvider) -> None:
    response = client.get(WHOAMI, headers=bearer(idp.issue_token(scopes=["openid"])))

    assert response.status_code == 403
    assert 'error="insufficient_scope"' in response.headers["WWW-Authenticate"]
    assert response.json()["error"]["code"] == "forbidden"


def test_rotated_signing_key_is_accepted(client: TestClient, idp: TestIdentityProvider) -> None:
    assert client.get(WHOAMI, headers=bearer(idp.issue_token())).status_code == 200
    idp.rotate_key(retire_old=True)

    assert client.get(WHOAMI, headers=bearer(idp.issue_token())).status_code == 200


def test_identity_provider_outage_returns_503(
    client: TestClient, idp: TestIdentityProvider
) -> None:
    idp.available = False

    response = client.get(WHOAMI, headers=bearer(idp.issue_token()))

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"


def test_identity_headers_cannot_override_the_token(
    client: TestClient, idp: TestIdentityProvider
) -> None:
    response = client.get(
        WHOAMI,
        headers={
            **bearer(idp.issue_token(object_id="real-user")),
            "X-User-Id": "someone-else",
            "X-MS-CLIENT-PRINCIPAL-ID": "someone-else",
        },
    )

    assert response.json()["object_id"] == "real-user"


def test_health_endpoints_stay_public(client: TestClient) -> None:
    assert client.get("/health/live").status_code == 200
