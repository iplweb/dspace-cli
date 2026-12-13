# Changelog

## Unreleased

- `import` no longer accepts the deposit licence for you. Before anything is
  written it shows each collection's licence (the collection's own or the
  repository default, `core/collections/<uuid>/license`) and asks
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

## 0.1.0 — unreleased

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
