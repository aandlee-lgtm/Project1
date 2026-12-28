#!/bin/bash
# Double-click on a Mac: choose a folder, get its 20 best photos. The first run installs what it needs
# in its own folder (needs internet once); photos never leave this Mac.
set -e
cd "$(dirname "$0")"
ENV="$HOME/Library/Application Support/Insta20/venv"
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  echo "Python 3 is needed. If macOS offers to install the command line developer tools, accept, then run this again."
  exit 1
fi
if [ ! -f "$ENV/ready" ]; then
  echo "First run: setting up (a minute or two)…"
  rm -rf "$ENV"
  python3 -m venv "$ENV"
  "$ENV/bin/python" -m pip install --quiet --upgrade pip
  "$ENV/bin/python" -m pip install --quiet --only-binary=numpy,pillow,rawpy,pillow-heif \
    numpy pillow rawpy exifread pillow-heif pyobjc-framework-Vision pyobjc-framework-Quartz
  touch "$ENV/ready"
fi
"$ENV/bin/python" insta20.py "$@"
