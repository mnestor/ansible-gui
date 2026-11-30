"""Starting runs: the playbook list, the launcher and its live preview, ad hoc commands. Then a run's own page."""

from __future__ import annotations

import dataclasses
import re
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from ..credentials.store import PER_RUN
from ..runs import logview, playbooks
from ..runs.store import Run
from .context import Ctx, see_other, who
from .launcher import Launcher, from_template, read_form, saved_secrets, ticked_env_secrets, verbosity

MODULE_NAME = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*){0,2}$")
COMMON_MODULES = ["ansible.builtin.shell", "ansible.builtin.command", "ansible.builtin.ping", "ansible.builtin.setup",
                  "ansible.builtin.package", "ansible.builtin.service", "ansible.builtin.systemd_service",
                  "ansible.builtin.reboot"]


def read_command(src) -> dict:
    return {"target": (src.get("target") or "").strip(),
            "module": (src.get("module") or "").strip() or "ansible.builtin.shell",
            "args": (src.get("args") or "").strip(), "become": src.get("become") == "1",
            "verbosity": verbosity(src),
            "inventory": str(src.get("inventory") or ""), **{kind: str(src.get(kind) or "") for kind in PER_RUN},
            "env_secret": ticked_env_secrets(src)}


def register(app: FastAPI, c: Ctx, lf: Launcher) -> None:
    store, ws, run_templates = c.store, c.ws, c.run_templates

    def launcher(request: Request, form: dict, form_error: str | None = None, status: int = 200) -> HTMLResponse:
        return c.render(request, "run_new.html", status, section="runs", form_error=form_error, purpose="run",
                        **lf.form_context(form))

    @app.get("/runs", response_class=HTMLResponse)
    def runs(request: Request):
        return c.render(request, "runs.html", section="runs", runs=store.recent())

    @app.get("/runs/playbooks", response_class=HTMLResponse)
    def playbook_list(request: Request):
        """Every playbook, with what it is for: its top comment, else its roles' descriptions, else its plays."""
        books = ws.discover()
        by_book: dict[str, list] = {}
        for t in run_templates.all():
            by_book.setdefault(ws.canonical(f"{t.repo_id}:{t.playbook}"), []).append(t)
        # Under a heading per repository, in the repositories' own order: a row then says only its path.
        by_repo = [(repo, [b for b in books if b.repo.id == repo.id]) for repo in ws.playbook_repos()]
        return c.render(request, "playbooks.html", section="runs", playbooks=books,
                        about=lf.playbook_summaries(books), templates_by=by_book,
                        by_repo=[(repo, some) for repo, some in by_repo if some],
                        git_repos=[r for r in ws.playbook_repos() if not r.local],
                        pulled=request.query_params.get("pulled"))

    @app.post("/runs/playbooks/pull")
    def pull_playbooks():
        c.pull_all("playbooks")
        return see_other(f"/runs/playbooks?pulled={datetime.now().strftime('%H:%M:%S')}")

    @app.get("/runs/new", response_class=HTMLResponse)
    def new_run(request: Request):
        q = request.query_params
        form = read_form(q)
        t = run_templates.get(int(form["template"])) if form["template"] else None
        if t:
            return launcher(request, {**from_template(t, q, form), "template": str(t.id)})
        form["template"] = ""
        c.default_credentials(form, q)
        return launcher(request, form)

    @app.get("/runs/preview", response_class=HTMLResponse)
    def run_preview(request: Request):
        q = request.query_params
        form = read_form(q)
        form["diff"] = q.get("diff") == "1"
        w, _ = lf.view_for(form)
        if not lf.known(form, w):
            form["playbook"] = ""
        prompts, _ = lf.prompts_for(form["playbook"], w)
        return c.render(request, "_run_preview.html", section="runs", form=form, form_error=None, oob=True,
                        purpose=q.get("purpose", "run"), editing=q.get("editing") == "1",
                        **lf.checked(form, w, prompts))

    @app.get("/runs/vars", response_class=HTMLResponse)
    def run_vars(request: Request):
        """The prompt fields, redrawn when the playbook changes. Answers to names both playbooks share stay."""
        q = request.query_params
        form = read_form(q)
        w, _ = lf.view_for(form)
        form["playbook"] = w.canonical(form["playbook"])
        prompts, bare_roles = lf.prompts_for(form["playbook"], w)
        lf.switch_view(form, prompts)
        form["answers"] = lf.form_answers(form, prompts)
        kind, _, ref = str(q.get("kept_from") or "").partition(":")
        source = None
        if ref.isdigit() and kind == "template":
            source = run_templates.get(int(ref))
        elif ref.isdigit() and kind == "schedule":
            source = c.schedules.get(int(ref))
        inv_repo = c.chosen_inventory(form, w)
        _, notes = lf.inventory_notes(prompts, lf.preview_for(form["playbook"], form["target"], inv_repo, w).hosts,
                                      inv_repo, lf.run_sets(form, prompts)[0])
        return c.render(request, "_run_vars.html", form=form, prompts=prompts, bare_roles=bare_roles, notes=notes,
                        kept_from=q.get("kept_from", ""), saved_secrets=saved_secrets(lf.kept_secrets(form, source)))

    @app.post("/runs")
    async def start_run(request: Request):
        data = await request.form()
        form = read_form(data)
        form["diff"] = data.get("diff") == "1"
        w, problem = lf.view_for(form)
        if problem:
            return launcher(request, form, problem, status=409)
        if not lf.known(form, w):
            return launcher(request, form, "Choose one of the playbooks listed.", status=400)
        inv_repo = c.chosen_inventory(form, w)
        if inv_repo is None:
            return launcher(request, form, "Choose the inventory to run against.", status=400)
        pv = lf.preview_for(form["playbook"], form["target"], inv_repo, w)
        if pv.error or not pv.hosts:
            return launcher(request, form, "Nothing to run: the targets match no hosts.", status=400)
        expected = sorted(data.getlist("expected"))
        if expected and expected != sorted(pv.hosts):
            return launcher(
                request, form,
                f"The targets changed since the preview: they now match {len(pv.hosts)} host(s). "
                "Check the list below, then run again.",
                status=409,
            )
        chosen, problem = c.pick_credentials(form)
        if problem:
            return launcher(request, form, problem, 400)
        template, changes = lf.template_changes(form)
        form.update(lf.effective(form, lf.prompts_for(form["playbook"], w)[0]))  # split by the commits that run
        prompt_vals, problem = lf.vars_for(form, lf.kept_secrets(form))
        if problem:
            return launcher(request, form, problem, 400)
        pb = w.find(form["playbook"])
        same = store.get(int(form["same"])) if form["same"] else None
        if same and pb.repo.id != same.repo_id:  # another repository's playbook: nothing of the earlier run's applies
            same = None
        run = store.create(
            playbook=pb.path, repo_id=pb.repo.id,
            same_as=same.id if same else None, commit_sha=same.commit_sha if same else None,
            inventory_commit=same.inventory_commit if same and inv_repo.id == same.inventory_id
            and inv_repo.last_commit == same.inventory_commit else None,
            target=form["target"], tags=form["tags"], skip_tags=form["skip_tags"],
            check_mode=form["mode"] != "apply", diff=form["diff"], verbosity=form["verbosity"],
            expected_hosts=pv.hosts, trigger=who(request), credentials=chosen,
            inventory_id=inv_repo.id,
            template_id=template.id if template else None, template_name=template.name if template else "",
            template_changes=[f"{ch['label']}: {ch['was']} → {ch['now']}" for ch in changes],
            prompt_vars=prompt_vals, extra_vars=form["extra_vars"],
        )
        c.executor.submit(run.id)
        return see_other(f"/runs/{run.id}")

    # --- ad hoc commands ------------------------------------------------------------
    def command_hosts(form: dict) -> playbooks.Preview:
        """Which hosts the command would reach. It runs with the first playbook repository's ansible.cfg and the
        group_vars next to its playbooks, as Gather facts does; without a playbook repository, from the top of
        the inventory's own."""
        inv = c.chosen_inventory(form)
        if not form["target"]:
            return playbooks.Preview()
        if inv is None:
            return playbooks.Preview(error="Choose the inventory to run against.")
        repo = ws.command_repo(inv)
        opts = dataclasses.replace(ws.run_opts(repo, inv),
                                   playbook_dir=str((repo.path / repo.playbook_dir).resolve()))
        return playbooks.list_hosts(opts, form["target"])

    def command_page(request: Request, form: dict, form_error: str | None = None, status: int = 200) -> HTMLResponse:
        pv = command_hosts(form)
        inv_repo = ws.inventory_repo(int(form["inventory"])) if form["inventory"].isdigit() else None
        return c.render(request, "run_command.html", status, section="runs", form=form, form_error=form_error,
                        preview=pv, inventories=ws.inventory_repos(), modules=COMMON_MODULES,
                        has_playbook_repo=bool(ws.playbook_repos()), **c.credential_choices(),
                        **c.target_suggestions(c.inventory_of(inv_repo)))

    @app.get("/runs/command", response_class=HTMLResponse)
    def new_command(request: Request):
        form = read_command(request.query_params)
        c.default_credentials(form, request.query_params)
        return command_page(request, form)

    @app.get("/runs/command/preview", response_class=HTMLResponse)
    def command_preview(request: Request):
        form = read_command(request.query_params)
        return c.render(request, "_command_preview.html", section="runs", form=form, form_error=None,
                        preview=command_hosts(form))

    @app.post("/runs/command")
    async def start_command(request: Request):
        data = await request.form()
        form = read_command(data)
        if not MODULE_NAME.match(form["module"]):
            return command_page(request, form, "Name a module, like ansible.builtin.shell or ansible.builtin.ping.", 400)
        if len(form["args"]) > 4000:
            return command_page(request, form, "The arguments are over 4000 characters. Put that in a playbook.", 400)
        pv = command_hosts(form)
        if pv.error or not pv.hosts:
            return command_page(request, form, pv.error or "Nothing to run: the targets match no hosts.", 400)
        if sorted(data.getlist("expected")) != sorted(pv.hosts):
            return command_page(request, form, f"The targets now match {len(pv.hosts)} host(s), not the ones listed "
                                "when you clicked. Check the list below, then run again.", 409)
        chosen, problem = c.pick_credentials(form)
        if problem:
            return command_page(request, form, problem, 400)
        run = store.create(kind="command", playbook="", module=form["module"], module_args=form["args"],
                           become=form["become"], repo_id=ws.command_repo(c.chosen_inventory(form)).id,
                           target=form["target"], tags="", skip_tags="", check_mode=False, diff=False,
                           verbosity=form["verbosity"], expected_hosts=pv.hosts, trigger=who(request),
                           credentials=chosen, inventory_id=int(form["inventory"]))
        c.executor.submit(run.id)
        return see_other(f"/runs/{run.id}")


