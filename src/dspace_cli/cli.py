"""The ``dspace-cli`` command."""

from __future__ import annotations

import getpass
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import click
import httpx
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.tree import Tree

from . import __version__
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


def main() -> None:
    cli(prog_name="dspace-cli")


if __name__ == "__main__":
    main()


__all__ = ["cli", "main", "run_password_command"]
