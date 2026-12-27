from uuid import UUID

from fastapi import APIRouter, Depends, Request
from starlette.responses import JSONResponse, Response

from api.app.apis.identity import DB, csrf, require_owner
from api.app.services.policies.editor import PolicyEdit, edit_policy

router = APIRouter(dependencies=[Depends(csrf)])


@router.api_route(
    "/account/consumers/{consumer_id}/sources/{source_id}/policy/",
    methods=["GET", "POST", "PUT"],
)
async def policy(
    request: Request, db: DB, consumer_id: UUID, source_id: UUID
) -> Response:
    owner = await require_owner(request, db)
    edit = None
    if request.method != "GET":
        edit = PolicyEdit.model_validate_json(await request.body(), strict=True)
    policy = await edit_policy(
        db, owner.id, consumer_id, source_id, edit, request.method == "PUT"
    )
    return JSONResponse(
        {
            key: policy[key]
            for key in ("revision", "policy", "summary", "operations", "locations")
        }
    )
