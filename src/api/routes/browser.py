from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from ...core.config import LAUNCH_WAIT_TIMEOUT
from ...core.logging import get_logger
from ...core.strings import get_string
from ...services.browser.launcher import ProfileBusyError, proxy_down_message
from ..auth import can_see, hub_store
from ..dependencies import get_browser_launcher, get_event_bus, get_profile_manager
from ..helpers import require_profile
from ..schemas.browser import (
    BrowserStatusResponse,
    LaunchResponse,
    RunningBrowsersResponse,
)
from ..schemas.common import ErrorResponse, SuccessResponse
from .chrome import require_build

if TYPE_CHECKING:
    from ...core.events import EventBus
    from ...interfaces import IBrowserLauncher, IProfileManager

logger = get_logger("api.browser")

router = APIRouter(prefix="/browser", tags=["browser"])


def _api_log(msg: str) -> None:
    logger.info("[browser] %s", msg)


@router.get("", response_model=RunningBrowsersResponse)
def list_running(
    request: Request,
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> RunningBrowsersResponse:
    names = sorted(n for n in bl.running_profile_names() if can_see(request, n))
    return RunningBrowsersResponse(running=names, count=len(names))


@router.get(
    "/{name}/status",
    response_model=BrowserStatusResponse,
    responses={404: {"model": ErrorResponse}},
)
def browser_status(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
) -> BrowserStatusResponse:
    require_profile(name, pm)
    return BrowserStatusResponse(name=name, is_running=bl.is_running(name))


@router.post(
    "/{name}/launch",
    response_model=LaunchResponse,
    responses={
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        502: {"model": LaunchResponse},
    },
)
def launch_browser(
    name: str,
    request: Request,
    response: Response,
    wait: bool = Query(
        True,
        description=(
            "If true (default), block until the browser is ready or has failed, "
            f"up to {LAUNCH_WAIT_TIMEOUT}s (FOXPROFILE_LAUNCH_TIMEOUT). "
            "Pass wait=false to return 202 immediately and poll GET /{name}/status."
        ),
    ),
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
) -> LaunchResponse:
    profile = require_profile(name, pm)
    if bl.is_running(name):
        raise HTTPException(status_code=409, detail=get_string("err_already_running"))
    require_build(request, bl, profile.chrome_version)

    def _on_ready() -> None:
        bus.emit()

    def _on_stop() -> None:
        bus.emit()

    if hub_store(request) is not None and request.state.user["role"] != "admin":
        from ...hub import army_status

        # Flagged whole in Army: only an admin releases it. Closed networks only
        # close inside the browser (details' "blocked", Container._details).
        if status := army_status.blocks(pm, profile)[0]:
            detail = get_string("err_army_status").format(status=get_string(f"status_{status}"))
            raise HTTPException(status_code=403, detail=detail)

    try:
        if hub_store(request) is not None:
            from ...hub.remote import AgentOfflineError

            try:
                bl.dispatch(request.state.user["name"], profile)
            except AgentOfflineError as e:
                raise HTTPException(status_code=409, detail=get_string(e.key)) from e
            started = True
        else:
            started = bl.start_thread(profile, _api_log, on_ready=_on_ready, on_stop=_on_stop)
    except ProfileBusyError as e:
        raise HTTPException(status_code=409, detail=get_string("err_busy")) from e
    if not started:
        raise HTTPException(status_code=409, detail=get_string("err_already_running"))
    logger.info("API launched browser for: %s", name)
    bus.emit()

    if not wait:
        response.status_code = 202
        return LaunchResponse(success=True, message=f"Browser launching for '{name}'")

    ok, error = bl.wait_for_launch(name, LAUNCH_WAIT_TIMEOUT)
    if ok:
        return LaunchResponse(success=True, message=f"Browser started for '{name}'")
    if error == "timeout":
        # Not opened yet: it may still fail (a client took success=True as "opened").
        response.status_code = 202
        return LaunchResponse(
            success=False,
            message=f"Browser for '{name}' is still starting",
        )
    response.status_code = 502
    return LaunchResponse(
        success=False, message=proxy_down_message(error) or f"Launch failed: {error}"
    )


@router.post(
    "/{name}/stop",
    response_model=SuccessResponse,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def stop_browser(
    name: str,
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    bus: EventBus = Depends(get_event_bus),
) -> SuccessResponse:
    require_profile(name, pm)
    if not bl.is_running(name):
        raise HTTPException(status_code=409, detail=get_string("err_browser_not_running"))

    bl.stop_profile(name)
    logger.info("API stopped browser for: %s", name)
    bus.emit()
    return SuccessResponse(message=f"Browser stopped for '{name}'")
