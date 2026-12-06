# Account collector

<a id="table-of-contents"></a>
## Table of Contents

- [Collect and test](#collect-and-test)

## Collect and test

From the [project directory](../README.md), run `python -m collect <X_USER_NAME>`. The command loads the session created by the [login helper](../auth/README.md) and saves the result in the [data directory](../data/README.md).

`cli.py` validates the command options and reports the result. `crawler.py` reads the account's browser responses, and `twitter_parser.py` extracts posts and replies. `archive_store.py` saves them in SQLite, and `archive_media.py` saves photos and videos. `requirements.txt` lists the Python dependencies for both packages.

See the [collector tests](tests/README.md) for local checks that do not use a real X session.

[↑ Back to Table of Contents](#table-of-contents)
