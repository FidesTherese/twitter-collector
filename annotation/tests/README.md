# Annotation Python tests

<a id="table-of-contents"></a>
## Table of Contents

- [Run the offline tests](#run-the-offline-tests)

## Run the offline tests

From the project directory, run `python -m unittest discover -s annotation/tests` with Python 3.12. Tests use temporary runtime directories, small generated SQLite archives, and the local sample when it is present. The tests exercise the bridge, artifact formats, project reopening, lock contention, and write recovery. They do not import PyWebView or require a sign-in. The launcher tests simulate a missing runtime without changing Windows.

[↑ Back to Table of Contents](#table-of-contents)
