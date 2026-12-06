"""Run the annotator as a Python package or a standalone Windows executable."""

from annotation.src.launcher import main

if __name__ == "__main__":
    raise SystemExit(main())
