"""Re-launch a source checkout entry point on an installed interpreter."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

for minor in range(14, 10, -1):
    name = f"python3.{minor}"
    candidates = [shutil.which(name), Path("/opt/homebrew/bin") / name,
                  Path("/usr/local/bin") / name]
    candidates.extend((Path.home() / ".local/share/uv/python").glob(f"cpython-3.{minor}*/bin/{name}"))
    for path in candidates:
        if not path or not Path(path).is_absolute() or not os.access(path, os.X_OK):
            continue
        try:
            subprocess.run([path, "-I", "-c", "import sys; sys.exit(sys.version_info < (3, 11))"],
                           check=True, stderr=subprocess.DEVNULL, timeout=5)
            os.execv(path, [str(path), entry_script, *sys.argv[1:]])
        except (OSError, subprocess.SubprocessError):
            continue
sys.exit("Python 3.11+ required. Install Python from https://www.python.org/downloads/ and retry.")
