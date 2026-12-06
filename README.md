# twitter_fetcher

Run `python -m collect <X_USER_NAME>` to save the posts and replies that X makes available to your signed-in account. The Python command writes a SQLite database and downloads the photos and videos. Open `TwitterAnnotator.exe` to label posts and replies in a local archive without signing in or going online.

<a id="table-of-contents"></a>
## Table of Contents

- [One-time setup](#one-time-setup)
- [Collect an account](#collect-an-account)
- [Read the archive](#read-the-archive)
- [Annotate an archive](#annotate-an-archive)
- [Check whether the run finished](#check-whether-the-run-finished)
- [Run the tests](#run-the-tests)
- [Project layout](#project-layout)

## One-time setup

Use Python 3.11 or later. From the workspace root, run these commands in Windows PowerShell:

```powershell
cd .\outputs\twitter_fetcher
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r collect/requirements.txt
python -m playwright install chromium
python -m auth
```

The login helper opens installed Google Chrome in a separate profile. Sign in to X there, open `https://x.com/home`, and close that Chrome window. The helper saves the session to `auth/storage-state.json`. Anyone with that file may be able to use your X session. Do not share or commit it. If a valid session file is already there, you can skip `python -m auth`. Use only content you are authorized to access and archive.

If PowerShell does not allow activation, run `.\.venv\Scripts\python.exe` in place of `python` after creating the environment. See the [login helper guide](auth/README.md) for more detail.

[↑ Back to Table of Contents](#table-of-contents)

## Collect an account

```powershell
python -m collect SnowfairySerina
python -m collect "@SnowfairySerina" --max-post 100
python -m collect SnowfairySerina -exclude-replies --max-post 100
python -m collect --help
```

| Option | What it does |
| --- | --- |
| `--max-post N` | Stops after at most `N` distinct items in this run. Posts and replies both count. Omit the option to collect without a cap. |
| `-exclude-replies` or `--exclude-replies` | Reads only the Posts tab and does not add any replies. It leaves replies already in the database alone. |
| `--storage-state PATH` | Uses a different authorized browser session file. The default is `auth/storage-state.json` in this project. |
| `--headed` | Shows the Chromium window so you can respond manually if X asks for interaction. |

By default, the command reads the Replies tab first and then the Posts tab. It counts each item once even if X shows it in both tabs. The command keeps what the account wrote, including quote posts. It skips reposts, ads, and posts by other people. X may withhold older, deleted, or otherwise unavailable items. The command does not restore content that X does not serve.

[↑ Back to Table of Contents](#table-of-contents)

## Read the archive

The command creates `data/<X_USER_NAME>/<X_USER_NAME>.db` and `data/<X_USER_NAME>/attachments/`. It groups downloaded files inside `attachments/` by their X item ID.

| Table | Columns |
| --- | --- |
| `posts` | `user_name`, `post_content`, `published_at`, `is_attached`, `attachment` |
| `replies` | `author_name`, `reply_to`, `replied_at`, `is_attached`, `attachment`, `reply_content` |

The collector saves the full reply text that X exposes as `reply_content`. When it opens an older archive, it adds the column without deleting rows or attachments. Rerun the account to fill in text for the replies X still shows. Text stays `NULL` for older replies not seen again; a collected reply with no text has an empty string.

Times are UTC strings such as `2026-09-08T12:25:30Z`. `is_attached` is `1` when X reports an attachment; it can be `1` even if the file could not be saved. `attachment` is a directory path relative to the database, such as `attachments/1840000000000000000`, or SQL `NULL` if no file has been saved for the item. A directory can contain several pictures or videos.

The command updates repeated items instead of adding duplicate rows. Use the same handle spelling when you rerun it, and run only one process per account at a time. To keep the exact column list, the collector uses SQLite's built-in `rowid` for the X item ID. Do not `VACUUM` this database: SQLite may change those IDs. Handles reserved as device names on Windows, such as `CON`, use percent-escaped directory and database names.

[↑ Back to Table of Contents](#table-of-contents)

## Annotate an archive

On Windows x64, open `TwitterAnnotator.exe` from a writable folder with the Microsoft Edge WebView2 Evergreen Runtime (version 122 or later) installed. Choose **New Annotation Project**, select an archive `.db`, add your labels, and choose **Posts** or **Replies**. The app leaves the database unchanged. Choose **Resume Project** later to reopen at the saved record. You do not need Python, Node.js, or a crawler sign-in to run the executable.

See the [annotation guide](annotation/README.md) for shortcuts, result files, save recovery, and how to build the executable from source.

[↑ Back to Table of Contents](#table-of-contents)

## Check whether the run finished

Long runs print progress as records are saved. The final line gives the numbers of posts and replies saved or refreshed in the run and the number of missing attachments. `cursor_exhausted` means the requested tab or tabs reached the end X exposed. `max_items` means the requested cap stopped the run. A run succeeds only if it reached one of those stops without missing attachments or unreadable items or pages.

If X stops responding while a next-page token remains, the command reports an incomplete run. It also reports access errors, rate limits, and failed attachments as incomplete. Rows and files already saved remain available. You can rerun the command to collect more pages or retry missing media. If X rate-limited the timeline, wait for the limit to clear first. If X rejected the session, recreate it with `python -m auth`.

[↑ Back to Table of Contents](#table-of-contents)

## Run the tests

```powershell
python -m unittest discover
python -m collect --help
python -m auth --help
```

The tests do not need an X session. Some tests start Playwright Chromium and use local examples rather than contacting X.

[↑ Back to Table of Contents](#table-of-contents)

## Project layout

- [`collect/`](collect/README.md) reads account timelines and saves posts, replies, and attachments.
- [`auth/`](auth/README.md) creates the local X session used by the collector.
- [`annotation/`](annotation/README.md) opens local archives in the offline labeling workspace.
- [`data/`](data/README.md) holds local archives, including `SnowfairySerina`, and local annotation files.
- [`docs/`](docs/README.md) contains the current design and older reference notes.

The command no longer includes the Go, keyword-search, or batch-job workflow.

[↑ Back to Table of Contents](#table-of-contents)
