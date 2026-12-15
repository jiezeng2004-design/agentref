"""Executable inventory. No session reads, model calls or host configuration."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


def desktop_codex():
    if sys.platform == "darwin":
        binary = Path("/Applications/Codex.app/Contents/Resources/codex")
        return binary if binary.is_file() else None
    if os.name == "nt":
        for directory in os.get_exec_path():
            path = Path(directory) / "codex.exe"
            if any(part.lower().startswith("openai.codex_") for part in path.parts) and path.is_file():
                return path
        shell = shutil.which("powershell.exe")
        if shell:
            try:
                info = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                                       "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation"],
                                      capture_output=True, text=True, errors="replace", timeout=8)
                for location in info.stdout.splitlines():
                    path = Path(location) / "app/resources/codex.exe"
                    if path.is_absolute() and path.is_file():
                        return path
            except (OSError, subprocess.TimeoutExpired):
                pass
    return None


def codex_info(path):
    if not path or not Path(path).is_file():
        return {"path": str(path) if path else None, "check": "not-found"}
    try:
        with tempfile.TemporaryDirectory() as home:
            proc = subprocess.run([str(path), "--version"], capture_output=True, text=True,
                                  errors="replace", timeout=5, env=dict(os.environ, CODEX_HOME=home))
        match = re.search(r"^codex-cli (\S+)", proc.stdout, re.MULTILINE)
        if not proc.returncode and match:
            return {"path": str(path), "version": match[1], "check": "version-only"}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"path": str(path), "check": "version-unavailable"}


def client_report(desktop=None):
    return {
        "agentref": {"python": sys.executable, "onPath": shutil.which("agentref")},
        "codex-cli": codex_info(shutil.which("codex")),
        "codex-desktop": codex_info(desktop or desktop_codex()),
        "otherCliPaths": {name: shutil.which(name) for name in ("claude", "opencode", "dsh", "grok", "agy", "gemini")},
    }
