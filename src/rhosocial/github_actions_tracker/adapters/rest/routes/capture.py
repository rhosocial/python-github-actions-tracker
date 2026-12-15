# src/rhosocial/github_actions_tracker/adapters/rest/routes/capture.py
"""Capture-queue routes: observe the queue, and act on one row.

The payloads are the shared view models (``CaptureQueuePage`` /
``CaptureJobView``), not a REST-only projection: MCP and the web page render the
same objects, so the three surfaces cannot drift into three shapes of the same
queue. Nothing here carries log text or a credential -- the queue stores
neither.

Management actions answer ``204``: the caller asked for a state change, and the
row it changed is what ``GET /capture/queue`` shows. A row that is not in a
state the action applies to answers ``404`` rather than pretending it changed.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, status

from ....controllers.capture import CaptureQueueData
from ....views import CaptureJobView, CaptureQueuePage, CaptureStateName
from ...common.errors import NotFoundError, ServiceUnavailableError

router = APIRouter()


def get_capture_queue(request: Request) -> CaptureQueueData:
    """Dependency: this application's capture queue.

    Absent when the process was built without a database; the queue is part of
    the deployment then, not of this route.
    """
    queue = getattr(request.app.state.container, "capture_queue", None)
    if queue is None:
        raise ServiceUnavailableError("the capture queue is not configured")
    return queue


@router.get("/capture/queue", response_model=CaptureQueuePage)
async def list_capture_queue(
    state: CaptureStateName | None = Query(None, description="Only rows in this state"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    queue: CaptureQueueData = Depends(get_capture_queue),
) -> CaptureQueuePage:
    """One page of capture rows, newest first, with the filter's total."""
    return await queue.page(state=state, limit=limit, offset=offset)


@router.post(
    "/capture/queue/{job_id}/requeue",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def requeue_capture(
    job_id: int,
    queue: CaptureQueueData = Depends(get_capture_queue),
) -> None:
    """Re-open a row for a deliberate retry (attempts and lease cleared)."""
    if not await queue.requeue(job_id):
        raise NotFoundError("capture job", str(job_id))


@router.post(
    "/capture/queue/{job_id}/drop",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def drop_capture(
    job_id: int,
    queue: CaptureQueueData = Depends(get_capture_queue),
) -> None:
    """Give up on a row; a leased worker is asked to stop at its next heartbeat."""
    if not await queue.drop(job_id):
        raise NotFoundError("capture job", str(job_id))


__all__ = ["CaptureJobView", "get_capture_queue", "router"]
