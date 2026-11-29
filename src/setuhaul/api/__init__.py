"""HTTP layer (B7a): FastAPI app factory, auth, ops command API. Thin: every rule lives in a service."""
from setuhaul.api.app import create_app

__all__ = ["create_app"]
