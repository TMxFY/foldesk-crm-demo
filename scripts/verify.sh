#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ -z "${PYTHON_BIN:-}" ] || [ ! -x "${PYTHON_BIN:-}" ]; then
  PYTHON_BIN="python3"
  if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  else
    COMMON_GIT_DIR="$(git -C "$ROOT_DIR" rev-parse --git-common-dir 2>/dev/null || true)"
    if [ -n "$COMMON_GIT_DIR" ]; then
      MAIN_REPO_ROOT="$(cd "$ROOT_DIR" && cd "$COMMON_GIT_DIR/.." 2>/dev/null && pwd || true)"
      if [ -n "$MAIN_REPO_ROOT" ] && [ -x "$MAIN_REPO_ROOT/.venv/bin/python" ]; then
        PYTHON_BIN="$MAIN_REPO_ROOT/.venv/bin/python"
      fi
    fi
  fi
fi

echo "== [1/4] Python AST & Sacred Rules static harness =="
"$PYTHON_BIN" - <<'PY'
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import sys

root = Path(".").resolve()
errors = []

for folder in ("app", "leadgen", "tests"):
    for py_file in sorted((root / folder).rglob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        try:
            ast.parse(src, filename=str(py_file))
        except SyntaxError as exc:
            errors.append(f"SyntaxError in {py_file}: {exc}")

# Sacred Rule 1: Zero legacy CreatorOS in prompts, templates, or outgoing copy across app/ & leadgen/
forbidden_re = re.compile(r"\bCreator\s*OS\b|creatoros", re.IGNORECASE)
defensive_guard_re = re.compile(
    r"(?:re\.compile|re\.sub|in\s+low|in\s+s1_low|not\s+in\b|\.lower\(\)|\.casefold\(\)|LIKE\s+'%creatoros%'|has_creatoros|legacy_creatoros|legacy_brand_creatoros|устаревший\s+бренд|for\s+marker\s+in|\(\?:creatoros\||\(\?P<|\\bCreatorOS\\b|_CREATOROS_|freeze_legacy_1300_and_scrub_creatoros)",
    re.IGNORECASE,
)
for folder in ("app", "leadgen"):
    for py_file in sorted((root / folder).rglob("*.py")):
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if forbidden_re.search(line) and not defensive_guard_re.search(line):
                errors.append(
                    f"Sacred Rule 1 violation: legacy brand 'CreatorOS' in {py_file}:{lineno}: {stripped[:120]}"
                )

# Anti-fragility check: no broken app.runtime_context import
for py_file in sorted((root / "leadgen").rglob("*.py")):
    src = py_file.read_text(encoding="utf-8")
    if "app.runtime_context" in src:
        errors.append(f"Broken import 'app.runtime_context' found in {py_file}")

# Gate A: Zero PYTEST_CURRENT_TEST / sys.modules["pytest"] / *_IN_TEST env split-brain across all app/ & leadgen/
pytest_split_re = re.compile(r"PYTEST_CURRENT_TEST|[\"']pytest[\"']\s+(?:not\s+)?in\s+sys\.modules")
in_test_env_re = re.compile(r"\b[A-Z][A-Z0-9_]*_IN_TEST\b")
for folder in ("app", "leadgen"):
    for py_file in sorted((root / folder).rglob("*.py")):
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), start=1):
            if pytest_split_re.search(line):
                errors.append(
                    f"Zero PYTEST_CURRENT_TEST Gate violation in {py_file}:{lineno}: {line.strip()[:120]}"
                )
            if in_test_env_re.search(line):
                errors.append(
                    f"Zero *_IN_TEST Env Gate violation in {py_file}:{lineno}: {line.strip()[:120]}"
                )

# Gate B: Systemd Hollow-Pipe, CRMTG_VPS_RUNTIME=1 & Missing Module Gate across deploy/systemd/*.service
import importlib.util

systemd_dir = root / "deploy" / "systemd"
discovery_markers = (
    "vps_autonomous_replenish",
    "tg_pipeline",
    "yc_ph_leads",
    "tg_channel_graph",
    "discover_",
)
dash_m_re = re.compile(r"(?:^|\s)-m\s+([A-Za-z_][A-Za-z0-9_.]*)")
for svc_file in sorted(systemd_dir.glob("*.service")):
    raw_lines = svc_file.read_text(encoding="utf-8").splitlines()
    logical_lines = []
    buf = ""
    for raw in raw_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1].rstrip() + " "
        else:
            logical_lines.append((buf + stripped).strip())
            buf = ""
    if buf:
        logical_lines.append(buf.strip())

    if 'Environment="CRMTG_VPS_RUNTIME=1"' not in logical_lines:
        errors.append(
            f'Systemd Runtime Gate violation in {svc_file}: missing Environment="CRMTG_VPS_RUNTIME=1"'
        )

    exec_starts = [
        ln.split("=", 1)[1].strip()
        for ln in logical_lines
        if ln.startswith("ExecStart=")
    ]
    if not exec_starts:
        errors.append(f"Systemd Hollow-Pipe Gate violation in {svc_file}: missing ExecStart=")
        continue
    for exec_cmd in exec_starts:
        if "push_discovered_now" in exec_cmd and not any(
            m in exec_cmd for m in discovery_markers
        ):
            errors.append(
                f"Systemd Hollow-Pipe Gate violation in {svc_file}: bare push_discovered_now without upstream discovery"
            )
        for mod_name in dash_m_re.findall(exec_cmd):
            top_pkg = mod_name.split(".", 1)[0]
            mod_rel = Path(*mod_name.split("."))
            if (root / top_pkg).is_dir() or top_pkg in ("app", "leadgen", "scripts", "tests"):
                py_target = (root / mod_rel).with_suffix(".py")
                pkg_target = root / mod_rel / "__init__.py"
                if not (py_target.is_file() or pkg_target.is_file()):
                    errors.append(
                        f"Systemd Hollow-Pipe Gate violation in {svc_file}: missing repo module '-m {mod_name}'"
                    )
            else:
                if importlib.util.find_spec(mod_name) is None:
                    errors.append(
                        f"Systemd Hollow-Pipe Gate violation in {svc_file}: unresolvable module '-m {mod_name}'"
                    )

# Gate C: Reply-Alert Eligibility & Anti-Echo Invariant Gate
if (root / "app" / "inbox.py").is_file():
    inbox_src = (root / "app" / "inbox.py").read_text(encoding="utf-8")
    if re.search(r"base_notify_trigger\s*=\s*\([\s\S]{0,400}dlg_row\s+is\s+not\s+None", inbox_src):
        errors.append("Reply-Alert Gate violation in app/inbox.py: bare 'dlg_row is not None' in base_notify_trigger spams non-leads")
    if "is_ineligible_reply_notify_peer" not in inbox_src:
        errors.append("Reply-Alert Gate violation: missing canonical is_ineligible_reply_notify_peer guard in app/inbox.py")
    if re.search(r"require_backing\s*=\s*(?:False\b|bool\()", inbox_src):
        errors.append("Reply-Alert Gate violation in app/inbox.py: forbidden require_backing=False/bool() bypass")
    if 'direction or "").strip().lower() != "in"' not in inbox_src:
        errors.append("Reply-Alert Gate violation in app/inbox.py: stop_outreach_on_reply must reject direction != 'in'")
if (root / "app" / "digest.py").is_file():
    digest_src = (root / "app" / "digest.py").read_text(encoding="utf-8")
    if "is_ineligible_reply_notify_peer" not in digest_src or "extract_bot_user_id_from_token" not in digest_src:
        errors.append("Reply-Alert Gate violation: missing is_ineligible_reply_notify_peer / extract_bot_user_id_from_token guard in app/digest.py")
    if re.search(r"require_backing\s*=\s*(?:False\b|bool\()", digest_src):
        errors.append("Reply-Alert Gate violation in app/digest.py: forbidden require_backing=False/bool() bypass")
    if 'direction or "").strip().lower() != "in"' not in digest_src:
        errors.append("Reply-Alert Gate violation in app/digest.py: send_lead_reply_notification must reject direction != 'in'")
if (root / "app" / "main.py").is_file() and (root / "app" / "inbox.py").is_file():
    main_guard_src = (root / "app" / "main.py").read_text(encoding="utf-8")
    if "record_account_health_transition" not in main_guard_src:
        errors.append("Reply-Alert/Health Gate violation in app/main.py: missing immediate record_account_health_transition on auth failure")
if (root / "app" / "outreach.py").is_file():
    outreach_guard_src = (root / "app" / "outreach.py").read_text(encoding="utf-8")
    if "skip_reply_stop=True" not in outreach_guard_src:
        errors.append("Outreach Gate violation in app/outreach.py: pre-followup cache_messages must pass skip_reply_stop=True")
if (root / "app" / "telegram_gateway.py").is_file():
    tg_gw_src = (root / "app" / "telegram_gateway.py").read_text(encoding="utf-8")
    if 'getattr(peer, "bot", False)' not in tg_gw_src or 'getattr(entity, "bot", False)' not in tg_gw_src:
        errors.append("Reply-Alert Gate violation in app/telegram_gateway.py: missing bot peer filter in _private_payload / _load_private")
if (root / "app" / "inbox.py").is_file() and (
    not (root / "scripts" / "proactive_audit.py").is_file()
    or not (root / "docs" / "VERIFICATION_PLAYBOOKS.md").is_file()
):
    errors.append("Harness Gate violation: missing scripts/proactive_audit.py or docs/VERIFICATION_PLAYBOOKS.md")

# Gate D: Vacancy Outreach Default-Off & Hard B2B Account Pool Isolation Gate
lg_settings_file = root / "app" / "leadgen_settings.py"
if lg_settings_file.is_file():
    lg_src = lg_settings_file.read_text(encoding="utf-8")
    if re.search(r'"vacancies"\s*:\s*\{\s*"enabled"\s*:\s*True', lg_src):
        errors.append(
            "Vacancy Gate violation: DEFAULT_LEADGEN_CONFIG['vacancies']['enabled'] must be False by default"
        )
db_file = root / "app" / "db.py"
if db_file.is_file():
    db_src = db_file.read_text(encoding="utf-8")
    if "def apply_disable_vacancy_outreach_v6(" not in db_src:
        errors.append(
            "Vacancy Gate violation: missing apply_disable_vacancy_outreach_v6 migration in app/db.py"
        )
outreach_file = root / "app" / "outreach.py"
if outreach_file.is_file():
    outreach_src = outreach_file.read_text(encoding="utf-8")
    if "def find_vacancy_account_pool_violations(" not in outreach_src:
        errors.append(
            "Vacancy Gate violation: missing find_vacancy_account_pool_violations in app/outreach.py"
        )
    if outreach_src.count("find_vacancy_account_pool_violations(") < 4:
        errors.append(
            "Vacancy Gate violation: find_vacancy_account_pool_violations must guard create_campaign, update_campaign, run_campaign_batch, and preview_outreach_batch"
        )
    if "_VACANCY_JUNK_ROLE_RE" not in outreach_src or "l.created_at AS lead_created_at" not in outreach_src:
        errors.append(
            "Vacancy Gate violation: app/outreach.py must enforce _VACANCY_JUNK_ROLE_RE and select l.created_at AS lead_created_at"
        )
job_mon_file = root / "leadgen" / "job_monitor.py"
if job_mon_file.is_file():
    if "VACANCY_JUNK_RX" not in job_mon_file.read_text(encoding="utf-8"):
        errors.append(
            "Vacancy Gate violation: leadgen/job_monitor.py must enforce VACANCY_JUNK_RX"
        )

# Gate E: Sniper ICP Hygiene & Zero-Hollow-Pipe Server Readiness Gate
main_py_file = root / "app" / "main.py"
if main_py_file.is_file():
    main_py_src = main_py_file.read_text(encoding="utf-8")
    try:
        main_tree = ast.parse(main_py_src, filename=str(main_py_file))
    except SyntaxError:
        main_tree = None
    health_strs = set()
    if main_tree is not None:
        for node in ast.walk(main_tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "api_health":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        health_strs.add(sub.value)
    if "icp_hygiene_ok" not in health_strs or "leadgen_ready" not in health_strs:
        errors.append(
            "Gate E violation in app/main.py: /api/health (api_health) must surface 'icp_hygiene_ok' and 'leadgen_ready'"
        )

proactive_audit_file = root / "scripts" / "proactive_audit.py"
if proactive_audit_file.is_file():
    pa_src = proactive_audit_file.read_text(encoding="utf-8")
    if "icp_hygiene_ok" not in pa_src or "leadgen_ready" not in pa_src:
        errors.append(
            "Gate E violation in scripts/proactive_audit.py: must enforce 'icp_hygiene_ok' and 'leadgen_ready'"
        )

deploy_wf_file = root / ".github" / "workflows" / "deploy-vps.yml"
if deploy_wf_file.is_file():
    wf_src = deploy_wf_file.read_text(encoding="utf-8")
    if "icp_hygiene_ok" not in wf_src or "leadgen_ready" not in wf_src:
        errors.append(
            "Gate E violation in .github/workflows/deploy-vps.yml: deep healthcheck must verify 'icp_hygiene_ok' and 'leadgen_ready'"
        )

for required_svc_name in ("crmtg.service", "crmtg-leadgen.service"):
    req_svc = systemd_dir / required_svc_name
    if req_svc.is_file():
        svc_active_lines = [
            ln.strip()
            for ln in req_svc.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith(";")
        ]
        has_usr_local_path = any(
            ln.startswith("Environment=") and "PATH=" in ln and "/usr/local/bin" in ln
            for ln in svc_active_lines
        )
        if not has_usr_local_path:
            errors.append(
                f"Gate E violation in {req_svc}: missing Environment PATH= containing /usr/local/bin"
            )

hygiene_py_file = root / "app" / "hygiene.py"
if hygiene_py_file.is_file():
    hygiene_src = hygiene_py_file.read_text(encoding="utf-8")
    for required_def in (
        "def audit_crm_hygiene(",
        "def heal_crm_hygiene(",
        "def audit_server_leadgen_readiness(",
    ):
        if required_def not in hygiene_src:
            errors.append(
                f"Gate E violation in app/hygiene.py: missing required contract function '{required_def}'"
            )

# Gate F: Zero Bare Mac Session Path Gate across leadgen/*.py
bare_mac_session_re = re.compile(
    r"^\s*(?:DEFAULT_)?SESSION\s*=\s*[\"']/Users/timofei/.*\.session[\"']"
)
for py_file in sorted((root / "leadgen").rglob("*.py")):
    for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), start=1):
        if bare_mac_session_re.search(line):
            errors.append(
                f"Gate F violation in {py_file}:{lineno}: hardcoded Mac .session path without TG_SESSION/SCRAPER_TG_SESSION env override"
            )

# Gate G: High-Yield Veins, Non-Empty Ad-Spy/Graph Seeds & Store Bridge Gate
def _has_nonempty_literal_assign(py_path: Path, target_name: str) -> bool:
    if not py_path.is_file():
        return True
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        val = None
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == target_name for t in node.targets):
                val = node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == target_name:
                val = node.value
        if val is not None:
            if isinstance(val, (ast.Tuple, ast.List, ast.Set)) and len(val.elts) > 0:
                return True
            return False
    return False

ad_spy_file = root / "leadgen" / "tg_ad_spy.py"
if not _has_nonempty_literal_assign(ad_spy_file, "DEFAULT_AD_SPY_CHANNELS"):
    errors.append("Gate G violation in leadgen/tg_ad_spy.py: missing or empty DEFAULT_AD_SPY_CHANNELS literal")

ch_graph_file = root / "leadgen" / "tg_channel_graph.py"
if not _has_nonempty_literal_assign(ch_graph_file, "DEFAULT_GRAPH_SEED_CHANNELS"):
    errors.append("Gate G violation in leadgen/tg_channel_graph.py: missing or empty DEFAULT_GRAPH_SEED_CHANNELS literal")

