# Local account archives

<a id="table-of-contents"></a>
## Table of Contents

- [Find and open an archive](#find-and-open-an-archive)
- [Find annotation files](#find-annotation-files)

## Find and open an archive

The [collector](../collect/README.md) writes one folder per account here. Each folder contains `<X_USER_NAME>.db` and `attachments/`. The existing test archive is `SnowfairySerina/SnowfairySerina.db`. Paths stored in the database start with `attachments/` and are relative to the database directory.

Keep the database and its attachments together when making a copy. Git ignores the per-account folders. See the [project guide](../README.md#read-the-archive) for the table columns and instructions for reading the archive.

[↑ Back to Table of Contents](#table-of-contents)

## Find annotation files

[Twitter Annotator](../annotation/README.md) creates `extraction/` for copies of both source tables, `sessions/` for the saved decisions and reading position, and `annotated/` for the result JSON files. It stores theme and text size in `annotation-settings.json`. Keep the snapshots with the sessions if you want to resume. You can copy the result JSON on its own to use it elsewhere.

When you move the executable to another directory, the app uses the `data/` directory next to that copy. It does not move existing projects for you.

[↑ Back to Table of Contents](#table-of-contents)
