"""Every HTTP route the app serves, as (path, methods).

FastAPI 0.13x+ no longer copies included routers' routes onto ``app.routes``;
it wraps each in an ``_IncludedRouter`` that resolves them lazily. Walking
``app.routes`` directly then sees only a handful of routes and any test built
on it passes vacuously, so tests enumerate through here instead.
"""

from __future__ import annotations

from collections.abc import Iterator

from starlette.routing import BaseRoute


def _flatten(routes: list[BaseRoute]) -> Iterator[BaseRoute]:
    for route in routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if contexts is None:
            yield route
            continue
        for context in contexts() if callable(contexts) else contexts:
            # Routers here are included without a prefix, so the original
            # route's path is the served path.
            assert context.original_route.path == context.path, context.path
            yield context.original_route


def all_routes(app) -> list[BaseRoute]:
    """Every route object, included routers flattened (APIRoute for API routes)."""
    api = app
    while not hasattr(api, "routes"):
        api = api.app
    found = list(_flatten(api.routes))
    assert len(found) > 100, f"route inventory found only {len(found)} routes"
    return found


def http_routes(app) -> list[tuple[str, frozenset[str]]]:
    return [
        (route.path, frozenset(getattr(route, "methods", None) or ()))
        for route in all_routes(app)
        if hasattr(route, "path")
    ]
