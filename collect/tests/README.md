# Collector tests

<a id="table-of-contents"></a>
## Table of Contents

- [Run the tests](#run-the-tests)

## Run the tests

From the [project directory](../../README.md), run `python -m unittest discover -s collect/tests` to test the [collector](../README.md). These tests check both account tabs, item limits, SQLite tables, attachment paths, and error messages using simulated X responses. Install Playwright Chromium before running the full suite because some tests launch a browser with local examples.

The [`fixtures` directory](fixtures/README.md) holds sanitized example responses. These tests do not require your X session file.

[↑ Back to Table of Contents](#table-of-contents)
