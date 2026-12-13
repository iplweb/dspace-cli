"""The ``dspace-cli`` command."""

from __future__ import annotations

import dataclasses
import getpass
import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import click
import httpx
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.tree import Tree

from . import __version__, cms
from .client import DSpaceClient, discover_rest, parse_object_id
from .config import Config, Profile, StoredToken
from .errors import (
    AuthRequired,
    ConfigError,
    DSpaceCliError,
    DSpaceError,
    NotFound,
    UsageError,
)
from .forms import FieldSpec, load_form_spec, vocabulary_entries
from .importer import ALWAYS, NO, PROTECTED, YES, Importer, ImportLog, LicenseRequest
from .licenses import LicenseStore, fetch_license
from .records import load_records
from .tree import CONTAINER, Resolver, is_id

CONTEXT = {"help_option_names": ["-h", "--help"], "max_content_width": 100}
EXIT_INTERRUPTED = 130

out = Console(
    highlight=False, soft_wrap=True, width=None if sys.stdout.isatty() else 1000
)
err = Console(stderr=True, highlight=False, soft_wrap=True)

# Tests replace this to talk to a mocked DSpace.
TRANSPORT: httpx.BaseTransport | None = None


# --- Plumbing ---------------------------------------------------------------


class App:
    def __init__(self) -> None:
        self.profile_name: str | None = None
        self._config: Config | None = None

    @property
    def config(self) -> Config:
        if self._config is None:
            self._config = Config.load()
        return self._config

    def profile(self) -> Profile:
        return self.config.get(self.profile_name)

    @property
    def selected(self) -> str:
        return self.config.selected_name(self.profile_name)

    def client(self, require_login: bool = False) -> DSpaceClient:
        profile = self.profile()
        name = profile.name
        stored = StoredToken.load(name)
        if stored and stored.rest and stored.rest != profile.rest:
            stored = None  # a token of another repository: ignore it
        email = (stored.email if stored else None) or profile.email

        def save(token: str, expires: float | None) -> None:
            StoredToken(
                token=token, expires=expires, email=email, rest=profile.rest
            ).save(name)

        relogin = None
        if profile.password_command and email:

            def relogin(client: DSpaceClient) -> str:
                err.print(
                    f"[dim]Logging in again as {escape(email)} (password command)…[/]"
                )
                return client.login(
                    email, run_password_command(profile.password_command)
                )

        client = DSpaceClient(
            profile.rest,
            stored.token if stored else None,
            on_token=save,
            relogin=relogin,
            transport=TRANSPORT,
        )
        if require_login and not client.token:
            if relogin is None:
                client.close()
                raise AuthRequired(
                    f"not logged in to {profile.url}",
                    hint=f"dspace-cli auth login --profile {name}",
                )
            client.relogin(client)
        return client


class Cli(click.Group):
    """Turns DSpaceCliError into a message and an exit code."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except DSpaceCliError as exc:
            err.print(f"[bold red]Error:[/] {escape(str(exc))}")
            if exc.hint:
                err.print(f"[dim]Hint:[/] {escape(exc.hint)}")
            ctx.exit(exc.exit_code)
        except KeyboardInterrupt:
            err.print("[red]Interrupted.[/]")
            ctx.exit(EXIT_INTERRUPTED)


pass_app = click.make_pass_decorator(App, ensure=True)


def profile_option(f: Any) -> Any:
    """``--profile`` accepted after the subcommand too."""

    def callback(ctx: click.Context, param: click.Parameter, value: str | None) -> None:
        if value:
            ctx.ensure_object(App).profile_name = value

    return click.option(
        "-p",
        "--profile",
        metavar="NAME",
        expose_value=False,
        callback=callback,
        help="Profile (repository) to use; default: the one set with `config use`.",
    )(f)


def json_option(f: Any) -> Any:
    return click.option("--json", "as_json", is_flag=True, help="Print JSON.")(f)


def print_json(data: Any) -> None:
    click.echo(json.dumps(data, indent=2, ensure_ascii=False))


def run_password_command(command: str) -> str:
    """The first line of the command's output (run by the shell)."""
    try:
        proc = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AuthRequired(f"the password command did not finish: {command}") from exc
    if proc.returncode != 0:
        first = (proc.stderr or "").strip().splitlines()[:1]
        raise AuthRequired(
            f"the password command failed (exit {proc.returncode})"
            + (f": {first[0]}" if first else "")
        )
    lines = proc.stdout.splitlines()
    if not lines or not lines[0]:
        raise AuthRequired("the password command printed no password")
    return lines[0]


def stdin_is_tty() -> bool:
    """Whether there is a terminal to ask questions on (tests replace this)."""
    return sys.stdin.isatty()


def resolve_collection(client: DSpaceClient, ref: str) -> dict[str, Any]:
    """The collection given as a UUID, handle, URL, name or path."""
    uuid = Resolver(client).resolve(ref)
    try:
        coll = client.get(f"core/collections/{uuid}") or {}
    except NotFound:
        raise NotFound(f"no collection {ref}", 404) from None
    if coll.get("type") not in (None, "collection"):
        raise UsageError(f"{ref} is a {coll.get('type')}, not a collection")
    return coll


def first(md: dict[str, Any], name: str) -> str | None:
    vals = md.get(name) or []
    return vals[0].get("value") if vals else None


def when(ts: float | None) -> str:
    if ts is None:
        return "unknown"
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


# --- Root -------------------------------------------------------------------


@click.group(cls=Cli, context_settings=CONTEXT, invoke_without_command=True)
@click.option(
    "-p",
    "--profile",
    metavar="NAME",
    envvar="DSPACE_CLI_PROFILE",
    help="Profile (repository) to use. Env: DSPACE_CLI_PROFILE.",
)
@click.version_option(__version__, "-V", "--version", prog_name="dspace-cli")
@click.pass_context
def cli(ctx: click.Context, profile: str | None) -> None:
    """Work with a DSpace 7-10 repository from the terminal.

    \b
    Start with:
      dspace-cli config repo https://repository.example.org
      dspace-cli auth login --email you@example.org
      dspace-cli collections
    """
    app = ctx.ensure_object(App)
    if profile:
        app.profile_name = profile
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


# --- config -----------------------------------------------------------------


@cli.group(context_settings=CONTEXT)
def config() -> None:
    """Repositories (profiles) and the default one.

    Stored in ~/.config/dspace-cli/config.toml.
    """


@config.command("repo")
@click.argument("url")
@click.option("--email", help="Your DSpace login e-mail for this repository.")
@profile_option
@pass_app
def config_repo(app: App, url: str, email: str | None) -> None:
    """Set the repository URL of a profile (created if new).

    URL is the address of the repository (its REST API is found by itself) or
    the REST root (…/server/api).

    \b
    Examples:
      dspace-cli config repo https://repozytorium-apoz.iplweb.pl --profile apoz
      dspace-cli config repo http://localhost:8080/server/api --profile local
    """
    rest = discover_rest(url, transport=TRANSPORT)
    with httpx.Client(transport=TRANSPORT, timeout=30) as http:
        info = http.get(rest, headers={"Accept": "application/json"}).json()
    ui = (info.get("dspaceUI") or url).rstrip("/")
    cfg = app.config
    name = app.selected
    old = cfg.profiles.get(name)
    profile = Profile(
        name=name,
        url=ui,
        rest=rest,
        email=email or (old.email if old else None),
        password_command=old.password_command if old and old.rest == rest else None,
    )
    cfg.profiles[name] = profile
    if not cfg.default or cfg.default not in cfg.profiles:
        cfg.default = name
    cfg.save()
    if old and old.rest != rest:
        StoredToken.delete(name)
        LicenseStore().forget(name)  # acceptances were for the other repository
    err.print(
        f"Profile [bold]{escape(name)}[/]: {escape(ui)} "
        f"(REST {escape(rest)}, {escape(str(info.get('dspaceVersion', 'DSpace')))})"
        + (" [dim]— default[/]" if cfg.default == name else "")
    )


