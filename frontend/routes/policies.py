from uuid import UUID

from fastapi import APIRouter, Depends, Request
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response

from api.app.apis.identity import DB, csrf, require_owner
from api.app.models.errors import HubError
from api.app.models.policies import AllowRule, Exclusions, PolicyDraft
from api.app.services.policies.editor import PolicyEdit, edit_policy
from frontend.pages import page

router = APIRouter(dependencies=[Depends(csrf)])


def form_edit(form: FormData) -> PolicyEdit:
    rules = []
    try:
        count = int(str(form["rules-TOTAL_FORMS"]))
        revision = int(str(form["revision"]))
    except (KeyError, ValueError) as exc:
        raise HubError("Некорректные поля версии или количества правил.") from exc
    # Matches the previous Django formset's absolute_max.
    if not 0 <= count <= 2000:
        raise HubError("Некорректное количество правил.")
    for index in range(count):
        prefix = f"rules-{index}-"
        if form.get(prefix + "DELETE"):
            continue
        selected = str(form.get(prefix + "location", ""))
        operations = tuple(map(str, form.getlist(prefix + "operations")))
        if not selected and not operations:
            continue
        if selected != "all" and not selected.startswith("scope:"):
            raise HubError("Выберите область правила.")
        rules.append(
            AllowRule(
                operations=operations,
                location="" if selected == "all" else selected.removeprefix("scope:"),
                sender=str(form.get(prefix + "sender", "")).strip(),
                recipients=tuple(
                    a.strip()
                    for a in str(form.get(prefix + "recipients", "")).split(",")
                    if a.strip()
                ),
                reactions=tuple(str(form.get(prefix + "reactions", "")).split()),
                forward_to=str(form.get(prefix + "forward_to", "")),
                any_destination=bool(form.get(prefix + "any_destination")),
                any_recipient=bool(form.get(prefix + "any_recipient")),
            )
        )
    exclusions = Exclusions(
        operations=tuple(map(str, form.getlist("operations"))),
        locations=tuple(map(str, form.getlist("locations"))),
        keywords=tuple(
            w.strip() for w in str(form.get("keywords", "")).splitlines() if w.strip()
        ),
    )
    return PolicyEdit(
        revision=revision,
        policy=PolicyDraft(rules=tuple(rules), exclusions=exclusions),
    )


@router.api_route(
    "/integrations/{consumer_id}/channels/{source_id}/", methods=["GET", "POST"]
)
async def policy(
    request: Request, db: DB, consumer_id: UUID, source_id: UUID
) -> Response:
    owner = await require_owner(request, db)
    edit = None
    save = False
    if request.method == "POST":
        form = await request.form()
        edit = form_edit(form)
        save = form.get("intent") == "save"
    context = await edit_policy(db, owner.id, consumer_id, source_id, edit, save)
    if save:
        return RedirectResponse(f"/access/?agent={consumer_id}&saved={source_id}", 303)
    return page(request, "policy.html", user=owner, **context)
