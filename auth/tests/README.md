# Login tests

<a id="table-of-contents"></a>
## Table of Contents

- [Run the tests](#run-the-tests)

## Run the tests

From the [project directory](../../README.md), run `python -m unittest discover -s auth/tests` to check the [login helper](../README.md) using temporary files and simulated responses. `test_login.py` tests the default destination, profile cleanup, and safe error messages. `python -m unittest auth.tests.smoke_login_profile` separately checks export from a synthetic profile using installed Google Chrome, without contacting X.

[↑ Back to Table of Contents](#table-of-contents)