@config.command("list")
@json_option
@pass_app
def config_list(app: App, as_json: bool) -> None:
    """List profiles."""
    cfg = app.config
    rows = []
    for name, p in sorted(cfg.profiles.items()):
        tok = StoredToken.load(name)
        rows.append(
            {
                "profile": name,
                "default": name == cfg.default,
                "url": p.url,
                "rest": p.rest,
                "email": (tok.email if tok else None) or p.email,
                "password_command": p.password_command,
                "token_expires": tok.expires if tok else None,
            }
        )
    if as_json:
        print_json(rows)
        return
    if not rows:
        err.print("No profiles. Add one: dspace-cli config repo URL [--profile NAME]")
        return
    table = Table(box=None, pad_edge=False)
    for col in ("", "profile", "url", "email", "login"):
        table.add_column(col)
    for r in rows:
        login = "no"
        if r["token_expires"]:
            login = "until " + when(r["token_expires"])
        if r["password_command"]:
            login += " (password command)"
        table.add_row(
            "*" if r["default"] else "", r["profile"], r["url"], r["email"] or "", login
        )
    out.print(table)


@config.command("use")
@click.argument("name")
@pass_app
def config_use(app: App, name: str) -> None:
    """Make NAME the default profile."""
    cfg = app.config
    if name not in cfg.profiles:
        raise ConfigError(f"no profile {name!r}", hint="dspace-cli config list")
    cfg.default = name
    cfg.save()
    err.print(
        f"Default profile: [bold]{escape(name)}[/] ({escape(cfg.profiles[name].url)})"
    )


@config.command("remove")
@click.argument("name")
@pass_app
def config_remove(app: App, name: str) -> None:
    """Remove profile NAME and its stored token."""
    cfg = app.config
    if cfg.profiles.pop(name, None) is None:
        raise ConfigError(f"no profile {name!r}", hint="dspace-cli config list")
    if cfg.default == name:
        cfg.default = next(iter(sorted(cfg.profiles)), None)
    cfg.save()
    StoredToken.delete(name)
    LicenseStore().forget(name)
    err.print(f"Removed profile {escape(name)}.")


# --- auth -------------------------------------------------------------------


@cli.group(context_settings=CONTEXT)
def auth() -> None:
    """Log in and out; the token is kept in ~/.config/dspace-cli/tokens/ (mode 600)."""


@auth.command("login")
@click.option(
    "--email", help="DSpace login e-mail (default: the profile's, else asked)."
)
@click.option(
    "--password-command",
    metavar="CMD",
    help="Shell command printing the password on its first line, e.g. "
    "'rbw get \"DSpace\"'. Saved in the profile and used to log in again when the "
    "session expires.",
)
@click.option(
    "--forget-password-command", is_flag=True, help="Remove a saved password command."
)
@profile_option
@pass_app
def auth_login(
    app: App,
    email: str | None,
    password_command: str | None,
    forget_password_command: bool,
) -> None:
    """Log in with your DSpace e-mail and password.

    The password is read from --password-command or asked for (never taken
    from the command line, never stored).

    \b
    Examples:
      dspace-cli auth login --email jan@example.org
      dspace-cli auth login --email jan@example.org \
          --password-command 'rbw get "APOZ DSpace"'
    """
    cfg = app.config
    profile = app.profile()
    email = email or profile.email
    if not email:
        email = click.prompt("E-mail")
    if forget_password_command:
        profile.password_command = None
    if password_command:
        profile.password_command = password_command
    if profile.password_command:
        password = run_password_command(profile.password_command)
    else:
        if not sys.stdin.isatty():
            raise AuthRequired(
                "no terminal to ask for the password",
                hint="use --password-command CMD",
            )
        password = getpass.getpass(f"Password for {email} at {profile.url}: ")
    profile.email = email
    with DSpaceClient(profile.rest, transport=TRANSPORT) as client:
        expires_holder: dict[str, float | None] = {}

        def save(token: str, expires: float | None) -> None:
            expires_holder["expires"] = expires
            StoredToken(
                token=token, expires=expires, email=email, rest=profile.rest
            ).save(profile.name)

        client.on_token = save
        client.login(email, password)
        del password
        status = client.status()
    cfg.profiles[profile.name] = profile
    cfg.save()
    eperson = (status.get("_embedded") or {}).get("eperson") or {}
    who = eperson.get("name") or email
    err.print(
        f"Logged in to {escape(profile.url)} as [bold]{escape(str(who))}[/] "
        f"<{escape(email)}>; token valid until {when(expires_holder.get('expires'))}"
        + (
            ", renewed while in use; logs in again with the password command."
            if profile.password_command
            else ", renewed while in use."
        )
    )


@auth.command("status")
@json_option
@profile_option
@pass_app
def auth_status(app: App, as_json: bool) -> None:
    """Show who you are logged in as (checked with DSpace)."""
    profile = app.profile()
    stored = StoredToken.load(profile.name)
    data: dict[str, Any] = {
        "profile": profile.name,
        "url": profile.url,
        "rest": profile.rest,
        "logged_in": False,
        "password_command": bool(profile.password_command),
    }
    if stored and stored.rest in ("", profile.rest):
        data["email"] = stored.email
        data["token_expires"] = stored.expires
        with app.client() as client:
            try:
                status = client.status()
            except AuthRequired as exc:
                data["error"] = str(exc)
                status = {}
            if client.expires and client.expires != stored.expires:
                data["token_expires"] = client.expires
        if status.get("authenticated"):
            eperson = (status.get("_embedded") or {}).get("eperson") or {}
            data.update(
                logged_in=True,
                name=eperson.get("name"),
                email=eperson.get("email") or stored.email,
                uuid=eperson.get("uuid"),
                method=status.get("authenticationMethod"),
            )
    if as_json:
        print_json(data)
    elif data["logged_in"]:
        out.print(
            f"{escape(profile.name)}: {escape(profile.url)}\n"
            f"  logged in as {escape(str(data.get('name')))} "
            f"<{escape(str(data.get('email')))}>\n"
            f"  token valid until {when(data.get('token_expires'))}"
            + ("\n  password command: yes" if profile.password_command else "")
        )
    else:
        out.print(f"{escape(profile.name)}: {escape(profile.url)}\n  not logged in")
    if not data["logged_in"]:
        click.get_current_context().exit(AuthRequired.exit_code)


@auth.command("logout")
@profile_option
@pass_app
def auth_logout(app: App) -> None:
    """End the DSpace session and delete the stored token."""
    profile = app.profile()
    stored = StoredToken.load(profile.name)
    if stored:
        client = DSpaceClient(profile.rest, stored.token, transport=TRANSPORT)
        with client:
            try:
                client.logout()
            except DSpaceCliError as exc:
                err.print(
                    f"[yellow]DSpace logout failed ({escape(str(exc))}); "
                    "token deleted.[/]"
                )
    StoredToken.delete(profile.name)
    err.print(f"Logged out of {escape(profile.url)}.")


# --- collections ------------------------------------------------------------


def _community_tree(client: DSpaceClient, community: dict[str, Any]) -> dict[str, Any]:
    uuid = community["uuid"]
    node = {
        "type": "community",
        "name": community.get("name"),
        "handle": community.get("handle"),
        "uuid": uuid,
        "subcommunities": [
            _community_tree(client, c)
            for c in client.paginate(
                f"core/communities/{uuid}/subcommunities", "subcommunities"
            )
        ],
        "collections": [
            {
                "type": "collection",
                "name": c.get("name"),
                "handle": c.get("handle"),
                "uuid": c["uuid"],
            }
            for c in client.paginate(
                f"core/communities/{uuid}/collections", "collections"
            )
        ],
    }
    return node


