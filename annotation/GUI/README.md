# Annotation desktop interface

<a id="table-of-contents"></a>
## Table of Contents

- [Check and build the interface](#check-and-build-the-interface)
- [How the interface connects](#how-the-interface-connects)

## Check and build the interface

From this directory, use Node.js 24 and run:

```powershell
npm ci
npm run typecheck
npm test
npm run build
```

The lockfile pins Vue, TypeScript, Vite and the test tools. Vite writes `dist/index.html`, a single local page containing the compiled code and styles. The [Windows launcher](../src/README.md) loads the page inside WebView2. You do not need a Vite development server. See the [annotation guide](../README.md) to run the complete desktop application.

[↑ Back to Table of Contents](#table-of-contents)

## How the interface connects

The [source files](src/README.md) display the saved state returned by the desktop bridge. The [frontend tests](tests/README.md) exercise the app using a simulated response from Python. The interface does not read or write the archive, saved projects, or results directly.

[↑ Back to Table of Contents](#table-of-contents)
