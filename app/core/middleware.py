"""
Custom middleware for request processing.
Handles rate limiting and other cross-cutting concerns.
"""

import logging
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.dependencies import get_client_ip
from app.config import get_settings
from app.services.apple_storekit import active_transaction_from_header
from app.services.auth import decode_access_token
from app.services.rate_limiter import rate_limiter

logger = logging.getLogger(__name__)
settings = get_settings()


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Middleware to enforce rate limits on API requests."""

    # Paths exempt from rate limiting
    EXEMPT_PATHS = {"/api/health", "/docs", "/redoc", "/openapi.json"}

    def _authenticated_user_id(self, request: Request) -> UUID | None:
        """Return the user id from a valid Bearer token, or None."""
        auth_header = request.headers.get("Authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            return None
        token = auth_header[7:]  # Remove "Bearer " prefix
        return decode_access_token(token)

    async def _purchase_id(self, request: Request) -> str | None:
        """Return the id of a verified, active App Store purchase the request carries."""
        transaction = await active_transaction_from_header(
            request.headers.get("X-StoreKit-JWS")
        )
        return transaction.original_transaction_id if transaction else None

    async def dispatch(self, request: Request, call_next):
        """Check rate limit before processing request."""
        # Skip rate limiting for CORS preflight requests
        if request.method == "OPTIONS":
            return await call_next(request)

        # Skip rate limiting for exempt paths
        if request.url.path in self.EXEMPT_PATHS:
            return await call_next(request)

        # Signed-in users are limited per account rather than per IP, so
        # people sharing a network don't share one budget. See
        # helvetra/backend#139.
        user_id = self._authenticated_user_id(request)
        if user_id is not None:
            result = await rate_limiter.check_rate_limit(
                f"user:{user_id}",
                minute_limit=settings.rate_limit_user_per_minute,
                day_limit=settings.rate_limit_user_per_day,
            )
        elif (purchase_id := await self._purchase_id(request)) is not None:
            # A paying subscriber without an account is limited per purchase,
            # with the same limits as an account. The purchase is never a
            # way around rate limiting.
            result = await rate_limiter.check_rate_limit(
                f"purchase:{purchase_id}",
                minute_limit=settings.rate_limit_user_per_minute,
                day_limit=settings.rate_limit_user_per_day,
            )
        else:
            result = await rate_limiter.check_rate_limit(get_client_ip(request))

        if not result.allowed:
            return JSONResponse(
                status_code=429,
                content={
                    "success": False,
                    "error": {
                        "code": "RATE_LIMIT_EXCEEDED",
                        "message": "Too many requests. Please try again later.",
                        "retry_after": result.retry_after,
                    },
                },
                headers={
                    "Retry-After": str(result.retry_after),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(result.reset_at),
                },
            )

        # Process request and add rate limit headers to response
        response = await call_next(request)
        response.headers["X-RateLimit-Remaining"] = str(result.remaining)
        response.headers["X-RateLimit-Reset"] = str(result.reset_at)

        return response
