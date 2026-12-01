"""Every HTTP route the app serves, as (path, methods).

FastAPI 0.13x+ no longer copies included routers' routes onto ``app.routes``;
it wraps each in an ``_IncludedRouter`` that resolves them lazily. Walking
``app.routes`` directly then sees only a handful of routes and any test built
on it passes vacuously, so tests enumerate through here instead.
"""

from __future__ import annotations

from collections.abc import Iterator

from starlette.routing import BaseRoute


def _routes(routes: list[BaseRoute]) -> Iterator[tuple[str, frozenset[str]]]:
    for route in routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if contexts is not None:
            for context in contexts() if callable(contexts) else contexts:
                original = context.original_route
                yield context.path, frozenset(getattr(original, "methods", None) or ())
        elif hasattr(route, "path"):
            yield route.path, frozenset(getattr(route, "methods", None) or ())


def http_routes(app) -> list[tuple[str, frozenset[str]]]:
    api = app
    while not hasattr(api, "routes"):
        api = api.app
    found = list(_routes(api.routes))
    assert len(found) > 100, f"route inventory found only {len(found)} routes"
    return found
