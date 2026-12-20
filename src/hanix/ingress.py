"""Ingress route projection from verified endpoint publications."""

import ipaddress
import re
from dataclasses import dataclass
from typing import Any

from hanix.endpoint import PublishedEndpoint


@dataclass(frozen=True)
class IngressRoute:
    """Describe one current domain-to-endpoint route."""

    domain: str
    node_id: str
    generation: int
    target: str


class IngressRouteTable:
    """Keep only current generation routes and remove stale publications."""

    def __init__(self) -> None:
        """Initialize an empty route projection."""
        self._routes: dict[str, IngressRoute] = {}

    def publish(self, publication: PublishedEndpoint) -> bool:
        """Project a valid web endpoint into the route table."""
        domain = publication.endpoint.domain
        if domain is None or publication.endpoint.protocol not in {"http", "https"}:
            return False
        current = self._routes.get(publication.instance)
        if current is not None and publication.generation <= current.generation:
            return False
        self._routes[publication.instance] = IngressRoute(
            domain,
            publication.node_id,
            publication.generation,
            f"{publication.endpoint.protocol}://{publication.node_id}:{publication.endpoint.port}",
        )
        return True

    def revoke(self, instance: str, generation: int) -> bool:
        """Remove only the route matching the published generation."""
        route = self._routes.get(instance)
        if route is None or route.generation != generation:
            return False
        del self._routes[instance]
        return True

    def resolve(self, instance: str) -> IngressRoute | None:
        """Return the current route or no route for an unhealthy endpoint."""
        return self._routes.get(instance)


class CaddyRouteRenderer:
    """Render the current verified route set for Caddy's local admin API."""

    @staticmethod
    def render(
        routes: list[dict[str, Any]], existing: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Replace only HaNix routes and retain unrelated Caddy configuration."""
        retained = [
            route
            for route in existing
            if not str(route.get("@id", "")).startswith("hanix-registry-")
        ]
        generated = []
        for route in routes:
            instance = route.get("instanceId")
            domain = route.get("domain")
            address = route.get("address")
            port = route.get("port")
            if (
                not isinstance(instance, str)
                or re.fullmatch(r"[a-z][a-z0-9-]*", instance) is None
                or not isinstance(domain, str)
                or re.fullmatch(r"[A-Za-z0-9.-]+", domain) is None
                or not isinstance(address, str)
                or not isinstance(port, int)
                or not 1 <= port <= 65535
            ):
                continue
            try:
                target = f"{ipaddress.ip_address(address).compressed}:{port}"
            except ValueError:
                continue
            generated.append(
                {
                    "@id": f"hanix-registry-{instance}",
                    "match": [{"host": [domain]}],
                    "handle": [
                        {
                            "handler": "reverse_proxy",
                            "upstreams": [{"dial": target}],
                        }
                    ],
                    "terminal": True,
                }
            )
        return generated + retained
