"""Authorized cross-folder search with bounded MCP pages."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic

from fastapi.concurrency import contextmanager_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.models.contracts import Fields, Search
from api.app.models.db.catalog import current_source, location_native, reference
from api.app.models.db.generated import Consumer
from api.app.models.errors import HubError, Unavailable
from api.app.models.messages import Message
from api.app.services.consumers.pages import (
    Recent,
    ResolvedChat,
    cursor_key,
    page,
    resume,
    size,
)
from api.app.services.policies.access import ConsumerSource
from api.app.services.security import digest, seal

# Yield a continuation at provider page boundaries instead of scanning empty
# folders or restricted chats until the MCP client's timeout.
SCAN_SECONDS = 10


def describe(msg: Message, ref: str, filters: Search, label: str) -> Fields:
    row: Fields = {
        "message_ref": ref,
        **msg.status(),
        "sender": msg.sender,
        "subject": msg.subject,
        "received_at": datetime.fromtimestamp(msg.timestamp, UTC).isoformat()
        if msg.timestamp
        else None,
    }
    if isinstance(filters, Recent):
        if label:
            row["location"] = label
        if msg.outgoing is not None:
            del row["subject"]
            row["direction"] = "out" if msg.outgoing else "in"
            row["kind"] = msg.kind
            if msg.body and filters.preview_chars:
                row["text"] = filters.terms.excerpt(msg.body, filters.preview_chars)
                if len(msg.body) > filters.preview_chars:
                    row["text_truncated"] = True
    return row


def trim_preview(row: Fields, response: Fields, filters: Recent) -> None:
    """Preserve a usable message reference even for a very long subject or text."""
    budget = filters.max_bytes
    for column in ("text", "subject", "sender", "location"):
        if size(response) <= budget:
            return
        full = row.get(column)
        if not isinstance(full, str) or not full:
            continue
        row[column + "_truncated"] = True
        low, high = 0, min(len(full), budget)
        while low < high:
            mid = (low + high + 1) // 2
            row[column] = filters.terms.excerpt(full, mid)
            if size(response) <= budget:
                low = mid
            else:
                high = mid - 1
        row[column] = filters.terms.excerpt(full, low)
    if size(response) > budget:
        raise HubError(
            "The cursor and reference exceed max_bytes. Increase the limit.", 413
        )


async def search(db: AsyncSession, integration: Consumer, filters: Search) -> Fields:
    channel = await current_source(db, integration, filters.connection_id)
    scope = (
        await location_native(db, channel, str(filters.location))
        if filters.location
        else None
    )
    connector = await ConsumerSource.load(db, integration, channel)
    if not any(
        action.id == "messages_search" for action in connector.granted_actions()
    ):
        raise Unavailable()
    async with contextmanager_in_threadpool(connector.search_session()):
        await connector.resolve_locations(scope)
        response = await collect(connector, filters, scope)
    await connector.check_current()
    return response


async def collect(
    connector: ConsumerSource,
    filters: Search,
    scope: str | None,
) -> Fields:
    senders: dict[str, set[str]] = {}
    for rule in connector.rules_for("messages_search"):
        if scope is None or rule.location == scope:
            senders.setdefault(rule.location, set()).add(rule.sender)
    if not senders:
        raise Unavailable()
    locations = sorted(senders)
    key = cursor_key(connector.consumer, filters, locations)
    state = resume(filters.cursor, key) if filters.cursor else {}
    index = int(state.get("index", 0))
    position = str(state.get("position", ""))
    offset = int(state.get("offset", 0))
    anchor = state.get("anchor")
    window = SearchWindow(
        filters, locations, connector, index, int(state.get("seen", 0))
    )
    preview = isinstance(filters, Recent) and (
        filters.preview_chars > 0 or bool(filters.keywords)
    )
    deadline = monotonic() + SCAN_SECONDS
    while index < len(locations):
        location = locations[index]
        allowed = senders[location]
        candidates, following = await run_in_threadpool(
            connector.search_page,
            location,
            position,
            filters,
            sorted(allowed) if "" not in allowed else [],
            offset,
            preview,
        )
        if anchor and (not candidates or digest(candidates[0][1].native) != anchor):
            raise HubError(
                "The page boundary changed. Restart the search from the first page.", 409
            )
        anchor = None
        for number, msg, matched in candidates:
            visible = msg.preferred_location or min(
                r.location for r in matched if r.location in senders
            )
            if visible != location or not filters.matches(msg):
                continue
            checkpoint: Fields = {
                "key": key,
                "index": index,
                "position": position,
                "offset": number,
                "anchor": digest(msg.native),
            }
            if window.full:
                return window.finish(index, checkpoint)
            ref = await reference(connector.db, connector.channel, msg.native)
            label = connector.location_label(location) if not scope else ""
            window.append(describe(msg, ref, filters, label), checkpoint)
            if window.latest_reached:
                return window.finish(index, None)
        offset = 0
        if following:
            if following == position:
                raise HubError("The source repeated a search position. Results are incomplete.", 502)
            position = following
        else:
            index += 1
            position = ""
        if (
            isinstance(filters, Recent)
            and index < len(locations)
            and (window.full or monotonic() >= deadline)
        ):
            return window.finish(
                index, {"key": key, "index": index, "position": position}
            )
    return window.finish(index, None)


@dataclass
class SearchWindow:
    """Rows and their resume points stay paired until the exact final page size is known."""

    filters: Search
    locations: list[str]
    connector: ConsumerSource
    first: int
    seen: int
    rows: list[Fields] = field(default_factory=list, init=False)
    checkpoints: list[Fields] = field(default_factory=list, init=False)
    used: int = field(default=0, init=False)

    @property
    def full(self) -> bool:
        if isinstance(self.filters, Recent):
            return (
                len(self.rows) >= self.filters.limit
                or self.used >= self.filters.max_bytes
            )
        return len(self.rows) >= 20

    @property
    def latest_reached(self) -> bool:
        return isinstance(
            self.filters, Recent
        ) and self.filters.latest == self.seen + len(self.rows)

    def append(self, row: Fields, checkpoint: Fields) -> None:
        self.rows.append(row)
        self.checkpoints.append(checkpoint)
        self.used += size(row)

    def finish(self, index: int, after: Fields | None) -> Fields:
        filters = self.filters
        payload: Fields = {"messages": self.rows}
        if history_scope := self.connector.history_scope:
            payload["history_scope"] = history_scope
        if not isinstance(filters, Recent):
            return {**payload, "cursor": seal(after) if after else None}
        if isinstance(filters, ResolvedChat):
            payload.update(
                chat=filters.chat,
                provider=self.connector.channel.provider,
                connection_id=str(filters.connection_id),
                chat_ref=str(filters.location),
            )
        # Fit the actual continuation. The last page needs no reserved token space.
        while True:
            if after and filters.latest:
                after["seen"] = self.seen + len(self.rows)
            done = int(after["index"]) if after else index
            if filters.latest:
                payload["latest"] = filters.latest
            elif not filters.location:
                payload.update(locations_done=done, locations_total=len(self.locations))
            response = page(len(self.rows), seal(after) if after else None, payload)
            if size(response) <= filters.max_bytes:
                break
            if len(self.rows) < 2:
                if not self.rows:
                    raise HubError(
                        "The source cursor exceeds max_bytes. Increase the limit.", 413
                    )
                trim_preview(self.rows[0], response, filters)
                break
            self.rows.pop()
            after = self.checkpoints.pop()
        if not filters.location and done > self.first:
            checked = [
                self.connector.location_label(place)
                for place in self.locations[self.first : done]
            ]
            if (
                all(checked)
                and size({**response, "checked_locations": checked})
                <= filters.max_bytes
            ):
                response["checked_locations"] = checked
        return response