catalogs_file = root / "leadgen" / "buyer_catalogs.py"
if catalogs_file.is_file():
    cat_src = catalogs_file.read_text(encoding="utf-8")
    m_sources = re.search(r"SOURCES\s*=\s*\(([\s\S]*?)\n\)", cat_src)
    if m_sources and ("fivem-server.org" in m_sources.group(1) or "6charts.com" in m_sources.group(1)):
        errors.append("Gate G violation in leadgen/buyer_catalogs.py: dead 0%-contact fivem/gta hosts left in default SOURCES")

repl_file = root / "leadgen" / "vps_autonomous_replenish.py"
repl_src = repl_file.read_text(encoding="utf-8") if repl_file.is_file() else ""
if (root / "leadgen" / "meta_ad_leads.py").is_file() or "def run_autonomous_replenish(" in repl_src:
    for req_leadgen_mod in (
        "monid_client.py",
        "high_yield_veins.py",
        "supply_side.py",
        "sync_manual_outreach_sheet.py",
    ):
        if not (root / "leadgen" / req_leadgen_mod).is_file():
            errors.append(f"Gate G violation: missing required module leadgen/{req_leadgen_mod}")
    if "def run_autonomous_replenish(" in repl_src:
        for req_stage in (
            "high_yield_veins.py",
            "last_run_summary.json",
        ):
            if req_stage not in repl_src:
                errors.append(f"Gate G violation in leadgen/vps_autonomous_replenish.py: missing '{req_stage}' wiring")
    lg_settings_src = lg_settings_file.read_text(encoding="utf-8") if lg_settings_file.is_file() else ""
    if "ofm_review_leads.jsonl" not in lg_settings_src:
        errors.append("Gate G violation in app/leadgen_settings.py: push_discovered_now must exclude ofm_review_leads.jsonl")
    hy_veins_file = root / "leadgen" / "high_yield_veins.py"
    hy_veins_src = hy_veins_file.read_text(encoding="utf-8") if hy_veins_file.is_file() else ""
    for d2c_label, d2c_src in (
        ("leadgen/high_yield_veins.py", hy_veins_src),
        ("leadgen/vps_autonomous_replenish.py", repl_src),
        ("app/leadgen_settings.py", lg_settings_src),
    ):
        if "d2c_whatsapp" not in d2c_src:
            errors.append(f"Gate G violation in {d2c_label}: missing 'd2c_whatsapp' wiring")
    for ecom_path in (
        root / "leadgen" / "tg_enrich_leads.py",
        root / "leadgen" / "tg_llm_qualify.py",
        root / "leadgen" / "tg_curate.py",
    ):
        if ecom_path.is_file():
            ecom_src = ecom_path.read_text(encoding="utf-8")
            if "E-com / D2C" not in ecom_src:
                errors.append(f"Gate G violation in {ecom_path.name}: missing 'E-com / D2C' category")
    tg_enrich_file = root / "leadgen" / "tg_enrich_leads.py"
    if tg_enrich_file.is_file():
        tg_enrich_src = tg_enrich_file.read_text(encoding="utf-8")
        if "d2c_whatsapp" not in tg_enrich_src or "fb_groups" not in tg_enrich_src:
            errors.append("Gate G violation in leadgen/tg_enrich_leads.py: missing 'd2c_whatsapp' or 'fb_groups' protection")
    mcp_push_file = root / "leadgen" / "crm_mcp_push.py"
    if mcp_push_file.is_file() and "_push_tg_wa_split" not in mcp_push_file.read_text(encoding="utf-8"):
        errors.append("Gate G violation in leadgen/crm_mcp_push.py: missing WA/TG split on --jsonl / Все2")
    mcp_srv_file = root / "app" / "mcp_server.py"
    if mcp_srv_file.is_file() and "is_item_wa_only" not in mcp_srv_file.read_text(encoding="utf-8"):
        errors.append("Gate G violation in app/mcp_server.py: missing WA-only isolation in ingest_discovered_leads")

# Gate H: Zero Fake Data, Zero Session Stubs & WhatsApp Anti-Ban Gate
forbidden_prod_tokens = (
    "generate_pairing_code",
    "generate_qr_svg",
    "generateWaPairingCode",
    "DEFAULT_WA_QR_SVG",
    "WA84-",
    "QR_SCANNED",
    "SQLite format 3\\x00whatsapp",
    "stub_bytes",
    "PENDING:{json",
    "_use_live_neonize",
    "+79990001122",
    "+79990000000",
    "SAMPLE_SESSION_JSON",
    "fill-sample-session-btn",
    'f"+7999000',
    "Math.floor(1000000",
)
for folder in ("app", "leadgen"):
    folder_path = root / folder
    if not folder_path.is_dir():
        continue
    for fpath in sorted(folder_path.rglob("*")):
        if not fpath.is_file() or fpath.suffix not in (".py", ".js", ".html"):
            continue
        fsrc = fpath.read_text(encoding="utf-8")
        for tok in forbidden_prod_tokens:
            if tok in fsrc:
                errors.append(f"Gate H violation in {fpath}: forbidden fake/stub token '{tok}'")

if hygiene_py_file.is_file() and "healed_fake_accounts" not in hygiene_py_file.read_text(encoding="utf-8"):
    errors.append("Gate H violation in app/hygiene.py: missing healed_fake_accounts self-healing")

forbidden_test_tokens = (
    "zip_session_bytes",
    "1BVtsOHwButest_session_string",
    "generate_pairing_code",
    "SQLite format 3\\x00whatsapp",
)
tests_dir = root / "tests"
if tests_dir.is_dir():
    for tpath in sorted(tests_dir.rglob("*.py")):
        tsrc = tpath.read_text(encoding="utf-8")
        for tok in forbidden_test_tokens:
            if tok in tsrc:
                errors.append(f"Gate H violation in {tpath}: forbidden fake test stub '{tok}'")

# Gate I: Static AST check for calling/reading a nested `def <name>` before its definition in the same function scope
def _check_local_def_use_before_def(py_path: Path) -> list[str]:
    found: list[str] = []
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    except SyntaxError:
        return found

    def _walk_scope_exprs(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        yield node
        for child in ast.iter_child_nodes(node):
            yield from _walk_scope_exprs(child)

    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        globals_or_nonlocals: set[str] = set()
        arg_names = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
        if fn.args.vararg:
            arg_names.add(fn.args.vararg.arg)
        if fn.args.kwarg:
            arg_names.add(fn.args.kwarg.arg)
        local_defs: dict[str, int] = {}
        local_imports: dict[str, int] = {}
        earliest_assigns: dict[str, int] = {}
        loads: list[tuple[str, int]] = []
        stack = list(fn.body)
        while stack:
            node = stack.pop(0)
            if isinstance(node, (ast.Global, ast.Nonlocal)):
                globals_or_nonlocals.update(node.names)
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local_defs[node.name] = min(local_defs.get(node.name, 10**9), node.lineno)
                for dec in node.decorator_list:
                    for sub in _walk_scope_exprs(dec):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                            loads.append((sub.id, sub.lineno))
                continue
            if isinstance(node, ast.ClassDef):
                local_defs[node.name] = min(local_defs.get(node.name, 10**9), node.lineno)
                continue
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    bound = (alias.asname or alias.name.split(".", 1)[0])
                    if bound != "*":
                        local_imports[bound] = min(local_imports.get(bound, 10**9), node.lineno)
                        earliest_assigns[bound] = min(earliest_assigns.get(bound, 10**9), node.lineno)
                continue
            if isinstance(node, ast.ExceptHandler) and node.name:
                earliest_assigns[node.name] = min(earliest_assigns.get(node.name, 10**9), node.lineno)
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Store):
                    earliest_assigns[node.id] = min(earliest_assigns.get(node.id, 10**9), node.lineno)
                elif isinstance(node.ctx, ast.Load):
                    loads.append((node.id, node.lineno))
            for child in ast.iter_child_nodes(node):
                stack.append(child)
        for name, uline in loads:
            if name in globals_or_nonlocals or name in arg_names:
                continue
            if name in local_defs or name in local_imports:
                ebind = min(
                    local_defs.get(name, 10**9),
                    local_imports.get(name, 10**9),
                    earliest_assigns.get(name, 10**9),
                )
                if uline < ebind:
                    bind_line = local_defs.get(name, local_imports.get(name, ebind))
                    found.append(
                        f"Gate I violation in {py_path}:{uline} ({fn.name}): local '{name}' used before def/import at line {bind_line}"
                    )
    return found

for folder in ("app", "leadgen"):
    folder_path = root / folder
    if not folder_path.is_dir():
        continue
    for py_file in sorted(folder_path.rglob("*.py")):
        errors.extend(_check_local_def_use_before_def(py_file))

# Gate J: Zero Hardcoded Stats & Undefined UI Symbols Gate
forbidden_stats_literals = (
    "2 174",
    "2174",
    "129 ждущих",
    "3.6% отказов",
    "30.5% всей выручки",
    "AI (30.6%",
)
for ui_sub in (root / "app").rglob("*"):
    if not ui_sub.is_file() or ui_sub.suffix not in (".py", ".js", ".html"):
        continue
    usrc = ui_sub.read_text(encoding="utf-8")
    for lit in forbidden_stats_literals:
        if lit in usrc:
            errors.append(f"Gate J violation in {ui_sub}: hardcoded stats literal '{lit}'")
    if ui_sub.suffix in (".js", ".html") and "setActiveSheet(" in usrc:
        errors.append(f"Gate J violation in {ui_sub}: undefined call 'setActiveSheet(' (use activateSheet)")

# Gate K: Simplified 4-Tab CRM UI Contract
idx_path = root / "app" / "templates" / "index.html"
js_path = root / "app" / "static" / "app.js"
if idx_path.is_file():
    idx_html = idx_path.read_text(encoding="utf-8")
    nav_match = re.search(r'<nav class="nav"[^>]*>([\s\S]*?)</nav>', idx_html)
    if not nav_match:
        errors.append("Gate K violation: missing <nav class=\"nav\"> in app/templates/index.html")
    else:
        nav_links = re.findall(
            r'<a\b[^>]*href="([^"]+)"[^>]*data-sheet-link="([^"]+)"[^>]*>([\s\S]*?)</a>',
            nav_match.group(1),
        )
        cleaned_links = [
            (href, sheet, re.sub(r"<[^>]+>", "", lbl).strip())
            for href, sheet, lbl in nav_links
        ]
        expected_links = [
            ("#s04", "inbox", "Входящие"),
            ("#leads", "leads", "Лиды"),
            ("#outreach", "outreach", "Рассылки"),
            ("#analytics", "analytics", "Статистика"),
        ]
        if cleaned_links != expected_links:
            errors.append(
                f"Gate K violation in app/templates/index.html: expected 4 nav tabs {expected_links}, got {cleaned_links}"
            )
    for req_id in (
        'id="pipeline-v7-host"',
        'id="outreach-subtabs"',
        'id="analytics-v7-host"',
        'id="miniapp-bottom-nav"',
    ):
        if req_id not in idx_html:
            errors.append(f"Gate K violation in app/templates/index.html: missing {req_id}")
    m_user_btn = re.search(r'<button[^>]*id="crm-user-btn"[^>]*>', idx_html)
    if not m_user_btn or "topbar-duplicate-btn" in m_user_btn.group(0):
        errors.append("Gate K violation in app/templates/index.html: #crm-user-btn must remain visible (no topbar-duplicate-btn)")

if idx_path.is_file() and js_path.is_file():
    js_src = js_path.read_text(encoding="utf-8")
    for req_fn in (
        "function moveDialogToStage(",
        "function renderStatsExecutiveBlocks(",
        "function buildInboxStageBar(",
        "function openClientProfile(",
    ):
        if req_fn not in js_src:
            errors.append(f"Gate K violation in app/static/app.js: missing {req_fn}")

# Gate L: Strict CRM-Only Inbox Eligibility & Full Client Profile Drawer
if idx_path.is_file() and 'id="client-profile-modal"' not in idx_html:
    errors.append("Gate L violation in app/templates/index.html: missing id=\"client-profile-modal\"")
if (root / "app" / "inbox.py").is_file():
    inbox_src_l = (root / "app" / "inbox.py").read_text(encoding="utf-8")
    m_fcm = re.search(r"def _filter_crm_only_rows\([\s\S]*?(?=\ndef\s)", inbox_src_l)
    if not m_fcm or "is_ineligible_reply_notify_peer" not in m_fcm.group(0):
        errors.append("Gate L violation in app/inbox.py: _filter_crm_only_rows must enforce is_ineligible_reply_notify_peer")
if main_py_file.is_file() and (root / "app" / "inbox.py").is_file():
    main_src_l = main_py_file.read_text(encoding="utf-8")
    for prof_route in ("/api/dialogs/{dialog_id}/profile", "/api/leads/{lead_id}/profile"):
        if prof_route not in main_src_l:
            errors.append(f"Gate L violation in app/main.py: missing route '{prof_route}'")

# Gate M: Old-Lead & Completed-Recipient Message Visibility, Chunked SQL & Git Hooks Gate
if (root / "app" / "inbox.py").is_file():
    db_src_m = (root / "app" / "db.py").read_text(encoding="utf-8") if (root / "app" / "db.py").is_file() else ""
    for db_sym in (
        "def clean_tg_username(",
        "def sql_norm_tg_username_expr(",
        "def is_recipient_contacted_outreach(",
        "def is_newer_dialog_snapshot_unbacked(",
    ):
        if db_sym not in db_src_m:
            errors.append(f"Gate M violation in app/db.py: missing canonical helper {db_sym}")

    inbox_src_m = (root / "app" / "inbox.py").read_text(encoding="utf-8")
    for fn_name, req_call in (
        ("def stop_outreach_on_reply(", "is_recipient_contacted_outreach("),
        ("def _person_is_crm_relevant(", "is_recipient_contacted_outreach("),
        ("def _filter_crm_only_rows(", "is_recipient_contacted_outreach("),
        ("def list_messages(", "is_newer_dialog_snapshot_unbacked("),
    ):
        m_fn = re.search(rf"{re.escape(fn_name)}[\s\S]*?(?=\ndef\s)", inbox_src_m)
        if not m_fn or req_call not in m_fn.group(0):
            errors.append(f"Gate M violation in app/inbox.py: {fn_name} must call {req_call}")

    outreach_src_m = (root / "app" / "outreach.py").read_text(encoding="utf-8") if (root / "app" / "outreach.py").is_file() else ""
    m_frd = re.search(r"def _find_recipient_dialogs\([\s\S]*?(?=\ndef\s)", outreach_src_m)
    if not m_frd or "sent_account_id" not in m_frd.group(0) or "sql_norm_tg_username_expr(" not in m_frd.group(0):
        errors.append("Gate M violation in app/outreach.py: _find_recipient_dialogs must use sent_account_id and sql_norm_tg_username_expr")

    analytics_src_m = (root / "app" / "analytics.py").read_text(encoding="utf-8") if (root / "app" / "analytics.py").is_file() else ""
    m_cca = re.search(r"def _compute_charts_analytics\([\s\S]*?(?=\ndef\s)", analytics_src_m)
    if not m_cca or "range(0, len(eligible_ids), 400)" not in m_cca.group(0):
        errors.append("Gate M violation in app/analytics.py: _compute_charts_analytics must chunk eligible_ids by 400")

    if main_py_file.is_file():
        main_src_m = main_py_file.read_text(encoding="utf-8")
        m_fpec = re.search(r"def _filter_people_to_existing_or_crm\([\s\S]*?(?=\ndef\s|\nasync def\s)", main_src_m)
        if not m_fpec or "is_recipient_contacted_outreach(" not in m_fpec.group(0):
            errors.append("Gate M violation in app/main.py: _filter_people_to_existing_or_crm must call is_recipient_contacted_outreach")
        m_auto = re.search(r"async def autopilot_loop\([\s\S]*?(?=\ndef\s|\nasync def\s)", main_src_m)
        if not m_auto or "sync_crm_dialog_messages_backfill_once(" not in m_auto.group(0):
            errors.append("Gate M violation in app/main.py: autopilot_loop must call sync_crm_dialog_messages_backfill_once")
        m_sync_now = re.search(r"    async def inbox_sync_now\([\s\S]*?(?=\n    @app\.|\n    def |\n    async def |\ndef )", main_src_m)
        if not m_sync_now or "sync_crm_dialog_messages_backfill_once(" not in m_sync_now.group(0):
            errors.append("Gate M violation in app/main.py: inbox_sync_now must call sync_crm_dialog_messages_backfill_once")
        m_prof = re.search(r"    async def _resolve_and_enrich_client_profile\([\s\S]*?(?=\n    @app\.|\n    def |\n    async def |\ndef )", main_src_m)
        if not m_prof or "get_thread(" not in m_prof.group(0):
            errors.append("Gate M violation in app/main.py: _resolve_and_enrich_client_profile must call get_thread for stale/missing messages")

    if js_path.is_file():
        js_src_m = js_path.read_text(encoding="utf-8")
        if "function sortDialogsByRecency(" not in js_src_m or js_src_m.count("sortDialogsByRecency(") < 5:
            errors.append("Gate M violation in app/static/app.js: sortDialogsByRecency must be defined and used across upsertDialog/renderDialogs/openInboxLive/loadInbox")

    if (root / "scripts" / "proactive_audit.py").is_file():
        audit_src_m = (root / "scripts" / "proactive_audit.py").read_text(encoding="utf-8")
        if "_audit_old_lead_message_visibility" not in audit_src_m or "--self-test" not in audit_src_m or "limit=0" not in audit_src_m:
            errors.append("Gate M violation in scripts/proactive_audit.py: missing _audit_old_lead_message_visibility, --self-test, or limit=0")

    import os as _os

    for hk in ("pre-commit", "pre-push"):
        hk_path = root / "githooks" / hk
        if not hk_path.is_file() or not _os.access(hk_path, _os.X_OK):
            errors.append(f"Gate M violation: githooks/{hk} must exist and be executable")

