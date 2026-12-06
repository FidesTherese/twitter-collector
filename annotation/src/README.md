# Annotation Python package

<a id="table-of-contents"></a>
## Table of Contents

- [Responsibilities](#responsibilities)

## Responsibilities

`source.py` reads the two SQLite tables without changing them. `service.py` controls the open project and the decisions. `models.py` defines and validates what the app saves. `repository.py` publishes snapshots and derives results from the project file; `storage.py` keeps a single writer and replaces each file atomically. The collector is not involved.

`bridge.py` exposes named operations for the [desktop interface](../GUI/README.md). `launcher.py` starts the Windows window and holds the writer lock. To run the app from source or package it, see the [annotation guide](../README.md#build-and-run-from-source). Run the [Python tests](../tests/README.md) without opening a window.

[↑ Back to Table of Contents](#table-of-contents)
