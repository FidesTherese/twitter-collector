# Twitter Fetcher

Save posts, replies, photos, and videos from X (Twitter) to your computer, then label the posts and replies offline with the included Windows app.

<a id="table-of-contents"></a>
## Table of Contents

- [Why use Twitter Fetcher?](#why-use-twitter-fetcher)
- [One-time setup](#one-time-setup)
- [Collect an account](#collect-an-account)
- [Check whether the run finished](#check-whether-the-run-finished)
- [Read the archive](#read-the-archive)
- [Annotate an archive](#annotate-an-archive)
  - [Build and open the app](#build-and-open-the-app)
  - [Label posts and replies](#label-posts-and-replies)
- [Project layout](#project-layout)
- [Run the tests](#run-the-tests)

<a id="why-use-twitter-fetcher"></a>
## ✨ Why use Twitter Fetcher?

- **Keep text and media together.** The collector saves posts and replies in a SQLite database you can open with a database viewer. It stores photos and videos alongside the database so you can refer to the archive without reopening X.
- **Collect only what you need.** You can limit the number of items or collect posts without replies. If a run stops early, the items already saved stay in your archive. Rerunning with the same handle spelling updates matching records instead of creating duplicates.
- **Turn an archive into labeled data.** Twitter Annotator lets you define your own labels, save your place, and export labeled records as JSON. It works offline and leaves the original database untouched.

[↑ Back to Table of Contents](#table-of-contents)

<a id="one-time-setup"></a>
## 🛠️ One-time setup

Install Git, Python 3.11 or later, and Google Chrome. If you also plan to build Twitter Annotator, use Python 3.12 x64 for both tools.

In Windows PowerShell, clone the repository. If you already have a copy, open PowerShell in the folder that contains this README and skip this block.

```powershell
git clone https://github.com/FidesTherese/twitter-collector.git
cd twitter-collector
```

Create a Python environment for this project, install its dependencies and Chromium, then start the login helper:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r collect/requirements.txt
python -m playwright install chromium
python -m auth
```

The login helper opens Google Chrome with a separate profile. Sign in to X in that window, confirm that `https://x.com/home` loads, then close the window. The helper saves the session in `auth/storage-state.json`. **Treat that file like a password.** Do not share or commit it. If it already contains a valid session, you can skip `python -m auth`.

Run the collector commands below from the same folder with `.venv` active. If PowerShell blocks activation, use `.\.venv\Scripts\python.exe` in place of `python` after creating `.venv`. See the [login helper guide](auth/README.md) for more options.

[↑ Back to Table of Contents](#table-of-contents)

<a id="collect-an-account"></a>
## 📥 Collect an account

Pass an X handle, with or without `@`. Start with a small run by setting a cap. Replace `NASA` with the account you are authorized to archive.

```powershell
python -m collect NASA --max-post 50
```

For posts only, use `--exclude-replies`. Omit `--max-post` to collect without a cap.

```powershell
python -m collect NASA --exclude-replies --max-post 50
python -m collect --help
```

| Option | What it does |
| --- | --- |
| `--max-post N` | Stops after at most `N` distinct items in the run. The collector counts posts and replies together. |
| `--exclude-replies` (also `-exclude-replies`) | Collects only from the Posts tab. It leaves existing replies in the database. |
| `--storage-state PATH` | Uses a different authorized browser session file. The default is `auth/storage-state.json`. |
| `--headed` | Shows the Chromium window so you can respond manually if X asks for interaction. |

By default, the collector reads the Replies tab first and then the Posts tab. It counts each item once, keeps the account’s own posts and replies (including quote posts), and skips ads, reposts, and other people’s posts. It cannot recover items X does not show to your signed-in account.

[↑ Back to Table of Contents](#table-of-contents)

<a id="check-whether-the-run-finished"></a>
## ✅ Check whether the run finished

The collector prints progress during long runs. Its last line reports how many posts and replies it saved or refreshed and how many attachments are missing. `Stopped: cursor_exhausted` means it reached the end of what X showed in the requested tabs, not necessarily the end of the account’s history. `Stopped: max_items` means it reached your requested cap.

If the line says `Incomplete`, the records and files already saved are still available. Rerun to collect more or retry missing files. If X rate-limited the run, wait for the limit to clear. If X rejected the session, run `python -m auth` again.

[↑ Back to Table of Contents](#table-of-contents)

<a id="read-the-archive"></a>
## 🗄️ Read the archive

Look in `data/<handle>/` for `<handle>.db` and any downloaded media in `attachments/`. For example, collecting `NASA` puts the database at `data/NASA/NASA.db`. The collector groups media files by X item ID. Keep the database and the attachments folder together when moving or backing up an archive.

| Table | Columns |
| --- | --- |
| `posts` | `user_name`, `post_content`, `published_at`, `is_attached`, `attachment` |
| `replies` | `author_name`, `reply_to`, `replied_at`, `is_attached`, `attachment`, `reply_content` |

Times use UTC. `is_attached = 1` means X reported media, not that the files were saved. The `attachment` column contains a folder path relative to the database, or SQL `NULL` if no file was saved for that item.

If an older archive lacks `reply_content`, the collector adds it when it opens the archive. Rerun collection to fill in text for older replies that X still shows. Replies the collector did not see again keep `NULL`; a collected reply with no text has an empty string.

Run only one collector per account at a time. **Do not run `VACUUM` on the archive.** SQLite may change the `rowid` values that the collector uses to match X items on later runs. Handles reserved as device names on Windows, such as `CON`, use encoded folder and database names.

[↑ Back to Table of Contents](#table-of-contents)

<a id="annotate-an-archive"></a>
## 🏷️ Annotate an archive

Twitter Annotator works with an existing archive even if you have not set up the collector. To run it, use Windows x64 with the x64 [Microsoft Edge WebView2 Evergreen Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/) (version 122 or later).

[↑ Back to Table of Contents](#table-of-contents)

<a id="build-and-open-the-app"></a>
### Build and open the app

If you already have `TwitterAnnotator.exe`, open it from a folder you can write to. The executable does not need Python, Node.js, an internet connection, or an X sign-in.

The executable is not included in a Git clone. To build it, install Node.js 24 and use a `.venv` created with Python 3.12 x64. If you did not create one during setup, run `python -m venv .venv` with that version. Then run the build from the repository root in PowerShell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\annotation\build.ps1
.\TwitterAnnotator.exe
```

The build downloads dependencies if they are not already cached and places the executable in the repository root.

[↑ Back to Table of Contents](#table-of-contents)

<a id="label-posts-and-replies"></a>
### Label posts and replies

1. Choose **New Annotation Project**. Browse to an archive `.db`, such as `data/NASA/NASA.db`, and select **Continue**.
2. Add labels, such as `Relevant` and `Not relevant`. Choose **Posts** or **Replies**, then select **Start Annotation**. The app locks the label list when the project starts.
3. Click a label or press **1–9** for the first nine labels. Use **← / →** to browse without labeling, **Space** to skip, and **Ctrl+Z** to undo. You can switch between posts and replies in the sidebar without losing your place in either list.
4. To pick up later, choose **Resume Project** and select **Open project** for your saved project.

The app leaves the archive unchanged and writes labeled records as JSON in `data/annotated/` next to the executable. It creates a file for each list when you label your first record in that list; skipped records are not exported. Back up `data/extraction/` and `data/sessions/` together if you want to resume a project later. The [annotation guide](annotation/README.md) covers more shortcuts, running from source, and what to do if a save fails.

[↑ Back to Table of Contents](#table-of-contents)

<a id="project-layout"></a>
## 🗂️ Project layout

| Directory | What you’ll find there |
| --- | --- |
| [`auth/`](auth/README.md) | The helper that opens Chrome for sign-in and saves a local X session. |
| [`collect/`](collect/README.md) | The command that reads X timelines, saves posts and replies, and downloads media. |
| [`annotation/`](annotation/README.md) | The offline labeling app and its Windows build script. The [interface](annotation/GUI/README.md) and [Python code](annotation/src/README.md) have their own guides. |
| [`data/`](data/README.md) | The local output folder for archives and annotation projects. Git does not track these outputs. |
| [`docs/`](docs/README.md) | The index of design notes. The detailed notes stay in the local workspace. |

[↑ Back to Table of Contents](#table-of-contents)

<a id="run-the-tests"></a>
## 🧪 Run the tests

From the repository root, run these commands after installing the collector dependencies and Chromium. The tests do not require a sign-in. Some start Chromium and use local examples instead of contacting X. A fresh clone skips the test that checks a local sample archive.

```powershell
python -m unittest discover
python -m collect --help
python -m auth --help
```

[↑ Back to Table of Contents](#table-of-contents)
