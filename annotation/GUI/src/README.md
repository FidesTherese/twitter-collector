# Vue screens and desktop commands

<a id="table-of-contents"></a>
## Table of Contents

- [Source files](#source-files)

## Source files

`App.vue` runs the welcome, resume, database, label, and workspace flow. `WorkspaceView.vue` presents one saved record and its controls. `LabelSetup.vue` keeps the editable label list before the project starts. `ModalDialog.vue` uses a native web dialog to keep keyboard focus inside it.

`types.ts` defines the desktop operation arguments and results, `bridge.ts` waits for the Python host, and `keyboard.ts` maps shortcuts without interrupting text editing. `style.css` sets layout and appearance. Use the [frontend guide](../README.md) to check and build these files.

[↑ Back to Table of Contents](#table-of-contents)
