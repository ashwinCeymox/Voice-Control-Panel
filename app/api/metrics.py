"""
Prometheus metrics export endpoint.
"""

from fastapi import APIRouter, Depends, Response
from app.core.security import require_api_key
from app.services.metrics import metrics_collector

router = APIRouter(tags=["Monitoring & Metrics"])


@router.get("/metrics")
async def get_metrics(user: str = Depends(require_api_key)) -> Response:
    """Expose application metrics in standard Prometheus text exposition format.
    Requires an authenticated API key or admin session.
    """
    data = metrics_collector.render_prometheus()
    return Response(
        content=data,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
