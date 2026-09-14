"""Together session diagnostics (milestone 1.2.0).

``GET /together`` is a read-only poll: the last session snapshot with the
derived position. It never rebuilds playback, never mutates state, and
answers 403 ``feature_disabled`` when ``TOGETHER_ENABLED`` is off.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse

from ..app import error_body


def register_together_routes(app, bridge) -> None:
    @app.get("/together")
    async def get_together():
        if not bridge.config.TOGETHER_ENABLED:
            return JSONResponse(
                status_code=403,
                content=error_body(
                    "feature_disabled",
                    "Together sessions are disabled on this deployment.",
                ),
            )
        snapshot = await bridge.together.snapshot(bridge.config.OWNER_USER_ID)
        return {"together": snapshot}


__all__ = ["register_together_routes"]