# Gate N: Inbox, Filters & Stable Workspace Counters
if idx_path.is_file() and js_path.is_file():
    if 'data-chip="groups"' in idx_html:
        errors.append("Gate N violation in app/templates/index.html: dead filter data-chip=\"groups\" must stay removed")
    if 'id="inbox-v2-host"' not in idx_html or 'id="stat-dialogs"' not in idx_html:
        errors.append("Gate N violation in app/templates/index.html: missing #inbox-v2-host or #stat-dialogs")
    js_src_n = js_path.read_text(encoding="utf-8")
    m_chip = re.search(r"function syncChipNote\([\s\S]*?(?=\nfunction |\ndocument\.querySelector)", js_src_n)
    if not m_chip or "#chip-note" not in m_chip.group(0):
        errors.append("Gate N violation in app/static/app.js: syncChipNote() must gate #chip-note")
    m_uws = re.search(r"function updateWorkspaceStats\([\s\S]*?(?=\nfunction )", js_src_n)
    if (
        not m_uws
        or "#stat-dialogs" not in m_uws.group(0)
        or "state.workspaceTotalDialogs" not in m_uws.group(0)
        or re.search(r"dialogsNode\.textContent\s*=\s*String\(\s*\(?\s*state\.dialogs", m_uws.group(0))
    ):
        errors.append("Gate N violation in app/static/app.js: #stat-dialogs must bind to state.workspaceTotalDialogs")
    m_qform = re.search(
        r'document\.querySelector\("#search-form"\)\??\.addEventListener\("submit"[\s\S]*?(?=\ndocument\.querySelector\("\.chips"\))',
        js_src_n,
    )
    if not m_qform or "loadLeads(" in m_qform.group(0) or "loadInbox(" not in m_qform.group(0):
        errors.append("Gate N violation in app/static/app.js: #search-form submit must query loadInbox(), never loadLeads()")

# Gate P: Leadgen Per-Campaign Starvation & UI Health Strip
hyg_file = root / "app" / "hygiene.py"
if idx_path.is_file() and js_path.is_file() and hyg_file.is_file() and main_py_file.is_file():
    hyg_src = hyg_file.read_text(encoding="utf-8")
    if "def _audit_per_campaign_leadgen_status(" not in hyg_src or "def inspect_leadgen_run_anomalies(" not in hyg_src:
        errors.append("Gate P violation in app/hygiene.py: missing per-campaign starvation or run anomaly helpers")
    m_rd = re.search(r"def audit_server_leadgen_readiness\([\s\S]*?(?=\ndef\s)", hyg_src)
    if not m_rd or not all(k in m_rd.group(0) for k in ("campaigns", "campaigns_starved", "starvation_alert", "tg_bridged_zero_streak")):
        errors.append("Gate P violation in app/hygiene.py: audit_server_leadgen_readiness must expose per-campaign starvation telemetry")
    main_src_p = main_py_file.read_text(encoding="utf-8")
    for req_p in (
        "leadgen_campaigns",
        "campaigns_starved",
        "leadgen_starvation_alert",
        "tg_bridged_zero_streak",
        '"/api/leadgen/health-summary"',
        '"/api/leadgen/direct-x-leads"',
    ):
        if req_p not in main_src_p:
            errors.append(f"Gate P violation in app/main.py: missing {req_p}")
    if 'id="leadgen-health-strip"' not in idx_html:
        errors.append('Gate P violation in app/templates/index.html: missing id="leadgen-health-strip"')
    if "#leadgen-health-strip" not in js_path.read_text(encoding="utf-8"):
        errors.append("Gate P violation in app/static/app.js: missing #leadgen-health-strip wiring")
    if "fcntl.flock" not in repl_src:
        errors.append("Gate P violation in leadgen/vps_autonomous_replenish.py: missing fcntl.flock single-instance lock")

# Gate Q: Session Safety, Lease Guard Order & Systemd Graceful Shutdown
tg_gw_file_q = root / "app" / "telegram_gateway.py"
if main_py_file.is_file() and tg_gw_file_q.is_file():
    main_src_q = main_py_file.read_text(encoding="utf-8")
    main_tree_q = ast.parse(main_src_q, filename=str(main_py_file))
    top_fns_q = {
        n.name: n
        for n in main_tree_q.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for gw_fn_name in ("_gateway", "_resolve_app_gateway"):
        fn_node = top_fns_q.get(gw_fn_name)
        if fn_node is None:
            errors.append(f"Gate Q violation in app/main.py: missing {gw_fn_name}")
            continue
        lease_lines = [n.lineno for n in ast.walk(fn_node) if isinstance(n, ast.Constant) and n.value == "tg_lease_ready"]
        gw_attr_lines = [
            n.lineno
            for n in ast.walk(fn_node)
            if isinstance(n, ast.Attribute)
            and n.attr == "gateway"
            and isinstance(n.ctx, ast.Load)
        ]
        if not lease_lines or not gw_attr_lines or min(lease_lines) >= min(gw_attr_lines):
            errors.append(f"Gate Q violation in app/main.py:{gw_fn_name}: must check tg_lease_ready before returning app.state.gateway")

    hb_fn = top_fns_q.get("_tg_lease_heartbeat_loop")
    if hb_fn is None:
        errors.append("Gate Q violation in app/main.py: missing _tg_lease_heartbeat_loop")
    else:
        stop_watch_lines = [
            n.lineno
            for n in ast.walk(hb_fn)
            if isinstance(n, ast.Call)
            and ((isinstance(n.func, ast.Name) and n.func.id == "stop_inbox_watches") or (isinstance(n.func, ast.Attribute) and n.func.attr == "stop_inbox_watches"))
        ]
        clear_gw_lines = [
            n.lineno
            for n in ast.walk(hb_fn)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Attribute) and t.attr == "gateway" for t in n.targets)
            and isinstance(n.value, ast.Constant)
            and n.value.value is None
        ]
        reacq_lines = [
            n.lineno
            for n in ast.walk(hb_fn)
            if isinstance(n, ast.Name) and n.id == "wait_and_acquire_tg_runtime_lease"
        ]
        if not stop_watch_lines or not clear_gw_lines or not reacq_lines or not (min(stop_watch_lines) < min(reacq_lines) and min(clear_gw_lines) < min(reacq_lines)):
            errors.append("Gate Q violation in app/main.py:_tg_lease_heartbeat_loop: must stop_inbox_watches & clear gateway=None before wait_and_acquire_tg_runtime_lease")

    rt_fn = top_fns_q.get("should_enable_live_tg_runtime")
    if rt_fn is None:
        errors.append("Gate Q violation in app/main.py: missing should_enable_live_tg_runtime")
    else:
        for stmt in ast.walk(rt_fn):
            if isinstance(stmt, ast.If) and any(isinstance(c, ast.Constant) and c.value == "RENDER" for c in ast.walk(stmt.test)):
                if any(isinstance(r, ast.Return) and isinstance(r.value, ast.Constant) and r.value.value is True for r in stmt.body):
                    errors.append("Gate Q violation in app/main.py: RENDER env must never enable live TG runtime")

    tg_src_q = tg_gw_file_q.read_text(encoding="utf-8")
    if "_schedule_bg_disconnect" in tg_src_q:
        errors.append("Gate Q violation in app/telegram_gateway.py: _schedule_bg_disconnect must be removed")
    m_rp = re.search(r"def _resolve_proxy\([\s\S]*?(?=\n    def |\ndef )", tg_src_q)
    if m_rp and re.search(r"\bacc_id\s+or\s+session_path\b", m_rp.group(0)):
        errors.append("Gate Q violation in app/telegram_gateway.py:_resolve_proxy: forbidden 'acc_id or session_path' global fallback")

svc_crmtg_q = systemd_dir / "crmtg.service"
if svc_crmtg_q.is_file():
    svc_text_q = svc_crmtg_q.read_text(encoding="utf-8")
    if "uvicorn app.main:app" in svc_text_q:
        m_gs = re.search(r"--timeout-graceful-shutdown\s+(\d+)", svc_text_q)
        m_ts = re.search(r"^TimeoutStopSec\s*=\s*(\d+)", svc_text_q, flags=re.MULTILINE)
        if not m_gs or not m_ts or int(m_ts.group(1)) < int(m_gs.group(1)) + 10:
            errors.append("Gate Q violation in deploy/systemd/crmtg.service: TimeoutStopSec must be >= timeout-graceful-shutdown + 10")

# Gate R: Analytics & Inbox SSOT Parity and Payload Budget
if (root / "app" / "inbox.py").is_file() and (root / "app" / "analytics.py").is_file():
    for mod_name in ("inbox.py", "analytics.py"):
        msrc = (root / "app" / mod_name).read_text(encoding="utf-8")
        if "is_waiting_our_answer" not in msrc and "sql_is_waiting_our_answer_expr" not in msrc:
            errors.append(f"Gate R violation in app/{mod_name}: must import and use canonical is_waiting_our_answer / sql_is_waiting_our_answer_expr")
    air_test = root / "tests" / "test_airtable_inbox_analytics_adequacy.py"
    if not air_test.is_file() or ("60 * 1024" not in air_test.read_text(encoding="utf-8") and "61440" not in air_test.read_text(encoding="utf-8")):
        errors.append("Gate R violation: tests/test_airtable_inbox_analytics_adequacy.py must test analytics <= 60 KB payload budget")

# Gate S: Security, Deep Health Auth, Zero Hardcoded E2E Secret & Bare Except Ceiling
forbidden_secret_marker = "e2e-" + "not-a-secret"
for scan_dir in ("app", "leadgen", "tests", "e2e"):
    dpath = root / scan_dir
    if not dpath.is_dir():
        continue
    for fpath in sorted(dpath.rglob("*")):
        if not fpath.is_file() or fpath.suffix not in (".py", ".ts", ".js") or "node_modules" in fpath.parts:
            continue
        if forbidden_secret_marker in fpath.read_text(encoding="utf-8", errors="ignore"):
            errors.append(f"Gate S violation: forbidden hardcoded secret literal in {fpath.relative_to(root)}")

sec_file_s = root / "app" / "security.py"
if main_py_file.is_file():
    ms_s = main_py_file.read_text(encoding="utf-8")
    if re.search(r'\.mount\(\s*["\']/a["\']|["\']/a/["\']', ms_s):
        errors.append("Gate S violation in app/main.py: /a/ Astryx proxy mount must remain unmounted")
    if sec_file_s.is_file() and "is_strict_loopback_direct" not in ms_s:
        errors.append("Gate S violation in app/main.py: api_health deep gate must enforce is_strict_loopback_direct")

if sec_file_s.is_file():
    sec_src_s = sec_file_s.read_text(encoding="utf-8")
    if "_is_deep_health_request" not in sec_src_s or "is_strict_loopback_direct" not in sec_src_s:
        errors.append("Gate S violation in app/security.py: /api/health?deep=1 must not bypass external auth")

bare_except_ceiling = 196
bare_except_actual = 0
for scan_sub in ("app", "leadgen"):
    for py_f in sorted((root / scan_sub).rglob("*.py")):
        t_ast = ast.parse(py_f.read_text(encoding="utf-8"), filename=str(py_f))
        for nd in ast.walk(t_ast):
            if isinstance(nd, ast.ExceptHandler) and len(nd.body) == 1 and isinstance(nd.body[0], ast.Pass):
                if nd.type is None or (isinstance(nd.type, ast.Name) and nd.type.id in ("Exception", "BaseException")):
                    bare_except_actual += 1
if bare_except_actual > bare_except_ceiling:
    errors.append(
        f"Gate S violation: bare except/pass count grew from {bare_except_ceiling} to {bare_except_actual}"
    )

# Gate T: Unified Inbox v2 React Bundle, Template Host, Modern Web CSS & SW Cache Contract
if (root / "app" / "inbox.py").is_file() or idx_path.is_file() or (root / "frontend").is_dir():
    req_t_files = (
        root / "frontend" / "package.json",
        root / "frontend" / "tsconfig.json",
        root / "app" / "static" / "inbox-v2" / "inbox-v2.js",
        root / "app" / "static" / "inbox-v2" / "inbox-v2.css",
        root / "app" / "static" / "sw-inbox.js",
    )
    for req_tf in req_t_files:
        if not req_tf.is_file():
            errors.append(f"Gate T violation: missing required file {req_tf.relative_to(root)}")

    if main_py_file.is_file():
        ms_t = main_py_file.read_text(encoding="utf-8")
        for route_tok in ("/sw-inbox.js", "/api/dialogs/switch-account", "/api/inbox/unified", "group_by_lead"):
            if route_tok not in ms_t:
                errors.append(f"Gate T violation in app/main.py: missing unified inbox route/param '{route_tok}'")

    if idx_path.is_file():
        for html_tok in ('id="inbox-v2-host"', "inbox-v2.css", "inbox-v2.js", "/sw-inbox.js"):
            if html_tok not in idx_html:
                errors.append(f"Gate T violation in app/templates/index.html: missing '{html_tok}'")

    v2_css_file = root / "app" / "static" / "inbox-v2" / "inbox-v2.css"
    v2_js_file = root / "app" / "static" / "inbox-v2" / "inbox-v2.js"
    if v2_css_file.is_file():
        v2_css_src = v2_css_file.read_text(encoding="utf-8")
        if re.search(r"figtree", v2_css_src, flags=re.IGNORECASE):
            errors.append("Gate T violation in app/static/inbox-v2/inbox-v2.css: forbidden font 'Figtree'")
        if not re.search(r"@supports\s*\(\s*position-area\s*:", v2_css_src):
            errors.append("Gate T violation in app/static/inbox-v2/inbox-v2.css: missing '@supports (position-area:' anchor positioning")
        if not re.search(r"\.dialog-row-deferred[^}]*content-visibility\s*:\s*auto", v2_css_src):
            errors.append("Gate T violation in app/static/inbox-v2/inbox-v2.css: missing '.dialog-row-deferred { ... content-visibility: auto }'")
        if not re.search(r"scrollbar-color\s*:", v2_css_src):
            errors.append("Gate T violation in app/static/inbox-v2/inbox-v2.css: missing 'scrollbar-color'")

    if v2_js_file.is_file():
        v2_js_src = v2_js_file.read_text(encoding="utf-8")
        if re.search(r"figtree", v2_js_src, flags=re.IGNORECASE):
            errors.append("Gate T violation in app/static/inbox-v2/inbox-v2.js: forbidden font 'Figtree'")

    fe_src_dir = root / "frontend" / "src"
    if fe_src_dir.is_dir():
        for fe_file in sorted(fe_src_dir.rglob("*")):
            if not fe_file.is_file() or fe_file.suffix not in (".ts", ".tsx", ".css"):
                continue
            if re.search(r"figtree", fe_file.read_text(encoding="utf-8"), flags=re.IGNORECASE):
                errors.append(f"Gate T violation in {fe_file.relative_to(root)}: forbidden font 'Figtree'")