def _add_tree(tree: Tree, node: dict[str, Any]) -> None:
    branch = tree.add(
        f"[bold]{escape(node['name'] or '')}[/]  "
        f"[cyan]{escape(node['handle'] or '')}[/]"
        f"  [dim]{node['uuid']}[/]"
    )
    for sub in node["subcommunities"]:
        _add_tree(branch, sub)
    for c in node["collections"]:
        branch.add(
            f"{escape(c['name'] or '')}  [cyan]{escape(c['handle'] or '')}[/]  "
            f"[dim]{c['uuid']}[/]"
        )


@cli.command(context_settings=CONTEXT)
@click.option(
    "--submittable",
    is_flag=True,
    help="Only collections you may submit to (needs login).",
)
@json_option
@profile_option
@pass_app
def collections(app: App, submittable: bool, as_json: bool) -> None:
    """Communities and collections as a tree (name, handle, UUID).

    \b
    Examples:
      dspace-cli collections
      dspace-cli collections --submittable --json
    """
    with app.client(require_login=submittable) as client:
        if submittable:
            rows = [
                {"name": c.get("name"), "handle": c.get("handle"), "uuid": c["uuid"]}
                for c in client.paginate(
                    "core/collections/search/findSubmitAuthorized", "collections"
                )
            ]
            if as_json:
                print_json(rows)
                return
            table = Table(box=None, pad_edge=False)
            for col in ("collection", "handle", "uuid"):
                table.add_column(col)
            for r in rows:
                table.add_row(r["name"], r["handle"], r["uuid"])
            out.print(table)
            return
        tops = [
            _community_tree(client, c)
            for c in client.paginate("core/communities/search/top", "communities")
        ]
    if as_json:
        print_json(tops)
        return
    tree = Tree(f"[bold]{escape(app.profile().url)}[/]")
    for node in tops:
        _add_tree(tree, node)
    out.print(tree)


# --- items ------------------------------------------------------------------


@click.group(context_settings=CONTEXT)
def items() -> None:
    """Search and show items (`item` is the same command)."""


@items.command("search")
@click.argument("query", required=False, default="*")
@click.option(
    "--scope",
    metavar="COLLECTION",
    help="Only in this community or collection (handle, UUID, URL, name or path).",
)
@click.option("-n", "--size", default=20, show_default=True, help="Results per page.")
@click.option("--page", default=1, show_default=True, help="Page number.")
@click.option("--sort", metavar="FIELD,ASC|DESC", help="e.g. dc.date.issued,DESC")
@json_option
@profile_option
@pass_app
def items_search(
    app: App,
    query: str,
    scope: str | None,
    size: int,
    page: int,
    sort: str | None,
    as_json: bool,
) -> None:
    """Search items (DSpace discovery; Solr query syntax).

    \b
    Examples:
      dspace-cli items search 'fire safety'
      dspace-cli items search 'dc.contributor.author:Kowalski*' --scope 123456789/7
    """
    with app.client() as client:
        params: dict[str, Any] = {
            "query": query,
            "dsoType": "ITEM",
            "page": max(page, 1) - 1,
            "size": size,
        }
        if scope:
            params["scope"] = Resolver(client).resolve(scope, CONTAINER)
        if sort:
            params["sort"] = sort
        data = client.get("discover/search/objects", params) or {}
    result = (data.get("_embedded") or {}).get("searchResult") or {}
    objs = (result.get("_embedded") or {}).get("objects") or []
    info = result.get("page") or {}
    rows = []
    for o in objs:
        it = (o.get("_embedded") or {}).get("indexableObject") or {}
        md = it.get("metadata") or {}
        rows.append(
            {
                "uuid": it.get("uuid"),
                "handle": it.get("handle"),
                "title": first(md, "dc.title") or it.get("name"),
                "authors": [
                    v.get("value") for v in md.get("dc.contributor.author", [])
                ],
                "date": first(md, "dc.date.issued"),
            }
        )
    if as_json:
        print_json({"total": info.get("totalElements"), "page": page, "items": rows})
        return
    table = Table(box=None, pad_edge=False)
    for col in ("handle", "date", "title", "authors", "uuid"):
        table.add_column(col)
    for r in rows:
        authors = "; ".join(r["authors"][:2]) + (" …" if len(r["authors"]) > 2 else "")
        table.add_row(
            r["handle"] or "", r["date"] or "", r["title"] or "", authors, r["uuid"]
        )
    out.print(table)
    err.print(
        f"[dim]{info.get('totalElements', 0)} items; page {page} of "
        f"{max(info.get('totalPages') or 1, 1)}[/]"
    )


@items.command("show")
@click.argument("item_id", metavar="HANDLE|UUID|URL")
@json_option
@profile_option
@pass_app
def items_show(app: App, item_id: str, as_json: bool) -> None:
    """Show an item: metadata and files.

    \b
    Examples:
      dspace-cli item show 123456789/42
      dspace-cli item show https://repo.example.org/items/0b5c… --json
    """
    with app.client() as client:
        uuid = client.resolve(item_id)
        try:
            item = client.get(f"core/items/{uuid}") or {}
        except NotFound:
            raise NotFound(f"no item {item_id} (or it is not an item)", 404) from None
        bundles = []
        for b in client.paginate(
            f"core/items/{uuid}/bundles", "bundles", {"embed": "bitstreams"}
        ):
            bits = (b.get("_embedded") or {}).get("bitstreams") or {}
            bits = (
                (bits.get("_embedded") or {}).get("bitstreams", [])
                if isinstance(bits, dict)
                else []
            )
            bundles.append(
                {
                    "name": b.get("name"),
                    "bitstreams": [
                        {
                            "uuid": s.get("uuid"),
                            "name": s.get("name"),
                            "size": s.get("sizeBytes"),
                            "checksum": (s.get("checkSum") or {}).get("value"),
                            "download": (
                                (s.get("_links") or {}).get("content") or {}
                            ).get("href"),
                        }
                        for s in bits
                    ],
                }
            )
    md = item.get("metadata") or {}
    data = {
        "uuid": item.get("uuid"),
        "handle": item.get("handle"),
        "name": item.get("name"),
        "inArchive": item.get("inArchive"),
        "withdrawn": item.get("withdrawn"),
        "discoverable": item.get("discoverable"),
        "lastModified": item.get("lastModified"),
        "url": f"{app.profile().url}/items/{item.get('uuid')}",
        "metadata": {
            k: [
                {"value": v.get("value"), "language": v.get("language")}
                | ({"authority": v["authority"]} if v.get("authority") else {})
                for v in sorted(vals, key=lambda x: x.get("place", 0))
            ]
            for k, vals in sorted(md.items())
        },
        "bundles": bundles,
    }
    if as_json:
        print_json(data)
        return
    out.print(f"[bold]{escape(data['name'] or '')}[/]")
    state = "archived" if data["inArchive"] else "not archived"
    if data["withdrawn"]:
        state = "withdrawn"
    out.print(f"[cyan]{escape(data['handle'] or '-')}[/]  {data['uuid']}  {state}")
    out.print(escape(data["url"]))
    table = Table(box=None, pad_edge=False, show_header=False)
    table.add_column(style="dim")
    table.add_column()
    for k, vals in data["metadata"].items():
        for v in vals:
            text = v["value"] or ""
            if v.get("language"):
                text += f"  [{v['language']}]"
            table.add_row(k, escape(text))
            k = ""
    out.print(table)
    for b in bundles:
        out.print(f"[bold]{escape(b['name'] or '')}[/]")
        for s in b["bitstreams"]:
            out.print(
                f"  {escape(s['name'] or '')}  {s['size']} B  [dim]{s['uuid']}[/]"
            )


cli.add_command(items, "items")
cli.add_command(items, "item")


# --- import -----------------------------------------------------------------

