"""One-way sanitized sync from a live local bridge directory into this public repo.

Usage:
    python scripts/sync_from_live.py --source "C:\\Path\\To\\Live\\bridge"

Optional local-only redaction map (gitignored, never committed):
    Create `.sync-redact.local.json` in the repo root with:
    {
      "literal_replacements": {
        "SensitiveName": "ExampleName"
      }
    }

Always runs `scripts/sanitize_audit.py` at the end and fails non-zero if any
leak pattern remains.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_DIR = REPO_ROOT / "bridge"
TESTS_DIR = REPO_ROOT / "tests"
LOCAL_REDACT = REPO_ROOT / ".sync-redact.local.json"

REQUIRED_BRIDGE_FILES = ("retry_media.cjs", "antigravity_client.py", "engine_router.py", "focus_chat.py", "card_ipc.cjs", "interactive_cards.py", "case_streams.py", "version_board.py", "bridge_updater.py", "version.json", "desktop_video_delivery.py", "desktop_wxwork_uia.ps1")
REQUIRED_TEST_FILES = ("test_retry_media.cjs", "test_version_board.py", "test_focus_chat.py", "test_card_ipc.cjs", "test_interactive_cards.py", "test_antigravity_dual_engine.py", "test_bridge_updater.py", "test_desktop_video_delivery.py")


def load_local_replacements() -> dict[str, str]:
    if not LOCAL_REDACT.is_file():
        return {}
    data = json.loads(LOCAL_REDACT.read_text(encoding="utf-8"))
    repl = data.get("literal_replacements", {})
    return {str(k): str(v) for k, v in repl.items() if k}


def sanitize_text(text: str, local_repls: dict[str, str], wrk_map: dict[str, str], tid_map: dict[str, str]) -> str:
    def _map_wrk(m: re.Match[str]) -> str:
        val = m.group(0)
        if val not in wrk_map:
            wrk_map[val] = f"wrk_fixture_group_{len(wrk_map) + 1:02d}xxxxxxxxxx"[: max(len(val), 24)]
        return wrk_map[val]

    def _map_tid(m: re.Match[str]) -> str:
        val = m.group(0)
        if val not in tid_map:
            tid_map[val] = f"U_FIXTURE_{len(tid_map) + 1:04d}"
        return tid_map[val]

    text = re.sub(r"\bwrk(?!_fixture|_example|_other|Group|Test|FAKE|-)[A-Za-z0-9_-]{18,}\b", _map_wrk, text)
    text = re.sub(r"\bT\d{6,}[A-Z]\b", _map_tid, text)
    text = re.sub(r"'woa\.com',\s*", "", text)
    text = re.sub(r'"woa\.com",\s*', "", text)
    text = re.sub(r"\b[a-z0-9.-]*woa\.com\b", "example.internal", text, flags=re.I)

    for old, new in local_repls.items():
        text = text.replace(old, new)
    return text


def public_layout(name, text, tests=False):
    text = re.sub(r"\bwok[A-Za-z0-9_-]{20,}\b", "fixture_owner_cli", text)
    text = re.sub(r"[A-Za-z]:[/\\]Users[/\\]secret(?=[/\\])", "C:/Users/fixture", text)
    if name == 'identity.py':
        text = text.replace('import json', 'import json\nimport os', 1)
        text = text.replace('"fixture_owner_cli"', "os.environ.get('FEIYU_CLI_OWNER', '')")
        text = text.replace('if sender == CLI_OWNER:', 'if CLI_OWNER and sender == CLI_OWNER:')
        text = text.replace('if (binding.get("sdk_userid")', 'if (CLI_OWNER and binding.get("sdk_userid")')
    if name == 'policy.py':
        text = text.replace("OWNER='fixture_owner_cli'", "from identity import CLI_OWNER as OWNER").replace("if grant.get('grantor')!=OWNER", "if not OWNER or grant.get('grantor')!=OWNER")
    if name == 'inbox.cjs':
        text = text.replace("const OWNER='fixture_owner_cli'", "const OWNER=process.env.FEIYU_CLI_OWNER || null").replace("b.from?.userid===OWNER", "Boolean(OWNER)&&b.from?.userid===OWNER")
    if name == 'test.cjs':
        text = text.replace("'use strict';", "'use strict';\nprocess.env.FEIYU_CLI_OWNER='fixture_owner_cli';", 1)
    if name == 'scoped_media.cjs':
        text = re.sub(r"^const EXACT_MEDIA_HOST=.*$", "const EXACT_MEDIA_HOST=process.env.FEIYU_EXACT_MEDIA_HOST||'ww-aibot-img-example.cos.ap-guangzhou.myqcloud.com';", text, flags=re.M)
        text = re.sub(r"^const TARGET_IDS=.*$", "const TARGET_IDS=new Set((process.env.FEIYU_MEDIA_TARGET_IDS||'').split(',').map(s=>s.trim()).filter(Boolean));", text, flags=re.M)
    if name == 'sealed_media.cjs':
        text = re.sub(r"^const python=.*$", "const python=process.env.FEIYU_PYTHON_EXE||'python';", text, flags=re.M)
    if name in ('wecom_cli.py','local_dispatch.py'):
        text = re.sub(r"^LOCAL = .*$", "LOCAL = Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local')))", text, flags=re.M)
        text = re.sub(r"^CLI = .*$", "CLI = Path(os.environ.get('WECOM_CLI_SCRIPT', str(Path.home() / '.codex/skills/wecom-unified/scripts/run_cli.py')))", text, flags=re.M)
    if tests and name.endswith('.py') and name != '__init__.py':
        if name == 'test_agent_relay.py':
            text = re.sub(r"""Path\(__file__\)\.with_name\((script|'[^']+\.py')\)""",
                          r'Path(private_bot_control.__file__).with_name(\1)', text)
        # Works for both direct execution and "unittest discover -s tests".
        import ast
        module = ast.parse(text)
        idx = 0
        for statement in module.body:
            if isinstance(statement, ast.Expr) and idx == 0 and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value,str):
                idx = statement.end_lineno
            elif isinstance(statement, ast.ImportFrom) and statement.module == '__future__':
                idx = statement.end_lineno
            else:
                break
        lines = text.splitlines(keepends=True)
        lines.insert(idx, '\nimport sys as _sys\nfrom pathlib import Path as _Path\n_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))\nimport os as _os\n_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")\n')
        text = ''.join(lines)
    if tests and name.endswith(".cjs"):
        text = text.replace("require('./", "require('../bridge/")
        text = text.replace("path.join(__dirname,'wecom_receiver.cjs')", "path.join(__dirname,'../bridge/wecom_receiver.cjs')")
        text = text.replace("const root=__dirname,", "const root=path.join(__dirname,'../bridge'),")
    if name == 'peer_pending.py':
        start = text.index('P4_USER=')
        end = text.index('P4=Path',start)
        text = text[:start] + "WORKSPACE=Path(os.environ.get('FEIYU_P4_WORKSPACE', str(Path.home() / 'Workspace')))\nPROJECT_SUBPATH=os.environ.get('FEIYU_P4_PROJECT_SUBPATH', 'Client/Projects/ExampleProject')\nBASE=WORKSPACE/PROJECT_SUBPATH\nCHECKED=Path(os.environ.get('FEIYU_P4_CHECKED_SCRIPT', str(WORKSPACE/'scripts/checked_p4.py')))\nP4_CLIENT=os.environ.get('FEIYU_P4_CLIENT', 'example_p4_client')\nP4_USER=os.environ.get('FEIYU_P4_USER', 'example_p4_user')\n" + text[end:]
        text = text.replace('Client/Projects/FirstProj','Client/Projects/ExampleProject')
    if name == 'ambiguity_gate.py':
        if 'import os\n' not in text:
            text = text.replace('import json\n','import json\nimport os\n',1)
        text = text.replace('--group "AI咨询过渡群"', '--group "{os.environ.get("FEIYU_LARGE_VIDEO_GROUP", "交付群")}"')
    if name == 'group_replies.py':
        text = text.replace('import json', 'import json\nimport os', 1)
        text = re.sub(r"^CHAT = .*?$", "CHAT = os.environ.get('FEIYU_DEFAULT_GROUP_CHATID', 'wrk_example_default_group')", text, flags=re.M)
        start = text.index('P4_KNOWN_DEPOT = ')
        end = text.index('P4_REV_OR_WILDCARD',start)
        text = text[:start] + "# Set FEIYU_P4_KNOWN_DEPOTS (comma-separated regex fragments) to whitelist custom Perforce depot roots.\n_EXTRA_P4_DEPOTS = '|'.join(p.strip() for p in os.environ.get('FEIYU_P4_KNOWN_DEPOTS', '').split(',') if p.strip())\nP4_KNOWN_DEPOT = re.compile(\n    r'^(?:depot|example_[a-z0-9_-]+|ue\\d*[a-z0-9_-]*' + (f'|{_EXTRA_P4_DEPOTS}' if _EXTRA_P4_DEPOTS else '') + r')$',\n    re.I,\n)\n" + text[end:]
    if name == 't3_context_watch.py':
        start = text.index('STANDARD = ')
        end = text.index('MEDIA = ',start)
        text = text[:start] + "STANDARD = re.compile(r'肥鱼桥|企微|桥接|文档|\\b(?:issue|tracker|watchdog|quota|context|i?wiki|adb)\\b', re.I | re.ASCII)\n# Append project-specific skill names via FEIYU_CONTEXT_WATCH_EXTRA_SKILLS (comma-separated) if needed.\n_BASE_SKILLS = ('animation-polish', 'jump-design', 'example-vault-planner', 'gemini-native-media', 'analyze-local-media')\n_EXTRA_SKILLS = tuple(s.strip() for s in os.environ.get('FEIYU_CONTEXT_WATCH_EXTRA_SKILLS', '').split(',') if s.strip())\nSKILLS = r'(?:' + '|'.join(re.escape(s) for s in (_BASE_SKILLS + _EXTRA_SKILLS)) + r')'\n" + text[end:]
    if name in ('test_retry_media.cjs','test_sealed_media.cjs'):
        text = text.replace("path.join(__dirname,name)", "path.join(__dirname,'../bridge',name)")
    text = text.replace('PF_Production', 'Example_Production').replace('PF_Depot','Example_Depot')
    if tests:
        text = re.sub(r'\bwrk[A-Za-z]{4}[A-Za-z]{2}(?=-|room)', 'wrk_fixture_', text)
    if name == 'version_board.py':
        start = text.index("P4_EXE =")
        end = text.index("SYNC_STATUS_LABELS", start)
        text = text[:start] + """P4_EXE = os.environ.get('FEIYU_P4_EXE', 'p4')
P4_PORT = os.environ.get('P4PORT', '')
P4_USER = os.environ.get('P4USER', '')
DEPOT_ROOT = os.environ.get('FEIYU_DEPOT_ROOT', '//example/main')
ENGINE_WATCH_SUMMARY = Path(os.environ.get('FEIYU_ENGINE_WATCH_SUMMARY', 'engine-watch-summary.json'))
WORKSPACES = {name: {'label': name, 'root': os.environ.get('FEIYU_' + name.upper() + '_ROOT', ''),
                     'client': os.environ.get('FEIYU_' + name.upper() + '_CLIENT', '')}
              for name in ('dev1', 'dev2')}
WORKSPACE_ALIASES = {'dev': 'dev1', 'dev1': 'dev1', 'old': 'dev1', '老工程': 'dev1',
                     'dev2': 'dev2', 'new': 'dev2', '新工程': 'dev2'}
for name, workspace in WORKSPACES.items():
    for alias in (workspace['client'], workspace['root']):
        if alias:
            WORKSPACE_ALIASES[alias.lower()] = name

""" + text[end:]
    text = re.sub(r'\b[DF]:[/\\]+Development(2?)\b', r'C:/Example/Workspace\1', text, flags=re.I)
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description="Sanitize and sync active bridge files into this repository.")
    parser.add_argument("--source", required=True, help="Path to your live local bridge directory.")
    parser.add_argument("--only", nargs="+", help="Sync only these allowlisted source filenames.")
    args = parser.parse_args()

    src = Path(args.source).resolve()
    if not src.is_dir():
        print(f"Source directory not found: {src}", file=sys.stderr)
        return 2

    local_repls = load_local_replacements()
    wrk_map: dict[str, str] = {}
    tid_map: dict[str, str] = {}

    synced = 0
    for target_dir, required in ((BRIDGE_DIR, REQUIRED_BRIDGE_FILES), (TESTS_DIR, REQUIRED_TEST_FILES)):
        names = {
            existing.name
            for existing in target_dir.iterdir()
            if existing.is_file() and existing.name != "__init__.py"
        }
        names.update(required)
        if args.only:
            names.intersection_update(args.only)
        for name in sorted(names):
            live_file = src / name
            if not live_file.is_file():
                if name in required:
                    raise FileNotFoundError(live_file)
                continue
            raw = live_file.read_text(encoding="utf-8", errors="replace")
            cleaned = sanitize_text(raw, local_repls, wrk_map, tid_map)
            cleaned = public_layout(name, cleaned, target_dir == TESTS_DIR)
            dest = target_dir / name
            if not dest.is_file() or dest.read_text(encoding='utf-8') != cleaned:
                dest.write_text(cleaned, encoding="utf-8", newline="\n")
            synced += 1

    if not args.only:
        for rel in ('scripts/install_antigravity_sidecar.ps1', 'sidecar/wecom_bridge_sidecar/main.mjs',
                    'sidecar/wecom_bridge_sidecar/sidecar.json'):
            dest = REPO_ROOT / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(sanitize_text((src / rel).read_text(encoding='utf-8-sig'), local_repls, wrk_map, tid_map),
                            encoding='utf-8', newline='\n')
    print(f"Synced {synced} tracked files from {src}.")
    from sanitize_audit import main as run_audit

    return run_audit()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
