"""The launcher form, shared by a run, a run template and a schedule: reading it, its variables in either view,
the commits it runs, and what the preview says about it."""

from __future__ import annotations

import json
from typing import Any

from ..credentials.store import KINDS, PER_RUN
from ..inventory.model import Vaulted
from ..repos import git as gitsync
from ..runs import playbooks, variables
from ..runs.templates import FIELDS as TEMPLATE_FIELDS, changed_fields
from .context import Ctx, digits
from .present import clip, rerun_url


def split_tags(tags: str, skip_tags: str) -> tuple[str, str]:
    """(the tags to run only, the tags to skip), as a run stores them and Ansible takes them.

    The Tags field takes !name for a tag to skip, as Targets takes !host. That is the form's own shorthand:
    Ansible has no such syntax, it has --tags and --skip-tags, and "--tags '!name'" would match nothing. So
    the two are taken apart here, whichever way they arrive (the form, a link). A tags field with no ! in it
    is left exactly as it was typed."""
    if "!" not in tags:
        return tags, skip_tags
    only: list[str] = []
    skip = [t.strip() for t in skip_tags.split(",") if t.strip()]
    for tag in (t.strip() for t in tags.split(",")):
        name = tag.lstrip("! ").strip()
        if tag.startswith("!"):
            if name and name not in skip:
                skip.append(name)
        elif tag and tag not in only:
            only.append(tag)
    return ",".join(only), ",".join(skip)


def ticked_env_secrets(src) -> list[str]:
    """The environment secrets ticked in a form or named in a link, as credential ids. A form also sends an
    empty one, so "none ticked" still arrives and a template's own aren't taken in its place."""
    return list(dict.fromkeys(v for v in map(str, src.getlist("env_secret")) if v.isdigit()))


def verbosity(src) -> int:
    value = str(src.get("verbosity") or "0")
    return int(value) if value in ("0", "1", "2", "3", "4") else 0


def stored_vars(src) -> dict:
    """Prompt values a link carries as JSON (Run again, Save as template…). Never secrets."""
    try:
        data = json.loads(src.get("vars") or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if variables.VAR_NAME.match(str(k)) and not variables.is_secret(v)}


def read_form(src) -> dict:
    tags, skip_tags = split_tags((src.get("tags") or "").strip(), (src.get("skip_tags") or "").strip())
    return {
        "playbook": src.get("playbook") or "",
        "target": (src.get("target") or "").strip(),
        "mode": "apply" if src.get("mode") == "apply" else "check",
        "diff": src.get("diff", "1") == "1",
        "tags": tags,
        "skip_tags": skip_tags,
        "verbosity": verbosity(src),
        "template": digits(src, "template"),
        "inventory": str(src.get("inventory") or ""),
        **{kind: str(src.get(kind) or "") for kind in PER_RUN},
        "env_secret": ticked_env_secrets(src),
        "extra_vars": "\n".join(line.rstrip() for line in str(src.get("extra_vars") or "").splitlines()).strip("\n"),
        "prompt_vars": stored_vars(src),
        "var_raw": variables.raw_fields(src),
        "rerun": digits(src, "rerun"),
        "same": digits(src, "same"),
        "from": digits(src, "from"),
        "vars_mode": "yaml" if src.get("vars_mode") == "yaml" else "fields",
    }


def from_template(t, given, form: dict) -> dict:
    """The template's form, then whatever the link said on top of it (Run again or Schedule this… on a run
    that changed it). `given` is the link's query."""
    named = {k for k in given if k != "template"}
    out = {**t.as_form(), **{k: v for k, v in form.items() if k in named}, "var_raw": form["var_raw"]}
    if "vars" in named:
        out["prompt_vars"] = form["prompt_vars"]
    return out


def saved_secrets(kept: dict) -> set[str]:
    return {k for k, v in kept.items() if variables.is_secret(v)}