LEVEL_STYLE = {"ok": "green", "warn": "yellow", "error": "red", "info": "dim"}


@cli.command("import", context_settings=CONTEXT)
@click.argument("records", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--files-dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Directory the records' 'file' paths are relative to "
    "(default: that of RECORDS).",
)
@click.option(
    "--collection",
    metavar="COLLECTION",
    help="Collection for records that name none (handle, UUID, URL, name or path).",
)
@click.option("--dry-run", is_flag=True, help="Check everything, write nothing.")
@click.option(
    "--deposit/--workspace",
    default=True,
    show_default=True,
    help="Deposit into the review workflow, or leave the submissions in your "
    "workspace.",
)
@click.option(
    "--accept-license",
    is_flag=True,
    help="Accept the deposit licence of every collection without asking. "
    "Without it, the licence of each collection is shown and you are asked "
    "(once per collection; 'always' remembers it until the text changes).",
)
@click.option(
    "--log",
    "log_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Import log (JSON Lines); default: RECORDS with .import-log.jsonl.",
)
@click.option(
    "--force-metadata",
    is_flag=True,
    help="Write fields that the submission form does not have straight into the "
    "item's metadata (before the deposit).",
)
@profile_option
@pass_app
@click.pass_context
def import_(
    ctx: click.Context,
    app: App,
    records: Path,
    files_dir: Path | None,
    collection: str | None,
    dry_run: bool,
    deposit: bool,
    log_path: Path | None,
    force_metadata: bool,
    accept_license: bool,
) -> None:
    """Import publications (metadata + file) as submissions.

    RECORDS is a JSON file of records with Dublin Core keys (see README). For
    each record: a new submission in its collection, the fields in the
    sections of the collection's form, the file uploaded, then deposit (or
    leave in the workspace). Records done before (by the log) are skipped.

    Before anything is written you are shown the deposit licence of each
    collection and asked to accept it: [y]es (this run), [n]o (its records are
    not written) or [a]lways (remembered until the licence text changes; see
    `dspace-cli license`). Without a terminal, give --accept-license.

    \b
    Examples:
      dspace-cli import records.json --files-dir pdf/ --dry-run
      dspace-cli import records.json --files-dir pdf/ --collection 123456789/7
      dspace-cli import records.json --files-dir pdf/ --collection Artykuły
      dspace-cli import records.json --files-dir pdf/ --workspace --log run1.jsonl
      dspace-cli import records.json --files-dir pdf/ --accept-license
    """
    recs = load_records(records)
    if not recs:
        raise UsageError(f"{records}: no records")
    files_dir = files_dir or records.resolve().parent
    if log_path is None:
        log_path = records.with_name(records.stem + ".import-log.jsonl")
    log = ImportLog(log_path)
    profile = app.profile()

    def report(level: str, message: str) -> None:
        if level == "head":
            err.print(f"[bold]{escape(message)}[/]")
        else:
            style = LEVEL_STYLE.get(level, "")
            err.print(
                f"  [{style}]{escape(message)}[/]" if style else f"  {escape(message)}"
            )

    with app.client(require_login=True) as client:
        who = client.status()
        eperson = (who.get("_embedded") or {}).get("eperson") or {}
        mode = "dry run" if dry_run else "deposit" if deposit else "workspace"
        err.print(
            f"{len(recs)} records -> {escape(profile.url)} as "
            f"{escape(str(eperson.get('email') or '?'))} ({mode}); "
            f"log {escape(str(log_path))}"
        )
        importer = Importer(
            client,
            files_dir=files_dir,
            deposit=deposit,
            dry_run=dry_run,
            force_metadata=force_metadata,
            default_collection=collection,
            log=None if dry_run else log,
            ui_url=profile.url,
            report=report,
            accept_license=accept_license,
            ask_license=ask_license if stdin_is_tty() else None,
            licenses=LicenseStore(),
            profile=profile.name,
        )
        if dry_run:
            importer.log = _ReadOnlyLog(log)
        summary = importer.run(recs)
    counts = ", ".join(f"{k}: {v}" for k, v in sorted(summary.counts.items()))
    err.print(f"[bold]Done.[/] {counts}")
    if summary.failed:
        ctx.exit(1)


ANSWERS = {"y": YES, "yes": YES, "n": NO, "no": NO, "a": ALWAYS, "always": ALWAYS}


def ask_license(req: LicenseRequest) -> str:
    """Show a collection's deposit licence and ask: yes, no or always."""
    where = req.handle or req.collection_uuid
    name = f"{req.collection_name or 'collection'} ({where})"
    n = req.records
    err.print()
    if req.changed:
        err.print(
            f"[bold yellow]The deposit licence of {escape(name)} has changed[/] "
            "since you accepted it with 'always'. Please read it again."
        )
    else:
        err.print(f"[bold]Deposit licence of {escape(name)}[/]")
    text = req.license.text.strip() or "(DSpace gives no licence text for it.)"
    kind = "collection's own licence" if req.license.custom else "repository default"
    # Plain text, never cropped: the whole licence must be readable.
    err.rule(kind, align="left")
    err.print(escape(text))
    err.rule()
    err.print(
        f"Accepting it grants it for the {n} record{'s' if n != 1 else ''} of "
        "this collection in this import (the licence step of the submission)."
    )
    while True:
        answer = click.prompt(
            "Accept? [y]es / [n]o / [a]lways",
            default="",
            show_default=False,
            prompt_suffix=" ",
            err=True,
        )
        choice = ANSWERS.get(answer.strip().lower())
        if choice:
            return choice
        err.print("Please answer y (yes), n (no) or a (always).")


class _ReadOnlyLog(ImportLog):
    """The log as read, for a dry run: shows what would be skipped, writes nothing."""

    def __init__(self, log: ImportLog):
        self.path = None
        self.state = dict(log.state)


# --- license ----------------------------------------------------------------


@cli.group("license", context_settings=CONTEXT)
def license_() -> None:
    """Deposit licences and the acceptances remembered with 'always'.

    Stored in ~/.config/dspace-cli/licenses.json (mode 600), per profile and
    collection, with the sha256 of the licence text: a changed text is asked
    about again.
    """


def _acceptance_rows(app: App, check: bool) -> list[dict[str, Any]]:
    stored = LicenseStore().all(app.selected)
    rows = []
    client = app.client() if check and stored else None
    try:
        for uuid, acc in sorted(
            stored.items(), key=lambda kv: (kv[1].collection or "", kv[0])
        ):
            row: dict[str, Any] = {
                "collection_uuid": uuid,
                "collection": acc.collection,
                "handle": acc.handle,
                "accepted": acc.accepted,
                "sha256": acc.sha256,
                "status": "not checked",
            }
            if client is not None:
                try:
                    current = fetch_license(client, uuid)
                except DSpaceError as exc:
                    row["status"] = f"not readable: {exc}"
                else:
                    row["status"] = (
                        "valid" if current.sha256 == acc.sha256 else "changed"
                    )
            rows.append(row)
    finally:
        if client is not None:
            client.close()
    return rows


@license_.command("list")
@click.option(
    "--no-check",
    is_flag=True,
    help="Do not ask DSpace whether the licence texts are still the same.",
)
@json_option
@profile_option
@pass_app
def license_list(app: App, no_check: bool, as_json: bool) -> None:
    """List the licences accepted with 'always' for this profile.

    STATUS is "valid" while the collection's licence text is the one accepted,
    "changed" when it differs (the next import asks again).
    """
    rows = _acceptance_rows(app, check=not no_check)
    if as_json:
        print_json(rows)
        return
    if not rows:
        err.print(f"No licences accepted with 'always' for profile {app.selected}.")
        return
    table = Table(box=None, pad_edge=False)
    for col in ("collection", "handle", "accepted", "status", "uuid"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            escape(r["collection"] or ""),
            r["handle"] or "",
            r["accepted"],
            r["status"],
            r["collection_uuid"],
        )
    out.print(table)


