"""Run templates: a saved launcher form with a name."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ..runs.templates import Invalid as TemplateInvalid
from .context import Ctx, see_other, who
from .launcher import Launcher, read_form


def register(app: FastAPI, c: Ctx, lf: Launcher) -> None:
    run_templates = c.run_templates

    def template_page(request: Request, form: dict, tmpl=None, errors: dict | None = None,
                      form_error: str | None = None, flash: str | None = None, status: int = 200) -> HTMLResponse:
        form["template"] = ""  # the form edits the template; nothing to compare it with
        return c.render(request, "template_form.html", status, section="runs", tmpl=tmpl, errors=errors or {},
                        form_error=form_error, flash=flash, purpose="template", editing=bool(tmpl),
                        **lf.form_context(form))

    @app.get("/runs/templates", response_class=HTMLResponse)
    def template_list(request: Request):
        return c.render(request, "templates.html", section="runs", templates_=run_templates.all(),
                        deleted=request.query_params.get("deleted"))

    @app.get("/runs/templates/new", response_class=HTMLResponse)
    def new_template(request: Request):
        q = request.query_params
        form = read_form(q)
        c.default_credentials(form, q)  # only the kinds the link leaves out: Save as template… sends all, None included
        form["name"], form["note"] = q.get("name", ""), q.get("note", "")
        return template_page(request, form)

    @app.get("/runs/templates/{tid}", response_class=HTMLResponse)
    def show_template(request: Request, tid: int):
        t = run_templates.get(tid)
        if not t:
            return see_other("/runs/templates")
        form = {**t.as_form(), "name": t.name, "note": t.note, "kept": t.prompt_vars}
        return template_page(request, form, t, flash="Saved." if request.query_params.get("saved") else None)

    async def save_template(request: Request, tid: int | None):
        data = await request.form()
        form = read_form(data)
        form["diff"] = data.get("diff") == "1"
        form["name"], form["note"] = str(data.get("name") or ""), str(data.get("note") or "")
        tmpl = run_templates.get(tid) if tid else None
        if tid and not tmpl:
            return see_other("/runs/templates")
        form["kept"] = None
        if not lf.known(form):
            return template_page(request, form, tmpl, form_error="Choose one of the playbooks listed.", status=400)
        if problem := c.pick_credentials(form)[1]:
            return template_page(request, form, tmpl, form_error=problem, status=400)
        inv_repo = c.chosen_inventory(form)
        if inv_repo is None:
            return template_page(request, form, tmpl, form_error="Choose the inventory to run against.", status=400)
        form["kept"] = lf.kept_secrets(form, tmpl)
        prompt_vals, problem = lf.vars_for(form, form["kept"])
        if problem:
            return template_page(request, form, tmpl, form_error=problem, status=400)
        pb = c.ws.find(form["playbook"])
        form.update(playbook_path=pb.path, repo_id=pb.repo.id, inventory_id=inv_repo.id, prompt_vars=prompt_vals)
        try:
            saved = run_templates.save(form, who(request), tid)
        except TemplateInvalid as e:
            return template_page(request, form, tmpl, errors=e.errors, status=400)
        return see_other(f"/runs/templates/{saved.id}?saved=1")

    @app.post("/runs/templates")
    async def create_template(request: Request):
        return await save_template(request, None)

    @app.post("/runs/templates/{tid}")
    async def update_template(request: Request, tid: int):
        return await save_template(request, tid)

    @app.post("/runs/templates/{tid}/delete")
    def delete_template(tid: int):
        t = run_templates.get(tid)
        if t:
            run_templates.delete(tid)
        return see_other(f"/runs/templates?{urlencode({'deleted': t.name if t else ''})}")