# Gate U: Global Accounts Connect / Reconnect Modal Contract
if idx_path.is_file():
    for tok_u in (
        'id="open-accounts-modal-btn"',
        '<dialog id="accounts-modal"',
        'closedby="any"',
        'id="account-reauth-banner"',
        'id="accounts-modal-status"',
    ):
        if tok_u not in idx_html:
            errors.append(f"Gate U violation in app/templates/index.html: missing '{tok_u}'")
    m_dlg_u = re.search(r"<dialog\b[^>]*id=\"accounts-modal\"[^>]*>", idx_html)
    if m_dlg_u and re.search(r"\brole=\"dialog\"|\baria-modal\b", m_dlg_u.group(0)):
        errors.append("Gate U violation in app/templates/index.html: <dialog id='accounts-modal'> must use native modal semantics without role='dialog' or aria-modal")

if idx_path.is_file() and js_path.is_file():
    js_src_u = js_path.read_text(encoding="utf-8")
    for js_tok_u in (
        "function openAccountsModal(",
        "function openReauthForAccount(",
        "openAccountsModal(opts)",
        "if (select && !isInboxV2Active())",
        "function resetAccountAuthFormState(",
    ):
        if js_tok_u not in js_src_u:
            errors.append(f"Gate U violation in app/static/app.js: missing '{js_tok_u}'")

css_path_u = root / "app" / "static" / "app.css"
if css_path_u.is_file():
    css_src_u = css_path_u.read_text(encoding="utf-8")
    if not re.search(r"dialog\.accounts-modal:modal\s*\{[^}]*overscroll-behavior:\s*contain", css_src_u):
        errors.append("Gate U violation in app/static/app.css: missing overscroll-behavior: contain on dialog.accounts-modal:modal")
    if not re.search(r"dialog\.accounts-modal::backdrop\s*\{[^}]*overscroll-behavior:\s*contain", css_src_u):
        errors.append("Gate U violation in app/static/app.css: missing overscroll-behavior: contain on dialog.accounts-modal::backdrop")

fe_dlg_pane = root / "frontend" / "src" / "components" / "DialogListPane.tsx"
if fe_dlg_pane.is_file():
    if 'id="inbox-connect-account-btn"' not in fe_dlg_pane.read_text(encoding="utf-8"):
        errors.append("Gate U violation in frontend/src/components/DialogListPane.tsx: missing id='inbox-connect-account-btn'")

fe_thread_pane = root / "frontend" / "src" / "components" / "ThreadPane.tsx"
if fe_thread_pane.is_file():
    if 'id="inbox-picker-manage-accounts-btn"' not in fe_thread_pane.read_text(encoding="utf-8"):
        errors.append("Gate U violation in frontend/src/components/ThreadPane.tsx: missing id='inbox-picker-manage-accounts-btn'")

fe_bundle_js = root / "app" / "static" / "inbox-v2" / "inbox-v2.js"
if fe_bundle_js.is_file() and fe_dlg_pane.is_file():
    bundle_txt = fe_bundle_js.read_text(encoding="utf-8")
    for b_tok in ("inbox-connect-account-btn", "inbox-picker-manage-accounts-btn", "assigned_account_username", "account-handle-pill"):
        if b_tok not in bundle_txt:
            errors.append(f"Gate U violation in app/static/inbox-v2/inbox-v2.js: stale bundle missing '{b_tok}' (run npm run build --prefix frontend)")

# Sender @username ratchet: outreach.py & leads.py must populate account_username fields
if (root / "app" / "outreach.py").is_file():
    _outreach_u = (root / "app" / "outreach.py").read_text(encoding="utf-8")
    for _tok in ('"assigned_account_username"', '"sent_account_username"'):
        if _tok not in _outreach_u:
            errors.append(f"Gate U violation in app/outreach.py: missing {_tok} enrichment")
if (root / "app" / "leads.py").is_file():
    _leads_u = (root / "app" / "leads.py").read_text(encoding="utf-8")
    for _tok in ('"account_username"', '"sent_account_username"'):
        if _tok not in _leads_u:
            errors.append(f"Gate U violation in app/leads.py: missing {_tok} enrichment")

acc_py_u = root / "app" / "accounts.py"
if acc_py_u.is_file() and fe_thread_pane.is_file():
    acc_src_u = acc_py_u.read_text(encoding="utf-8")
    m_apply = re.search(r"def _apply_result\b[\s\S]{0,900}", acc_src_u)
    if m_apply and '"offline"' not in m_apply.group(0):
        errors.append("Gate U violation in app/accounts.py: _apply_result() must include 'offline' in replaceable health statuses")

