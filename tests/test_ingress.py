"""Tests for generation-safe ingress route projection."""

from hanix.endpoint import EndpointDeclaration, EndpointPublisher
from hanix.ingress import CaddyRouteRenderer, IngressRouteTable


class TestIngressRouteTable:
    """Verify route movement and stale route withdrawal."""

    def test_route_moves_and_stale_revoke_is_ignored(self) -> None:
        """Move a healthy route and remove only its current generation."""
        endpoint = EndpointDeclaration("http", 8080, "127.0.0.1", "app.test")
        publisher = EndpointPublisher()
        table = IngressRouteTable()
        publisher.publish(
            endpoint, True, True, instance="app", node_id="node-a", generation=1
        )
        first = publisher.resolve("app", 1)
        assert first is not None and table.publish(first)
        publisher.publish(
            endpoint, True, True, instance="app", node_id="node-b", generation=2
        )
        second = publisher.resolve("app", 2)
        assert second is not None and table.publish(second)
        assert table.resolve("app").node_id == "node-b"
        assert not table.publish(first)
        assert not table.revoke("app", 1)
        assert table.revoke("app", 2)
        assert table.resolve("app") is None


def test_caddy_renderer_replaces_only_verified_registry_routes() -> None:
    """Remove stale registry hosts while preserving unrelated Caddy routes."""
    unrelated = {"@id": "operator-route", "handle": [{"handler": "static_response"}]}
    old = {"@id": "hanix-registry-old", "handle": []}
    desired = [
        {
            "instanceId": "notes",
            "domain": "notes.example.test",
            "address": "192.0.2.20",
            "port": 8080,
        },
        {
            "instanceId": "unsafe",
            "domain": "notes.example.test; respond forbidden",
            "address": "192.0.2.21",
            "port": 8080,
        },
    ]

    rendered = CaddyRouteRenderer.render(desired, [unrelated, old])

    assert len(rendered) == 2
    assert rendered[0]["@id"] == "hanix-registry-notes"
    assert rendered[0]["match"] == [{"host": ["notes.example.test"]}]
    assert rendered[0]["handle"][0]["upstreams"] == [{"dial": "192.0.2.20:8080"}]
    assert rendered[1] == unrelated
    assert CaddyRouteRenderer.render([], rendered) == [unrelated]


def test_caddy_renderer_enforces_declared_forward_auth_before_proxy() -> None:
    """Apply an app's declared SSO endpoint before its upstream handler."""
    rendered = CaddyRouteRenderer.render(
        [
            {
                "instanceId": "private-app",
                "domain": "private.example.test",
                "address": "192.0.2.20",
                "port": 8080,
                "sso": {
                    "enable": True,
                    "provider": "authentik",
                    "authUrl": "http://authentik.internal/outpost.goauthentik.io/auth/caddy",
                },
            }
        ],
        [],
    )

    assert [handler["handler"] for handler in rendered[0]["handle"]] == [
        "forward_auth",
        "reverse_proxy",
    ]
    assert rendered[0]["handle"][0]["upstream"] == {"dial": "authentik.internal"}
    assert rendered[0]["handle"][0]["uri"] == "/outpost.goauthentik.io/auth/caddy"


def test_caddy_renderer_drops_enabled_sso_without_safe_auth_url() -> None:
    """Fail closed when declared SSO cannot be rendered safely."""
    rendered = CaddyRouteRenderer.render(
        [
            {
                "instanceId": "private-app",
                "domain": "private.example.test",
                "address": "192.0.2.20",
                "port": 8080,
                "sso": {"enable": True, "provider": "authentik"},
            }
        ],
        [],
    )

    assert rendered == []
