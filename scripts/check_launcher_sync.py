"""Fail when modules shared verbatim by the launchers drift apart.

CodexApter, ClaudApter, CopilApter and AntigravApter keep separate copies of a few
security/transport helpers so each launcher stays installable on its own. A fix
applied to one copy must reach the others; this check makes a missed copy
visible. Package names and each launcher's own error class are normalized before
comparison; nothing else is ignored.
"""

import argparse
import difflib
import sys
from pathlib import Path

SHARED_MODULES = (
    "command.py",
    "connection_probe.py",
    "gateway_options.py",
    "http_deadline.py",
    "key_file.py",
    "provider_url.py",
    "retry_log.py",
    "retry_relay.py",
    "settings_store.py",
    "toml_text.py",
    "updates.py",
    "web_http.py",
    "web_security.py",
    "web_template.html",
)
PACKAGES = {"codex": "codexapter", "claude": "claudapter", "copilot": "copilapter", "antigravity": "antigravapter"}
# Each launcher raises its own error type from otherwise identical code.
ERRORS = {
    "codex": "ConfigError",
    "claude": "ClaudapterError",
    "copilot": "CopilapterError",
    "antigravity": "AntigravError",
}
# These CLIs are always reached through the gateway.
NOT_NEEDED = {"copilot": {"retry_relay.py"}, "antigravity": {"retry_relay.py"}}


def _normalized(path: Path, launcher: str) -> list[str]:
    text = path.read_text(encoding="utf-8").replace(PACKAGES[launcher], "<package>")
    return text.replace(ERRORS[launcher], "<LauncherError>").splitlines(keepends=True)


def drift(sources: dict[str, Path], modules=SHARED_MODULES) -> list[str]:
    """Return one human-readable report per copy that is missing or differs from the first launcher's."""
    (first, first_source), *others = sources.items()
    reports = []
    for name in modules:
        original = first_source / "src" / PACKAGES[first] / name
        for launcher, source in others:
            if name in NOT_NEEDED.get(launcher, ()):
                continue
            copy = source / "src" / PACKAGES[launcher] / name
            missing = [str(path) for path in (original, copy) if not path.is_file()]
            if missing:
                reports.append(f"{name}: missing {', '.join(missing)}")
                continue
            left, right = _normalized(original, first), _normalized(copy, launcher)
            if left != right:
                diff = "".join(difflib.unified_diff(left, right, f"{first}/{name}", f"{launcher}/{name}"))
                reports.append(f"{name}: copies differ\n{diff}")
    return reports


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-source", type=Path, required=True)
    parser.add_argument("--claude-source", type=Path, required=True)
    parser.add_argument("--copilot-source", type=Path)
    parser.add_argument("--antigravity-source", type=Path)
    args = parser.parse_args()
    sources = {
        "codex": args.codex_source,
        "claude": args.claude_source,
        "copilot": args.copilot_source,
        "antigravity": args.antigravity_source,
    }
    reports = drift({launcher: source for launcher, source in sources.items() if source is not None})
    for report in reports:
        print(report, file=sys.stderr)
    if reports:
        print(f"Launcher shared-module drift: {len(reports)} copies.", file=sys.stderr)
        return 1
    print(f"Launcher shared modules in sync: {len(SHARED_MODULES)} modules.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