# Gate V: Outreach v2 Spec-9 Static Regression Gates
# V1. Ban roblox / fortnite / fivem inside leadgen/meta_ad_leads.py SEARCH_QUERIES
#     and leadgen/tg_llm_qualify.py Golden ICP clusters (while allowing them in REJECT sections)
meta_ads_v_file = root / "leadgen" / "meta_ad_leads.py"
if meta_ads_v_file.is_file():
    ma_tree = ast.parse(meta_ads_v_file.read_text(encoding="utf-8"), filename=str(meta_ads_v_file))
    sq_val = None
    for nd in ma_tree.body:
        if isinstance(nd, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SEARCH_QUERIES" for t in nd.targets):
            sq_val = nd.value
            break
        if isinstance(nd, ast.AnnAssign) and isinstance(nd.target, ast.Name) and nd.target.id == "SEARCH_QUERIES":
            sq_val = nd.value
            break
    if sq_val is None:
        errors.append("Gate V violation in leadgen/meta_ad_leads.py: missing SEARCH_QUERIES literal")
    else:
        sq_strings = [
            sub.value
            for sub in ast.walk(sq_val)
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
        ]
        if not sq_strings:
            errors.append("Gate V violation in leadgen/meta_ad_leads.py: empty SEARCH_QUERIES")
        for q_str in sq_strings:
            q_low = q_str.lower()
            for banned_tok in ("roblox", "fortnite", "fivem"):
                if banned_tok in q_low:
                    errors.append(
                        f"Gate V violation in leadgen/meta_ad_leads.py: banned gaming token '{banned_tok}' in SEARCH_QUERIES ({q_str!r})"
                    )

tg_qual_v_file = root / "leadgen" / "tg_llm_qualify.py"
if tg_qual_v_file.is_file():
    tq_tree = ast.parse(tg_qual_v_file.read_text(encoding="utf-8"), filename=str(tg_qual_v_file))
    sp_val = None
    for nd in tq_tree.body:
        if isinstance(nd, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SYSTEM_PROMPT" for t in nd.targets):
            sp_val = nd.value
            break
        if isinstance(nd, ast.AnnAssign) and isinstance(nd.target, ast.Name) and nd.target.id == "SYSTEM_PROMPT":
            sp_val = nd.value
            break
    if isinstance(sp_val, ast.Constant) and isinstance(sp_val.value, str):
        sp_text = sp_val.value
        if "Golden ICP clusters" not in sp_text or "REJECT" not in sp_text:
            errors.append(
                "Gate V violation in leadgen/tg_llm_qualify.py: SYSTEM_PROMPT must define 'Golden ICP clusters' and 'REJECT' sections"
            )
        else:
            golden_section = sp_text.split("REJECT", 1)[0]
            golden_low = golden_section.lower()
            for banned_tok in ("roblox", "fortnite", "fivem"):
                if banned_tok in golden_low:
                    errors.append(
                        f"Gate V violation in leadgen/tg_llm_qualify.py: banned gaming token '{banned_tok}' in Golden ICP clusters section"
                    )
    else:
        errors.append("Gate V violation in leadgen/tg_llm_qualify.py: missing string SYSTEM_PROMPT")

# V4. Verify REVSHARE_OFFER_TEXT is NOT used in whale_mass Step 1 (leadgen/outreach_copy.py)
oc_v_file = root / "leadgen" / "outreach_copy.py"
if oc_v_file.is_file():
    oc_src_v = oc_v_file.read_text(encoding="utf-8")
    oc_tree = ast.parse(oc_src_v, filename=str(oc_v_file))
    oc_fns = {n.name: n for n in oc_tree.body if isinstance(n, ast.FunctionDef)}
    whale_steps_fn = oc_fns.get("_build_whale_mass_steps")
    if whale_steps_fn is None:
        errors.append("Gate V violation in leadgen/outreach_copy.py: missing _build_whale_mass_steps")
    else:
        used_names = {n.id for n in ast.walk(whale_steps_fn) if isinstance(n, ast.Name)}
        if "REVSHARE_OFFER_TEXT" in used_names:
            errors.append("Gate V violation in leadgen/outreach_copy.py: _build_whale_mass_steps must NOT reference REVSHARE_OFFER_TEXT")
        str_lits = " ".join(n.value.lower() for n in ast.walk(whale_steps_fn) if isinstance(n, ast.Constant) and isinstance(n.value, str))
        if "revshare" in str_lits or "cpa" in str_lits:
            errors.append("Gate V violation in leadgen/outreach_copy.py: _build_whale_mass_steps must NOT contain revshare/CPA copy")
    for mod_assign in oc_tree.body:
        if isinstance(mod_assign, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("WHALE_OFFER_TEXT", "WHALE_PITCH_TEXT") for t in mod_assign.targets):
            lit_txt = " ".join(n.value.lower() for n in ast.walk(mod_assign.value) if isinstance(n, ast.Constant) and isinstance(n.value, str))
            if "revshare" in lit_txt or "cpa" in lit_txt:
                errors.append("Gate V violation in leadgen/outreach_copy.py: WHALE_OFFER_TEXT / WHALE_PITCH_TEXT must NOT mention revshare/CPA")
    for fn_nm in ("_default_steps_for_profile", "upgrade_to_vlad_step1", "_validate_and_assemble_llm_step1"):
        fn_nd = oc_fns.get(fn_nm)
        if fn_nd is not None:
            for if_nd in ast.walk(fn_nd):
                if (
                    isinstance(if_nd, ast.If)
                    and isinstance(if_nd.test, ast.Compare)
                    and len(if_nd.test.ops) == 1
                    and isinstance(if_nd.test.ops[0], ast.Eq)
                    and any(
                        isinstance(c, ast.Constant) and c.value == "whale_mass"
                        for c in (if_nd.test.left, *if_nd.test.comparators)
                    )
                ):
                    for body_stmt in if_nd.body:
                        if any(isinstance(nm, ast.Name) and nm.id == "REVSHARE_OFFER_TEXT" for nm in ast.walk(body_stmt)):
                            errors.append(
                                f"Gate V violation in leadgen/outreach_copy.py:{fn_nm}: whale_mass branch must NOT use REVSHARE_OFFER_TEXT"
                            )

# V5. Verify frozen-account no-spillover guard & language match guard exist in app/outreach.py and leadgen/language_router.py
lr_v_file = root / "leadgen" / "language_router.py"
if lr_v_file.is_file():
    lr_src_v = lr_v_file.read_text(encoding="utf-8")
    for req_lr in ("def assert_copy_matches_language(", "def detect_lead_language(", "def resolve_target_campaign("):
        if req_lr not in lr_src_v:
            errors.append(f"Gate V violation in leadgen/language_router.py: missing {req_lr}")

if outreach_file.is_file():
    outreach_src_v = outreach_file.read_text(encoding="utf-8")
    for req_outreach_guard in (
        "def is_account_eligible_for_outreach(",
        "def assert_campaign_copy_language(",
        "def get_account_global_sent_today(",
        "BLOCKED_OUTREACH_HEALTHS",
        "assert_copy_matches_language",
    ):
        if req_outreach_guard not in outreach_src_v:
            errors.append(
                f"Gate V violation in app/outreach.py: missing v2 guard '{req_outreach_guard}'"
            )
    if '"frozen"' not in outreach_src_v:
        errors.append("Gate V violation in app/outreach.py: missing 'frozen' account isolation guard")
    if outreach_src_v.count("assert_campaign_copy_language(") < 2:
        errors.append("Gate V violation in app/outreach.py: assert_campaign_copy_language must be wired into campaign ingestion/sending")

    outreach_tree_v = ast.parse(outreach_src_v, filename=str(outreach_file))
    outreach_fns_v = {
        nd.name: nd
        for nd in ast.walk(outreach_tree_v)
        if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    def _fn_calls_v(fn_node: ast.AST) -> list[ast.Call]:
        return [c for c in ast.walk(fn_node) if isinstance(c, ast.Call)]

    def _call_name_v(call_node: ast.Call) -> str:
        if isinstance(call_node.func, ast.Name):
            return call_node.func.id
        if isinstance(call_node.func, ast.Attribute):
            return call_node.func.attr
        return ""

    def _has_call_v(fn_node: ast.AST, target: str, req_kw: str | None = None) -> bool:
        for c in _fn_calls_v(fn_node):
            if _call_name_v(c) == target:
                if req_kw is None or any(kw.arg == req_kw for kw in c.keywords):
                    return True
        return False

    v5_outreach_reqs = (
        ("_validate_template_text_language", "assert_campaign_copy_language", None),
        ("_normalize_steps", "_validate_template_text_language", None),
        ("create_campaign", "_normalize_steps", "expected_language"),
        ("create_campaign", "_normalize_custom_step_templates_json", "expected_language"),
        ("update_campaign", "_normalize_steps", "expected_language"),
        ("update_campaign", "_validate_template_text_language", None),
        ("_validate_campaign_steps_for_preview", "_validate_template_text_language", None),
        ("run_campaign_batch", "is_account_eligible_for_outreach", None),
        ("run_campaign_batch", "get_account_global_sent_today", None),
    )
    for fn_name, req_callee, req_kw in v5_outreach_reqs:
        fn_nd = outreach_fns_v.get(fn_name)
        if fn_nd is not None and not _has_call_v(fn_nd, req_callee, req_kw=req_kw):
            kw_desc = f"(..., {req_kw}=...)" if req_kw else "()"
            errors.append(
                f"Gate V violation in app/outreach.py:{fn_name}: must call {req_callee}{kw_desc}"
            )

main_v_file = root / "app" / "main.py"
if main_v_file.is_file():
    main_tree_v = ast.parse(main_v_file.read_text(encoding="utf-8"), filename=str(main_v_file))
    main_fns_v = {
        nd.name: nd
        for nd in ast.walk(main_tree_v)
        if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    sct_fn = main_fns_v.get("_save_campaign_templates")
    if sct_fn is not None:
        sct_calls = {
            (c.func.id if isinstance(c.func, ast.Name) else c.func.attr if isinstance(c.func, ast.Attribute) else "")
            for c in ast.walk(sct_fn)
            if isinstance(c, ast.Call)
        }
        if "_validate_template_text_language" not in sct_calls:
            errors.append(
                "Gate V violation in app/main.py:_save_campaign_templates: must call _validate_template_text_language"
            )

bg_v_file = root / "leadgen" / "budget_guard.py"
if bg_v_file.is_file():
    bg_tree_v = ast.parse(bg_v_file.read_text(encoding="utf-8"), filename=str(bg_v_file))
    bg_fn = next(
        (
            nd for nd in ast.walk(bg_tree_v)
            if isinstance(nd, ast.FunctionDef) and nd.name == "check_balances_and_alert"
        ),
        None,
    )
    if bg_fn is None:
        errors.append("Gate V violation in leadgen/budget_guard.py: missing check_balances_and_alert")
    else:
        kw_defaults = dict(zip([a.arg for a in bg_fn.args.kwonlyargs], bg_fn.args.kw_defaults))
        pos_defaults = dict(
            zip(
                [a.arg for a in bg_fn.args.args[-len(bg_fn.args.defaults):]],
                bg_fn.args.defaults,
            )
        ) if bg_fn.args.defaults else {}
        allow_def = kw_defaults.get("allow_unavailable") or pos_defaults.get("allow_unavailable")
        if not (isinstance(allow_def, ast.Constant) and allow_def.value is False):
            errors.append(
                "Gate V violation in leadgen/budget_guard.py:check_balances_and_alert must default allow_unavailable=False"
            )

hygiene_v_file = root / "app" / "hygiene.py"
if hygiene_v_file.is_file():
    hyg_src_v = hygiene_v_file.read_text(encoding="utf-8")
    hyg_tree_v = ast.parse(hyg_src_v, filename=str(hygiene_v_file))
    hyg_fn = next(
        (nd for nd in ast.walk(hyg_tree_v) if isinstance(nd, ast.FunctionDef) and nd.name == "_collect_hygiene_findings"),
        None,
    )
    if hyg_fn is not None or "_CONTACTLESS_EXEMPT_SEGMENTS" in hyg_src_v or (root / "app" / "outreach.py").is_file():
        if "_CONTACTLESS_EXEMPT_SEGMENTS" not in hyg_src_v or '"social_manual"' not in hyg_src_v or '"vacancy_assisted"' not in hyg_src_v:
            errors.append(
                "Gate V violation in app/hygiene.py: must define _CONTACTLESS_EXEMPT_SEGMENTS with 'social_manual' and 'vacancy_assisted'"
            )
        if hyg_fn is not None:
            hyg_names = {nm.id for nm in ast.walk(hyg_fn) if isinstance(nm, ast.Name)}
            if "_CONTACTLESS_EXEMPT_SEGMENTS" not in hyg_names:
                errors.append(
                    "Gate V violation in app/hygiene.py:_collect_hygiene_findings must use _CONTACTLESS_EXEMPT_SEGMENTS"
                )

# Gate W: Whales EN — TG Autostart, Meta Ads Geo Slicing & Direct/X Retro-Bridge Gate
if repl_file.is_file() and "def _run_autonomous_replenish_locked(" in repl_src:
    repl_tree_w = ast.parse(repl_src, filename=str(repl_file))
    repl_locked_fn = next(
        (nd for nd in repl_tree_w.body if isinstance(nd, ast.FunctionDef) and nd.name == "_run_autonomous_replenish_locked"),
        None,
    )
    if "--max-runtime-sec" not in repl_src or "meta_ads_seen.json" not in repl_src or "% len(whales_geos)" not in repl_src:
        errors.append(
            "Gate W violation in leadgen/vps_autonomous_replenish.py: meta_ad_leads must slice whales_geos via meta_ads_seen.json cursor and pass --max-runtime-sec"
        )
    if repl_locked_fn is None:
        errors.append("Gate W violation in leadgen/vps_autonomous_replenish.py: missing _run_autonomous_replenish_locked")
    else:
        locked_calls = {
            (c.func.id if isinstance(c.func, ast.Name) else c.func.attr)
            for c in ast.walk(repl_locked_fn)
            if isinstance(c, ast.Call) and isinstance(c.func, (ast.Name, ast.Attribute))
        }
        if "ensure_whales_tg_campaign_ready" not in locked_calls:
            errors.append(
                "Gate W violation in leadgen/vps_autonomous_replenish.py:_run_autonomous_replenish_locked must call ensure_whales_tg_campaign_ready"
            )

if lg_settings_file.is_file():
    lg_src_w = lg_settings_file.read_text(encoding="utf-8")
    if "def sync_leadgen_campaigns(" in lg_src_w:
        lg_tree_w = ast.parse(lg_src_w, filename=str(lg_settings_file))
        lg_fns_w = {nd.name: nd for nd in lg_tree_w.body if isinstance(nd, ast.FunctionDef)}
        ready_fn_w = lg_fns_w.get("ensure_whales_tg_campaign_ready")
        sync_fn_w = lg_fns_w.get("sync_leadgen_campaigns")
        if ready_fn_w is None:
            errors.append("Gate W violation in app/leadgen_settings.py: missing ensure_whales_tg_campaign_ready")
        else:
            ready_calls_w = {
                (c.func.id if isinstance(c.func, ast.Name) else c.func.attr)
                for c in ast.walk(ready_fn_w)
                if isinstance(c, ast.Call) and isinstance(c.func, (ast.Name, ast.Attribute))
            }
            for req_ready_call in ("is_autopilot_enabled", "preview_outreach_batch"):
                if req_ready_call not in ready_calls_w:
                    errors.append(
                        f"Gate W violation in app/leadgen_settings.py:ensure_whales_tg_campaign_ready must call {req_ready_call}"
                    )
        if sync_fn_w is not None:
            sync_calls_w = {
                (c.func.id if isinstance(c.func, ast.Name) else c.func.attr)
                for c in ast.walk(sync_fn_w)
                if isinstance(c, ast.Call) and isinstance(c.func, (ast.Name, ast.Attribute))
            }
            if "ensure_whales_tg_campaign_ready" not in sync_calls_w:
                errors.append(
                    "Gate W violation in app/leadgen_settings.py:sync_leadgen_campaigns must call ensure_whales_tg_campaign_ready"
                )

if hygiene_py_file.is_file():
    hyg_src_w = hygiene_py_file.read_text(encoding="utf-8")
    if "def _audit_per_campaign_leadgen_status(" in hyg_src_w and "b2b_tg_campaign_not_running" not in hyg_src_w:
        errors.append(
            "Gate W violation in app/hygiene.py: _audit_per_campaign_leadgen_status must flag b2b_tg_campaign_not_running"
        )

if proactive_audit_file.is_file():
    pa_src_w = proactive_audit_file.read_text(encoding="utf-8")
    if "def _audit_leadgen_starvation_and_anomalies(" in pa_src_w and (
        "b2b_tg_campaign_not_running" not in pa_src_w or "whales_en_tg_starved" not in pa_src_w
    ):
        errors.append(
            "Gate W violation in scripts/proactive_audit.py: must flag b2b_tg_campaign_not_running / whales_en_tg_starved"
        )

# Gate X: AST invariant — non-admin CRM roles can delete & purge accounts with strict proxy masking
sec_py_file = root / "app" / "security.py"
main_py_file = root / "app" / "main.py"
if sec_py_file.is_file() and main_py_file.is_file():
    sec_src_x = sec_py_file.read_text(encoding="utf-8")
    if "def _requires_admin_role(" in sec_src_x:
        sec_tree_x = ast.parse(sec_src_x, filename=str(sec_py_file))
        req_admin_fn = next(
            (n for n in ast.walk(sec_tree_x) if isinstance(n, ast.FunctionDef) and n.name == "_requires_admin_role"),
            None,
        )
        if req_admin_fn is not None:
            admin_lits = {
                n.value for n in ast.walk(req_admin_fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)
            }
            if any("/api/accounts" in s or "purge-dead" in s for s in admin_lits):
                errors.append(
                    "Gate X violation in app/security.py: _requires_admin_role must not block /api/accounts DELETE or /api/accounts/purge-dead"
                )
            for req_admin_lit in ("/api/settings", "/api/leadgen", "/api/proxy/nodemaven", "/api/cloud"):
                if req_admin_lit not in admin_lits:
                    errors.append(
                        f"Gate X violation in app/security.py: _requires_admin_role must keep {req_admin_lit} admin-only"
                    )
    main_src_x = main_py_file.read_text(encoding="utf-8")
    if "async def accounts_purge_dead(" in main_src_x and "async def accounts_delete(" in main_src_x:
        main_tree_x = ast.parse(main_src_x, filename=str(main_py_file))
        main_fns_x = {
            n.name: n for n in ast.walk(main_tree_x) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for acc_fn_name in ("accounts_delete", "accounts_purge_dead"):
            fn_node = main_fns_x.get(acc_fn_name)
            if fn_node is None:
                errors.append(f"Gate X violation in app/main.py: missing {acc_fn_name}")
                continue
            call_names = {
                (c.func.id if isinstance(c.func, ast.Name) else c.func.attr)
                for c in ast.walk(fn_node)
                if isinstance(c, ast.Call) and isinstance(c.func, (ast.Name, ast.Attribute))
            }
            if "_require_admin_or_mcp_auth" in call_names:
                errors.append(f"Gate X violation in app/main.py:{acc_fn_name} must not call _require_admin_or_mcp_auth")
            if "_mask_account_payload_for_caller" not in call_names:
                errors.append(f"Gate X violation in app/main.py:{acc_fn_name} must wrap payload in _mask_account_payload_for_caller")

# Gate Y: Wave A Telegram Leadgen Scale-Up Invariants
tg_web_client_file = root / "leadgen" / "tg_web_client.py"
if (root / "leadgen" / "tg_ad_spy.py").is_file() and (root / "leadgen" / "tg_channel_graph.py").is_file():
    if not tg_web_client_file.is_file():
        errors.append("Gate Y violation: missing leadgen/tg_web_client.py")

tg_ad_spy_file = root / "leadgen" / "tg_ad_spy.py"
if tg_ad_spy_file.is_file():
    tg_ad_src = tg_ad_spy_file.read_text(encoding="utf-8")
    if "def scan_ad_channels(" in tg_ad_src and "tg_web_client" not in tg_ad_src:
        errors.append("Gate Y violation in leadgen/tg_ad_spy.py: must import/use tg_web_client")

tg_graph_file = root / "leadgen" / "tg_channel_graph.py"
if tg_graph_file.is_file():
    tg_graph_src = tg_graph_file.read_text(encoding="utf-8")
    if "def crawl_channel_graph(" in tg_graph_src and "tg_web_client" not in tg_graph_src:
        errors.append("Gate Y violation in leadgen/tg_channel_graph.py: must import/use tg_web_client")

llm_qual_file = root / "leadgen" / "tg_llm_qualify.py"
if llm_qual_file.is_file():
    llm_qual_tree = ast.parse(llm_qual_file.read_text(encoding="utf-8"), filename=str(llm_qual_file))
    icp_score_val = None
    for node in ast.walk(llm_qual_tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "MIN_ICP_SCORE" and isinstance(node.value, ast.Constant):
                    icp_score_val = node.value.value
    if icp_score_val is not None and icp_score_val != 70:
        errors.append(f"Gate Y violation in leadgen/tg_llm_qualify.py: MIN_ICP_SCORE must be 70, got {icp_score_val!r}")

repl_file_y = root / "leadgen" / "vps_autonomous_replenish.py"
if repl_file_y.is_file():
    repl_src_y = repl_file_y.read_text(encoding="utf-8")
    if "def _run_autonomous_replenish_locked(" in repl_src_y:
        if "def find_ro_scraper_sessions(" not in repl_src_y:
            errors.append("Gate Y violation in leadgen/vps_autonomous_replenish.py: missing find_ro_scraper_sessions")
        if "def emit_leadgen_daily_digest(" not in repl_src_y:
            errors.append("Gate Y violation in leadgen/vps_autonomous_replenish.py: missing emit_leadgen_daily_digest")
        if re.search(r"min\s*\(\s*12\s*,[^\n]*yc_limit", repl_src_y):
            errors.append("Gate Y violation in leadgen/vps_autonomous_replenish.py: hardcoded min(12, yc_limit) cap remains")
        if re.search(r"min\s*\(\s*10\s*,[^\n]*external_limit", repl_src_y):
            errors.append("Gate Y violation in leadgen/vps_autonomous_replenish.py: hardcoded min(10, external_limit) cap remains")
        repl_tree_y = ast.parse(repl_src_y, filename=str(repl_file_y))
        locked_fn_y = next(
            (n for n in ast.walk(repl_tree_y) if isinstance(n, ast.FunctionDef) and n.name == "_run_autonomous_replenish_locked"),
            None,
        )
        if locked_fn_y is not None:
            wf_lines_y: list[int] = []
            admin_lines_y: list[int] = []
            for node in ast.walk(locked_fn_y):
                if isinstance(node, ast.Call):
                    callee_name = node.func.id if isinstance(node.func, ast.Name) else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                    if callee_name == "run_contact_waterfall_with_budget":
                        wf_lines_y.append(int(node.lineno))
                    elif callee_name == "enrich_whales_with_tg_group_admins":
                        admin_lines_y.append(int(node.lineno))
            if not admin_lines_y:
                errors.append(
                    "Gate Y violation in leadgen/vps_autonomous_replenish.py:_run_autonomous_replenish_locked must call enrich_whales_with_tg_group_admins"
                )

gw_file_y = root / "app" / "telegram_gateway.py"
if gw_file_y.is_file():
    gw_src_y = gw_file_y.read_text(encoding="utf-8")
    if "class TelegramGateway" in gw_src_y and ("def send_message_by_phone(" not in gw_src_y or "DeleteContactsRequest" not in gw_src_y):
        errors.append("Gate Y violation in app/telegram_gateway.py: must implement send_message_by_phone with DeleteContactsRequest cleanup")

timer_file_y = root / "deploy" / "systemd" / "crmtg-leadgen.timer"
if timer_file_y.is_file():
    timer_src_y = timer_file_y.read_text(encoding="utf-8")
    if "*:15:00 UTC" not in timer_src_y and "00,03,06,09,12,15,18,21:15:00 UTC" not in timer_src_y:
        errors.append("Gate Y violation in deploy/systemd/crmtg-leadgen.timer: must use 1h (*:15:00 UTC) or 3h (00,03,06,09,12,15,18,21:15:00 UTC) schedule")

mcp_file_y = root / "app" / "mcp_server.py"
if mcp_file_y.is_file():
    mcp_src_y = mcp_file_y.read_text(encoding="utf-8")
    if "low_icp_score" in mcp_src_y and ("float(raw_icp_score) < 80" in mcp_src_y or "float(raw_icp) < 80" in mcp_src_y):
        errors.append("Gate Y violation in app/mcp_server.py: stale ICP threshold < 80 blocks 70..79 Wave A leads")

ls_file_y = root / "app" / "leadgen_settings.py"
if ls_file_y.is_file():
    ls_src_y = ls_file_y.read_text(encoding="utf-8")
    if "def push_discovered_now(" in ls_src_y and "float(raw_score) < 80" in ls_src_y:
        errors.append("Gate Y violation in app/leadgen_settings.py: push_discovered_now stale score < 80 blocks 70..79 Wave A leads")

if tg_web_client_file.is_file():
    twc_src_y = tg_web_client_file.read_text(encoding="utf-8")
    if "def _check_budget(" in twc_src_y and "BUDGET_PAID_ALLOWED" not in twc_src_y:
        errors.append("Gate Y violation in leadgen/tg_web_client.py: _check_budget must enforce BUDGET_PAID_ALLOWED")

if repl_file_y.is_file() and "def _run_autonomous_replenish_locked(" in repl_src_y:
    if "def _retry_pending_tg_verify_queue(" not in repl_src_y or '"pending_tg_verify_queue.jsonl"' not in repl_src_y:
        errors.append("Gate Y violation in leadgen/vps_autonomous_replenish.py: pending_tg_verify_queue.jsonl must be protected and drained")

# Gate Z: Wave B Telegram Mini Apps, Auto-Catalogs, Segment Copy & UI Invariants
tma_file_z = root / "leadgen" / "tma_apps.py"
if tma_file_z.is_file():
    tma_src_z = tma_file_z.read_text(encoding="utf-8")
    if "def is_rejected_tma_app(" not in tma_src_z or "def collect_tma_leads(" not in tma_src_z or "tma_bot_handle" not in tma_src_z:
        errors.append("Gate Z violation in leadgen/tma_apps.py: must reject tap-to-earn/gambling and isolate bot handles to tma_bot_handle")

cat_file_z = root / "leadgen" / "tg_catalog_discovery.py"
if cat_file_z.is_file():
    cat_src_z = cat_file_z.read_text(encoding="utf-8")
    if (
        "def discover_and_replenish_catalogs(" not in cat_src_z
        or "def safe_join_public_groups(" not in cat_src_z
        or "MAX_RO_JOINS_PER_DAY" not in cat_src_z
    ):
        errors.append("Gate Z violation in leadgen/tg_catalog_discovery.py: missing required catalog/safe-join contracts")
    else:
        cat_tree_z = ast.parse(cat_src_z, filename=str(cat_file_z))
        max_joins_val = None
        for stmt in cat_tree_z.body:
            val_node = None
            if (
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "MAX_RO_JOINS_PER_DAY" for t in stmt.targets)
            ):
                val_node = stmt.value
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "MAX_RO_JOINS_PER_DAY"
                and stmt.value is not None
            ):
                val_node = stmt.value
            if val_node is not None:
                try:
                    max_joins_val = ast.literal_eval(val_node)
                except Exception:
                    max_joins_val = None
                break
        if not isinstance(max_joins_val, int) or not (1 <= max_joins_val <= 10):
            errors.append(f"Gate Z violation in leadgen/tg_catalog_discovery.py: MAX_RO_JOINS_PER_DAY must be 1..10, got {max_joins_val!r}")
    if "fcntl.flock" not in cat_src_z or "def _try_reserve_join_slot(" not in cat_src_z or "phone_checker_1" not in cat_src_z:
        errors.append("Gate Z violation in leadgen/tg_catalog_discovery.py: must use fcntl.flock, _try_reserve_join_slot, and phone_checker_1 guard")

qual_file_z = root / "leadgen" / "tg_llm_qualify.py"
if qual_file_z.is_file():
    qual_src_z = qual_file_z.read_text(encoding="utf-8")
    if "_TYPESAFE_RESCUE_SOURCES" in qual_src_z and '"tma_apps"' not in qual_src_z:
        errors.append("Gate Z violation in leadgen/tg_llm_qualify.py: _TYPESAFE_RESCUE_SOURCES must include tma_apps")

oc_file_z = root / "leadgen" / "outreach_copy.py"
if oc_file_z.is_file():
    oc_src_z = oc_file_z.read_text(encoding="utf-8")
    if "def _infer_subniche_pain(" in oc_src_z:
        if "def build_reverse_bridge_draft(" not in oc_src_z:
            errors.append("Gate Z violation in leadgen/outreach_copy.py: missing build_reverse_bridge_draft")
        for seg_tok in ("tma_apps", "tg_ad_spy", "app_stores", "tiktok_shop"):
            if seg_tok not in oc_src_z:
                errors.append(f"Gate Z violation in leadgen/outreach_copy.py: missing Wave B hook for {seg_tok}")

main_file_z = root / "app" / "main.py"
if main_file_z.is_file() and "def register_routes(" in main_file_z.read_text(encoding="utf-8"):
    main_src_z = main_file_z.read_text(encoding="utf-8")
    if "/api/leadgen/batch-scrape" not in main_src_z:
        errors.append("Gate Z violation in app/main.py: missing /api/leadgen/batch-scrape endpoint")
    m_hyb_z = re.search(r"async def _collect_hybrid_batch_leads\(.*?(?=\ndef |\nasync def |\Z)", main_src_z, flags=re.S)
    if m_hyb_z is not None:
        hyb_src_z = m_hyb_z.group(0)
        if "client.start(" in hyb_src_z or "is_user_authorized" not in hyb_src_z:
            errors.append("Gate Z violation in app/main.py: _collect_hybrid_batch_leads must use connect()+is_user_authorized(), never client.start()")
    if "_is_bot_lead_record" not in main_src_z or "DELETE FROM campaign_recipients" not in main_src_z:
        errors.append("Gate Z violation in app/main.py: batch-scrape must filter bot aliases and roll back Rule 5 violations")

if repl_file_y.is_file() and tma_file_z.is_file() and cat_file_z.is_file():
    repl_src_z = repl_file_y.read_text(encoding="utf-8")
    if "def _run_autonomous_replenish_locked(" in repl_src_z:
        for req_wire_z in ("tg_catalog_discovery", "tma_apps", "build_reverse_bridge_draft"):
            if req_wire_z not in repl_src_z:
                errors.append(f"Gate Z violation in leadgen/vps_autonomous_replenish.py: missing Wave B wiring for {req_wire_z}")

# Gate AA: Production Hardening Ratchet (SQLite WAL lock recovery & closing, follower_graph wall-clock/checkpoints, AR copy guard, LLM deadline)
for _scan_dir_aa in ("app", "leadgen"):
    _dir_aa = root / _scan_dir_aa
    if not _dir_aa.is_dir():
        continue
    for _py_aa in sorted(_dir_aa.rglob("*.py")):
        _src_aa = _py_aa.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"^\s*with\s+sqlite3\.connect\(", _src_aa, flags=re.MULTILINE):
            errors.append(
                f"Gate AA violation in {_py_aa.relative_to(root)}: bare 'with sqlite3.connect(...)' leaks FDs; wrap in contextlib.closing(...)"
            )

db_file_aa = root / "app" / "db.py"
if db_file_aa.is_file():
    db_src_aa = db_file_aa.read_text(encoding="utf-8")
    if "class ThreadSafeCursor" in db_src_aa and (
        "_explicit_tx_depth" not in db_src_aa or "_is_sqlite_locked_error" not in db_src_aa
    ):
        errors.append("Gate AA violation in app/db.py: missing WAL SQLITE_BUSY_SNAPSHOT recovery guard in ThreadSafeCursor")

if repl_file_y.is_file():
    repl_src_aa = repl_file_y.read_text(encoding="utf-8")
    if "def _run_autonomous_replenish_locked(" in repl_src_aa:
        for req_repl_aa in ("--max-runtime-sec", "is_provider_paid_allowed", "check_copy_language"):
            if req_repl_aa not in repl_src_aa:
                errors.append(f"Gate AA violation in leadgen/vps_autonomous_replenish.py: missing {req_repl_aa}")

if qual_file_z.is_file():
    qual_src_aa = qual_file_z.read_text(encoding="utf-8")
    if "def call_llm_retry(" in qual_src_aa and "deadline_mono" not in qual_src_aa:
        errors.append("Gate AA violation in leadgen/tg_llm_qualify.py: call_llm_retry must enforce deadline_mono")

# Gate AA (Wave C Sacred Invariants):
# 1. Zero Paid Stars auto-spend ($0 Paid Stars policy)
# 2. deploy/systemd/crmtg-follower-graph.service (when present) obeys Gate E (HOME=/root + .venv/bin PATH)
# 3. app/whatsapp_gateway.py (when updated) has US +1 block + 463 guard + reply-ratio circuit breaker
# 4. app/main.py (when updated) has zero bare TelegramClient( without device fingerprint kwargs
for _scan_dir_wc in ("app", "leadgen"):
    _dir_wc = root / _scan_dir_wc
    if not _dir_wc.is_dir():
        continue
    for _py_wc in sorted(_dir_wc.rglob("*.py")):
        _src_wc = _py_wc.read_text(encoding="utf-8", errors="ignore")
        if re.search(r'["\']paid_stars_enabled["\']\s*:\s*True\b', _src_wc):
            errors.append(
                f"Gate AA (Wave C) violation in {_py_wc.relative_to(root)}: paid_stars_enabled must NEVER default to True ($0 Paid Stars policy)"
            )
        try:
            _tree_wc = ast.parse(_src_wc, filename=str(_py_wc))
        except SyntaxError:
            continue
        for _node_wc in ast.walk(_tree_wc):
            if isinstance(_node_wc, ast.Call):
                for _kw_wc in _node_wc.keywords:
                    if _kw_wc.arg in ("allow_paid_stars", "paid_stars_enabled", "pay_stars"):
                        _val_wc = _kw_wc.value
                        if isinstance(_val_wc, ast.Constant):
                            if _val_wc.value is True or (
                                isinstance(_val_wc.value, (int, float))
                                and not isinstance(_val_wc.value, bool)
                                and _val_wc.value > 0
                            ):
                                errors.append(
                                    f"Gate AA (Wave C) violation in {_py_wc.relative_to(root)}:{_node_wc.lineno}: "
                                    f"hardcoded positive {_kw_wc.arg}={_val_wc.value!r} violates $0 Paid Stars policy"
                                )
                        elif (
                            isinstance(_val_wc, ast.UnaryOp)
                            and isinstance(_val_wc.op, ast.UAdd)
                            and isinstance(_val_wc.operand, ast.Constant)
                            and isinstance(_val_wc.operand.value, (int, float))
                            and _val_wc.operand.value > 0
                        ):
                            errors.append(
                                f"Gate AA (Wave C) violation in {_py_wc.relative_to(root)}:{_node_wc.lineno}: "
                                f"hardcoded positive {_kw_wc.arg} violates $0 Paid Stars policy"
                            )

if ls_file_y.is_file():
    _ls_wc_src = ls_file_y.read_text(encoding="utf-8")
    if "DEFAULT_LEADGEN_CONFIG" in _ls_wc_src and "whales" in _ls_wc_src:
        if '"paid_stars_enabled": False' not in _ls_wc_src:
            errors.append(
                "Gate AA (Wave C) violation in app/leadgen_settings.py: whales.paid_stars_enabled must default to False"
            )

_tg_guards_wc = root / "app" / "tg_outreach_guards.py"
if _tg_guards_wc.is_file():
    _tg_guards_src = _tg_guards_wc.read_text(encoding="utf-8")
    if "def evaluate_contact_requirement(" not in _tg_guards_src:
        errors.append(
            "Gate AA (Wave C) violation in app/tg_outreach_guards.py: missing evaluate_contact_requirement ($0 Paid Stars guard)"
        )

_wa_gw_wc = root / "app" / "whatsapp_gateway.py"
if _wa_gw_wc.is_file():
    _wa_gw_src = _wa_gw_wc.read_text(encoding="utf-8")
    for _wa_req in (
        "is_us_cold_wa_blocked",
        "check_wa_reply_ratio_breaker",
        "WhatsAppProtocol463Error",
        "has_forbidden_step1_link",
        "whatsapp_number_cache",
    ):
        if _wa_req not in _wa_gw_src:
            errors.append(
                f"Gate AA (Wave C) violation in app/whatsapp_gateway.py: missing required anti-ban/cache token '{_wa_req}'"
            )

if main_py_file.is_file():
    _main_wc_src = main_py_file.read_text(encoding="utf-8")
    _main_wave_c_updated = any(
        tok in _main_wc_src
        for tok in (
            "/api/accounts/health-matrix",
            "/api/analytics/ab-rp100",
            "/ai-draft",
            "deterministic_device_profile",
        )
    )
    if _main_wave_c_updated:
        try:
            _main_wc_tree = ast.parse(_main_wc_src, filename=str(main_py_file))
        except SyntaxError:
            _main_wc_tree = None
        if _main_wc_tree is not None:
            for _node_m in ast.walk(_main_wc_tree):
                if not isinstance(_node_m, ast.Call):
                    continue
                _callee = _node_m.func
                _is_tgc = (
                    (isinstance(_callee, ast.Name) and _callee.id == "TelegramClient")
                    or (isinstance(_callee, ast.Attribute) and _callee.attr == "TelegramClient")
                )
                if not _is_tgc:
                    continue
                _kw_names = {kw.arg for kw in _node_m.keywords if kw.arg is not None}
                _has_star_kwargs = any(kw.arg is None for kw in _node_m.keywords)
                _has_fp = (
                    "device_model" in _kw_names
                    and ("system_version" in _kw_names or "app_version" in _kw_names)
                )
                if not _has_fp and not _has_star_kwargs:
                    errors.append(
                        f"Gate AA (Wave C) violation in app/main.py:{_node_m.lineno}: "
                        "bare TelegramClient(...) without device fingerprint kwargs"
                    )

# Gate AB: Maritime x-sidecar, No-Local-Headless-Playwright, Cold-Email-Off & +995 GE Geo Invariants
def _env_get_has_truthy_default_ab(tree: ast.AST, env_var: str) -> bool:
    for _nd in ast.walk(tree):
        if not isinstance(_nd, ast.Call):
            continue
        _fn_name = (
            _nd.func.id
            if isinstance(_nd.func, ast.Name)
            else (_nd.func.attr if isinstance(_nd.func, ast.Attribute) else "")
        )
        if _fn_name not in ("get", "getenv"):
            continue
        if not _nd.args or not isinstance(_nd.args[0], ast.Constant) or _nd.args[0].value != env_var:
            continue
        _def_node = (
            _nd.args[1]
            if len(_nd.args) >= 2
            else next((_kw.value for _kw in _nd.keywords if _kw.arg == "default"), None)
        )
        if isinstance(_def_node, ast.Constant):
            _dv = _def_node.value
            if _dv is True or (isinstance(_dv, (int, float)) and not isinstance(_dv, bool) and _dv != 0):
                return True
            if isinstance(_dv, str) and _dv.strip().lower() in ("1", "true", "yes", "on"):
                return True
    return False


def _if_test_gates_flag_ab(
    test_node: ast.AST,
    *,
    env_var: str | None = None,
    fn_name: str | None = None,
) -> bool:
    if isinstance(test_node, ast.UnaryOp) and isinstance(test_node.op, ast.Not):
        return False
    if isinstance(test_node, ast.BoolOp):
        if isinstance(test_node.op, ast.And):
            return any(
                _if_test_gates_flag_ab(_v, env_var=env_var, fn_name=fn_name)
                for _v in test_node.values
            )
        return False
    if isinstance(test_node, ast.Compare) and any(
        isinstance(_op, (ast.NotEq, ast.NotIn, ast.IsNot)) for _op in test_node.ops
    ):
        _neg_lits = {
            str(_c.value).strip().lower()
            for _comp in test_node.comparators
            for _c in ast.walk(_comp)
            if isinstance(_c, ast.Constant) and _c.value is not None
        }
        if _neg_lits & {"1", "true", "yes", "on"}:
            return False
    if env_var is not None:
        return any(
            isinstance(_c, ast.Constant) and _c.value == env_var for _c in ast.walk(test_node)
        )
    if fn_name is not None:
        return any(
            isinstance(_c, ast.Call)
            and (
                (isinstance(_c.func, ast.Name) and _c.func.id == fn_name)
                or (isinstance(_c.func, ast.Attribute) and _c.func.attr == fn_name)
            )
            for _c in ast.walk(test_node)
        )
    return False


def _find_unguarded_nodes_ab(
    node: ast.AST,
    *,
    is_target_fn,
    gate_predicate,
    gated: bool = False,
) -> list[int]:
    bad_lines: list[int] = []
    if is_target_fn(node):
        if not gated:
            bad_lines.append(int(getattr(node, "lineno", 0)))
        return bad_lines
    if isinstance(node, ast.If):
        bad_lines.extend(
            _find_unguarded_nodes_ab(
                node.test, is_target_fn=is_target_fn, gate_predicate=gate_predicate, gated=gated
            )
        )
        body_gated = gated or gate_predicate(node.test)
        for _stmt in node.body:
            bad_lines.extend(
                _find_unguarded_nodes_ab(
                    _stmt, is_target_fn=is_target_fn, gate_predicate=gate_predicate, gated=body_gated
                )
            )
        for _stmt in node.orelse:
            bad_lines.extend(
                _find_unguarded_nodes_ab(
                    _stmt, is_target_fn=is_target_fn, gate_predicate=gate_predicate, gated=gated
                )
            )
        return bad_lines
    for _child in ast.iter_child_nodes(node):
        bad_lines.extend(
            _find_unguarded_nodes_ab(
                _child, is_target_fn=is_target_fn, gate_predicate=gate_predicate, gated=gated
            )
        )
    return bad_lines


_outreach_file_ab = root / "app" / "outreach.py"
if _outreach_file_ab.is_file():
    _outreach_src_ab = _outreach_file_ab.read_text(encoding="utf-8")
    _outreach_has_warmbly_scope_ab = any(
        _tok in _outreach_src_ab.lower()
        for _tok in (
            "warmbly",
            "_enqueue_paid_stars_multichannel_fallback",
            "is_cold_email_enabled",
            "def run_campaign_batch(",
        )
    )
    if _outreach_has_warmbly_scope_ab:
        try:
            _outreach_tree_ab = ast.parse(_outreach_src_ab, filename=str(_outreach_file_ab))
        except SyntaxError:
            _outreach_tree_ab = None
        if _outreach_tree_ab is not None:
            _cold_fn_ab = next(
                (
                    _n
                    for _n in _outreach_tree_ab.body
                    if isinstance(_n, ast.FunctionDef) and _n.name == "is_cold_email_enabled"
                ),
                None,
            )
            if _cold_fn_ab is None:
                errors.append(
                    "Gate AB violation in app/outreach.py: missing is_cold_email_enabled() guard for CRMTG_COLD_EMAIL_ENABLED"
                )
            else:
                _cold_lits_ab = {
                    _n.value
                    for _n in ast.walk(_cold_fn_ab)
                    if isinstance(_n, ast.Constant) and isinstance(_n.value, str)
                }
                _cold_returns_true_ab = any(
                    isinstance(_n, ast.Return)
                    and isinstance(_n.value, ast.Constant)
                    and _n.value.value is True
                    for _n in ast.walk(_cold_fn_ab)
                )
                if (
                    "CRMTG_COLD_EMAIL_ENABLED" not in _cold_lits_ab
                    or _cold_returns_true_ab
                    or _env_get_has_truthy_default_ab(_cold_fn_ab, "CRMTG_COLD_EMAIL_ENABLED")
                ):
                    errors.append(
                        "Gate AB violation in app/outreach.py: is_cold_email_enabled() must gate behind CRMTG_COLD_EMAIL_ENABLED with default False"
                    )
            _unguarded_warmbly_ab = _find_unguarded_nodes_ab(
                _outreach_tree_ab,
                is_target_fn=lambda _n: (
                    (
                        isinstance(_n, ast.Call)
                        and (
                            (isinstance(_n.func, ast.Name) and _n.func.id == "enqueue_leads_to_warmbly")
                            or (isinstance(_n.func, ast.Attribute) and _n.func.attr == "enqueue_leads_to_warmbly")
                        )
                    )
                    or (
                        isinstance(_n, ast.Name)
                        and _n.id == "enqueue_leads_to_warmbly"
                        and isinstance(_n.ctx, ast.Load)
                    )
                    or (
                        isinstance(_n, ast.ImportFrom)
                        and _n.module == "app.warmbly_bridge"
                        and any(_a.name == "enqueue_leads_to_warmbly" for _a in _n.names)
                    )
                ),
                gate_predicate=lambda _t: _if_test_gates_flag_ab(_t, fn_name="is_cold_email_enabled"),
            )
            if _unguarded_warmbly_ab:
                errors.append(
                    f"Gate AB violation in app/outreach.py: unguarded Warmbly enqueue at lines {_unguarded_warmbly_ab} (must be gated by is_cold_email_enabled())"
                )

_tg_guards_ab = root / "app" / "tg_outreach_guards.py"
if _tg_guards_ab.is_file():
    _tg_guards_src_ab = _tg_guards_ab.read_text(encoding="utf-8")
    try:
        _tg_guards_tree_ab = ast.parse(_tg_guards_src_ab, filename=str(_tg_guards_ab))
    except SyntaxError:
        _tg_guards_tree_ab = None
    if _tg_guards_tree_ab is not None:
        _sim_geo_val_ab = None
        for _stmt_ab in _tg_guards_tree_ab.body:
            _val_node_ab = None
            if (
                isinstance(_stmt_ab, ast.Assign)
                and any(isinstance(_t, ast.Name) and _t.id == "_SIM_GEO_PREFIXES" for _t in _stmt_ab.targets)
            ):
                _val_node_ab = _stmt_ab.value
            elif (
                isinstance(_stmt_ab, ast.AnnAssign)
                and isinstance(_stmt_ab.target, ast.Name)
                and _stmt_ab.target.id == "_SIM_GEO_PREFIXES"
                and _stmt_ab.value is not None
            ):
                _val_node_ab = _stmt_ab.value
            if _val_node_ab is not None:
                try:
                    _sim_geo_val_ab = ast.literal_eval(_val_node_ab)
                except Exception:
                    _sim_geo_val_ab = None
                break
        _ge_mapped_ok_ab = False
        if isinstance(_sim_geo_val_ab, (tuple, list)):
            _geo_pairs_ab = [
                (str(_item[0]), str(_item[1]))
                for _item in _sim_geo_val_ab
                if isinstance(_item, (tuple, list)) and len(_item) == 2
            ]
            _first_995_ab = next((_b for _p, _b in _geo_pairs_ab if "995".startswith(_p)), None)
            _ge_mapped_ok_ab = ("995", "GE") in _geo_pairs_ab and _first_995_ab == "GE"
        if not _ge_mapped_ok_ab:
            errors.append(
                'Gate AB violation in app/tg_outreach_guards.py: _SIM_GEO_PREFIXES must map ("995", "GE") without prefix shadowing'
            )

_req_file_ac = root / "requirements.txt"
if _req_file_ac.is_file():
    _req_lines_ac = [
        _ln.strip().lower()
        for _ln in _req_file_ac.read_text(encoding="utf-8").splitlines()
        if _ln.strip() and not _ln.strip().startswith("#")
    ]
    for _pkg_ac in ("cryptg", "python-multipart"):
        if not any(_ln.startswith(_pkg_ac) for _ln in _req_lines_ac):
            errors.append(
                f"Gate AC violation in requirements.txt: missing required media package '{_pkg_ac}'"
            )

_tg_gw_file_ac = root / "app" / "telegram_gateway.py"
if _tg_gw_file_ac.is_file():
    _tg_gw_src_ac = _tg_gw_file_ac.read_text(encoding="utf-8")
    if "def _media_upload_timeout_for(" not in _tg_gw_src_ac:
        errors.append(
            "Gate AC violation in app/telegram_gateway.py: missing _media_upload_timeout_for scaling helper"
        )
    try:
        _tg_gw_tree_ac = ast.parse(_tg_gw_src_ac, filename=str(_tg_gw_file_ac))
    except SyntaxError:
        _tg_gw_tree_ac = None
    if _tg_gw_tree_ac is not None:
        _tg_cls_ac = next(
            (
                _n
                for _n in _tg_gw_tree_ac.body
                if isinstance(_n, ast.ClassDef) and _n.name == "TelethonGateway"
            ),
            None,
        )
        _send_media_fn_ac = (
            next(
                (
                    _m
                    for _m in _tg_cls_ac.body
                    if isinstance(_m, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and _m.name == "send_media_message"
                ),
                None,
            )
            if _tg_cls_ac is not None
            else None
        )
        if _send_media_fn_ac is None:
            errors.append("Gate AC violation in app/telegram_gateway.py: missing TelethonGateway.send_media_message")
        else:
            _uses_rpc_timeout_ac = any(
                isinstance(_sub, ast.Attribute)
                and isinstance(_sub.value, ast.Name)
                and _sub.value.id == "self"
                and _sub.attr == "_rpc_timeout"
                for _sub in ast.walk(_send_media_fn_ac)
            )
            if _uses_rpc_timeout_ac:
                errors.append(
                    "Gate AC violation in app/telegram_gateway.py: send_media_message must NOT use self._rpc_timeout (use _media_upload_timeout_for)"
                )

_v3_copy_file_ac = root / "leadgen" / "softugc_v3_copy.py"
if _v3_copy_file_ac.is_file():
    _v3_copy_src_ac = _v3_copy_file_ac.read_text(encoding="utf-8")
    if "def has_v3_legacy_or_tag_violation(" not in _v3_copy_src_ac:
        errors.append(
            "Gate AC violation in leadgen/softugc_v3_copy.py: missing has_v3_legacy_or_tag_violation"
        )
    if "Посмотрели {brand} (" in _v3_copy_src_ac or "looked at {brand} (" in _v3_copy_src_ac:
        errors.append(
            "Gate AC violation in leadgen/softugc_v3_copy.py: parenthetical bio template 'Посмотрели {brand} (' / 'looked at {brand} (' is forbidden"
        )
    if "_STEP1_PARENTHETICAL_BIO_RE" not in _v3_copy_src_ac:
        errors.append(
            "Gate AC violation in leadgen/softugc_v3_copy.py: missing _STEP1_PARENTHETICAL_BIO_RE guard"
        )
for _v3_guard_rel in ("app/mcp_server.py", "app/outreach.py"):
    _v3_guard_path = root / _v3_guard_rel
    if _v3_guard_path.is_file() and "has_v3_legacy_or_tag_violation(" not in _v3_guard_path.read_text(encoding="utf-8"):
        errors.append(
            f"Gate AC violation in {_v3_guard_rel}: must call has_v3_legacy_or_tag_violation()"
        )
_mcp_path_ac = root / "app" / "mcp_server.py"
if _mcp_path_ac.is_file():
    _mcp_src_ac = _mcp_path_ac.read_text(encoding="utf-8")
    _skip_idx_ac = _mcp_src_ac.find("skip_v2_revshare = bool(")
    if _skip_idx_ac == -1 or '"softugc_v3"' not in _mcp_src_ac[_skip_idx_ac : _skip_idx_ac + 1000]:
        errors.append(
            "Gate AC violation in app/mcp_server.py: skip_v2_revshare must include softugc_v3/softugc_v3_ru"
        )
_outreach_path_ac = root / "app" / "outreach.py"
if _outreach_path_ac.is_file():
    _outreach_src_ac = _outreach_path_ac.read_text(encoding="utf-8")
    if "Заблокировано v3-гейтом:" not in _outreach_src_ac:
        errors.append(
            "Gate AC violation in app/outreach.py: run_campaign_batch missing last-mile v3 send blocker"
        )

# Gate AD: Cross-channel stop_outreach_on_reply wiring + SoftUGC Q&A dataset SSOT compliance
_inbox_path_ad = root / "app" / "inbox.py"
if _inbox_path_ad.is_file():
    _inbox_src_ad = _inbox_path_ad.read_text(encoding="utf-8")
    try:
        _inbox_tree_ad = ast.parse(_inbox_src_ad, filename=str(_inbox_path_ad))
    except SyntaxError:
        _inbox_tree_ad = None
    _stop_fn_ad = (
        next(
            (
                _n
                for _n in _inbox_tree_ad.body
                if isinstance(_n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _n.name == "stop_outreach_on_reply"
            ),
            None,
        )
        if _inbox_tree_ad is not None
        else None
    )
    _calls_global_stop_ad = bool(
        _stop_fn_ad is not None
        and any(
            isinstance(_sub, ast.Call)
            and (
                (isinstance(_sub.func, ast.Name) and _sub.func.id == "global_stop_all_channels_for_lead")
                or (isinstance(_sub.func, ast.Attribute) and _sub.func.attr == "global_stop_all_channels_for_lead")
            )
            for _sub in ast.walk(_stop_fn_ad)
        )
    )
    if not _calls_global_stop_ad:
        errors.append(
            "Gate AD violation in app/inbox.py: stop_outreach_on_reply must call global_stop_all_channels_for_lead()"
        )

_qa_json_ad = root / "app" / "softugc_qa_dataset.json"
if _qa_json_ad.is_file():
    _qa_raw_ad = _qa_json_ad.read_text(encoding="utf-8")
    _qa_low_ad = _qa_raw_ad.lower()
    for _banned_ad in ("creatoros", "revshare", "rev-share", "50%+ us", "3 free", "—", "--"):
        if _banned_ad in _qa_low_ad:
            errors.append(
                f"Gate AD violation in app/softugc_qa_dataset.json: forbidden token '{_banned_ad}'"
            )
    try:
        _qa_items_ad = json.loads(_qa_raw_ad)
    except Exception as _qa_exc:
        _qa_items_ad = None
        errors.append(f"Gate AD violation in app/softugc_qa_dataset.json: invalid JSON ({_qa_exc})")
    if isinstance(_qa_items_ad, list):
        if len(_qa_items_ad) < 10:
            errors.append(f"Gate AD violation in app/softugc_qa_dataset.json: expected >= 10 entries, got {len(_qa_items_ad)}")
        for _entry_ad in _qa_items_ad:
            if not isinstance(_entry_ad, dict) or not _entry_ad.get("id"):
                errors.append("Gate AD violation in app/softugc_qa_dataset.json: entry missing 'id'")
                break
            for _lg_ad in ("ru", "en"):
                _blk_ad = _entry_ad.get(_lg_ad)
                if not isinstance(_blk_ad, dict) or not all(
                    str(_blk_ad.get(_k_ad) or "").strip()
                    for _k_ad in ("real_client_question", "winning_reply", "why_logic")
                ):
                    errors.append(
                        f"Gate AD violation in app/softugc_qa_dataset.json: entry '{_entry_ad.get('id')}' incomplete '{_lg_ad}' block"
                    )
                    break
    elif _qa_items_ad is not None:
        errors.append("Gate AD violation in app/softugc_qa_dataset.json: root must be a JSON array")

# Gate AE: SoftUGC v3 person-name-in-brand-slot guard (anti-regression for "для Дмитрий Мирошников")
_v3_copy_ae = root / "leadgen" / "softugc_v3_copy.py"
if _v3_copy_ae.is_file():
    _v3_src_ae = _v3_copy_ae.read_text(encoding="utf-8")
    try:
        _v3_tree_ae = ast.parse(_v3_src_ae, filename=str(_v3_copy_ae))
    except SyntaxError:
        _v3_tree_ae = None
    _v3_fns_ae = {
        _n.name: _n
        for _n in (_v3_tree_ae.body if _v3_tree_ae is not None else [])
        if isinstance(_n, ast.FunctionDef)
    }
    for _fn_req_ae, _callee_req_ae in (
        ("is_person_name_not_brand", None),
        ("has_v3_person_name_in_brand_slot", "is_person_name_not_brand"),
        ("_sanitize_v3_brand", "is_person_name_not_brand"),
        ("has_v3_legacy_or_tag_violation", "has_v3_person_name_in_brand_slot"),
    ):
        _fnode_ae = _v3_fns_ae.get(_fn_req_ae)
        if _fnode_ae is None:
            errors.append(f"Gate AE violation in leadgen/softugc_v3_copy.py: missing function '{_fn_req_ae}'")
        elif _callee_req_ae is not None:
            _called_ae = any(
                isinstance(_sub, ast.Call)
                and isinstance(_sub.func, ast.Name)
                and _sub.func.id == _callee_req_ae
                for _sub in ast.walk(_fnode_ae)
            )
            if not _called_ae:
                errors.append(
                    f"Gate AE violation in leadgen/softugc_v3_copy.py: {_fn_req_ae}() must call {_callee_req_ae}()"
                )
    try:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from leadgen.softugc_v3_copy import (
            _brand_from_host as _bh_ae,
            build_v3_step2 as _b2_ae,
            build_v3_step3 as _b3_ae,
            has_v3_legacy_or_tag_violation as _chk_ae,
            is_person_name_not_brand as _ip_ae,
        )
        for _st_ae, _fn_ae in ((2, _b2_ae), (3, _b3_ae)):
            _out_ru_ae = _fn_ae("ru", brand="Дмитрий Мирошников", lead_name="Дмитрий (Дмитрий Мирошников)")
            if "Дмитрий" in _out_ru_ae or "Мирошников" in _out_ru_ae or "для вашего проекта" not in _out_ru_ae:
                errors.append(
                    f"Gate AE runtime violation: build_v3_step{_st_ae}('ru') leaked person name or missed fallback: {_out_ru_ae[:120]!r}"
                )
            _out_en_ae = _fn_ae("en", brand="John Smith", lead_name="John Smith")
            if "John Smith" in _out_en_ae:
                errors.append(
                    f"Gate AE runtime violation: build_v3_step{_st_ae}('en') leaked person name: {_out_en_ae[:120]!r}"
                )
        for _bad_name_ae in (
            "Дмитрий",
            "Sergey",
            "Дмитрий Мирошников",
            "Дмитрий (Founder)",
            "Ivan Петров",
            "Сидоров А.В.",
            "Дмитрий, CEO",
        ):
            if not _ip_ae(_bad_name_ae):
                errors.append(f"Gate AE runtime violation: is_person_name_not_brand missed {_bad_name_ae!r}")
        for _ok_brand_ae in ("Золотое Яблоко", "ИП Мирошников", "ООО Иванов", "Svetik App", "Junheeth"):
            if _ip_ae(_ok_brand_ae, lead_name=_ok_brand_ae):
                errors.append(f"Gate AE runtime violation: is_person_name_not_brand false-positived {_ok_brand_ae!r}")
        if _bh_ae("app.foo.co.uk") != "Foo" or _bh_ae("blog.svetik-app.ru") != "Svetik App" or _bh_ae("v2.0.ru") != "":
            errors.append("Gate AE runtime violation: _brand_from_host failed multi-level TLD / subdomain / version guard")
        if not _chk_ae("Поднимаю сообщение по органике для Дмитрий Мирошников. Тест.", step_order=2, lead_name="Дмитрий Мирошников")[0]:
            errors.append("Gate AE runtime violation: has_v3_legacy_or_tag_violation failed to catch RU person name in Step 2")
        if not _chk_ae("Последний короткий фоллоуап для Дмитрий Мирошников. Тест.", step_order=3, lead_name="Дмитрий Мирошников")[0]:
            errors.append("Gate AE runtime violation: has_v3_legacy_or_tag_violation failed to catch RU person name in Step 3")
        if not _chk_ae("Bumping this with quick proof for Ivan Петров. Test.", step_order=2, lead_name="Ivan Petrov")[0]:
            errors.append("Gate AE runtime violation: has_v3_legacy_or_tag_violation failed to catch mixed-script person name in Step 2")
    except Exception as _ae_exc:
        errors.append(f"Gate AE runtime check failed: {_ae_exc}")

# Gate AF: @SpamBot anti-loop ratchet (AST-verified constants, no automated sends from frozen accounts, persistent backoff)
if (root / "app" / "outreach.py").is_file():
    _outreach_src_af = (root / "app" / "outreach.py").read_text(encoding="utf-8")
    _outreach_tree_af = ast.parse(_outreach_src_af)
    _consts_af = {}
    for _node_af in _outreach_tree_af.body:
        if isinstance(_node_af, ast.Assign) and len(_node_af.targets) == 1 and isinstance(_node_af.targets[0], ast.Name):
            if isinstance(_node_af.value, ast.Constant) and isinstance(_node_af.value.value, (int, float)):
                _consts_af[_node_af.targets[0].id] = float(_node_af.value.value)
        elif isinstance(_node_af, ast.AnnAssign) and isinstance(_node_af.target, ast.Name):
            if isinstance(_node_af.value, ast.Constant) and isinstance(_node_af.value.value, (int, float)):
                _consts_af[_node_af.target.id] = float(_node_af.value.value)
    for _cname_af, _cmin_af in (
        ("_SPAMBOT_PROBE_COOLDOWN_SEC", 900.0),
        ("_SPAMBOT_EXPIRED_RETRY_SEC", 900.0),
        ("_SPAMBOT_UNKNOWN_COOLDOWN_SEC", 1800.0),
        ("_SPAMBOT_WARM_RECHECK_SEC", 21600.0),
    ):
        if _consts_af.get(_cname_af, 0.0) < _cmin_af:
            errors.append(
                f"Gate AF violation in app/outreach.py: {_cname_af} must be >= {_cmin_af}"
            )
    _run_batch_fn_af = next(
        (n for n in _outreach_tree_af.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_campaign_batch"),
        None,
    )
    if _run_batch_fn_af is None:
        errors.append("Gate AF violation in app/outreach.py: run_campaign_batch not found")
    else:
        for _sub_af in ast.walk(_run_batch_fn_af):
            if isinstance(_sub_af, ast.Call) and isinstance(_sub_af.func, ast.Name):
                if _sub_af.func.id in ("_reserve_account_send_slot", "is_account_eligible_for_outreach"):
                    for _kw_af in _sub_af.keywords:
                        if _kw_af.arg == "allow_spambot_warm" and _sub_af.func.id == "_reserve_account_send_slot":
                            if not (isinstance(_kw_af.value, ast.Constant) and _kw_af.value.value is False):
                                errors.append(
                                    "Gate AF violation in app/outreach.py: _reserve_account_send_slot must pass allow_spambot_warm=False"
                                )
        _rb_src_af = ast.get_source_segment(_outreach_src_af, _run_batch_fn_af) or ""
        if "acc_cd_until is not None and not is_spambot_warm_only" in _rb_src_af:
            errors.append(
                "Gate AF violation in app/outreach.py: frozen @SpamBot accounts must stay disabled during automated outreach"
            )
        if "not st.get(\"spambot_warm_only\")" not in _rb_src_af:
            errors.append(
                "Gate AF violation in app/outreach.py: run_campaign_batch must filter out spambot_warm_only for all steps"
            )
        for _req_af in ("_should_probe_frozen_spambot", "set_spambot_last_probe_ts", "set_spambot_probe_backoff_until"):
            if _req_af not in _outreach_src_af:
                errors.append(f"Gate AF violation in app/outreach.py: missing {_req_af}")
    if (root / "app" / "accounts.py").is_file():
        _acc_src_af = (root / "app" / "accounts.py").read_text(encoding="utf-8")
        if "clear_spambot_last_probe_ts" in _acc_src_af:
            errors.append(
                "Gate AF violation in app/accounts.py: probe_account must not unconditionally clear_spambot_last_probe_ts"
            )
        if "_apply_frozen_spambot_probe_outcome" not in _acc_src_af:
            errors.append(
                "Gate AF violation in app/accounts.py: probe_account must use _apply_frozen_spambot_probe_outcome"
            )

# Gate AG: SSOT invariant — 'unqualified' ('Неквал') across closed sets, authz & aliases
_db_ag = root / "app" / "db.py"
if _db_ag.is_file():
    _db_tree_ag = ast.parse(_db_ag.read_text(encoding="utf-8"), filename=str(_db_ag))
    _unq_aliases_ag = set()
    for _n_ag in _db_tree_ag.body:
        if isinstance(_n_ag, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "UNQUALIFIED_STATUS_ALIASES" for t in _n_ag.targets
        ):
            _unq_aliases_ag = {
                c.value for c in ast.walk(_n_ag.value)
                if isinstance(c, ast.Constant) and isinstance(c.value, str)
            }
            break
    for _req_alias_ag in (
        "unqualified",
        "disqualified",
        "неквал",
        "неквалифицирован",
        "неквалифицированный",
        "нецелевой",
        "not qualified",
        "not_qualified",
        "dq",
        "junk",
        "spam",
    ):
        if _req_alias_ag not in _unq_aliases_ag:
            errors.append(
                f"Gate AG violation in app/db.py: UNQUALIFIED_STATUS_ALIASES missing {_req_alias_ag!r}"
            )

for _rel_ag, _sym_ag in (
    ("app/digest.py", "CLOSED_LEAD_STATUSES"),
    ("app/digest.py", "CLOSED_AIRTABLE_STATUSES"),
    ("app/db.py", "CLOSED_WAITING_STATUSES"),
    ("app/ai_inbox.py", "GHOSTING_EXCLUDED_STAGES"),
):
    _f_ag = root / _rel_ag
    if not _f_ag.is_file():
        continue
    _src_ag = _f_ag.read_text(encoding="utf-8")
    _tree_ag = ast.parse(_src_ag, filename=str(_f_ag))
    _found_ag = False
    _has_unq_ag = False
    for _n_ag in _tree_ag.body:
        _tgt_ag = None
        if isinstance(_n_ag, ast.Assign):
            _tgt_ag = next((t.id for t in _n_ag.targets if isinstance(t, ast.Name) and t.id == _sym_ag), None)
        elif isinstance(_n_ag, ast.AnnAssign) and isinstance(_n_ag.target, ast.Name) and _n_ag.target.id == _sym_ag:
            _tgt_ag = _n_ag.target.id
        if _tgt_ag == _sym_ag:
            _found_ag = True
            _lits_ag = {
                c.value for c in ast.walk(_n_ag.value)
                if isinstance(c, ast.Constant) and isinstance(c.value, str)
            } if _n_ag.value is not None else set()
            _names_ag = {
                c.id for c in ast.walk(_n_ag.value)
                if isinstance(c, ast.Name)
            } if _n_ag.value is not None else set()
            _has_unq_ag = ("unqualified" in _lits_ag) or ("UNQUALIFIED_STATUS_ALIASES" in _names_ag)
            break
    if not _found_ag or not _has_unq_ag:
        errors.append(
            f"Gate AG violation in {_rel_ag}: {_sym_ag} must include 'unqualified' or UNQUALIFIED_STATUS_ALIASES"
        )

_dig_ag = root / "app" / "digest.py"
if _dig_ag.is_file():
    _dig_src_ag = _dig_ag.read_text(encoding="utf-8")
    _dig_tree_ag = ast.parse(_dig_src_ag, filename=str(_dig_ag))
    _cb_fn_ag = next(
        (n for n in _dig_tree_ag.body if isinstance(n, ast.FunctionDef) and n.name == "apply_digest_callback"),
        None,
    )
    if _cb_fn_ag is None:
        errors.append("Gate AG violation in app/digest.py: apply_digest_callback missing")
    else:
        _cb_names_ag = {n.id for n in ast.walk(_cb_fn_ag) if isinstance(n, ast.Name)}
        _cb_strs_ag = {
            n.value for n in ast.walk(_cb_fn_ag)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        _cb_kws_ag = {kw.arg for n in ast.walk(_cb_fn_ag) if isinstance(n, ast.Call) for kw in n.keywords}
        _cb_args_ag = {a.arg for a in (_cb_fn_ag.args.args + _cb_fn_ag.args.kwonlyargs)}
        if "require_chat_auth" not in _cb_args_ag or "unauthorized_chat" not in _cb_strs_ag:
            errors.append(
                "Gate AG violation in app/digest.py: apply_digest_callback must enforce require_chat_auth and return 'unauthorized_chat'"
            )
        if "won_only" not in _cb_kws_ag or "unqualified_skipped_won" not in _cb_strs_ag:
            errors.append(
                "Gate AG violation in app/digest.py: apply_digest_callback must protect won leads (won_only=True, 'unqualified_skipped_won')"
            )

_main_ag = root / "app" / "main.py"
if _main_ag.is_file():
    _main_src_ag = _main_ag.read_text(encoding="utf-8")
    if "apply_digest_callback" in _main_src_ag and "require_chat_auth=True" not in _main_src_ag:
        errors.append(
            "Gate AG violation in app/main.py: webhook must call apply_digest_callback with require_chat_auth=True"
        )

_fa_ag = root / "app" / "funnel_analytics.py"
if _fa_ag.is_file():
    _fa_src_ag = _fa_ag.read_text(encoding="utf-8")
    if _fa_src_ag.count("lead_airtable_status") < 5:
        errors.append(
            "Gate AG violation in app/funnel_analytics.py: must select and check lead_airtable_status in all funnel/AB/RP100 paths"
        )

_fmt_ts_ag = root / "frontend" / "src" / "utils" / "format.ts"
if _fmt_ts_ag.is_file():
    _fmt_src_ag = _fmt_ts_ag.read_text(encoding="utf-8")
    _m_ag = re.search(r"export const CLOSED_DEAL_STATUSES\s*=\s*new Set\(\[(.*?)\]\)", _fmt_src_ag, re.DOTALL)
    if (
        not _m_ag
        or '"unqualified"' not in _m_ag.group(1)
        or '"disqualified"' not in _m_ag.group(1)
        or '"неквал"' not in _m_ag.group(1)
    ):
        errors.append(
            "Gate AG violation in frontend/src/utils/format.ts: CLOSED_DEAL_STATUSES must include \"unqualified\", \"disqualified\", \"неквал\""
        )

# Gate AH: Period-Only Outreach Report ('1d'/'7d') & Unanswered-by-Account Gate
_ana_path_ah = root / "app" / "analytics.py"
_dig_path_ah = root / "app" / "digest.py"
_main_path_ah = root / "app" / "main.py"
_mcp_path_ah = root / "app" / "mcp_server.py"
if _ana_path_ah.is_file():
    _ana_src_ah = _ana_path_ah.read_text(encoding="utf-8")
    if "def get_analytics_summary(" in _ana_src_ah:
        for _tok_ah in (
            'OUTREACH_REPORT_PERIODS = ("1d", "7d")',
            "def normalize_outreach_report_period(",
            "def compute_outreach_period_report(",
            "waiting_on_frozen_accounts",
            "unanswered_by_account",
        ):
            if _tok_ah not in _ana_src_ah:
                errors.append(f"Gate AH violation in app/analytics.py: missing '{_tok_ah}'")
if _dig_path_ah.is_file():
    _dig_src_ah = _dig_path_ah.read_text(encoding="utf-8")
    if "def send_morning_digest(" in _dig_src_ah:
        for _tok_ah in (
            "def format_outreach_period_report(",
            "def build_outreach_period_report(",
            "def send_outreach_period_report(",
        ):
            if _tok_ah not in _dig_src_ah:
                errors.append(f"Gate AH violation in app/digest.py: missing '{_tok_ah}'")
if _main_path_ah.is_file():
    _main_src_ah = _main_path_ah.read_text(encoding="utf-8")
    if "def create_app(" in _main_src_ah:
        for _tok_ah in (
            '@app.get("/api/analytics/outreach-report")',
            '@app.post("/api/digest/outreach-report")',
        ):
            if _tok_ah not in _main_src_ah:
                errors.append(f"Gate AH violation in app/main.py: missing route '{_tok_ah}'")
if _mcp_path_ah.is_file():
    _mcp_src_ah = _mcp_path_ah.read_text(encoding="utf-8")
    if "TOOLS_SCHEMA" in _mcp_src_ah and '"name": "get_outreach_period_report"' not in _mcp_src_ah:
        errors.append("Gate AH violation in app/mcp_server.py: missing MCP tool 'get_outreach_period_report'")

if errors:
    for err in errors:
        print("FAIL:", err, file=sys.stderr)
    sys.exit(1)
print("Static AST & Sacred Rules invariants OK.")
PY

echo "== [2/4] Frontend JS syntax & TypeScript check =="
if command -v node >/dev/null 2>&1; then
  node --check app/static/app.js
  if [ -f "app/static/sw-inbox.js" ]; then
    node --check app/static/sw-inbox.js
  fi
  if [ -f "app/static/inbox-v2/inbox-v2.js" ]; then
    node --check app/static/inbox-v2/inbox-v2.js
  fi
  echo "Frontend JS syntax OK."
  if [ -d "$ROOT_DIR/frontend/node_modules" ] && command -v npx >/dev/null 2>&1; then
    npx --prefix "$ROOT_DIR/frontend" tsc -p "$ROOT_DIR/frontend/tsconfig.json" --noEmit
    echo "frontend TypeScript check OK."
  fi
fi

echo "== [3/4] Design, launch & CLI smoke gates =="
"$PYTHON_BIN" .claude/skills/replica-design/contrast.py replica/design/tokens.json
"$PYTHON_BIN" .claude/skills/replica-launch/listing.py replica/launch/listing.json
PYTHONPATH="$ROOT_DIR" "$PYTHON_BIN" -m leadgen.vps_autonomous_replenish --help >/dev/null
if [ -f "$ROOT_DIR/scripts/proactive_audit.py" ]; then
  PYTHONPATH="$ROOT_DIR" "$PYTHON_BIN" scripts/proactive_audit.py --help >/dev/null
fi
echo "leadgen.vps_autonomous_replenish & proactive_audit --help smoke checks OK."

if [ "${1:-}" = "--fast-checks-only" ]; then
  echo "== Fast static checks passed =="
  exit 0
fi

echo "== [4/4] Proactive audit self-test & full pytest harness (zero ignored suites) =="
PYTHONPATH="$ROOT_DIR" "$PYTHON_BIN" scripts/proactive_audit.py --self-test
PYTHONPATH=. "$PYTHON_BIN" -m pytest -q
