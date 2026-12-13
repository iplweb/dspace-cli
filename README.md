# dspace-cli

[![tests](https://github.com/iplweb/dspace-cli/actions/workflows/tests.yml/badge.svg)](https://github.com/iplweb/dspace-cli/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

> **dspace-cli is an independent, third-party set of command-line tools.** It is
> not part of DSpace and is not affiliated with, endorsed by or supported by
> LYRASIS or the DSpace project. It is not the `dspace` command that ships with
> DSpace (the server-side CLI, `[dspace]/bin/dspace`); it talks to a DSpace
> server only through its public REST API.

A command line client for the REST API of [DSpace](https://dspace.org) 7, 8, 9
and 10. Work with a remote repository from a terminal, the way `gh` works with
GitHub: log in once, then run commands.

- profiles for several repositories (`--profile apoz`),
- login with your DSpace e-mail and password; the password comes from a
  password manager command (`rbw`, `pass`, `op`…) or a prompt, and is never
  stored; the session token is renewed while in use,
- the community/collection tree, item search, an item's metadata and files,
- **import of publications** (metadata + PDF) from a JSON file as ordinary
  submissions: into the fields of the collection's own submission form, with
  the file uploaded, then deposited into the review workflow (or left in your
  workspace). Dry run, an import log, safe to re-run.
- the **deposit licence** of each collection is shown and you accept it
  (`yes` for this run, `always` until its text changes) — or
  `--accept-license` for scripts,
- `form show`: the fields of a collection's submission form, to see where
  your records' fields will land,
- **news and site texts of a [dspace-iplweb](https://github.com/iplweb/dspace-iplweb)
  repository** (administrators): list, add, edit, pin, hide, delete the news
  ("Aktualności"), export them to files for an editor and import them back;
  show and set the footer, privacy statement, robots.txt and the other site
  texts, one language at a time,
- collections given by **name or path** (`"Artykuły"`,
  `"Publikacje pracowników/Artykuły"`) wherever a handle or UUID is taken.

Every write goes through the same REST calls the DSpace web UI makes for a
new submission, with your account's permissions: nothing an editor would not
see in the review queue.


## Installation

```bash
uv tool install dspace-cli          # once released on PyPI
# the development version:
uv tool install --force git+https://github.com/iplweb/dspace-cli@main
```

Python 3.11+.

## Quick start

```bash
dspace-cli config repo https://repozytorium-apoz.iplweb.pl --profile apoz
dspace-cli auth login --email jan@example.org --password-command 'rbw get "APOZ DSpace"'
dspace-cli collections
dspace-cli import records.json --files-dir pdf/ --dry-run
dspace-cli import records.json --files-dir pdf/
```

## Commands

`dspace-cli <command> --help` shows the options and examples of each command.
Read commands take `--json`. Every command takes `-p/--profile NAME` (also
before the command, or as `DSPACE_CLI_PROFILE`).

| Command | |
|---|---|
| `config repo URL [--profile P] [--email E]` | set a profile's repository (the REST API is found by itself: `URL/server/api`, or give the REST root) |
| `config list`, `config use P`, `config remove P` | list profiles, choose the default one, remove one |
| `auth login [--email E] [--password-command CMD]` | log in; the token is stored, the password is not |
| `auth status`, `auth logout` | who you are (checked with DSpace); end the session |
| `collections [--submittable]` | the community/collection tree with handles and UUIDs; `--submittable`: only collections you may submit to |
| `items search [QUERY] [--scope C] [-n N] [--page P] [--sort F,DESC]` | discovery search (Solr syntax) |
| `item show HANDLE\|UUID\|URL` | metadata, bundles and files (`items show` is the same) |
| `import RECORDS [--files-dir D] [--collection C] [--dry-run] [--deposit\|--workspace] [--accept-license] [--log F] [--force-metadata]` | import records as submissions |
| `form show COLLECTION [--no-values]` | the collection's submission sections and form fields (metadata key, label, required, repeatable, input type, value list/vocabulary, type-bind) |
| `license show COLLECTION` | the collection's deposit licence text and whether you accepted it with `always` |
| `license list [--no-check]` | licences accepted with `always` (profile), and whether each text is still the one accepted |
| `license forget [COLLECTION]...` | forget `always` acceptances: of the collections given, or all of the profile |
| `news list [--all] [--lang L]` | news of a dspace-iplweb repository in page order; `--all`: hidden and unlisted ones too, see [News and site texts](#news-and-site-texts) |
| `news show SLUG [--html]` | one item (its text, or `--html` its HTML source) |
| `news add --title T [--slug S] [--date D] [--lang L] (--html TEXT\|--html-file F) [--pinned] [--hidden] [--unlisted]` | add an item |
| `news edit SLUG [--title] [--date] [--lang] [--slug] [--html\|--html-file] [--unlisted\|--listed]` | change an item |
| `news pin\|unpin\|hide\|unhide\|unlist\|relist SLUG`, `news delete SLUG [--yes]` | flags; delete (asks first) |
| `news export DIR`, `news import DIR [--dry-run] [--delete-missing]` | one `<slug>.html` file with front matter per item, for editing in an editor |
| `texts list`, `texts show TEXT [--lang L]` | the site texts (footer, privacy statement, robots.txt…) and their languages |
| `texts set TEXT --lang L (--file F\|--text T)`, `texts clear TEXT --lang L` | set or empty a site text in one language |

Examples:

```bash
dspace-cli collections --json | jq -r '.. | objects | select(.type=="collection") | .handle'
dspace-cli items search 'dc.contributor.author:Kowalski*' --scope 123456789/7
dspace-cli item show 123456789/42 --json
dspace-cli form show 123456789/7 --json | jq -r '.sections[].fields[].metadata'
dspace-cli form show "Publikacje pracowników/Artykuły"
dspace-cli --profile local auth status
```

Exit codes: `0` success, `1` error (also: some records of an import failed
or were not written because their collection's licence was declined),
`2` bad usage or input (also: a licence to accept and no terminal to ask on), `3` not logged in / session expired / access denied,
`4` not found, `130` interrupted.

### Naming a collection

`COLLECTION` (and `--collection`, `--scope`, a record's `collection`) is
any of:

- a UUID, a handle (`123456789/7`, `hdl:123456789/7`) or a URL of the
  collection; these come first. A bare handle-like value that is no handle
  in the repository (`2024/Reports`) is then tried as a path;
- a name, `Artykuły`, when only one collection has it;
- a path, `Community/Subcommunity/Collection`, matched against the end of
  the collection's full path from its top community, so a path from any
  level works, the full one too: `Publikacje pracowników/Artykuły`,
  `Faculty/Department/Articles`, `Department/Articles`. A `/` inside a
  name is written `\/` (`Reports 2024\/25`), a backslash `\\`.

Names are compared exactly first (after Unicode NFC normalization and
trimming spaces); only when that finds nothing, without regard to case and
runs of spaces. Several matches are an error that lists them with their full
paths and handles (give more of the path, or the handle); no match is an
error that lists similar names. `--scope` also takes a community. The tree is
read from the REST API (`core/communities/search/top`, then each community's
subcommunities and collections) once per run, and only when a name is given.

## Configuration and login

Files are in `~/.config/dspace-cli/` (`$XDG_CONFIG_HOME/dspace-cli`;
`$DSPACE_CLI_CONFIG_DIR` overrides it):

- `config.toml`: profiles (repository URL, REST URL, e-mail, password
  command) and the default profile. No secrets:

  ```toml
  default = "apoz"

  [profiles.apoz]
  url = "https://repozytorium-apoz.iplweb.pl"
  rest = "https://repozytorium-apoz.iplweb.pl/server/api"
  email = "jan@example.org"
  password_command = 'rbw get "APOZ DSpace"'
  ```

- `tokens/<profile>.json` (mode 600, directory 700): the DSpace JWT and its
  expiry.
- `licenses.json` (mode 600): deposit licences accepted with `always`, see
  [Deposit licence](#deposit-licence).

The password is read from the first line of `--password-command`'s output
(run by your shell) or asked for at a prompt; it is never accepted as a
command line argument and never written to disk.

DSpace tokens are short-lived (30 minutes by default). `dspace-cli` renews a
token that is about to expire while you use it. When it has expired:

- with a password command in the profile, `dspace-cli` logs in again by
  itself (long imports keep going);
- without one, commands that need a login stop with
  `Error: the DSpace session has expired` and the hint `dspace-cli auth login`.

Read commands work anonymously too (you see what an anonymous visitor sees).

## Import

```bash
dspace-cli import records.json --files-dir pdf/ --dry-run   # check, write nothing
dspace-cli import records.json --files-dir pdf/             # deposit for review
dspace-cli import records.json --files-dir pdf/ --workspace # leave as drafts
```

The dry run needs a login too: DSpace shows submission forms only to
logged-in users. `dspace-cli form show COLLECTION` lists the fields of a
collection's form: a record field that is not there is an error unless
`--force-metadata` is given.

### Record format

The input is a JSON array of records (or `{"records": [...]}`, or JSON
Lines). A record is an object with Dublin Core keys, as written by
`tei-tools read`:

```json
[
  {
    "id": "kowalski-2024",
    "collection": "123456789/7",
    "file": "kowalski-2024.pdf",
    "dc.title": "Fire safety of timber buildings",
    "dc.contributor.author": ["Kowalski, Jan", "Nowak, Anna"],
    "dc.date.issued": "2024-05",
    "dc.identifier.doi": "10.1234/abcd.5678",
    "dc.identifier.isbn": "978-83-00000-00-0",
    "dc.publisher": "Akademia Pożarnicza",
    "dc.language.iso": "en",
    "dc.description.abstract": {"value": "The paper …", "language": "en"},
    "dc.subject": ["fire safety", "timber"],
    "dc.rights": "CC BY 4.0",
    "dc.rights.uri": "https://creativecommons.org/licenses/by/4.0/"
  }
]
```

- **Metadata**: every key with a dot is a metadata field
  (`schema.element[.qualifier]`; a trailing `[]`, as in
  `dc.contributor.author[]`, is ignored). A value is a string (numbers are
  taken as text), an object `{"value": "…", "language": "en"}`, or a list of
  these. Empty values are dropped. Fields may also be given in a nested
  `"metadata": {…}` object.
- `file` (or `files`): the file to upload, relative to `--files-dir`
  (default: the directory of the records file), or a list of files.
  Optional if the collection does not require a file. An entry can also be
  an object:

  ```json
  "files": [
    {"path": "kowalski-2024.pdf", "name": "Kowalski 2024.pdf",
     "description": "Full text"},
    {"path": "data/k24.bin", "name": "kowalski-2024-data.csv",
     "description": "Measurements"}
  ]
  ```

  `path` is required; `name` is the file's name in DSpace (default: the
  local file name; the mimetype is guessed from it, so it should have the
  right extension; no slashes), `description` the file's description
  (`dc.description` of the bitstream). With several files the first one
  becomes the item's primary file. Two files with the same name are an
  error. Other keys are an error.
- `collection`: handle, UUID, URL, name or path of the target collection
  (see [Naming a collection](#naming-a-collection)); records without one go
  to `--collection`.
- `id`: optional, your own identifier, shown in messages and the log.
- Other keys without a dot are ignored with a warning.

Write names as the form expects them (`Surname, Given names`), dates as
`YYYY`, `YYYY-MM` or `YYYY-MM-DD`.

### What happens

For each record, in order:

1. **Checks** (all of them also in `--dry-run`): the file exists; the
   collection exists and you may submit to it; the collection's submission
   definition and forms are read from the REST API
   (`config/submissiondefinitions/search/findByCollection`,
   `config/submissionforms/<form>`); every field is in one of the form's
   sections; dates are dates; values of closed lists (drop-downs such as
   `dc.language.iso`) are allowed values — `en` matches `en_US`, a label
   matches its value, case is ignored; a field that takes one value has one;
   the form's required fields are there; the form has an upload step if
   there is a file. Fields shown only for some types (type-bind) give a
   warning. A record with an error is not written.
2. `POST /api/submission/workspaceitems?owningCollection=<uuid>` — a new
   submission (workspace item) in the collection.
3. One `PATCH` of the workspace item with `add /sections/<section>/<field>`
   for each field, into the section of the form that has the field.
4. The file: `POST /api/submission/workspaceitems/<id>` (multipart `file`,
   under its `name`). Then, if a file has a `description` or there are
   several files, one `PATCH` of the workspace item with
   `add /sections/upload/files/<n>/metadata/dc.description` per described
   file and `add /sections/upload/primary` (the first file). Files already
   uploaded and described in an earlier run are left as they are.
5. With `--force-metadata`: fields that no form section has are written into
   the item's metadata (`PATCH /api/core/items/<uuid>`), while the item is
   still your workspace item. Without it such fields are an error, listed by
   name.
6. If the submission has a licence step: the licence is granted
   (`add /sections/<licence section>/granted`, the UI's checkbox) — only
   once you have accepted it, see [Deposit licence](#deposit-licence). This
   is done with `--workspace` too, so the draft is complete.
7. `--deposit` (default): `POST /api/workflow/workflowitems` with the
   workspace item hands the submission to the collection's reviewers. A
   collection without a review workflow archives it at once. If DSpace still
   reports a problem (a required field, a missing file), nothing is deposited
   and the error says which workspace item to fix.
   `--workspace`: the submission stays in your MyDSpace workspace, to be
   checked and deposited in the web UI (its link is printed).

All records are checked (step 1) and the licences settled before the first
write.

### Deposit licence

A collection whose submission has a licence step takes a submission only with
its deposit licence granted. The text comes from
`GET /api/core/collections/<uuid>/license`: the collection's own licence, or
the repository's default one when it has none (DSpace says which:
`custom`). Before anything is written, for each collection the import will
write to (records already done or invalid do not count), in the order the
collections first appear:

- with `--accept-license`: accepted, nothing shown;
- accepted before with `always` and the text is the same (sha256): accepted,
  nothing shown;
- otherwise, in a terminal, the whole text is shown and you are asked
  `Accept? [y]es / [n]o / [a]lways`:
  - `yes`: accepted for this run;
  - `no`: the records of that collection are not written (nothing in DSpace,
    nothing in the log), each says so, the other collections go on, and the
    import ends with exit code 1;
  - `always`: accepted, and remembered for this profile and collection with
    the sha256 of the text. While the text stays the same you are not asked
    again; when it changes, it is shown again ("has changed") and you are
    asked again;
- without a terminal (stdin is not a TTY): the import stops before writing
  anything, naming the collections, with the hint `--accept-license`.

`--dry-run` never asks and never stores: it says for each collection whether
the licence would be asked about, is accepted with `always` (and still the
same text), or has changed since.

```console
$ dspace-cli import records.json --files-dir pdf/
2 records -> https://repozytorium-apoz.iplweb.pl as jan@example.org (deposit); log records.import-log.jsonl
  checking 2 records…

Deposit licence of Artykuły (123456789/7)
repository default ──────────────────────────────────────────────────────
Licencja na udostępnianie utworu w repozytorium
…
─────────────────────────────────────────────────────────────────────────
Accepting it grants it for the 2 records of this collection in this import (the licence step of the submission).
Accept? [y]es / [n]o / [a]lways a
  deposit licence of Artykuły (123456789/7): accepted, remembered until its text changes (dspace-cli license forget to undo)
[1/2] #1 kowalski-2024 “Fire safety of timber buildings”
…
```

`always` acceptances are kept in `licenses.json` in the config directory
(mode 600):

```json
{
  "version": 1,
  "profiles": {
    "apoz": {
      "c197ca47-2191-4559-a18e-d2ad0e732be1": {
        "sha256": "1edc7912eb96997943583324ef3ed4bf802d71f1e30e5593b3992473124efc0c",
        "accepted": "2026-12-13T15:02:09+00:00",
        "collection": "Artykuły",
        "handle": "123456789/7",
        "custom": false,
        "rest": "https://repozytorium-apoz.iplweb.pl/server/api"
      }
    }
  }
}
```

The hash is the sha256 of the licence text exactly as DSpace returns it
(UTF-8). `dspace-cli license list` shows them (and checks each against the
current text), `dspace-cli license show COLLECTION` prints a licence,
`dspace-cli license forget [COLLECTION]...` removes them. Removing a profile
(`config remove`) or pointing it at another repository (`config repo`) drops
its acceptances too.

### Import log and re-runs

Each step that matters is appended to the log (JSON Lines, default
`records.import-log.jsonl` next to the records file; `--log` to choose):

```json
{"time": "2026-12-13T15:02:11+00:00", "key": "9f2c…", "status": "deposited", "record": 1, "id": "kowalski-2024", "title": "Fire safety of timber buildings", "files": ["kowalski-2024.pdf"], "sha256": "9f2c…", "collection": "c197ca47-…", "item": "5d0e…", "workflow_item": 1234, "license_granted": true, "license_sha256": "1edc…", "license_accepted": "always"}
```

`license_accepted` says how the licence was accepted: `yes`, `always` (now or
earlier) or `--accept-license`; `license_sha256` is the text accepted.

`key` is the sha256 of the record's (first) file, or of its metadata if it
has none. `status`: `created` (the workspace item exists), `deposited`,
`archived`, `workspace`, `failed` (with `error`), `invalid` (with `errors`).
Running the same import again:

- skips records whose last status is `deposited`, `archived` or `workspace`
  (renamed files are recognised by their content);
- continues a record that stopped half-way (`created`, `failed`) in the same
  workspace item — metadata is written again, a file already uploaded (same
  MD5) is not uploaded twice; if the submission was deposited in the UI in the
  meantime, the record is marked done;
- tries `invalid` records again.

`--dry-run` reads the log (to show what would be skipped) but writes nothing,
neither to DSpace nor to the log.

## News and site texts

[dspace-iplweb](https://github.com/iplweb/dspace-iplweb) (with either of its
frontends, the Angular UI or dspace-plain) keeps the news and the texts the
administrators edit in the UI on the DSpace *Site* object. `news` and
`texts` edit the same values from the command line; they need a site
administrator's login to write (reading works without one: the Site object
is public). A stock DSpace lacks the fields; writing then stops with an
error naming the missing field.

```bash
dspace-cli news list --all
dspace-cli news add --title "Nowa wersja repozytorium" --lang pl --html-file nowa.html
dspace-cli news edit nowa-wersja-repozytorium --date 2026-12-15
dspace-cli news pin nowa-wersja-repozytorium
dspace-cli news hide nowa-wersja-repozytorium
dspace-cli news delete nowa-wersja-repozytorium

dspace-cli news export news/          # news/<slug>.html, front matter + HTML
$EDITOR news/*.html                   # change, or add a file without an id
dspace-cli news import news/ --dry-run
dspace-cli news import news/

dspace-cli texts list
dspace-cli texts show footer --lang pl > footer.pl.html
dspace-cli texts set footer --lang pl --file footer.pl.html
dspace-cli texts set robots --file robots.txt
```

**News** are the values of the repeatable field `dspace.cms.news`, one JSON
object per item (`{"id", "title", "date", "html", "lang", "pinned",
"hidden", "slug"}`, optionally `"unlisted"`), stored without a metadata
language. SLUG is the item's address (`/news/SLUG`) or its id. `dspace-cli`
makes the same checks as the editor of the UI, so the UI accepts what it
writes: a title of up to 200 characters, a real `yyyy-mm-dd` date, a UI
language code or `all`, an address of lower-case letters, digits and hyphens
(up to 80, unique; made from the title like the UI does when `--slug` is not
given), up to 20,000 characters of HTML, at most 100 items and about 200,000
characters for all of them. Ids are made like the UI makes them (12
characters a-z0-9). Keys of an item `dspace-cli` does not know are kept;
stored values that are not valid items are left as they are.

The HTML is stored as given (trimmed). The pages clean it when they show it
(scripts, styles, frames, forms, event attributes and `javascript:` links
are removed); `dspace-cli` warns when the text contains such markup.

`--hidden`: only administrators see the item. `--unlisted` (`news unlist`):
not in the news list and the home page block, but its page is there for
anyone with the link.

**Site texts** (`texts`): `home-header`, `home-news`, `footer`,
`footer-bottom`, `privacy-statement`, `end-user-agreement` (`dc.rights`),
`deposit-license` (plain text) and `robots` (plain text, one for all
languages); the field name (`dspace.cms.footer`) works too. Each has one
value per UI language: `texts set` and `texts clear` change the one in
`--lang` (`--lang none`: the value without a language) and leave the others
alone. A text set for the end user agreement does not make users accept it
again (the UI's *End user agreement* page offers that).

**How it writes**: the Site is read with all its languages, and only the
values concerned change, by their position in the field: `replace
/metadata/F/i`, `add /metadata/F/-`, `remove /metadata/F/i` (an import sends
all its changes in one request). A `replace` of the whole field is never
sent: DSpace 10 keeps only one value of it.

**When the pages show it**: dspace-plain keeps the Site object in its cache:
its pages show a change within about 6 minutes (`SHARED_TTL_MS`, 5 min, plus
`CACHE_TTL_MS`, 60 s, by default), or at once after a restart of the
frontend. (A change saved in its own admin pages shows at once.) The Angular
UI shows it at the next page load; pages cached for search engine bots
follow within a day.

## Why not dspace-rest-client

[`dspace-rest-client`](https://pypi.org/project/dspace-rest-client/) (0.1.20)
is a general library for scripts run by repository administrators. For this
tool it misses most of what the import needs: no creation of workspace items
in a collection, no PATCH of submission sections, no upload into a
submission (`create_bitstream` targets a bundle of an existing item), no
reading of submission forms; tokens are not persisted and their expiry is not
tracked; the password comes from the constructor or environment variables;
errors are logged and `None` is returned instead of exceptions; `api_patch`
sends one operation per request. It also pins `requests~=2.32.5` and pulls in
`pysolr` and `smart_open[all]`. Of the needed calls it covers only the
login/XSRF handling and `start_workflow`, so `dspace-cli` uses
[httpx](https://www.python-httpx.org/) directly; the REST calls follow
dspace-angular 10 (and iplweb's
[dspace-mcp](https://github.com/iplweb/dspace-mcp)).

## Development

```bash
uv run pytest
uvx ruff check . && uvx ruff format --check .
```

The tests run the REST flow against an in-memory fake of the DSpace API
(`tests/fake_dspace.py`, through [respx](https://lundberg.github.io/respx/)),
which checks the XSRF header/cookie and bearer token on each request.

`tests/test_live.py` runs against a real DSpace **on localhost only** when
`DSPACE_CLI_LIVE_URL`, `DSPACE_CLI_LIVE_EMAIL`, `DSPACE_CLI_LIVE_PASSWORD`
and `DSPACE_CLI_LIVE_COLLECTION` are set; it writes (a workspace item) only
with `DSPACE_CLI_LIVE_WRITE=1`.

## License

MIT — see [LICENSE](LICENSE).
