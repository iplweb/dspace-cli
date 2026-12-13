# Changelog

## Unreleased

- `import`: a record's `file`/`files` entry can be an object
  `{"path": …, "name": …, "description": …}` besides a path. `name` is the
  file's name in DSpace (default: that of the local file; the mimetype is
  guessed from it), `description` its `dc.description`, set with a `PATCH`
  of the workspace item's upload section after the upload. With several
  files the first becomes the item's primary file. Two files of a record
  with the same name are an error; unknown keys, empty values and a slash in
  `name` are rejected. The dry run, messages and the log show the names in
  DSpace.

## 0.2.0 — 2026-12-13

- `news list|show|add|edit|pin|unpin|hide|unhide|unlist|relist|delete|export|import`:
  the news ("Aktualności") of a dspace-iplweb repository, the Site field
  `dspace.cms.news` (one JSON value per item), with the checks and limits of
  the UI's editor (dspace-plain `iplweb-news/model.mjs`): title, date,
  language, unique address made from the title, HTML size, 100 items,
  200,000 characters in all; ids made like the UI. Unknown keys of an item
  are kept, invalid stored values left alone; `unlisted` items are shown
  and can be set. `export DIR` / `import DIR [--dry-run] [--delete-missing]`:
  one `<slug>.html` file with front matter per item.
- `texts list|show|set|clear`: the site texts (footer, bottom bar, home page
  texts, privacy statement, end user agreement, deposit licence, robots.txt),
  one language at a time.
- Both change only the values concerned (`replace`/`remove` at a value's
  index, `add` at the end), never a whole field, and say when dspace-plain's
  cache shows the change.

- A collection can be given by name (`"Artykuły"`, when unique) or path
  (`"Publikacje pracowników/Artykuły"`, the end of the path from the top
  community; `\/` for a slash in a name) wherever a handle or UUID is taken:
  `form show`, `license show|forget`, `import --collection` and a record's
  `collection`, `items search --scope` (communities too). UUIDs, handles and
  URLs come first. Names are matched exactly, then without regard to case;
  several matches are an error listing their paths and handles, none an
  error listing similar names.

## 0.1.0 — 2026-12-13

First version.

- `config repo|list|use|remove`: profiles in `~/.config/dspace-cli/config.toml`;
  the REST API is found from the repository URL.
- `auth login|status|logout`: password from `--password-command` or a prompt,
  never stored; the JWT in `tokens/<profile>.json` (mode 600), renewed while
  in use, renewed by a new login when a password command is configured.
- `collections [--submittable]`, `items search`, `item show` (`--json`).
- `import`: JSON records with Dublin Core keys → workspace items in the
  fields of the collection's submission form, file upload, deposit into the
  workflow (`--deposit`, default) or `--workspace`; `--dry-run`,
  `--force-metadata`, JSON Lines log with resume and skip of done records.
- `import` asks for the deposit licence: before anything is written it shows
  each collection's licence (the collection's own or the repository default, `core/collections/<uuid>/license`) and asks
  `Accept? [y]es / [n]o / [a]lways`: `no` skips that collection's records
  (nothing written, exit code 1), `always` remembers the acceptance in
  `licenses.json` (mode 600) per profile and collection with the sha256 of
  the text, asked again when the text changes. The licence is granted with
  `--workspace` too.
- `import --accept-license`: accept without asking. Without a terminal and
  without it (or a valid `always`), the import stops before writing anything.
- `import --dry-run` reports, per collection, whether the licence would be
  asked about, is accepted with `always`, or has changed.
- The import log records `license_sha256` and `license_accepted`.
- `license show|list|forget`: show a collection's licence, list and forget
  `always` acceptances.
- `form show COLLECTION [--json]`: the sections and form fields of a
  collection's submission (metadata key, label, required, repeatable, input
  type, value list/vocabulary, type-bind).
