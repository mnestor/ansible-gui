"""Repositories: the inventory and playbook repositories, pulling them, and the ansible.cfg report."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response

from .. import ansible_config
from ..repos import git as gitsync
from ..repos.store import Invalid as RepoInvalid
from .context import Ctx, see_other, who


def register(app: FastAPI, c: Ctx) -> None:
    repos, ws, creds = c.repos, c.ws, c.creds

    def repo_users(repo) -> list:
        if repo.role != "playbooks":
            return []
        return [sc for sc in c.schedules.all() if sc.repo_id == repo.id]

    def reload_if_inventory(repo) -> None:
        if repo.role == "inventory":
            c.invs.reload(repo.id)

    def sign_in(url: str, picked, error: str | None = None) -> dict:
        """What the repository form's "Sign in with" offers for a clone URL: the git tokens for HTTPS, the SSH
        keys for SSH, nothing for a path on this server, and both while the URL doesn't say which."""
        url, picked = (url or "").strip(), str(picked or "")
        kind = ("git_token" if gitsync.is_https(url) else "ssh_key" if gitsync.is_ssh(url)
                else "none" if url.startswith(("/", "file://")) else "")
        tokens, ssh_keys = creds.by_kind("git_token"), creds.by_kind("ssh_key")
        there = {str(cred.id) for cred in tokens + ssh_keys}
        return {"signin": {"kind": kind, "picked": picked, "deleted": bool(picked) and picked not in there,
                           "error": error},
                "git_tokens": tokens, "ssh_keys": ssh_keys}

    def sign_in_problem(form: dict) -> str | None:
        """Why the credential picked can't sign in to the URL given, if it can't."""
        cred = creds.get(int(form["ssh_key_id"])) if form["ssh_key_id"].isdigit() else None
        url = form["url"].strip()
        want = "git_token" if gitsync.is_https(url) else "ssh_key"
        if not cred:
            return "That credential no longer exists. Choose another."
        if cred.kind != want:
            return ("An HTTPS URL signs in with a git token." if want == "git_token"
                    else "An SSH URL signs in with an SSH key.") + " Pick one of those, or change the URL."
        if want == "git_token" and not url.startswith("https://"):
            return "A git token is only sent over https://, never unencrypted. Use the https:// URL."
        return None

    def repo_form(request: Request, repo=None, values: dict | None = None, errors: dict | None = None,
                  status: int = 200) -> HTMLResponse:
        values, errors = values or {}, errors or {}
        return c.render(request, "repo_form.html", status, section="repos", repo=repo, values=values, errors=errors,
                        used_by=repo_users(repo) if repo else [],
                        **sign_in(values.get("url") or "", values.get("ssh_key_id"), errors.get("ssh_key_id")))

    @app.get("/repos", response_class=HTMLResponse)
    def repos_page(request: Request):
        q = request.query_params
        busy = q.get("busy_run", "")
        return c.render(request, "repos.html", section="repos", repos=repos.all(),
                        inventories=ws.inventory_repos(), playbook_repos=ws.playbook_repos(),
                        ssh_keys={cred.id: cred for cred in creds.all()},
                        saved=q.get("saved"), pulled=q.get("pulled"), deleted=q.get("deleted"),
                        kept=q.get("kept"), busy_run=int(busy) if busy.isdigit() else None, pulling=ws.pulling())

    @app.get("/repos/pulling")
    def repos_pulling(ids: str = ""):
        """Asked every 2 s by the Repositories page while a pull started there is going: nothing to show until
        one ends (or another starts), then the page reloads once, for the commit or the error."""
        changed = ids != ",".join(str(i) for i in sorted(ws.pulling()))
        return Response(status_code=204, headers={"HX-Refresh": "true"} if changed else None)

    @app.get("/repos/sign-in", response_class=HTMLResponse)
    def repo_sign_in(request: Request, url: str = "", ssh_key_id: str = ""):
        return c.render(request, "_repo_signin.html", section="repos", **sign_in(url, ssh_key_id))

    @app.get("/repos/new", response_class=HTMLResponse)
    def new_repo(request: Request, role: str = ""):
        has_inv = any(r.role == "inventory" for r in repos.all())
        role = role if role in ("inventory", "playbooks") else ("playbooks" if has_inv else "inventory")
        return repo_form(request, values={"role": role, "branch": "main",
                                          "paths": "inventory/hosts.yml" if role == "inventory" else ""})

    @app.get("/repos/{rid}/ansible", response_class=HTMLResponse)
    def repo_ansible(request: Request, rid: int):
        repo = ws.playbook_repo(rid)
        if not repo:
            return see_other("/repos")
        found = (ansible_config.report(repo.run_dir, repo.path, ws.ansible_env(repo), ws.runner)
                 if repo.run_dir.is_dir() else None)
        return c.render(request, "ansible_config.html", section="repos", repo=repo, report=found)

    @app.get("/repos/{rid}", response_class=HTMLResponse)
    def edit_repo(request: Request, rid: int):
        repo = repos.get(rid)
        if not repo:
            return see_other("/repos")
        return repo_form(request, repo, values=vars(repo))

    async def save_repo(request: Request, rid: int | None):
        data = await request.form()
        form = {k: data.get(k, "") for k in ("name", "role", "url", "branch", "ssh_key_id", "paths", "edit_url", "forge",
                                             "requirements")}
        if form["ssh_key_id"] and (problem := sign_in_problem(form)):
            return repo_form(request, repos.get(rid) if rid else None, form, {"ssh_key_id": problem}, status=400)
        try:
            repo = repos.save(form, who(request), rid)
        except RepoInvalid as e:
            return repo_form(request, repos.get(rid) if rid else None, form, e.errors, status=400)
        # A first pull right away, so a wrong URL or key shows up now, not at 03:00. In the background: a big
        # clone takes minutes, and this request would hold the whole server until it was done.
        ws.sync_in_background(repo, reload_if_inventory)
        return see_other(f"/repos?saved={repo.id}")

    @app.post("/repos")
    async def create_repo(request: Request):
        return await save_repo(request, None)

    @app.post("/repos/{rid}")
    async def update_repo(request: Request, rid: int):
        return await save_repo(request, rid)

    @app.post("/repos/{rid}/pull")
    def pull_repo(rid: int):
        repo = repos.get(rid)
        if repo:
            ws.sync_in_background(repo, reload_if_inventory)
        return see_other(f"/repos?pulled={rid}")

    @app.post("/repos/{rid}/delete")
    def delete_repo(rid: int):
        repo = repos.get(rid)
        if repo and (busy := ws.user(rid)):  # its files would go from under the playbook
            return see_other(f"/repos?kept={rid}&busy_run={busy}")
        if repo and rid in ws.pulling():  # the pull would write its clone back after it was removed
            return see_other(f"/repos?kept={rid}")
        if repo:
            repos.delete(rid)
            ws.remove(repo)
            reload_if_inventory(repo)
        return see_other(f"/repos?deleted={repo.name if repo else ''}")