@license_.command("show")
@click.argument("collection", metavar="COLLECTION")
@json_option
@profile_option
@pass_app
def license_show(app: App, collection: str, as_json: bool) -> None:
    """Show the deposit licence of COLLECTION (handle, UUID, URL, name or path)."""
    with app.client() as client:
        coll = resolve_collection(client, collection)
        lic = fetch_license(client, coll["uuid"])
    acc = LicenseStore().get(app.selected, coll["uuid"])
    data = {
        "collection_uuid": coll["uuid"],
        "collection": coll.get("name"),
        "handle": coll.get("handle"),
        "custom": lic.custom,
        "sha256": lic.sha256,
        "text": lic.text,
        "always": None
        if acc is None
        else {
            "accepted": acc.accepted,
            "valid": acc.sha256 == lic.sha256,
        },
    }
    if as_json:
        print_json(data)
        return
    kind = "collection's own licence" if lic.custom else "repository default"
    out.print(
        f"[bold]{escape(coll.get('name') or '')}[/]  "
        f"[cyan]{escape(coll.get('handle') or '')}[/]  [dim]{coll['uuid']}[/]"
    )
    out.print(f"{kind}, sha256 {lic.sha256}")
    if acc is None:
        out.print("not accepted with 'always'")
    elif acc.sha256 == lic.sha256:
        out.print(f"accepted with 'always' on {acc.accepted}")
    else:
        out.print(
            f"accepted with 'always' on {acc.accepted}, but the text has changed "
            "since: the next import asks again"
        )
    out.print()
    out.print(escape(lic.text.strip() or "(DSpace gives no licence text.)"))


@license_.command("forget")
@click.argument("collections", nargs=-1, metavar="[COLLECTION]...")
@profile_option
@pass_app
def license_forget(app: App, collections: tuple[str, ...]) -> None:
    """Forget 'always' acceptances: of COLLECTION, or all.

    COLLECTION is a handle, UUID or URL, or a collection name or path (looked
    up in the repository).

    Without COLLECTION, every acceptance of the profile is forgotten. The next
    import asks again.

    \b
    Examples:
      dspace-cli license forget 123456789/7
      dspace-cli license forget --profile apoz
    """
    store = LicenseStore()
    profile = app.selected
    if not collections:
        dropped = store.forget(profile)
        err.print(
            f"Forgot {len(dropped)} licence acceptance"
            f"{'s' if len(dropped) != 1 else ''} of profile {escape(profile)}."
        )
        return
    missing = []
    for ref in collections:
        if is_id(ref):
            _, ident = parse_object_id(ref)
        else:
            with app.client() as client:
                ident = Resolver(client).resolve(ref)
        dropped = store.forget(profile, ident)
        if dropped:
            err.print(f"Forgot the licence acceptance of {escape(ref)}.")
        else:
            missing.append(ref)
    if missing:
        raise NotFound(
            "no licence accepted with 'always' for " + ", ".join(missing),
            hint="dspace-cli license list",
        )


# --- form -------------------------------------------------------------------


@cli.group(context_settings=CONTEXT)
def form() -> None:
    """Submission forms of collections."""


def _field_row(
    client: DSpaceClient, spec: Any, f: FieldSpec, *, values: bool
) -> dict[str, Any]:
    entries = None
    if values and f.vocabulary and f.closed:
        entries = [
            {"value": e.get("value"), "display": e.get("display")}
            for e in vocabulary_entries(client, spec, f.vocabulary)
        ] or None
    return {
        "metadata": f.metadata,
        "label": f.label,
        "required": f.required,
        "repeatable": f.repeatable,
        "input_type": f.input_type,
        "vocabulary": f.vocabulary,
        "closed": f.closed,
        "values": entries,
        "type_bind": f.type_bind,
        "regex": f.regex,
        "alternatives": f.alternatives if len(f.alternatives) > 1 else [],
    }


def _values_text(r: dict[str, Any]) -> str:
    if not r["vocabulary"]:
        return ""
    if not r["values"]:
        return f"{r['vocabulary']} ({'closed' if r['closed'] else 'open'})"
    vals = [str(v["value"]) for v in r["values"]]
    shown = ", ".join(vals[:8]) + (f", … ({len(vals)})" if len(vals) > 8 else "")
    return f"{r['vocabulary']}: {shown}"


@form.command("show")
@click.argument("collection", metavar="COLLECTION")
@click.option(
    "--no-values", is_flag=True, help="Do not read the values of closed lists."
)
@json_option
@profile_option
@pass_app
def form_show(app: App, collection: str, no_values: bool, as_json: bool) -> None:
    """Show the submission form of COLLECTION.

    COLLECTION is a handle, UUID or URL, or the collection's name ("Artykuły")
    or path ("Publikacje pracowników/Artykuły": the end of the path from the
    top community is enough; a slash in a name is written \\/).

    The sections (steps) of the collection's submission and the fields of its
    forms: metadata key, label, required, repeatable, input type, value list
    or vocabulary, and the types a field is shown for. These are the record
    fields `import` puts into the form; any other field is an error unless
    --force-metadata writes it to the item directly. Needs a login (DSpace
    shows submission forms only to logged-in users).

    \b
    Examples:
      dspace-cli form show 123456789/7
      dspace-cli form show "Publikacje pracowników/Artykuły"
      dspace-cli form show 123456789/7 --json | jq -r '.sections[].fields[].metadata'
    """
    with app.client(require_login=True) as client:
        coll = resolve_collection(client, collection)
        spec = load_form_spec(client, coll["uuid"])
        sections = [
            {
                "id": s.id,
                "type": s.type,
                "mandatory": s.mandatory,
                "form": s.form,
                "fields": [
                    _field_row(client, spec, f, values=not no_values) for f in s.fields
                ],
            }
            for s in spec.sections
        ]
    data = {
        "collection": {
            "uuid": coll["uuid"],
            "name": coll.get("name"),
            "handle": coll.get("handle"),
        },
        "definition": spec.definition,
        "sections": sections,
        "protected": sorted(PROTECTED),
    }
    if as_json:
        print_json(data)
        return
    out.print(
        f"[bold]{escape(coll.get('name') or '')}[/]  "
        f"[cyan]{escape(coll.get('handle') or '')}[/]  [dim]{coll['uuid']}[/]"
    )
    out.print(f"submission definition: {escape(str(spec.definition))}")
    describe = {
        "upload": "file upload",
        "license": "deposit licence (granted by import once you accept it)",
        "collection": "choice of collection",
    }
    for s in sections:
        flags = "mandatory" if s["mandatory"] else "optional"
        out.print()
        if s["type"] != "submission-form":
            what = describe.get(s["type"] or "", s["type"] or "?")
            out.print(f"[bold]{escape(s['id'])}[/]  {escape(what)} [dim]({flags})[/]")
            continue
        out.print(
            f"[bold]{escape(s['id'])}[/]  form {escape(str(s['form']))} "
            f"[dim]({flags})[/]"
        )
        table = Table(box=None, pad_edge=False)
        for col in ("metadata", "label", "req", "rep", "input", "values", "shown for"):
            table.add_column(col)
        for r in s["fields"]:
            table.add_row(
                r["metadata"],
                escape(r["label"] or ""),
                "yes" if r["required"] else "",
                "yes" if r["repeatable"] else "",
                escape(r["input_type"] or ""),
                escape(_values_text(r)),
                escape(", ".join(r["type_bind"])),
            )
        out.print(table)
    out.print()
    err.print(
        "[dim]Record fields not listed here are not in the form: `import` stops "
        "on them unless --force-metadata writes them to the item directly. "
        f"Never imported: {', '.join(sorted(PROTECTED))}.[/]"
    )