class Launcher:
    def __init__(self, c: Ctx):
        self.c = c
        self.ws = c.ws

    # --- the playbook, its commits and its hosts ---------------------------------
    def known(self, form: dict, w=None) -> bool:
        """Names the form's playbook as the workspace does, and whether it is one of its playbooks."""
        w = w or self.ws
        form["playbook"] = w.canonical(form["playbook"])
        return form["playbook"] in [p.key for p in w.discover()]

    def preview_for(self, key: str, target: str, inv, w=None) -> playbooks.Preview:
        w = w or self.ws
        pb = w.find(key) if key else None
        if not pb:
            return playbooks.Preview()
        if inv is None:
            return playbooks.Preview(error="Choose the inventory to run against.")
        return playbooks.preview(w.run_opts(pb.repo, inv), str((pb.repo.path / pb.path).resolve()), target)

    def view_for(self, form: dict):
        """(The workspace as the form's run will see it, a problem to show). With "same", the earlier run's
        commits, written out again if pruning removed them; if they can't be had, the latest, saying why."""
        ws, store = self.ws, self.c.store
        if not form.get("same"):
            return ws, None
        src = store.get(int(form["same"]))
        repo = ws.playbook_repo(src.repo_id) if src else None
        if not src or not repo or repo.local or not gitsync.SHA.match(src.commit_sha or ""):
            form["same"] = ""
            return ws, "That run’s commits aren’t recorded, so this runs the latest."
        commits, used = {repo.id: src.commit_sha}, [repo]
        inv = ws.inventory_repo(src.inventory_id)
        if (inv and not inv.local and gitsync.SHA.match(src.inventory_commit or "")
                and form.get("inventory") in ("", None, str(inv.id))):
            commits[inv.id] = src.inventory_commit
            used.append(inv)
        for r in used:
            error, _ = ws.ensure_commit(r, commits[r.id])
            if error:
                form["same"] = ""
                return ws, f"Can’t run the commits run #{src.id} used: {error} This runs the latest instead."
        return ws.at(commits), None

    def commit_notice(self, form: dict) -> dict | None:
        """What the launcher says about which commits run, when it came from an earlier run and that matters:
        {text, href, label} offering the other choice."""
        ws = self.ws
        ref = form.get("same") or form.get("from")
        src = self.c.store.get(int(ref)) if ref else None
        if not src or src.kind != "playbook" or not gitsync.SHA.match(src.commit_sha or ""):
            return None
        repo = ws.playbook_repo(src.repo_id)
        if not repo or repo.local:
            return None
        inv = ws.inventory_repo(src.inventory_id)
        inv_old = src.inventory_commit if inv and not inv.local and gitsync.SHA.match(src.inventory_commit or "") else None
        back = rerun_url(src, form.get("mode") or ("check" if src.check_mode else "apply"))
        if form.get("same"):
            parts = [f"{repo.name} at {src.commit_sha[:10]}"] + ([f"{inv.name} at {inv_old[:10]}"] if inv_old else [])
            return {"text": f"Runs the commits run #{src.id} used: {', '.join(parts)}. Nothing is pulled.",
                    "href": back, "label": "Use the latest commits instead"}
        moved = [(r.name, r.last_commit, old) for r, old in ((repo, src.commit_sha), (inv, inv_old))
                 if r and old and r.last_commit and r.last_commit != old]
        if not moved:
            return None
        said = "; ".join(f"{name} is at {now[:10]}, run #{src.id} used {old[:10]}" for name, now, old in moved)
        return {"text": f"This runs the latest commits: {said}.", "href": back + f"&same={src.id}",
                "label": f"Run the commits run #{src.id} used instead"}

    # --- variables ---------------------------------------------------------------
    def prompts_for(self, key: str, w=None) -> tuple[list, list]:
        """The playbook's prompts, from its roles' argument specs, and the roles that declare none."""
        w = w or self.ws
        pb = w.find(key) if key else None
        if not pb:
            return [], []
        return variables.discover(pb.repo.path / pb.path, pb.repo.path)

    @staticmethod
    def effective(form: dict, prompts: list) -> dict:
        """The form as the fields view sees it. In the YAML view the declared variables are typed in the YAML:
        take them out into their fields (sent as plain text, like any field), and leave the rest as YAML."""
        if form.get("vars_mode") != "yaml" or not prompts:
            return form
        if any(p.name in (form.get("var_raw") or {}) for p in prompts if p.kind != "secret"):
            return form  # still drawn as fields: the switch was just clicked and the redraw hasn't landed
        answers, rest = variables.split_yaml(form.get("extra_vars", ""), prompts)
        secret = {p.name for p in prompts if p.kind == "secret"}
        raw = {k: v for k, v in (form.get("var_raw") or {}).items() if k.split(".")[0] in secret}
        raw.update({k: v if isinstance(v, list) else [v] for k, v in answers.items()})
        raw["__yaml__"] = [""]  # never empty: an empty one would fall back to the template's values
        return {**form, "var_raw": raw, "extra_vars": rest, "vars_mode": "fields"}

    def switch_view(self, form: dict, prompts: list) -> None:
        """Redraw for the view asked for, carrying the values over from the other one."""
        secret = {p.name for p in prompts if p.kind == "secret"}
        raw = form.get("var_raw") or {}
        has_fields = any(k in raw for k in (p.name for p in prompts if p.kind != "secret"))
        if form["vars_mode"] == "yaml" and has_fields:
            vals, _ = variables.values(variables.read_answers(raw, prompts), prompts, self.c.creds.fernet)
            plain = {k: v for k, v in vals.items() if k not in secret}
            form["extra_vars"] = variables.join_yaml(plain, form.get("extra_vars", ""))
            form["var_raw"] = {k: v for k, v in raw.items() if k.split(".")[0] in secret} or {"__yaml__": [""]}
        elif form["vars_mode"] == "fields" and not has_fields and form.get("extra_vars"):
            form.update(self.effective({**form, "vars_mode": "yaml"}, prompts))

    def secrets_of(self, source, form: dict) -> dict:
        """The encrypted answers of a run or template that an empty secret field may reuse: only for the same
        playbook, so they can't be handed to another one that prints a variable of that name."""
        canonical = self.ws.canonical
        if source is None or canonical(f"{source.repo_id}:{source.playbook}") != canonical(form["playbook"]):
            return {}
        return {k: v for k, v in source.prompt_vars.items() if variables.is_secret(v)}

    def kept_secrets(self, form: dict, base=None) -> dict:
        """What empty secret fields keep: `base` (the template or schedule being edited, or copied), else the
        template the form started from; then the run being re-run, which used what it used."""
        if base is None and form.get("template"):
            base = self.c.run_templates.get(int(form["template"]))
        rerun = self.c.store.get(int(form["rerun"])) if form.get("rerun") else None
        return {**self.secrets_of(base, form), **self.secrets_of(rerun, form)}

    @staticmethod
    def form_answers(form: dict, prompts: list) -> dict:
        """What the prompt fields show: the fields as sent, or else the stored values (template, schedule, link)."""
        if form.get("var_raw"):
            return variables.read_answers(form["var_raw"], prompts)
        return variables.answers_from_values(prompts, form.get("prompt_vars") or {})

    def login_for(self, form: dict) -> tuple[str, str]:
        """The user the run signs in as, from its account, and which account."""
        acct = self.c.creds.get(int(form["account"])) if str(form.get("account") or "").isdigit() else None
        if acct and acct.kind == "account" and acct.meta.get("username"):
            return acct.meta["username"], f"the account {acct.name}"
        return "", ""

    def vars_for(self, form: dict, kept: dict, w=None) -> tuple[dict, str | None]:
        """The prompt values to store, or what is wrong with the variables, checked against the playbook as the
        workspace `w` has it: the commits the run will use. `kept` holds the secrets an empty secret field keeps.
        The YAML view is taken apart into the form first, so it stores like the fields."""
        prompts, _ = self.prompts_for(form["playbook"], w)
        form.update(self.effective(form, prompts))
        vals, errors = variables.values(self.form_answers(form, prompts), prompts, self.c.creds.fernet, kept)
        if errors:
            return {}, next(iter(errors.values()))
        free, problem = variables.check_freeform(form["extra_vars"])
        if problem:
            return {}, problem
        both = sorted(set(free) & set(vals))
        if both:
            return {}, f"{both[0]} is set in its own field and in Extra variables. Keep one."
        login, by = self.login_for(form)
        if login and {"ansible_user", "ansible_ssh_user"} & set(free):
            return {}, f"Extra variables set ansible_user, and so does {by}. Keep one."
        return vals, None

    def run_sets(self, form: dict, prompts: list) -> tuple[dict[str, str], set[str]]:
        """What the run's variables set, as shown: {name: value}, a secret as "secret". Second: the names that
        only mirror another (the account's login sets ansible_ssh_user alongside ansible_user)."""
        form = self.effective(form, prompts)
        vals, _ = variables.values(self.form_answers(form, prompts), prompts, self.c.creds.fernet,
                                   self.kept_secrets(form))
        sets = {k: "secret" if variables.is_secret(v) else variables.show_value(v) for k, v in vals.items()}
        free, _ = variables.check_freeform(form.get("extra_vars", ""))
        for k, v in free.items():
            sets.setdefault(str(k), variables.show_value(v))
        login, _ = self.login_for(form)
        twins = set()
        if login:
            sets["ansible_user"] = sets["ansible_ssh_user"] = login
            twins.add("ansible_ssh_user")
        return sets, twins

    # --- what the inventory already sets ----------------------------------------------
    def inventory_notes(self, prompts: list, hosts: list[str], inv_repo,
                        sets: dict | None = None) -> tuple[list[str], dict]:
        """For each prompt, and for ansible_user (Connect as): what the inventory already sets on the targeted
        hosts, and whether the run's value (`sets`, from run_sets) replaces it. Returns (every name, so a redraw
        can clear a note; notes by name)."""
        sets = sets or {}
        names = [p.name for p in prompts if p.name != "ansible_user"] + ["ansible_user"]
        inv = self.c.inventory_of(inv_repo)
        if not hosts:
            return names, {}
        if not inv:  # chosen, but it didn't load: say so rather than nothing
            return names, ({n: {"state": "unknown"} for n in names} if inv_repo else {})

        def whole(v) -> str:
            return "vaulted" if isinstance(v, Vaulted) else variables.show_value(v)

        notes = {}
        for name in names:
            found = [(h, inv.hosts[h].var(name)) for h in hosts if h in inv.hosts]
            found = sorted((h, v) for h, v in found if v is not None)
            if not found:
                notes[name] = {"state": "none", "total": len(hosts)}
                continue
            values = {clip(whole(v.value), 40) for _, v in found}
            now = sets.get(name)
            replaces = None if now is None else (
                "same" if {whole(v.value) for _, v in found} == {now} and now != "secret" else "replaces")
            if len(values) == 1:
                where = sorted({v.source.path or v.source.label for _, v in found})
                notes[name] = {"state": "same", "value": values.pop(), "count": len(found), "total": len(hosts),
                               "host": found[0][0], "where": where[0] if len(where) == 1 else f"{len(where)} files",
                               "replaces": replaces}
            else:
                notes[name] = {"state": "mixed", "items": [(h, clip(whole(v.value), 40)) for h, v in found[:4]],
                               "more": max(0, len(found) - 4), "replaces": replaces, "total": len(hosts)}
        return names, notes

    def run_overrides(self, sets: dict[str, str], twins: set[str], hosts: list[str], inv_repo) -> dict:
        """Which inventory values the run's variables replace on the targeted hosts, by variable: every host,
        so "nothing changes" is only said when it was checked.
        {checked, sets, vars: [{name, now, groups: [{was, where, hosts}]}], also: [names that change nothing]}."""
        inv = self.c.inventory_of(inv_repo)
        out = {"checked": inv is not None, "sets": bool(sets), "vars": [], "also": []}
        if inv is None:
            return out
        for name, now in sets.items():
            groups: dict[str, dict] = {}  # by the value replaced: host_vars give each host a file of its own
            for h in hosts:
                host = inv.hosts.get(h)
                v = host.var(name) if host else None
                if v is None:
                    continue
                was = "vaulted" if v.vaulted else variables.show_value(v.value)
                if was == now and now != "secret":
                    continue
                g = groups.setdefault(was[:40], {"was": was[:40], "files": set(), "hosts": []})
                g["files"].add(v.source.path or v.source.label)
                g["hosts"].append(h)
            if groups:
                ranked = sorted(groups.values(), key=lambda g: (-len(g["hosts"]), g["was"]))
                for g in ranked:
                    files = g.pop("files")
                    g["where"] = files.pop() if len(files) == 1 else f"{len(files)} files"
                out["vars"].append({"name": name, "now": now[:40], "groups": ranked})
            elif name not in twins:
                out["also"].append(name)
        return out

    # --- changes from the template it started from -------------------------------------
    def shown(self, key: str, value) -> str:
        """A launcher field's value, as the template changes list shows it."""
        ws, creds = self.ws, self.c.creds
        if key == "playbook":
            return str(value).split(":", 1)[-1] or "none"
        if key == "inventory":
            inv = ws.inventory_repo(int(value)) if str(value).isdigit() else None
            return inv.name if inv else "none"
        if key == "mode":
            return "Apply" if value == "apply" else "Dry run"
        if key == "diff":
            return "on" if value else "off"
        if key == "verbosity":
            return "-" + "v" * int(value) if value else "default"
        if key in PER_RUN:
            cred = creds.get(int(value)) if str(value).isdigit() else None
            return cred.name if cred else "none"
        if key == "env_secret":
            found = [creds.get(int(v)) for v in value or [] if str(v).isdigit()]
            return ", ".join(sorted("$" + str(c.meta.get("env")) for c in found if c)) or "none"
        if key == "target":
            return value or "playbook’s hosts"
        if key == "extra_vars":
            text = " ".join(str(value or "").split())
            return (text[:40] + "…" if len(text) > 41 else text) or "none"
        return value or "none"

    def template_changes(self, form: dict) -> tuple[Any, list[dict]]:
        """The template the form started from, and each field changed from it: {label, was, now}."""
        t = self.c.run_templates.get(int(form["template"])) if form.get("template") else None
        if not t:
            return None, []
        prompts, _ = self.prompts_for(form["playbook"])
        form = self.effective(form, prompts)
        base = t.as_form()
        base["playbook"] = self.ws.canonical(base["playbook"])
        labels = dict(TEMPLATE_FIELDS)
        out = [{"label": labels[k] or KINDS[k], "was": self.shown(k, base.get(k)), "now": self.shown(k, form.get(k))}
               for k in changed_fields(form, base)]
        now_vals, _ = variables.values(self.form_answers(form, prompts), prompts, self.c.creds.fernet,
                                       self.kept_secrets(form, t))
        return t, out + variables.changes(now_vals, t.prompt_vars, prompts)

    # --- what a page shows -------------------------------------------------------
    def checked(self, form: dict, w, prompts: list) -> dict:
        """The preview of a run of the form: the hosts it reaches, what it changes from its template, and the
        inventory values its variables replace."""
        inv_repo = self.c.chosen_inventory(form, w)
        pv = self.preview_for(form["playbook"], form["target"], inv_repo, w)
        template, changes = self.template_changes(form)
        sets, twins = self.run_sets(form, prompts)
        note_names, notes = self.inventory_notes(prompts, pv.hosts, inv_repo, sets)
        return dict(inventory_repo=inv_repo, preview=pv, from_template=template, changes=changes,
                    note_names=note_names, notes=notes, overrides=self.run_overrides(sets, twins, pv.hosts, inv_repo))

    def playbook_summaries(self, books) -> dict[str, variables.Folded]:
        """What each playbook does, as one line and the rest of its comment (variables.lead_and_rest)."""
        return {b.key: variables.folded(variables.describe(b.repo.path / b.path, b.repo.path)) for b in books}

    def form_context(self, form: dict) -> dict:
        """What the launcher, the template form and the schedule form need: playbooks, the live host preview,
        credentials."""
        ws, c = self.ws, self.c
        w, commit_problem = self.view_for(form)
        books = w.discover()
        keys = [b.key for b in books]
        form["playbook"] = w.canonical(form["playbook"])
        if form["playbook"] not in keys:
            form["playbook"] = keys[0] if len(keys) == 1 else ""
        prompts, bare_roles = self.prompts_for(form["playbook"], w)
        shown = self.checked(form, w, prompts)
        form["answers"] = self.form_answers(form, prompts)
        kept = form["kept"] if form.get("kept") is not None else self.kept_secrets(form)
        return dict(
            **shown, prompts=prompts, bare_roles=bare_roles,
            commit_notice=self.commit_notice(form), commit_problem=commit_problem,
            saved_secrets=saved_secrets(kept),
            playbooks=books, form=form, multi_repo=len(ws.playbook_repos()) > 1,
            playbook_about=self.playbook_summaries(books),
            playbook_repos=ws.playbook_repos(), inventories=ws.inventory_repos(),
            **c.credential_choices(),
            **c.target_suggestions(c.inventory_of(shown["inventory_repo"])),
        )
