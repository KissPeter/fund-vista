"""Standalone FastAPI sub-application for the private GitHub issue agent gateway."""

from fastapi import FastAPI

from .agent_gateway import router

BASE_PATH = "/ddaac7b8-a965-4bdd-8b65-907bd08f4dbb"


def create_app() -> FastAPI:
    """Build the gateway sub-app with OpenAPI, Swagger and ReDoc disabled."""
    app = FastAPI(
        title="Agent Gateway",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.include_router(router)
    return app


app = create_app()

__all__ = ["BASE_PATH", "app", "create_app", "router"]
