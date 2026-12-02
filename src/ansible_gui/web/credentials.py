"""Credentials: accounts, secrets, and the SSH settings (ssh_config, known hosts)."""

from __future__ import annotations

import contextlib

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ..credentials import ssh as sshtools
from ..credentials.store import KINDS, Invalid, picked_ids
from ..inventory.attribution import edit_url
from ..inventory.model import Layer
from .context import ACCOUNT_SIDE, Ctx, cred_list, see_other, who


def register(app: FastAPI, c: Ctx) -> None:
    settings, creds = c.settings, c.creds

    def ssh_config_panel() -> dict:
        path = settings.ssh_config
        panel: dict = {"path": path, "exists": bool(path and path.is_file()), "text": None, "edit": None}
        if panel["exists"]:
            try:
                panel["text"] = path.read_text(errors="replace")[:20000]
            except OSError as e:
                panel["error"] = str(e)
            if settings.project_dir:
                with contextlib.suppress(ValueError):  # ssh_config lives outside the project
                    rel = path.relative_to(settings.project_dir)
                    panel["rel"] = str(rel)
                    panel["edit"] = edit_url(settings.edit_url, Layer(kind="unknown", path=str(rel)))
        panel["overridden_on"] = sorted({
            h.name for _, data in c.invs.loaded() for h in data.hosts.values()
            if any(v.name in ("ansible_ssh_common_args", "ansible_ssh_args") for v in h.vars)
        })
        return panel

    def credentials_page(request: Request, view: str = "accounts") -> HTMLResponse:
        q = request.query_params
        everything = creds.all()
        if view == "accounts":
            items = [cred for cred in everything if cred.kind == "account"]
        else:
            order = list(KINDS)
            items = sorted((cred for cred in everything if cred.kind not in ACCOUNT_SIDE),
                           key=lambda cred: (order.index(cred.kind), cred.name.lower()))
        users: dict[int, int] = {}
        for owner in [*c.schedules.all(), *c.run_templates.all()]:
            for cid in picked_ids(owner.credentials):
                users[cid] = users.get(cid, 0) + 1
        used_by_repo: dict[int, list] = {}
        for r in c.repos.all():
            if r.ssh_key_id:
                used_by_repo.setdefault(r.ssh_key_id, []).append(r)
        key_accounts: dict[int, list] = {}
        for a in everything:
            if a.kind == "account" and a.meta.get("ssh_key_id"):
                key_accounts.setdefault(a.meta["ssh_key_id"], []).append(a)
        return c.render(request, "credentials.html", section="credentials", view=view, items=items, kinds=KINDS,
                        token_repos=used_by_repo, key_accounts=key_accounts, saved=q.get("saved"),
                        deleted=q.get("deleted"), key_file=c.keys.generated_at, users=users)

    def ssh_page(request: Request, hosts_text: str | None = None, hosts_error: str | None = None,
                 status: int = 200) -> HTMLResponse:
        q = request.query_params
        host_keys = {"mode": settings.ssh_host_key_checking, "count": sshtools.known_hosts_count(settings.data_dir),
                     "path": sshtools.known_hosts_path(settings.data_dir), "error": hosts_error,
                     "text": sshtools.read_known_hosts(settings.data_dir) if hosts_text is None else hosts_text,
                     "saved": q.get("hosts") if q.get("hosts", "").isdigit() else None}
        return c.render(request, "credentials_ssh.html", status, section="credentials",
                        ssh_panel=ssh_config_panel(), host_keys=host_keys)

    @app.get("/credentials", response_class=HTMLResponse)
    def credentials(request: Request):
        return credentials_page(request)

    @app.get("/credentials/secrets", response_class=HTMLResponse)
    def credential_secrets(request: Request):
        return credentials_page(request, "secrets")

    @app.get("/credentials/ssh", response_class=HTMLResponse)
    def credential_ssh(request: Request):
        return ssh_page(request)

    @app.post("/credentials/known-hosts")
    async def save_known_hosts(request: Request):
        text = str((await request.form()).get("known_hosts", ""))
        try:
            count = sshtools.save_known_hosts(settings.data_dir, text)
        except sshtools.InvalidKey as e:
            return ssh_page(request, hosts_text=text, hosts_error=str(e), status=400)
        return see_other(f"/credentials/ssh?hosts={count}#known-hosts")

    def cred_form(request: Request, kind: str, cred=None, values: dict | None = None,
                  errors: dict | None = None, status: int = 200) -> HTMLResponse:
        used_by = [sc for sc in c.schedules.all() if cred.id in picked_ids(sc.credentials)] if cred else []
        used_by_repos = [r for r in c.repos.all() if r.ssh_key_id == cred.id] if cred else []
        used_by_accounts = creds.accounts_using(cred.id) if cred and cred.kind == "ssh_key" else []
        return c.render(request, "credential_form.html", status, section="credentials", kind=kind, kinds=KINDS,
                        cred=cred, values=values or {}, errors=errors or {}, used_by=used_by,
                        used_by_repos=used_by_repos, used_by_accounts=used_by_accounts,
                        ssh_keys=creds.by_kind("ssh_key"))

    @app.get("/credentials/new", response_class=HTMLResponse)
    def new_credential(request: Request, kind: str = "ssh_key"):
        kind = kind if kind in KINDS else "ssh_key"
        return cred_form(request, kind, values={"is_default": not creds.by_kind(kind)})

    @app.get("/credentials/{cred_id}", response_class=HTMLResponse)
    def edit_credential(request: Request, cred_id: int):
        cred = creds.get(cred_id)
        if not cred:
            return see_other("/credentials")
        return cred_form(request, cred.kind, cred, values={
            "name": cred.name, "is_default": cred.is_default, "env": cred.meta.get("env", ""),
            "username": cred.meta.get("username", ""), "ssh_key_id": cred.meta.get("ssh_key_id") or "",
            "ssoossh_server": (cred.meta.get("ssoossh") or {}).get("server", "")})

    async def save_credential(request: Request, cred_id: int | None):
        data = await request.form()
        kind = data.get("kind", "")
        values = {k: data.get(k, "") for k in ("private_key", "certificate", "password", "env", "value", "username",
                                                "token", "become_password", "ssh_key_id", "ssoossh_server",
                                                "ssoossh_code")}
        for flag in ("remove_certificate", "remove_become"):
            values[flag] = data.get(flag) == "1"
        is_default = data.get("is_default") == "1"
        try:
            cred = creds.save(kind=kind, name=data.get("name", ""), values=values, is_default=is_default,
                              user=who(request), cred_id=cred_id)
        except Invalid as e:
            # Secrets are never echoed back into the page; the form asks for them again.
            keep = {"name": data.get("name", ""), "is_default": is_default,
                    **{k: values[k] for k in ("env", "username", "certificate", "ssh_key_id", "ssoossh_server")}}
            return cred_form(request, kind if kind in KINDS else "ssh_key", creds.get(cred_id) if cred_id else None,
                             keep, e.errors, status=400)
        return see_other(f"{cred_list(cred.kind)}?saved={cred.id}")

    @app.post("/credentials")
    async def create_credential(request: Request):
        return await save_credential(request, None)

    @app.post("/credentials/{cred_id}")
    async def update_credential(request: Request, cred_id: int):
        return await save_credential(request, cred_id)

    @app.post("/credentials/{cred_id}/delete")
    def delete_credential(cred_id: int):
        cred = creds.get(cred_id)
        if cred:
            creds.delete(cred_id)
        return see_other(f"{cred_list(cred.kind if cred else 'account')}?deleted={cred.name if cred else ''}")
