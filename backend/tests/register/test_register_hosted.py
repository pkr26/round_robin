"""Register checks for hosted mode (decision D4: off by default, fixed when contained)."""

from __future__ import annotations

from dataclasses import replace

from audit_register import assert_corrected, finding


@finding("app-config-security-1")
def test_anonymous_login_requests_cannot_lock_out_invited_users(tmp_path, monkeypatch):
    from fastapi.responses import RedirectResponse
    from fastapi.testclient import TestClient

    import round_robin.security.hosted as hosted
    from round_robin.app import create_app
    from round_robin.configuration import Settings

    monkeypatch.setattr(hosted, "MAX_LOGIN_STATES", 25)  # the shipped cap is 1,000; the mechanism is the same
    settings = replace(Settings(), development=False, hosted_enabled=True, public_origin="https://app.example",
                       oidc_issuer="https://identity.example", oidc_client_id="synthetic-client", oidc_client_secret="synthetic-secret",
                       command_hash_key="synthetic-persistent-hash-key-32-characters!",
                       invite_allowlist=(("https://identity.example", "alice"),), hosted_quotas_configured=True,
                       private_storage_configured=True, retention_configured=True, artifact_directory=tmp_path / "artifacts")
    app = create_app(f"sqlite:///{tmp_path / 'hosted.db'}", settings=settings, initialize=True)

    class IdentityProvider:
        async def authorize_redirect(self, request, redirect):
            request.session["_state_identity_x"] = {"data": {"nonce": "n"}, "exp": 0}
            return RedirectResponse("https://identity.example/authorize")

    app.state.oidc = IdentityProvider()
    attacker = TestClient(app, base_url="https://app.example", follow_redirects=False)
    for _ in range(25):
        attacker.cookies.clear()
        attacker.get("/auth/login")
    invited = TestClient(app, base_url="https://app.example", follow_redirects=False).get("/auth/login")
    assert_corrected(invited.status_code != 429, f"Anonymous cookieless login requests exhaust the deployment-wide cap; an invited user gets {invited.status_code}")