# --- news -------------------------------------------------------------------


@cli.group(context_settings=CONTEXT)
def news() -> None:
    """News ("Aktualności") of a dspace-iplweb repository.

    The items are values of the Site field dspace.cms.news (dspace-iplweb,
    dspace-plain's iplweb-news plugin): one JSON object per item. Writes need
    a site administrator's login and change only the values concerned; the
    checks and limits are those of the UI's editor, so the UI accepts what is
    written here.
    """


def _read_html(html: str | None, html_file: Any) -> str | None:
    if html is not None and html_file is not None:
        raise UsageError("give --html or --html-file, not both")
    if html_file is not None:
        try:
            html = html_file.read()
        except UnicodeDecodeError as exc:
            raise UsageError(f"{html_file.name}: not UTF-8 text ({exc})") from None
    return None if html is None else cms.js_trim(html.replace("\r\n", "\n"))


def _news_lang(lang: str | None) -> str | None:
    if lang is None:
        return None
    return "" if lang in ("", "all") else lang


def _warn_unsafe(what: str, html: str) -> None:
    found = cms.unsafe_markup(html)
    if found:
        err.print(
            f"[yellow]Warning:[/] {escape(what)} contains "
            f"{escape(', '.join(found))}: the pages remove it when they show the "
            "text (scripts, styles, frames, forms, event attributes, javascript: "
            "links are never shown)."
        )


def _cache_note() -> None:
    err.print(f"[dim]{escape(cms.PLAIN_CACHE_NOTE)}[/]")


def _write_news(
    client: DSpaceClient,
    site: dict[str, Any],
    current: cms.News,
    items: list[cms.NewsItem],
) -> int:
    """Check and write the new item list; the number of operations sent."""
    cms.check_items(current, items)
    ops = cms.news_operations(current, items)
    if ops:
        cms.patch_site(client, site, ops)
    return len(ops)


def _news_row(item: cms.NewsItem) -> dict[str, Any]:
    return item.as_dict() | {"text": cms.html_to_text(item.html)}


def _flags(item: cms.NewsItem) -> str:
    return ", ".join(
        f
        for f, on in (
            ("pinned", item.pinned),
            ("hidden", item.hidden),
            ("unlisted", item.unlisted),
        )
        if on
    )


@news.command("list")
@click.option("--all", "show_all", is_flag=True, help="Hidden and unlisted items too.")
@click.option(
    "--lang",
    metavar="LANG",
    help="Only what visitors of this UI language see (items in LANG and for "
    "all languages).",
)
@json_option
@profile_option
@pass_app
def news_list(app: App, show_all: bool, lang: str | None, as_json: bool) -> None:
    """List the news, in page order (pinned first, then newest).

    Without --all, hidden and unlisted items are left out (as visitors see
    the list on /news).

    \b
    Examples:
      dspace-cli news list --all
      dspace-cli news list --lang pl --json | jq -r '.[].slug'
    """
    with app.client() as client:
        current = cms.load_news(cms.load_site(client))
    items = cms.sort_news(current.items)
    if not show_all:
        items = [i for i in items if not i.hidden and not i.unlisted]
    if lang is not None:
        lang = _news_lang(lang)
        items = [i for i in items if i.lang in ("", lang)]
    if as_json:
        print_json([i.as_dict() for i in items])
        return
    if items:
        table = Table(box=None, pad_edge=False)
        for col in ("slug", "title", "date", "lang", "flags"):
            table.add_column(col)
        for i in items:
            table.add_row(i.slug, escape(i.title), i.date, i.lang or "all", _flags(i))
        out.print(table)
    else:
        err.print("No news items.")
    hidden = sum(1 for i in current.items if i.hidden)
    unlisted = sum(1 for i in current.items if i.unlisted)
    left = ", ".join(
        f"{n} {what}" for n, what in ((hidden, "hidden"), (unlisted, "unlisted")) if n
    )
    err.print(
        f"[dim]{len(current.items)} of at most {cms.LIMIT_ITEMS} items"
        + (f" ({left})" if left else "")
        + f", {round(current.size() * 100 / cms.LIMIT_TOTAL)}% of the space.[/]"
    )
    if current.invalid:
        err.print(
            f"[yellow]{len(current.invalid)} stored value(s) of {cms.NEWS_FIELD} "
            "are not valid news items (left as they are).[/]"
        )


@news.command("show")
@click.argument("ref", metavar="SLUG")
@click.option("--html", "raw_html", is_flag=True, help="Print the HTML source.")
@json_option
@profile_option
@pass_app
def news_show(app: App, ref: str, raw_html: bool, as_json: bool) -> None:
    """Show one news item (SLUG: its address, or its id).

    \b
    Examples:
      dspace-cli news show new-version-of-the-repository
      dspace-cli news show new-version-of-the-repository --html > item.html
    """
    with app.client() as client:
        item = cms.load_news(cms.load_site(client)).find(ref)
        url = f"{app.profile().url}/news/{item.slug}"
    if as_json:
        print_json(_news_row(item) | {"url": url})
        return
    if raw_html:
        click.echo(item.html)
        return
    out.print(f"[bold]{escape(item.title)}[/]")
    out.print(
        f"{item.date}  {item.lang or 'all languages'}"
        + (f"  {_flags(item)}" if _flags(item) else "")
        + f"  [dim]id {item.id}[/]"
    )
    out.print(escape(url))
    out.print()
    out.print(escape(cms.html_to_text(item.html)))


html_options = [
    click.option("--html", "html", metavar="TEXT", help="The text, as HTML."),
    click.option(
        "--html-file",
        type=click.File("r", encoding="utf-8"),
        metavar="FILE",
        help="Read the HTML text from FILE (- for standard input).",
    ),
]


def with_html_options(f: Any) -> Any:
    for option in reversed(html_options):
        f = option(f)
    return f


@news.command("add")
@click.option("--title", required=True, help=f"Up to {cms.LIMIT_TITLE} characters.")
@click.option(
    "--slug",
    help="Address: /news/SLUG (default: made from the title, unique).",
)
@click.option("--date", "date_", metavar="YYYY-MM-DD", help="Default: today.")
@click.option(
    "--lang",
    default="",
    metavar="LANG",
    help="UI language that shows the item (pl, en); default: all languages.",
)
@with_html_options
@click.option("--pinned", is_flag=True, help="Show before the others.")
@click.option("--hidden", is_flag=True, help="Only administrators see it.")
@click.option(
    "--unlisted",
    is_flag=True,
    help="Not in the news list and the home page block; its page is there.",
)
@profile_option
@pass_app
def news_add(
    app: App,
    title: str,
    slug: str | None,
    date_: str | None,
    lang: str,
    html: str | None,
    html_file: Any,
    pinned: bool,
    hidden: bool,
    unlisted: bool,
) -> None:
    """Add a news item.

    \b
    Examples:
      dspace-cli news add --title "Nowa wersja repozytorium" --lang pl \\
          --html-file nowa-wersja.html
      dspace-cli news add --title "Break on Friday" --html "<p>…</p>" --hidden
    """
    text = _read_html(html, html_file)
    if text is None:
        raise UsageError("give the text: --html TEXT or --html-file FILE")
    with app.client(require_login=True) as client:
        site = cms.load_site(client)
        current = cms.load_news(site)
        taken = [i.slug for i in current.items]
        item = cms.NewsItem(
            id=cms.new_id(),
            title=cms.js_trim(title),
            date=date_ or date.today().isoformat(),
            html=text,
            lang=_news_lang(lang) or "",
            pinned=pinned,
            hidden=hidden,
            unlisted=True if unlisted else None,
            slug=slug if slug is not None else cms.unique_slug(title, taken),
        )
        _warn_unsafe("the text", item.html)
        _write_news(client, site, current, [*current.items, item])
        url = f"{app.profile().url}/news/{item.slug}"
    err.print(f"Added {escape(item.title)} [dim](id {item.id})[/]: {escape(url)}")
    _cache_note()


