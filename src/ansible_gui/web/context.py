"""What every group of routes shares: the services, rendering, and the inventory and credentials a form picked."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import auth
from ..config import Settings
from ..credentials.store import KINDS, PER_RUN, CredentialStore
from ..facts import FactStore
from ..inventory.service import Inventories
from ..keys import Keys
from ..notify import Notifier
from ..repos.store import RepoStore
from ..repos.workspace import Workspace
from ..runs.executor import Executor
from ..runs.schedules import Scheduler, ScheduleStore
from ..runs.store import RunStore
from ..runs.templates import TemplateStore

ACCOUNT_SIDE = ("account",)  # listed under Accounts; the rest are Secrets


def cred_list(kind: str) -> str:
    return "/credentials" if kind in ACCOUNT_SIDE else "/credentials/secrets"


def who(request: Request) -> str:
    return auth.display_name(auth.current_user(request))


def see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def cred_ref(cred) -> dict:
    """A credential as a run, schedule or template records it."""
    ref = {"id": cred.id, "name": cred.name}
    if cred.kind == "account":
        ref["user"] = cred.meta.get("username", "")
    return ref


def digits(src, key: str) -> str:
    """A form or query value that must be a number (an id), else ""."""
    value = str(src.get(key) or "")
    return value if value.isdigit() else ""


@dataclass
class Ctx:
    settings: Settings
    templates: Jinja2Templates
    keys: Keys
    store: RunStore
    creds: CredentialStore
    repos: RepoStore
    ws: Workspace
    invs: Inventories
    facts: FactStore
    executor: Executor
    schedules: ScheduleStore
    run_templates: TemplateStore
    notifier: Notifier
    scheduler: Scheduler

    def render(self, request: Request, template: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        active = sum(1 for r in self.store.recent(20) if not r.finished)
        return self.templates.TemplateResponse(
            request, template,
            {"settings": self.settings, "active_runs": active, "user": auth.current_user(request), **ctx},
            status_code=status,
        )

    def inventory_of(self, inv_repo):
        """The parsed inventory of an inventory repository, or None if it isn't chosen or didn't load."""
        state = self.invs.get(inv_repo.id)[1] if inv_repo else None
        return state.inventory if state else None

    def pull_all(self, role: str) -> list[tuple[Any, str | None]]:
        """Pull every git repository with this role, now. A running run is unaffected: it keeps its commits."""
        found = self.ws.inventory_repos() if role == "inventory" else self.ws.playbook_repos()
        return [(r, self.ws.sync(r)) for r in found if not r.local]

    def chosen_inventory(self, form: dict, w=None):
        """The form's inventory: the one asked for, or the only one there is."""
        w = w if w is not None else self.ws
        inv = w.inventory_repo(int(form["inventory"])) if form.get("inventory", "").lstrip("-").isdigit() else None
        if inv is None and len(w.inventory_repos()) == 1:
            inv = w.inventory_repos()[0]
        form["inventory"] = str(inv.id) if inv else ""
        return inv

    def default_credentials(self, form: dict, given) -> None:
        for kind in PER_RUN:
            if kind not in given:
                default = self.creds.default(kind)
                form[kind] = str(default.id) if default else ""

    def pick_credentials(self, form: dict) -> tuple[dict, str | None]:
        """The credentials a form picked, as a run stores them, or the reason one can't be used."""
        chosen: dict = {}
        for kind in PER_RUN:
            if not form[kind]:
                continue
            cred = self.creds.get(int(form[kind])) if form[kind].isdigit() else None
            if not cred or cred.kind != kind:
                return {}, f"That {KINDS[kind].lower()} no longer exists. Choose another."
            chosen[kind] = cred_ref(cred)
        # Only the environment secrets ticked: a run gets no other.
        chosen["env_secret"] = []
        for cid in form.get("env_secret") or []:
            cred = self.creds.get(int(cid)) if str(cid).isdigit() else None
            if not cred or cred.kind != "env_secret":
                return {}, ("An environment secret ticked here was deleted. Check what is ticked under More "
                            "options, then try again.")
            chosen["env_secret"].append({"id": cred.id, "name": cred.name, "env": cred.meta.get("env")})
        chosen["env_secret"].sort(key=lambda e: str(e["env"]))
        return chosen, None

    def credential_choices(self) -> dict:
        """What a launcher's credential pickers offer."""
        return {"cred_choices": {kind: self.creds.by_kind(kind) for kind in PER_RUN}, "kinds": KINDS,
                "env_secrets": self.creds.by_kind("env_secret")}

    @staticmethod
    def target_suggestions(inv) -> dict:
        """What the Targets box offers: every group that reaches a host, but all (which the box adds, last),
        with how many it reaches through its children too, and every host."""
        if not inv:
            return {"hosts": [], "groups": [], "group_sizes": {}}
        sizes = {name: len(g.all_hosts) for name, g in inv.groups.items()}
        return {"hosts": sorted(inv.hosts), "groups": sorted(g for g in inv.groups if g != "all" and sizes[g]),
                "group_sizes": sizes}
