"""HTTP routes. Server-rendered pages; htmx boosts navigation and polls live runs."""

from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from .. import auth, repofiles
from ..config import LOOPBACK_HOSTS, Settings, scrub_environment
from ..credentials.store import CredentialStore
from ..facts import FactStore
from ..headers import SecurityHeaders
from ..inventory.attribution import edit_url
from ..inventory.model import by_source
from ..inventory.service import Inventories
from ..keys import Keys
from ..notify import Notifier
from ..repos import forge
from ..repos.store import RepoStore
from ..repos.workspace import Workspace
from ..runs import variables
from ..runs.executor import Executor
from ..runs.schedules import Scheduler, ScheduleStore
from ..runs.store import Retention, RunStore, host_result
from ..runs.templates import TemplateStore
from ..sessions import SessionStore
from ..worker.socket import SocketWorker
from . import credentials, inventory, repos, run_templates, runs, schedules
from .context import ACCOUNT_SIDE, Ctx, cred_list
from .launcher import Launcher
from .present import (PACKAGE as HERE, clip, command_url, lcfirst, present, rerun_hosts, rerun_url, run_tone,
                      seconds, static_url, status_label, status_tone, when, where)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    lock_down(settings.data_dir)
    store = RunStore(settings.data_dir)
    keys = Keys.load(settings.secret_key, settings.data_dir)
    creds = CredentialStore(settings.data_dir, keys.fernet)
    repo_store = RepoStore(settings.data_dir, settings.repos)
    fetcher = SocketWorker(settings.fetcher_socket, "fetcher") if settings.fetcher_socket else None
    runner = SocketWorker(settings.runner_socket, "runner") if settings.runner_socket else None
    ws = Workspace(settings, repo_store, creds, fetcher, runner)
    # With workers, the server reads repository files only where the repositories are: see repofiles.
    repofiles.confine([settings.repos, *([settings.project_dir] if settings.project_dir else [])]
                      if fetcher and runner else None)
    if any(r.last_commit and not r.path.is_dir() for r in repo_store.all()):
        threading.Thread(target=ws.restore, daemon=True, name="ansible-gui-restore").start()
    invs = Inventories(ws)
    ws.on_inventory_changed = invs.reload
    facts = FactStore(settings.data_dir)
    executor = Executor(store, ws, creds, settings.data_dir, facts=facts, run_timeout=settings.run_timeout_minutes * 60)
    sessions = SessionStore(settings.data_dir)
    if settings.run_retention_days:
        Retention(store, settings.run_retention_days)
    schedule_store = ScheduleStore(settings.data_dir)
    template_store = TemplateStore(settings.data_dir)
    # Saved before environment secrets were picked per run: each keeps the ones it got, which was all of them.
    env_secrets_now = [cred.id for cred in creds.by_kind("env_secret")]
    schedule_store.keep_earlier_env_secrets(env_secrets_now)
    template_store.keep_earlier_env_secrets(env_secrets_now)
    notifier = Notifier(settings.smtp, store, schedule_store, settings.public_url)
    executor.on_finish = notifier.run_finished
    scheduler = Scheduler(schedule_store, store, executor, creds, on_finish=notifier.run_finished)
    for run_id in store.interrupted_at_start:
        notifier.run_finished(run_id)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """On the way out (SIGTERM, docker stop): fire no more schedules, and end the run in progress with
        its playbook, ssh-agent and temp directory, so none of them outlives the server."""
        yield
        scheduler.stop()
        await run_in_threadpool(executor.shutdown)

    https = bool(settings.public_url and settings.public_url.startswith("https://"))
    # No API description either: the pages are the interface, and /openapi.json would list every route.
    app = FastAPI(title="ansible-gui", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    # Starlette runs the last-added middleware first: the session must exist before the gate looks at it.
    app.add_middleware(auth.Gate, settings=settings, sessions=sessions)
    app.add_middleware(SessionMiddleware, secret_key=keys.session_secret, session_cookie="ansible_gui",
                       max_age=12 * 3600, same_site="lax", https_only=https)
    app.add_middleware(SecurityHeaders, hsts=https)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.state.creds = creds
    app.state.templates = template_store
    app.state.notifier = notifier
    app.state.workspace = ws
    app.state.repos = repo_store
    app.state.schedules = schedule_store
    app.state.scheduler = scheduler
    app.state.executor = executor
    app.state.store = store
    app.state.facts = facts

    templates = Jinja2Templates(directory=HERE / "templates")

    def run_label(x) -> str:
        """What a run or schedule did, in a few words: the playbook, Gather facts, or the command."""
        kind = getattr(x, "kind", "playbook")
        if kind == "facts":
            return "Gather facts"
        if kind == "command":
            what = x.module.removeprefix("ansible.builtin.")
            return clip(f"{what}: {x.module_args}" if x.module_args else what, 60)
        return ws.label(x.repo_id, x.playbook)

    def inv_label(inv_id) -> str:
        inv = ws.inventory_repo(inv_id)
        return inv.name if inv else "removed inventory"

    def account_name(cid) -> str:
        cred = creds.get(cid) if cid else None
        return cred.name if cred else ""

    templates.env.globals.update(
        cred_list=cred_list,
        account_side=ACCOUNT_SIDE,
        default_account=lambda: creds.default("account"),
        account_name=account_name,
        account_key=creds.key_of,
        present=present,
        by_source=by_source,
        edit_url=lambda layer, inv=None: edit_url((inv.link_template if inv else None) or settings.edit_url, layer),
        commit_link=lambda repo, sha: repo.commit_url(sha) if repo else None,
        playbook_repo=ws.playbook_repo,
        inventory_repo=ws.inventory_repo,
        forges=forge.FORGES,
        detected_forge=lambda url: (forge.KNOWN.get((forge.web_base(url) or ("",))[0]) or ""),
        inv_label=inv_label,
        host_result=host_result,
        status_tone=status_tone,
        run_tone=run_tone,
        status_label=status_label,
        rerun_url=rerun_url,
        rerun_hosts=rerun_hosts,
        pb_label=run_label,
        command_url=command_url,
        static_url=static_url,
        shown_vars=variables.shown,
    )
    templates.env.filters.update(
        extra_names=lambda text: [str(k) for k in variables.check_freeform(text or "")[0]],
        clock=lambda dt: dt.astimezone().strftime("%H:%M:%S") if dt else "",
        stamp=lambda dt: dt.astimezone().isoformat(timespec="seconds") if dt else "",
        seconds=seconds,
        when=when,
        lcfirst=lcfirst,
        where=where,
    )

    auth.install(app, settings, templates, sessions)

    @app.get("/healthz")
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    c = Ctx(settings=settings, templates=templates, keys=keys, store=store, creds=creds, repos=repo_store, ws=ws,
            invs=invs, facts=facts, executor=executor, schedules=schedule_store, run_templates=template_store,
            notifier=notifier, scheduler=scheduler)
    lf = Launcher(c)
    inventory.register(app, c)
    runs.register(app, c, lf)
    run_templates.register(app, c, lf)
    runs.register_pages(app, c)  # after every other /runs/... route: /runs/{run_id} would catch them
    credentials.register(app, c)
    repos.register(app, c)
    schedules.register(app, c, lf)
    return app


def main() -> None:
    import uvicorn

    settings = Settings.from_env()
    host = os.environ.get("ANSIBLE_GUI_HOST", "127.0.0.1")
    port = int(os.environ.get("ANSIBLE_GUI_PORT", "8080"))
    proxies = os.environ.get("ANSIBLE_GUI_TRUSTED_PROXIES", "127.0.0.1")
    check_bind(settings, host, os.environ.get("ANSIBLE_GUI_INSECURE_NO_AUTH") == "1")
    # Everything is read: from here on no child process can see the secrets in the environment.
    scrub_environment()
    # On SIGTERM, requests still being answered get three seconds; then the run in progress is ended and
    # cleaned up (create_app's lifespan), inside the ten seconds `docker stop` allows before it kills.
    uvicorn.run(create_app(settings), host=host, port=port, proxy_headers=True, forwarded_allow_ips=proxies,
                timeout_graceful_shutdown=3)


def lock_down(data_dir: Path) -> None:
    """Only the server's own user can read the data: credentials, run logs, the git clones.

    The directory goes to 0700, which also closes everything already inside it, and the
    umask makes every new file and directory private, including those git and Ansible write."""
    os.umask(0o077)
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
        for name in ("ansible-gui.db", "ansible-gui.db-journal", "ansible-gui.db-wal", "ansible-gui.db-shm",
                     "secret.key"):
            f = data_dir / name
            if f.exists():
                os.chmod(f, 0o600)
    except PermissionError as e:
        raise SystemExit(
            f"{e.filename} isn’t owned by the user ansible-gui runs as (uid {os.getuid()}), so it can’t be made "
            f"private. On the host, give it to that user: sudo chown -R {os.getuid()} <the directory mounted at "
            f"{data_dir}>") from None


def check_bind(settings: Settings, host: str, insecure_ok: bool) -> None:
    """Without sign-in, anyone who reaches the port can run playbooks. Only allow that on loopback.

    And beyond loopback people reach ansible-gui under a name, which it has to be told: it answers only
    requests addressed to that name or to localhost (Settings.allowed_hosts), so without one every page
    would be refused."""
    loopback = host in LOOPBACK_HOSTS
    if not (settings.auth_enabled or insecure_ok or loopback):
        raise SystemExit(
            f"Refusing to listen on {host} without sign-in: anyone who can reach it could run playbooks. "
            "Set ANSIBLE_GUI_OIDC_ISSUER (and its client settings), or ANSIBLE_GUI_INSECURE_NO_AUTH=1 if "
            "something in front of ansible-gui already does the sign-in."
        )
    if not loopback and not settings.public_url:
        raise SystemExit(
            f"Refusing to listen on {host} without ANSIBLE_GUI_PUBLIC_URL: ansible-gui only answers requests "
            "addressed to that URL’s host or to localhost, so a web page elsewhere can’t reach it under a name "
            "of its own. Set it to the address people use, like https://ansible.example.com."
        )