@news.command("edit")
@click.argument("ref", metavar="SLUG")
@click.option("--title")
@click.option("--date", "date_", metavar="YYYY-MM-DD")
@click.option("--lang", metavar="LANG", help="A UI language, or 'all'.")
@click.option(
    "--slug", help="New address (links shared with the old one stop working)."
)
@with_html_options
@click.option(
    "--unlisted/--listed",
    default=None,
    help="Leave out of / put back into the news list and the home page block.",
)
@profile_option
@pass_app
def news_edit(
    app: App,
    ref: str,
    title: str | None,
    date_: str | None,
    lang: str | None,
    slug: str | None,
    html: str | None,
    html_file: Any,
    unlisted: bool | None,
) -> None:
    """Change a news item (SLUG: its address, or its id).

    Only the options given change. The address does not follow a new title.

    \b
    Examples:
      dspace-cli news edit nowa-wersja --html-file nowa-wersja.html
      dspace-cli news edit nowa-wersja --date 2026-12-15 --lang all
    """
    text = _read_html(html, html_file)
    changes: dict[str, Any] = {
        k: v
        for k, v in {
            "title": cms.js_trim(title) if title is not None else None,
            "date": date_,
            "lang": _news_lang(lang),
            "slug": slug,
            "html": text,
            "unlisted": unlisted,
        }.items()
        if v is not None
    }
    if not changes:
        raise UsageError(
            "nothing to change: give --title, --date, --lang, --slug, --html, "
            "--html-file or --unlisted/--listed"
        )
    if text is not None:
        _warn_unsafe("the text", text)
    _change_news(app, ref, changes, "Saved")


def _change_news(app: App, ref: str, changes: dict[str, Any], done: str) -> None:
    with app.client(require_login=True) as client:
        site = cms.load_site(client)
        current = cms.load_news(site)
        old = current.find(ref)
        new = dataclasses.replace(old, **changes)
        items = [new if i is old else i for i in current.items]
        sent = _write_news(client, site, current, items)
    if not sent:
        err.print(f"{escape(new.title)}: nothing changed.")
        return
    err.print(f"{done}: {escape(new.title)} [dim]({new.slug})[/]")
    _cache_note()


def _flag_command(name: str, changes: dict[str, bool], done: str, doc: str) -> None:
    @news.command(name, help=doc + "\n\nSLUG: the item's address, or its id.")
    @click.argument("ref", metavar="SLUG")
    @profile_option
    @pass_app
    def command(app: App, ref: str) -> None:
        _change_news(app, ref, changes, done)


_flag_command("pin", {"pinned": True}, "Pinned", "Pin a news item (shown first).")
_flag_command("unpin", {"pinned": False}, "Unpinned", "Unpin a news item.")
_flag_command(
    "hide",
    {"hidden": True},
    "Hidden",
    "Hide a news item (kept; only administrators see it).",
)
_flag_command("unhide", {"hidden": False}, "Shown", "Show a hidden news item again.")
_flag_command(
    "unlist",
    {"unlisted": True},
    "Unlisted",
    "Leave a news item out of the news list and the home page block (its "
    "page stays at /news/SLUG).",
)
_flag_command(
    "relist",
    {"unlisted": False},
    "Listed",
    "Put an unlisted news item back into the news list.",
)


@news.command("delete")
@click.argument("ref", metavar="SLUG")
@click.option("-y", "--yes", is_flag=True, help="Do not ask.")
@profile_option
@pass_app
def news_delete(app: App, ref: str, yes: bool) -> None:
    """Delete a news item (SLUG: its address, or its id)."""
    with app.client(require_login=True) as client:
        site = cms.load_site(client)
        current = cms.load_news(site)
        item = current.find(ref)
        if not yes:
            if not stdin_is_tty():
                raise UsageError(
                    f"delete {item.title!r}? No terminal to ask on: add --yes"
                )
            click.confirm(
                f"Delete the news item {item.title!r} ({item.date})?", abort=True
            )
        _write_news(client, site, current, [i for i in current.items if i is not item])
    err.print(f"Deleted {escape(item.title)}.")
    _cache_note()


@news.command("export")
@click.argument(
    "directory", type=click.Path(file_okay=False, path_type=Path), metavar="DIR"
)
@profile_option
@pass_app
def news_export(app: App, directory: Path) -> None:
    """Write every news item to DIR/<slug>.html, for editing in an editor.

    Each file starts with front matter (id, title, date, lang, pinned,
    hidden, unlisted, slug; strings in JSON quotes), then the HTML text. Change the
    files, add new ones (without an id), then `news import DIR`.

    \b
    Example:
      dspace-cli news export news/
      $EDITOR news/*.html
      dspace-cli news import news/ --dry-run
      dspace-cli news import news/
    """
    with app.client() as client:
        current = cms.load_news(cms.load_site(client))
    directory.mkdir(parents=True, exist_ok=True)
    for item in cms.sort_news(current.items):
        (directory / f"{item.slug}.html").write_text(
            cms.to_front_matter(item), encoding="utf-8"
        )
    err.print(f"Wrote {len(current.items)} news item(s) to {escape(str(directory))}.")
    if current.invalid:
        err.print(
            f"[yellow]{len(current.invalid)} stored value(s) are not valid news "
            "items: not exported (and left as they are by import).[/]"
        )


@news.command("import")
@click.argument(
    "directory",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    metavar="DIR",
)
@click.option("--dry-run", is_flag=True, help="Show the changes, write nothing.")
@click.option(
    "--delete-missing",
    is_flag=True,
    help="Delete stored items that have no file in DIR (asks first).",
)
@click.option("-y", "--yes", is_flag=True, help="Do not ask before deleting.")
@profile_option
@pass_app
def news_import(
    app: App, directory: Path, dry_run: bool, delete_missing: bool, yes: bool
) -> None:
    """Write the news files of DIR (as `news export` makes them) back.

    A file with the id of a stored item changes that item (only when its
    content differs); a file without an id (or with an unknown one) is a new
    item: its address is the slug of the front matter, else the file name.
    Stored items without a file are kept, unless --delete-missing. Every
    change is checked first and all are written in one request.
    """
    files = sorted(directory.glob("*.html"))
    if not files:
        raise UsageError(f"no *.html files in {directory}")
    with app.client(require_login=not dry_run) as client:
        site = cms.load_site(client)
        current = cms.load_news(site)
        by_id = {i.id: i for i in current.items}
        items = list(current.items)
        seen: set[str] = set()
        report: list[tuple[str, str]] = []
        for path in files:
            try:
                fields = cms.from_front_matter(path.read_text("utf-8"), path.name)
            except UnicodeDecodeError as exc:
                raise UsageError(f"{path.name}: not UTF-8 text ({exc})") from None
            fid = fields.pop("id", "") or ""
            if "lang" in fields:
                fields["lang"] = _news_lang(fields["lang"]) or ""
            if "title" in fields:
                fields["title"] = cms.js_trim(fields["title"])
            if fid in seen:
                raise UsageError(f"{path.name}: the id {fid!r} is in another file too")
            old = by_id.get(fid)
            if old is not None:
                seen.add(fid)
                new = dataclasses.replace(old, **fields)
                if new != old:
                    items[items.index(old)] = new
                    report.append(("changed", new.slug))
                continue
            taken = [i.slug for i in items]
            slug = fields.pop("slug", "") or cms.unique_slug(path.stem, taken)
            item = cms.NewsItem(
                id=fid or cms.new_id(),
                title=fields.get("title", ""),
                date=fields.get("date") or date.today().isoformat(),
                html=fields.get("html", ""),
                lang=_news_lang(fields.get("lang", "")) or "",
                pinned=fields.get("pinned", False),
                hidden=fields.get("hidden", False),
                unlisted=fields.get("unlisted"),
                slug=slug,
            )
            seen.add(item.id)
            items.append(item)
            report.append(("new", item.slug))
        missing = [i for i in current.items if i.id not in seen]
        if delete_missing and missing:
            items = [i for i in items if i.id in seen]
            report.extend(("deleted", i.slug) for i in missing)
        for item in items:
            if item.id not in by_id or by_id[item.id] != item:
                _warn_unsafe(item.slug, item.html)
        cms.check_items(current, items)
        for what, slug in report:
            out.print(f"{what:8} {slug}")
        if missing and not delete_missing:
            err.print(
                f"[dim]{len(missing)} stored item(s) have no file and are kept: "
                + escape(", ".join(i.slug for i in missing))
                + "[/]"
            )
        if not report:
            err.print("Nothing to change.")
            return
        if dry_run:
            err.print("[dim]Dry run: nothing written.[/]")
            return
        if delete_missing and missing and not yes:
            if not stdin_is_tty():
                raise UsageError(
                    f"{len(missing)} item(s) would be deleted; no terminal to ask "
                    "on: add --yes"
                )
            click.confirm(f"Delete {len(missing)} news item(s)?", abort=True)
        _write_news(client, site, current, items)
    err.print(f"Saved {len(report)} change(s).")
    _cache_note()