def register_pages(app: FastAPI, c: Ctx) -> None:
    """A run's own page. Registered after every other /runs/... route, which {run_id} would otherwise catch."""
    store, executor = c.store, c.executor

    def run_context(run: Run, offset: int) -> dict:
        live = executor.live_stats(run.id)
        stats = run.host_stats if run.finished else (live or {h: {} for h in run.expected_hosts})
        stats = {h: {k: s.get(k, 0) for k in ("ok", "changed", "failed", "unreachable", "skipped")}
                 for h, s in stats.items()}
        return {"run": run, "stats": stats, "queue_position": executor.queue_position(run.id), "log_offset": offset}

    def read_log(run_id: int, offset: int = 0) -> tuple[str, int]:
        path = store.log_path(run_id)
        if not path.exists():
            return "", offset
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
        # Only hand out whole lines, so a half-written line is not split in two.
        cut = data.rfind(b"\n") + 1
        return data[:cut].decode("utf-8", "replace"), offset + cut

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: int):
        run = store.get(run_id)
        if not run:
            return c.render(request, "run_missing.html", status=404, section="runs", run_id=run_id)
        text, offset = read_log(run_id)
        log_html, log_state = logview.render(text)
        return c.render(request, "run.html", section="runs", log_html=log_html, log_state=log_state,
                        **run_context(run, offset))

    @app.get("/runs/{run_id}/live", response_class=HTMLResponse)
    def run_live(request: Request, run_id: int, offset: int = 0, state: str = ""):
        run = store.get(run_id)
        if not run:
            return HTMLResponse("", status_code=404)
        chunk, offset = read_log(run_id, offset)
        chunk, state = logview.render(chunk, state)  # coloured on from where the page's last piece ended
        resp = c.render(request, "_run_live.html", section="runs", chunk=chunk, log_state=state,
                        **run_context(run, offset))
        if run.finished:
            resp.headers["HX-Refresh"] = "true"  # reload once for the final actions and full log
        return resp

    @app.get("/runs/{run_id}/log.txt")
    def run_log(run_id: int):
        path = store.log_path(run_id)
        if not store.get(run_id) or not path.exists():
            return PlainTextResponse("No output for this run.", status_code=404)
        return FileResponse(path, media_type="text/plain", filename=f"run-{run_id}.log")

    @app.post("/runs/{run_id}/cancel")
    def cancel(run_id: int):
        executor.cancel(run_id)
        return see_other(f"/runs/{run_id}")
