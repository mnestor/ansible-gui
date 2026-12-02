"""Schedules: a launcher form that runs on a cron line, and the email it sends."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ..notify import NOTIFY_MODES
from ..runs.schedules import Invalid as ScheduleInvalid
from ..runs.schedules import check_cron, local_now, next_times
from ..runs.templates import launcher_form
from .context import Ctx, see_other, who
from .launcher import Launcher, from_template, read_form
from .present import when


def when_context(cron: str) -> dict:
    problem = check_cron(cron) if cron.strip() else None
    return {"when_error": problem, "when_next": [] if problem or not cron.strip() else next_times(cron, 3)}


def register(app: FastAPI, c: Ctx, lf: Launcher) -> None:
    store, schedules, settings = c.store, c.schedules, c.settings
    tz_name = local_now().tzname()

    def schedule_page(request: Request, form: dict, sched=None, errors: dict | None = None,
                      form_error: str | None = None, flash: str | None = None, status: int = 200) -> HTMLResponse:
        return c.render(request, "schedule_form.html", status, section="schedules", sched=sched, errors=errors or {},
                        notify_modes=NOTIFY_MODES, smtp=settings.smtp,
                        form_error=form_error, flash=flash, purpose="schedule", editing=bool(sched), tz=tz_name,
                        recent=store.for_schedule(sched.id) if sched else [], **when_context(form["cron"]),
                        **lf.form_context(form))

    @app.get("/schedules", response_class=HTMLResponse)
    def schedule_list(request: Request):
        items = schedules.all()
        for sc in items:
            recent = store.for_schedule(sc.id, 1)
            sc.last_run = recent[0] if recent else None
        return c.render(request, "schedules.html", section="schedules", schedules=items, tz=tz_name,
                        deleted=request.query_params.get("deleted"), smtp=settings.smtp,
                        last_notified=store.last_notified(),
                        mailed=request.query_params.get("mailed"), mail_error=request.session.pop("mail_error", None))

    @app.post("/schedules/test-email")
    def test_email(request: Request):
        error = c.notifier.send_test(who(request))
        if error:
            request.session["mail_error"] = error
            return see_other("/schedules#email")
        return see_other("/schedules?mailed=1#email")

    @app.get("/schedules/new", response_class=HTMLResponse)
    def new_schedule(request: Request):
        q = request.query_params
        form = read_form(q)
        t = c.run_templates.get(int(form["template"])) if form["template"] else None
        if t:
            form = from_template(t, q, form)
            form["copy_from"] = str(t.id)  # its secrets come along
            form["kept"] = lf.kept_secrets(form, t)
        else:
            c.default_credentials(form, q)
        form["template"] = ""
        form["template_name"] = t.name if t else ""
        form["name"] = q.get("name", "")
        form["cron"] = q.get("cron", "0 3 * * *")
        form["notify"] = "problems"
        return schedule_page(request, form)

    @app.get("/schedules/when", response_class=HTMLResponse)
    def schedule_when(request: Request, cron: str = ""):
        return c.render(request, "_schedule_when.html", **when_context(cron))

    async def save_schedule(request: Request, sid: int | None):
        data = await request.form()
        form = read_form(data)
        form["diff"] = data.get("diff") == "1"
        form["name"] = data.get("name", "")
        form["cron"] = data.get("cron", "")
        form["notify"] = data.get("notify", "problems")
        form["template_name"] = str(data.get("template_name") or "")[:64]
        sched = schedules.get(sid) if sid else None
        if sid and not sched:
            return see_other("/schedules")
        copy_from = str(data.get("copy_from") or "")
        source = sched or (c.run_templates.get(int(copy_from)) if copy_from.isdigit() else None)
        form["copy_from"] = copy_from if not sched else ""
        known = lf.known(form)
        form["kept"] = lf.kept_secrets(form, source)
        if not known:
            return schedule_page(request, form, sched, form_error="Choose one of the playbooks listed.", status=400)
        if problem := c.pick_credentials(form)[1]:
            return schedule_page(request, form, sched, status=400, form_error=problem)
        inv_repo = c.chosen_inventory(form)
        if inv_repo is None:
            return schedule_page(request, form, sched, status=400, form_error="Choose the inventory to run against.")
        pv = lf.preview_for(form["playbook"], form["target"], inv_repo)
        if pv.error or not pv.hosts:
            return schedule_page(request, form, sched, status=400,
                                 form_error="The targets match no hosts, so every run would fail. Change them first.")
        prompt_vals, problem = lf.vars_for(form, form["kept"])
        if problem:
            return schedule_page(request, form, sched, status=400, form_error=problem)
        pb = c.ws.find(form["playbook"])
        form.update(prompt_vars=prompt_vals, inventory_id=inv_repo.id, enabled=sched.enabled if sched else True,
                    playbook_path=pb.path, repo_id=pb.repo.id)
        try:
            saved = schedules.save(form, who(request), sid)
        except ScheduleInvalid as e:
            return schedule_page(request, form, sched, errors=e.errors, status=400)
        return see_other(f"/schedules/{saved.id}?saved=1")

    @app.post("/schedules")
    async def create_schedule(request: Request):
        return await save_schedule(request, None)

    @app.get("/schedules/{sid}", response_class=HTMLResponse)
    def show_schedule(request: Request, sid: int):
        sched = schedules.get(sid)
        if not sched:
            return see_other("/schedules")
        q = request.query_params
        flash = None
        if q.get("saved"):
            flash = f"Saved. Next run: {when(sched.next_run_at)}." if sched.enabled else "Saved. It’s paused, so nothing runs."
        elif q.get("paused"):
            flash = "Paused. Nothing runs until you resume it."
        elif q.get("resumed"):
            flash = f"Resumed. Next run: {when(sched.next_run_at)}."
        form = {**launcher_form(sched), "name": sched.name, "cron": sched.cron, "notify": sched.notify,
                "template_name": sched.template_name, "kept": sched.prompt_vars}
        return schedule_page(request, form, sched, flash=flash)

    @app.post("/schedules/{sid}")
    async def update_schedule(request: Request, sid: int):
        return await save_schedule(request, sid)

    @app.post("/schedules/{sid}/run")
    def run_schedule_now(request: Request, sid: int):
        sched = schedules.get(sid)
        if not sched:
            return see_other("/schedules")
        run = c.scheduler.fire(sched, by=who(request))
        return see_other(f"/runs/{run.id}")

    @app.post("/schedules/{sid}/pause")
    def pause_schedule(request: Request, sid: int):
        schedules.set_enabled(sid, False, who(request))
        return see_other(f"/schedules/{sid}?paused=1")

    @app.post("/schedules/{sid}/resume")
    def resume_schedule(request: Request, sid: int):
        schedules.set_enabled(sid, True, who(request))
        return see_other(f"/schedules/{sid}?resumed=1")

    @app.post("/schedules/{sid}/delete")
    def delete_schedule(sid: int):
        sched = schedules.get(sid)
        if sched:
            schedules.delete(sid)
        return see_other(f"/schedules?deleted={sched.name if sched else ''}")
