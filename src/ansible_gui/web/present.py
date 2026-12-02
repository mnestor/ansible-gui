"""How values, times and runs are drawn, and the links that start a run again. No app state."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import yaml

from ..credentials.store import PER_RUN
from ..inventory.model import Layer, Vaulted
from ..runs import variables
from ..runs.store import Run

PACKAGE = Path(__file__).parent.parent
_static_versions: dict[str, tuple[int, int, str]] = {}


def static_url(name: str) -> str:
    """A /static URL that changes whenever the file does, so a browser never runs a cached app.js against
    newer pages. The hash is redone only when the file's mtime or size changes."""
    path = PACKAGE / "static" / name
    st = path.stat()
    seen = _static_versions.get(name)
    if not seen or seen[:2] != (st.st_mtime_ns, st.st_size):
        seen = (st.st_mtime_ns, st.st_size, hashlib.sha256(path.read_bytes()).hexdigest()[:12])
        _static_versions[name] = seen
    return f"/static/{name}?v={seen[2]}"


STATUS = {
    "queued": ("neutral", "Queued"),
    "running": ("neutral", "Running"),
    "successful": ("ok", "Succeeded"),
    "failed": ("failed", "Failed"),
    "canceled": ("neutral", "Canceled"),
    "error": ("failed", "Couldn’t start"),
    "interrupted": ("changed", "Interrupted"),
    "skipped": ("neutral", "Skipped"),
}


def present(value: Any) -> dict:
    """How a variable's value is drawn: a scalar inline, a list or mapping as YAML."""
    if isinstance(value, Vaulted):
        return {"kind": "vaulted"}
    if isinstance(value, (dict, list)):
        if not value:
            return {"kind": "scalar", "text": "{}" if isinstance(value, dict) else "[]", "type": "empty"}
        text = yaml.safe_dump(value, default_flow_style=False, sort_keys=False, allow_unicode=True).rstrip()
        return {"kind": "block", "text": text, "lines": text.count("\n") + 1}
    if value is None:
        return {"kind": "scalar", "text": "null", "type": "null"}
    if isinstance(value, bool):
        return {"kind": "scalar", "text": "true" if value else "false", "type": "bool"}
    if isinstance(value, (int, float)):
        return {"kind": "scalar", "text": str(value), "type": "number"}
    text = str(value)
    if text == "":
        return {"kind": "scalar", "text": '""', "type": "empty"}
    return {"kind": "scalar", "text": text, "type": "template" if "{{" in text or "{%" in text else "string"}


def seconds(value: float | None) -> str:
    if value is None:
        return "—"
    s = int(round(value))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def when(dt: datetime | None) -> str:
    if not dt:
        return "—"
    local = dt.astimezone()
    days = (local.date() - datetime.now().astimezone().date()).days
    day = {0: "Today", 1: "Tomorrow", -1: "Yesterday"}.get(days)
    return f"{day} {local:%H:%M}" if day else f"{local:%b %d %H:%M}"


def where(layer: Layer) -> str:
    if not layer.path:
        return "set outside the repo"
    return f"{layer.path}:{layer.line}" if layer.line else layer.path


def lcfirst(text: str) -> str:
    """"Vault password" -> "vault password", but "SSH key" stays "SSH key"."""
    return text if len(text) > 1 and text[1].isupper() else text[:1].lower() + text[1:]


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def status_tone(status: str) -> str:
    return STATUS.get(status, ("neutral", status))[0]


def found_changes(run: Run) -> bool:
    return run.status == "successful" and run.check_mode and any(st.get("changed") for st in run.host_stats.values())


def run_tone(run: Run) -> str:
    return "changed" if found_changes(run) else status_tone(run.status)


def status_label(run: Run) -> str:
    if found_changes(run):
        return "Dry run: would change"
    if run.status == "successful" and run.check_mode:
        return "Dry run passed"
    return STATUS.get(run.status, ("neutral", run.status))[1]


def _credential_ids(run: Run) -> dict[str, Any]:
    """The run's credentials as a launcher link names them: one id per kind, and its environment secrets."""
    q: dict[str, Any] = {kind: str((run.credentials.get(kind) or {}).get("id", "")) for kind in PER_RUN}
    q["env_secret"] = [str(e["id"]) for e in run.credentials.get("env_secret") or []
                       if isinstance(e, dict) and "id" in e]
    return q


def command_url(run: Run) -> str:
    q = {"target": run.target, "module": run.module, "args": run.module_args, "become": "1" if run.become else "",
         "inventory": "" if run.inventory_id is None else str(run.inventory_id),
         "verbosity": str(run.verbosity) if run.verbosity else "", **_credential_ids(run)}
    return "/runs/command?" + urlencode({k: v for k, v in q.items() if v}, doseq=True)


def rerun_url(run: Run, mode: str) -> str:
    q = {"playbook": f"{run.repo_id}:{run.playbook}", "target": run.target, "mode": mode,
         "inventory": "" if run.inventory_id is None else str(run.inventory_id),
         "tags": run.tags, "skip_tags": run.skip_tags, "diff": "1" if run.diff else "0",
         "verbosity": str(run.verbosity),
         "template": "" if run.template_id is None else str(run.template_id), "from": str(run.id),
         **_credential_ids(run)}
    q["env_secret"] = q["env_secret"] or ""  # named even when there are none: the template's aren't this run's
    # Secret answers never go in a link: a template keeps its own, anything else is typed again.
    plain = {k: v for k, v in run.prompt_vars.items() if not variables.is_secret(v)}
    if plain:
        q["vars"] = json.dumps(plain, separators=(",", ":"))
    if run.extra_vars.strip():
        q["extra_vars"] = run.extra_vars
    if any(variables.is_secret(v) for v in run.prompt_vars.values()):
        q["rerun"] = str(run.id)  # its secrets stay on the server; an empty secret field reuses them
    return "/runs/new?" + urlencode(q, doseq=True)


def rerun_hosts(run: Run, mode: str, hosts: list[str]) -> str:
    """The launcher, filled in from `run` but limited to `hosts` (all of which that run targeted)."""
    url = urlsplit(rerun_url(run, mode))
    q = [(k, ",".join(hosts) if k == "target" else v) for k, v in parse_qsl(url.query, keep_blank_values=True)]
    return f"{url.path}?{urlencode(q)}"
