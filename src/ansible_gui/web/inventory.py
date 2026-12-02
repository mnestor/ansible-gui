"""The overview (home), the inventory pages, Gather facts and reloading the inventory."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from .. import overview as ov
from ..credentials.store import PER_RUN
from ..runs.schedules import local_now
from .context import Ctx, cred_ref, see_other, who


def register(app: FastAPI, c: Ctx) -> None:
    store, ws, invs, facts, schedules = c.store, c.ws, c.invs, c.facts, c.schedules

    def last_result(results: dict, inv, host: str):
        hit = results.get((inv.id, host))
        if hit is None and len(ws.inventory_repos()) == 1:
            hit = results.get((None, host))  # runs from before there could be several inventories
        return hit

    def group_trail(inv_repo, name: str) -> list[str]:
        """The group's parents, outermost first, following the first parent each time (all left out)."""
        inv = c.inventory_of(inv_repo)
        if inv is None:
            return []
        out, seen = [], {name}
        g = inv.groups.get(name)
        while g and g.parents:
            parent = next((p for p in g.parents if p != "all" and p not in seen), None)
            if not parent:
                break
            out.insert(0, parent)
            seen.add(parent)
            g = inv.groups.get(parent)
        return out

    def inventory_page(request: Request, template: str, status: int = 200, listing: str = "hosts",
                       **ctx: Any) -> HTMLResponse:
        entries = invs.entries()
        results = store.last_status_by_host()
        return c.render(
            request, template, status,
            section=listing, listing=listing,
            entries=entries,
            loaded=[(i, st.inventory) for i, st in entries if st.inventory],
            multi_inv=len(entries) > 1,
            merged_hosts=invs.hosts(), merged_groups=invs.groups(), duplicates=invs.duplicate_hosts(),
            reloaded=request.query_params.get("reloaded"),
            last_result=lambda inv, host: last_result(results, inv, host),
            os_of=lambda host: (facts.get(host).os if facts.get(host) else ""),
            trail=group_trail,
            **ctx,
        )

    def overview_context() -> dict:
        entries = invs.entries()
        known = {name for name, _ in invs.hosts()} if any(st.inventory for _, st in entries) else None
        recent = store.recent(500)
        active = sorted((r for r in recent if not r.finished), key=lambda r: r.id)
        soon = datetime.now(timezone.utc) + timedelta(hours=24)
        every = schedules.all()
        upcoming = sorted((sc for sc in every if sc.enabled and sc.next_run_at and sc.next_run_at <= soon),
                          key=lambda sc: sc.next_run_at)
        return {
            "host_issues": ov.host_issues(recent, known),
            "schedule_issues": ov.schedule_issues(every, store),
            "setup_issues": ov.setup_issues(c.settings, entries, c.creds, c.repos.all()),
            "run_issues": ov.run_issues(recent),
            "email_issue": ov.email_issue(store) if c.settings.smtp else None,
            "active": active, "live": {r.id: c.executor.live_stats(r.id) or {} for r in active},
            "positions": {r.id: c.executor.queue_position(r.id) for r in active},
            "upcoming": upcoming, "recent": recent[:10], "week": ov.week_counts(recent),
            "has_schedules": bool(every), "has_runs": bool(recent), "tz": local_now().tzname(),
        }

    def vars_order(request: Request) -> str:
        """How a variables table is laid out: "file" (under the source that set each, the default) or "name"
        (A to Z, ?by=name)."""
        return "name" if request.query_params.get("by") == "name" else "file"

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        return c.render(request, "home.html", section="home", **overview_context())

    @app.get("/home/active", response_class=HTMLResponse)
    def home_active(request: Request, ids: str = ""):
        ctx = overview_context()
        resp = c.render(request, "_home_active.html", **ctx)
        # When a run finishes, the issues and recent lists change too: reload the page once.
        if ids != ",".join(str(r.id) for r in ctx["active"]):
            resp.headers["HX-Refresh"] = "true"
        return resp

    @app.get("/inventory", response_class=HTMLResponse)
    @app.get("/inventory/hosts", response_class=HTMLResponse)
    def overview(request: Request):
        return inventory_page(request, "overview.html", selected=None)

    @app.get("/inventory/groups", response_class=HTMLResponse)
    def groups_overview(request: Request):
        return inventory_page(request, "overview.html", listing="groups", selected=None)

    @app.get("/inventory/hosts/{name}", response_class=HTMLResponse)
    def host(request: Request, name: str):
        found = invs.find_host(name)
        if not found and invs.loaded():
            return inventory_page(request, "missing.html", status=404, kind="host", name=name, selected=None)
        names = [n for n, _ in invs.hosts()]
        at = names.index(name) if name in names else -1
        neighbours = (names[at - 1] if at > 0 else None, names[at + 1] if 0 <= at < len(names) - 1 else None)
        return inventory_page(request, "host.html", name=name, found=found, selected=("host", name),
                              neighbours=neighbours, position=(at + 1, len(names)),
                              facts=facts.get(name), vars_by=vars_order(request))

    @app.get("/inventory/groups/{name}", response_class=HTMLResponse)
    def group(request: Request, name: str):
        found = invs.find_group(name)
        if not found and invs.loaded():
            return inventory_page(request, "missing.html", status=404, listing="groups", kind="group", name=name,
                                  selected=None)
        return inventory_page(request, "group.html", listing="groups", name=name, found=found,
                              selected=("group", name), vars_by=vars_order(request))

    @app.post("/facts/gather")
    async def gather_facts(request: Request):
        """A read-only run: ansible TARGET -m setup, with the default credentials. Its facts are saved like
        any run's. It starts where a command does: see Workspace.command_repo()."""
        data = await request.form()
        target = str(data.get("target") or "").strip()
        inv_repo = c.chosen_inventory({"inventory": str(data.get("inventory") or "")})
        if not target or target.startswith("-") or inv_repo is None:
            return PlainTextResponse("Gather facts needs a host or group and an inventory.", status_code=400)
        chosen = {kind: cred_ref(cred) for kind in PER_RUN if (cred := c.creds.default(kind))}
        chosen["env_secret"] = []  # ansible -m setup reads the hosts; nothing in it takes a token
        run = store.create(kind="facts", playbook="", repo_id=ws.command_repo(inv_repo).id, target=target, tags="",
                           skip_tags="", check_mode=False, diff=False, verbosity=0, expected_hosts=[],
                           credentials=chosen, trigger=who(request), inventory_id=inv_repo.id)
        c.executor.submit(run.id)
        return see_other(f"/runs/{run.id}")

    @app.post("/inventory/reload")
    def reload(request: Request):
        """Pull the inventory repositories, then have Ansible parse them again."""
        pulled = c.pull_all("inventory")
        failed = any(st.error for _, st in invs.reload()) or any(err for _, err in pulled)
        # Only ever return to a page of this app, whatever the Referer says.
        back = urlsplit(request.headers.get("referer", "")).path
        if not back.startswith("/inventory"):
            back = "/inventory"
        flag = "failed" if failed else datetime.now().strftime("%H:%M:%S")
        return see_other(f"{back}?reloaded={flag}")
