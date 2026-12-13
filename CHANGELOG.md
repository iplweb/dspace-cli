# Changelog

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
