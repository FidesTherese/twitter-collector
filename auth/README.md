# Login helper

<a id="table-of-contents"></a>
## Table of Contents

- [Create an X session file](#create-an-x-session-file)
- [Test the login helper](#test-the-login-helper)

## Create an X session file

From the [project directory](../README.md), run `python -m auth`. `login.py` opens installed Google Chrome with a separate temporary profile under `auth/.private/`. Sign in on the X website, verify that `https://x.com/home` loads, then close the window. The helper exports the session and removes the temporary profile before saving `auth/storage-state.json` for `python -m collect`. If you choose a different destination with `--save-state PATH`, give the collector the same path with `--storage-state PATH`.

The helper does not read your normal Chrome profile or ask you to enter your password in the terminal. Treat the resulting file as a credential. Do not print, share, or commit it.

[↑ Back to Table of Contents](#table-of-contents)

## Test the login helper

See the [login tests](tests/README.md) for checks that use temporary files instead of a real X account.

[↑ Back to Table of Contents](#table-of-contents)