# --- site texts --------------------------------------------------------------


@cli.group("texts", context_settings=CONTEXT)
def texts() -> None:
    """Site texts of a dspace-iplweb repository (footer, privacy statement…).

    The texts the administrators edit in the UI under "Site texts": values of
    Site fields (dspace.cms.*, dc.rights), one per UI language; robots.txt
    one for all languages. TEXT is a short name (footer) or the field
    (dspace.cms.footer); `texts list` shows them all.
    """


def _lang_value(lang: str | None) -> str | None:
    """--lang: a language code; 'none' = the value without a language."""
    return None if lang in (None, "", "none") else lang


def _text_rows(site: dict[str, Any], t: cms.SiteText) -> list[dict[str, Any]]:
    return [
        {"language": v["language"], "value": v["value"]}
        for v in cms.text_values(site, t.key)
        if v["value"].strip()
    ]


@texts.command("list")
@json_option
@profile_option
@pass_app
def texts_list(app: App, as_json: bool) -> None:
    """The site texts, where they are shown and which languages are filled."""
    with app.client() as client:
        site = cms.load_site(client)
    rows = [
        {
            "name": t.name,
            "field": t.key,
            "label": t.label,
            "format": t.format,
            "shown": t.shown,
            "single": t.single,
            "languages": [v["language"] or "" for v in _text_rows(site, t)],
        }
        for t in cms.SITE_TEXTS
    ]
    if as_json:
        print_json(rows)
        return
    table = Table(box=None, pad_edge=False)
    for col in ("name", "text", "field", "filled", "shown"):
        table.add_column(col)
    for r in rows:
        filled = ", ".join(
            lang or ("all" if r["single"] else "no language") for lang in r["languages"]
        )
        table.add_row(
            r["name"], r["label"], r["field"], filled or "[dim]empty[/]", r["shown"]
        )
    out.print(table)


@texts.command("show")
@click.argument("name", metavar="TEXT")
@click.option(
    "--lang", metavar="LANG", help="Only this language ('none': without one)."
)
@json_option
@profile_option
@pass_app
def texts_show(app: App, name: str, lang: str | None, as_json: bool) -> None:
    """Print a site text as stored (HTML or plain text).

    \b
    Examples:
      dspace-cli texts show footer --lang pl > footer.pl.html
      dspace-cli texts show robots
    """
    t = cms.site_text(name)
    with app.client() as client:
        site = cms.load_site(client)
    rows = _text_rows(site, t)
    if lang is not None and not t.single:
        rows = [r for r in rows if (r["language"] or None) == _lang_value(lang)]
    if t.single:
        rows = rows[:1]
    if as_json:
        print_json({"name": t.name, "field": t.key, "values": rows})
        return
    if not rows:
        err.print(
            f"{t.label}: empty" + (f" in {lang}" if lang and not t.single else "")
        )
        return
    if len(rows) == 1:
        click.echo(rows[0]["value"])
        return
    for r in rows:
        err.print(f"[bold]--- {escape(r['language'] or 'no language')}[/]")
        click.echo(r["value"])


@texts.command("set")
@click.argument("name", metavar="TEXT")
@click.option(
    "--lang",
    metavar="LANG",
    help="UI language of the text (pl, en; 'none': without a language). "
    "Required, except for robots.",
)
@click.option("--text", "value", metavar="TEXT", help="The new text.")
@click.option(
    "--file",
    "file",
    type=click.File("r", encoding="utf-8"),
    metavar="FILE",
    help="Read the new text from FILE (- for standard input).",
)
@profile_option
@pass_app
def texts_set(
    app: App, name: str, lang: str | None, value: str | None, file: Any
) -> None:
    """Set a site text in one language; the other languages are kept.

    \b
    Examples:
      dspace-cli texts set footer --lang pl --file footer.pl.html
      dspace-cli texts set robots --file robots.txt
    """
    t = cms.site_text(name)
    if t.single:
        lang = None
    elif lang is None:
        raise UsageError(f"{t.name} has one text per UI language: give --lang")
    if (value is None) == (file is None):
        raise UsageError("give the text: --text TEXT or --file FILE (not both)")
    if file is not None:
        try:
            value = file.read()
        except UnicodeDecodeError as exc:
            raise UsageError(f"{file.name}: not UTF-8 text ({exc})") from None
    text = (value or "").replace("\r\n", "\n")
    text = text.strip() if t.format == "html" or t.single else text
    if not text.strip():
        raise UsageError("the text is empty", hint=f"dspace-cli texts clear {t.name}")
    if t.format == "html":
        _warn_unsafe(t.label, text)
    with app.client(require_login=True) as client:
        site = cms.load_site(client)
        ops = cms.text_operations(site, t, _lang_value(lang), text)
        cms.patch_site(client, site, ops)
    err.print(f"Saved {escape(t.label)}" + (f" ({escape(lang)})" if lang else "") + ".")
    if t.key == "dc.rights":
        err.print(
            "[dim]Users who accepted the end user agreement are not asked to "
            "accept it again (the UI's End user agreement page offers that).[/]"
        )
    _cache_note()


@texts.command("clear")
@click.argument("name", metavar="TEXT")
@click.option("--lang", metavar="LANG", help="Language to clear ('none': without one).")
@click.option("-y", "--yes", is_flag=True, help="Do not ask.")
@profile_option
@pass_app
def texts_clear(app: App, name: str, lang: str | None, yes: bool) -> None:
    """Empty a site text in one language (the page then shows its fallback).

    \b
    Example:
      dspace-cli texts clear home-header --lang en
    """
    t = cms.site_text(name)
    if t.single:
        lang = None
    elif lang is None:
        raise UsageError(f"{t.name} has one text per UI language: give --lang")
    with app.client(require_login=True) as client:
        site = cms.load_site(client)
        ops = cms.text_operations(site, t, _lang_value(lang), None)
        if not ops:
            err.print(f"{t.label}: already empty.")
            return
        if not yes:
            if not stdin_is_tty():
                raise UsageError("no terminal to ask on: add --yes")
            click.confirm(
                f"Clear {t.label}" + (f" ({lang})" if lang else "") + "?", abort=True
            )
        cms.patch_site(client, site, ops)
    err.print(
        f"Cleared {escape(t.label)}" + (f" ({escape(lang)})" if lang else "") + "."
    )
    _cache_note()


def main() -> None:
    cli(prog_name="dspace-cli")


if __name__ == "__main__":
    main()


__all__ = ["cli", "main", "run_password_command"]
