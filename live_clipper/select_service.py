"""Select service: selection formats and rules over HTTP (/api/formats*, /api/rules*).

Formats and rules are validated by live_clipper.formats and stored in SQLite (namespace `select`). The
built-in
format is seeded on start and never overwritten; POST /api/formats/{id}/reset restores it explicitly. The
active
format is pushed into the selection core (formats.set_active) whenever it changes.
"""
from __future__ import annotations

import functools
import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import formats

log = logging.getLogger(__name__)


def _error(e: Exception) -> JSONResponse:
    if isinstance(e, formats.FormatError):
        return JSONResponse(status_code=422, content={"detail": e.to_dict()})
    if isinstance(e, formats.NotFound):
        return JSONResponse(status_code=404, content={"detail": {"message": str(e), "errors": []}})
    return JSONResponse(status_code=409, content={"detail": {"message": str(e), "errors": []}})


_HANDLED = (formats.FormatError, formats.NotFound, formats.Conflict)


async def _body(request: Request) -> Any:
    raw = await request.body()
    return formats.parse_json(raw) if raw.strip() else None


class SelectService:
    name = "select"

    def __init__(self) -> None:
        self.ctx = None
        self.router = APIRouter(prefix="/api", tags=["select"])
        self._routes()

    # ------------------------------------------------------------------ lifecycle
    async def start(self, ctx) -> None:
        self.ctx = ctx
        added = formats.seed(ctx.db)
        if added:
            log.info("seeded built-in selection formats %s", added)
        self._sync_active()

    async def stop(self) -> None:
        formats.set_active(None)

    def status(self) -> dict:
        if self.ctx is None:
            return {"ready": False}
        db = self.ctx.db
        return {"ready": True, "active_format": formats.active_id(db),
                "formats": len(formats.list_formats(db)),
                "rules": len(formats.list_rules(db))}

    def _sync_active(self) -> None:
        db = self.ctx.db
        try:
            formats.set_active(formats.get_format_model(db, formats.active_id(db)))
        except formats.FormatError:
            log.exception("stored active format is invalid; using the built-in default")
            formats.set_active(None)

    def _routed(self, context: dict, pin: str | None, locked: bool) -> tuple[str | None, dict | None]:
        """(format id, routing stamp) of a capture made now with this live category and title, decided as
        Engine.route does: the stamp is None with routing off, and the format is then the channel's own."""
        import time

        from . import routing

        db = self.ctx.db
        on, chosen = routing.read(db)
        if not on:
            return pin or None, None
        rows = db.execute("SELECT id, data_json FROM select_formats")
        docs = {r[0]: json.loads(r[1] or "{}") for r in rows}
        now = time.time()
        topic = {"category": context.get("category"), "title": context.get("title"), "observed_at": now,
                 "source": "official"}  # the preview's category stands for a fresh official answer
        trusted = self.ctx.settings.get("monitor.topic_category_evidence")
        route = routing.decide(True, chosen, pin if locked else None, topic, "unverified", docs, now=now,
                               category_trusted=trusted is None or bool(trusted))
        return route["format_id"], route

    def _changed(self, what: str, ident: str | None) -> None:
        self._sync_active()
        self.ctx.bus.publish("select.formats_changed", {"what": what, "id": ident})

    # ------------------------------------------------------------------ routes
    def _routes(self) -> None:
        r = self.router

        def guarded(fn):
            @functools.wraps(fn)
            async def wrapper(*a, **k):
                try:
                    return await fn(*a, **k)
                except _HANDLED as e:
                    return _error(e)
            return wrapper

        @r.get("/formats")
        @guarded
        async def list_formats():
            return {"active": formats.active_id(self.ctx.db), "formats": formats.list_formats(self.ctx.db)}

        @r.get("/formats/routing")
        @guarded
        async def get_routing():
            """Choosing each new capture's format from the stream's live category (live_clipper.routing)."""
            from . import routing

            db = self.ctx.db
            names = {f["id"]: f["name"] for f in formats.list_formats(db)}
            on, ids = routing.read(db)
            return {"on": on, "ids": ids,
                    "games": [{"id": g, "name": names.get(g, g)} for g in routing.GAMES if g in names]}

        @r.put("/formats/routing")
        @guarded
        async def set_routing(request: Request):
            from . import routing

            body = await _body(request)
            ok = (isinstance(body, dict) and isinstance(body.get("on"), bool)
                  and isinstance(body.get("ids"), list) and all(i in routing.GAMES for i in body["ids"]))
            if not ok:
                games = ", ".join(routing.GAMES)
                raise formats.FormatError(f"body must be {{on: true|false, ids: [{games}]}}")
            try:
                routing.write(self.ctx.db, body["on"], body["ids"], formats._now())
            except ValueError as e:
                raise formats.FormatError(str(e)) from e
            self._changed("routing", None)
            return await get_routing()

        @r.post("/formats", status_code=201)
        @guarded
        async def create_format(request: Request):
            doc = formats.create_format(self.ctx.db, await _body(request))
            self._changed("format", doc["id"])
            return doc

        @r.post("/formats/import", status_code=201)
        @guarded
        async def import_format(request: Request, overwrite: bool = False):
            doc = formats.import_format(self.ctx.db, await request.body(), overwrite=overwrite)
            self._changed("format", doc["id"])
            return doc

        @r.post("/formats/preview-effective")
        @guarded
        async def preview_effective(request: Request):
            """A format_id in the body is a what-if and is used as given. Without one the answer is what a
            capture made now would get: with routing on, the format of the live category in the context (or
            held on the neutral format, with the reason) and the stamp under "routing"; a channel's own
            format (channel_format) first when the channel locks it (format_locked); channel_layout says
            the channel has a layout of its own. With routing off: the channel's own format, else the active
            one."""
            body = await _body(request) or {}
            if not isinstance(body, dict):
                raise formats.FormatError("body must be an object {channel, context, clip, format_id}")
            context = body.get("context") if isinstance(body.get("context"), dict) else {}
            fid, route = body.get("format_id"), None
            if not fid:
                pin = body.get("channel_format")
                fid, route = self._routed(context, pin if isinstance(pin, str) else None,
                                          body.get("format_locked") is True)
                if route and body.get("channel_layout") is True:
                    route.pop("preset_id", None)  # the channel's own layout is its picture (Engine.route)
            res = formats.resolve_effective(self.ctx.db, body.get("channel"), context,
                                            body.get("clip") or {}, fid, (route or {}).get("preset_id"))
            return res if route is None else {**res, "routing": route}

        @r.get("/formats/schema")
        async def format_schema():
            return formats.SelectionFormat.model_json_schema()

        @r.get("/formats/{fid}")
        @guarded
        async def get_format(fid: str):
            return formats.get_format(self.ctx.db, fid)

        @r.put("/formats/{fid}")
        @guarded
        async def update_format(fid: str, request: Request):
            doc = formats.update_format(self.ctx.db, fid, await _body(request))
            self._changed("format", fid)
            return doc

        @r.delete("/formats/{fid}")
        @guarded
        async def delete_format(fid: str):
            formats.delete_format(self.ctx.db, fid)
            self._changed("format", fid)
            return {"deleted": fid}

        @r.get("/formats/{fid}/export")
        @guarded
        async def export_format(fid: str):
            doc = formats.export_format(self.ctx.db, fid)
            return Response(json.dumps(doc, indent=1, ensure_ascii=False), media_type="application/json",
                            headers={"Content-Disposition":
                                     f'attachment; filename="{fid}.selection-format.json"'})

        @r.post("/formats/{fid}/reset")
        @guarded
        async def reset_format(fid: str):
            doc = formats.reset_format(self.ctx.db, fid)
            self._changed("format", fid)
            return doc

        @r.post("/formats/{fid}/duplicate", status_code=201)
        @guarded
        async def duplicate_format(fid: str, request: Request):
            body = await _body(request) or {}
            doc = formats.duplicate_format(self.ctx.db, fid, body.get("id"), body.get("name"))
            self._changed("format", doc["id"])
            return doc

        @r.post("/formats/{fid}/activate")
        @guarded
        async def activate_format(fid: str):
            formats.set_active_id(self.ctx.db, fid)
            self._changed("active", fid)
            return {"active": fid}

        @r.get("/rules")
        @guarded
        async def list_rules():
            return {"rules": formats.list_rules(self.ctx.db)}

        @r.post("/rules", status_code=201)
        @guarded
        async def create_rule(request: Request, position: int | None = None):
            doc = formats.create_rule(self.ctx.db, await _body(request), position)
            self._changed("rule", doc["id"])
            return doc

        @r.post("/rules/reorder")
        @guarded
        async def reorder_rules(request: Request):
            body = await _body(request) or {}
            ids = body.get("ids") if isinstance(body, dict) else body
            if not isinstance(ids, list):
                raise formats.FormatError("body must be {\"ids\": [rule ids in the new order]}")
            rules = formats.reorder_rules(self.ctx.db, [str(x) for x in ids])
            self._changed("rules", None)
            return {"rules": rules}

        @r.get("/rules/schema")
        async def rule_schema():
            return formats.Rule.model_json_schema()

        @r.get("/rules/{rid}")
        @guarded
        async def get_rule(rid: str):
            return formats.get_rule(self.ctx.db, rid)

        @r.put("/rules/{rid}")
        @guarded
        async def update_rule(rid: str, request: Request):
            doc = formats.update_rule(self.ctx.db, rid, await _body(request))
            self._changed("rule", rid)
            return doc

        @r.delete("/rules/{rid}")
        @guarded
        async def delete_rule(rid: str):
            formats.delete_rule(self.ctx.db, rid)
            self._changed("rule", rid)
            return {"deleted": rid}
