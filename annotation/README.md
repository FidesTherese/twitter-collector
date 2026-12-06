# Twitter Annotator

Twitter Annotator labels posts and replies in a local SQLite archive. It does not sign in, start the collector, or send records anywhere.

<a id="table-of-contents"></a>
## Table of Contents

- [Open and label an archive](#open-and-label-an-archive)
- [Find your results and recover a save](#find-your-results-and-recover-a-save)
- [Build and run from source](#build-and-run-from-source)
- [Source and tests](#source-and-tests)

## Open and label an archive

Use Windows x64 with the [Microsoft Edge WebView2 Evergreen Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/) (x64, version 122 or later). Open `TwitterAnnotator.exe` in a location where you can write files. The app does not install system dependencies. Once WebView2 is installed, no internet connection, Python, or Node.js is required to run the executable.

1. Choose **New Annotation Project**, then enter or browse to a local `.db` containing `posts` and `replies`.
2. Add the labels in the order you want to use them. Choose a starting dataset and select **Start Annotation**. Labels are locked once the project starts.
3. Click a label or press **1–9** to assign it. Use **← / →** to move without making a decision, **Space** to skip, **Ctrl+Z** to undo, and **Ctrl+G** to open an exact record number. **Help → Keyboard Shortcuts** lists the controls. Switch datasets in the sidebar; each keeps its own position.
4. Choose **Resume Project** after restarting. You do not need the original `.db` again if the extraction and session files are intact.

[↑ Back to Table of Contents](#table-of-contents)

## Find your results and recover a save

The app writes under `data/` next to the executable, even if you start it from another directory. In source mode it writes under the [project's `data/`](../data/README.md). Back up `extraction/` and `sessions/` together if you want to resume later. Read or copy the result JSON from `annotated/`; the app creates a dataset's result on its first label, and keeps its filename when you resume. Skipped records do not appear in results.

If the app says **Recovery required**, close any program using the result file and select **Retry Save**. Python repairs the result from the already-recorded decision and restores the correct position. Do not repeat the decision while repair is pending. If the extraction has changed, restore the exact original snapshots to reopen that project. Do not edit generated files in place.

[↑ Back to Table of Contents](#table-of-contents)

## Build and run from source

Use Windows x64, Python 3.12 x64, and Node.js 24 (tested with 24.11.1). From `outputs/twitter_fetcher` in PowerShell, reuse the existing `.venv`; if it does not exist, create it with `python -m venv .venv` using Python 3.12.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\annotation\build.ps1
.\TwitterAnnotator.exe
```

The script installs locked frontend and pinned Python packages, checks types, runs both test suites, builds the desktop page, and packages `TwitterAnnotator.exe` at the project root. Package installation needs access to the package registries or a populated cache. The executable does not need the build tools. Check the [frontend guide](GUI/README.md) for the individual UI commands.

After building the UI and installing `annotation/requirements-windows.txt`, you can also run `.\.venv\Scripts\python.exe -m annotation` from the project directory. This starts the same window without packaging.

[↑ Back to Table of Contents](#table-of-contents)

## Source and tests

The [Python package](src/README.md) reads the archive and saves decisions. The [desktop interface](GUI/README.md) displays the record and asks Python to save each action. The [tests](tests/README.md) cover the data formats and recovery without using a webview. The collector has no dependency on annotation.

[↑ Back to Table of Contents](#table-of-contents)
