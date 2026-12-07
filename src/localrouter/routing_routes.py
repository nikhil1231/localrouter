"""Private routing controls; dashboard access is proxied through fixed routes."""

from fastapi import APIRouter, Request

from .config import Model, Provider, RoutingPolicy, StrictModel


class PreviewRequest(StrictModel):
    provider: Provider = "claude"
    policy: RoutingPolicy | None = None


router = APIRouter(prefix="/admin/routing")


@router.get("")
async def read(request: Request):
    service = request.app.state.service
    return {
        "policy": service.router.policy.model_dump(),
        "defaults": service.settings.routing.model_dump(),
        "providers": sorted({a.provider for a in service.settings.accounts if a.enabled}),
    }


@router.put("")
async def save(body: RoutingPolicy, request: Request):
    request.app.state.service.store.save_routing_policy(body)
    return {"policy": body.model_dump()}


@router.post("/preview")
async def preview(body: PreviewRequest, request: Request):
    model = Model(id=body.provider + "/preview", provider=body.provider, cli_model="unused")
    return request.app.state.service.router.preview(model, body.policy)
