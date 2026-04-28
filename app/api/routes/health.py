from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.config import get_settings

health_router = APIRouter()


@health_router.get("/health", status_code=200)
async def health_check() -> JSONResponse:
    settings = get_settings()
    return JSONResponse(
        content={
            "status": "ok",
            "service": settings.SERVICE_NAME,
            "version": "1.0.0",
            "environment": settings.ENV,
        }
    )
