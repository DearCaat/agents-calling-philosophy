#!/usr/bin/env python3
"""Mechanical drift checker for local/targets.json, api-routes.tsv, and local/*.md.

Usage:
  check-drift.py [--local-dir PATH] [--live] [--json] [--timeout S]

Exit codes:
  0  no error-severity issues found (warnings may still be reported)
  1  one or more error-severity issues found
  2  fatal CLI, file-access, or JSON/TSV parse error
"""
import argparse
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys

VALID_KINDS = ("cpa-tool", "cpa-v1", "harness")
VALID_STATES = ("available", "restricted", "unverified", "unavailable")
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\n]+)\)")
DEFAULT_TIMEOUT = 5.0


def _load_sibling(module_name, filename):
    path = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _issue(check, severity, location, detail):
    return {
        "check": check,
        "severity": severity,
        "location": location,
        "detail": detail,
    }


def _read_text(path, label):
    try:
        return Path(path).read_bytes().decode("utf-8")
    except FileNotFoundError:
        if os.path.lexists(path):
            raise RuntimeError(f"{label} is not readable: {path} (link target missing)") from None
        raise RuntimeError(f"{label} is missing: {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"{label} is not readable: {path} ({type(exc).__name__})") from None


def _routes_index(route_rows):
    index = {}
    for row in route_rows:
        if not row or row[0] == "api_id":
            continue
        index.setdefault(row[0], row)
    return index


def check_targets_schema(targets_data, route_rows, agents_query):
    """Mechanically validate targets.json structure and cross-references to api-routes.tsv."""
    issues = []
    routes_by_id = _routes_index(route_rows)

    schema_ver = targets_data.get("schema_version")
    if isinstance(schema_ver, bool) or schema_ver != 1:
        issues.append(_issue(
            "targets_schema",
            "error",
            "targets.json:schema_version",
            f"expected schema_version == 1, got {schema_ver!r}",
        ))

    targets = targets_data.get("targets")
    if not isinstance(targets, list) or not targets:
        issues.append(_issue(
            "targets_schema",
            "error",
            "targets.json:targets",
            "targets must be a non-empty list",
        ))
        return issues

    seen_ids = set()
    alias_owners = {}
    for idx, target in enumerate(targets):
        loc = f"targets[{idx}]"
        if not isinstance(target, dict):
            issues.append(_issue("targets_schema", "error", loc, "target entry must be a JSON object"))
            continue

        tid = target.get("id")
        if not isinstance(tid, str) or not tid.strip():
            issues.append(_issue("targets_schema", "error", loc, "target missing non-empty string id"))
            tid_label = loc
        else:
            tid_label = tid
            if tid in seen_ids:
                issues.append(_issue("targets_schema", "error", tid_label, f"duplicate target id: {tid}"))
            seen_ids.add(tid)

        aliases = target.get("aliases")
        if not isinstance(aliases, list) or not aliases or not all(isinstance(a, str) and a.strip() for a in aliases):
            issues.append(_issue(
                "targets_schema",
                "error",
                tid_label,
                "aliases must be a non-empty list of non-empty strings",
            ))
        else:
            seen_for_target = set()
            keys_to_register = list(aliases)
            if isinstance(tid, str) and tid.strip():
                keys_to_register.insert(0, tid)
            for alias in keys_to_register:
                norm = agents_query.normalize(alias)
                if norm in seen_for_target:
                    continue
                seen_for_target.add(norm)
                prev_owner = alias_owners.get(norm)
                if prev_owner is not None and prev_owner != tid_label:
                    issues.append(_issue(
                        "targets_schema",
                        "error",
                        tid_label,
                        f"normalized identifier/alias {norm!r} (from {alias!r}) duplicates target {prev_owner!r}",
                    ))
                else:
                    alias_owners[norm] = tid_label

        kind = target.get("kind")
        if kind not in VALID_KINDS:
            issues.append(_issue(
                "targets_schema",
                "error",
                tid_label,
                f"invalid kind {kind!r}; expected one of {', '.join(VALID_KINDS)}",
            ))

        state = target.get("state")
        if state not in VALID_STATES:
            issues.append(_issue(
                "targets_schema",
                "error",
                tid_label,
                f"invalid state {state!r}; expected one of {', '.join(VALID_STATES)}",
            ))

        api_id = target.get("api_id")
        if not isinstance(api_id, str) or not api_id.strip():
            issues.append(_issue("targets_schema", "error", tid_label, "missing non-empty api_id"))
        elif api_id not in routes_by_id:
            issues.append(_issue(
                "targets_schema",
                "error",
                tid_label,
                f"api_id {api_id!r} not found in api-routes.tsv",
            ))

        mode = target.get("mode")
        allowed_modes = target.get("allowed_modes")
        if mode is not None and isinstance(allowed_modes, list) and mode not in allowed_modes:
            issues.append(_issue(
                "targets_schema",
                "error",
                tid_label,
                f"mode {mode!r} not in allowed_modes {allowed_modes!r}",
            ))

        effort = target.get("effort")
        allowed_efforts = target.get("allowed_efforts")
        if effort is not None and isinstance(allowed_efforts, list) and effort not in allowed_efforts:
            issues.append(_issue(
                "targets_schema",
                "error",
                tid_label,
                f"effort {effort!r} not in allowed_efforts {allowed_efforts!r}",
            ))

        default_effort = target.get("default_effort")
        if default_effort is not None and isinstance(allowed_efforts, list) and default_effort not in allowed_efforts:
            issues.append(_issue(
                "targets_schema",
                "error",
                tid_label,
                f"default_effort {default_effort!r} not in allowed_efforts {allowed_efforts!r}",
            ))

    return issues


def check_retired_ports(local_dir, targets_data):
    """Scan local/api-routes.tsv and local/*.md for active URL references to retired ports."""
    issues = []
    policy = targets_data.get("policy")
    if not isinstance(policy, dict):
        return issues
    raw_ports = policy.get("retired_ports") or []
    ports = [p for p in raw_ports if isinstance(p, int) and not isinstance(p, bool) and p > 0]
    if not ports:
        return issues

    ports_alt = "|".join(str(p) for p in ports)
    pattern = re.compile(rf"https?://[^/\s:]+:(?:{ports_alt})(?:[/:\s\"'`\)\]|]|$)")

    files = []
    routes_file = local_dir / "api-routes.tsv"
    if routes_file.is_file():
        files.append(routes_file)
    files.extend(sorted(local_dir.glob("*.md")))

    for path in files:
        text = _read_text(path, path.name)
        for lineno, line in enumerate(text.splitlines(), 1):
            match = pattern.search(line)
            if match:
                issues.append(_issue(
                    "retired_ports",
                    "error",
                    f"{path.name}:L{lineno}",
                    f"active URL uses retired port: {match.group(0).rstrip()}",
                ))
    return issues


def _clean_link_target(raw_target):
    target = raw_target.strip()
    if target.startswith("<") and ">" in target:
        target = target[1:target.index(">")].strip()
    elif " " in target or "\t" in target:
        target = target.split(None, 1)[0]
    return target


def check_relative_links(local_dir):
    """Check that relative markdown link targets in local/*.md resolve to existing files."""
    issues = []
    for path in sorted(local_dir.glob("*.md")):
        text = _read_text(path, path.name)
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in LINK_RE.finditer(line):
                raw = _clean_link_target(match.group(1))
                if not raw:
                    continue
                low = raw.lower()
                if low.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                file_part = raw.split("#", 1)[0]
                if not file_part:
                    continue
                resolved = (path.parent / file_part).resolve()
                if not resolved.exists():
                    issues.append(_issue(
                        "relative_links",
                        "error",
                        f"{path.name}:L{lineno}",
                        f"relative link target does not exist: {raw}",
                    ))
    return issues


def _models_url(route):
    base_url = route[1].strip()
    models_path = route[4].strip() if len(route) > 4 else "-"
    if not base_url or base_url == "-":
        return None
    suffix = models_path if models_path.startswith("/") else "/models"
    return f"{base_url.rstrip('/')}{suffix}"


def _model_id(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict) and isinstance(item.get("id"), str):
        return item["id"]
    return None


def _extract_enabled_tools(payload):
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            items = payload["data"]
        elif isinstance(payload.get("tools"), list):
            items = payload["tools"]
        else:
            return None
    else:
        return None

    names = set()
    for item in items:
        if isinstance(item, str) and item.strip():
            names.add(item.strip())
        elif isinstance(item, dict):
            name = item.get("id") or item.get("name")
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
    return names


def run_live_checks(targets_data, route_rows, agents_query, plugin_dir, timeout):
    """Run live HTTP checks against configured routes without proxy interference."""
    issues = []
    checks_run = ["live_v1_models", "live_ua_checks", "live_tools", "live_tool_models"]
    routes_by_id = _routes_index(route_rows)
    targets = [t for t in (targets_data.get("targets") or []) if isinstance(t, dict)]

    # 1. live_v1_models (deduplicated per (models_url, credential_ref))
    v1_groups = {}
    for target in targets:
        if (
            target.get("kind") != "cpa-v1"
            or target.get("state") != "available"
            or target.get("requires_user_agent")
            or not target.get("model")
        ):
            continue
        route = routes_by_id.get(target.get("api_id"))
        if not route or len(route) < 7:
            continue
        url = _models_url(route)
        if not url:
            continue
        cred_ref = route[3].strip()
        v1_groups.setdefault((url, cred_ref), []).append(target)

    for (url, cred_ref), group_targets in v1_groups.items():
        token = agents_query.resolve_credential_value(cred_ref, plugin_dir)
        _, payload, err = agents_query.fetch_live_json(url, token=token, timeout=timeout)
        if err is not None:
            issues.append(_issue("live_v1_models", "error", url, err))
            continue
        models = agents_query.extract_models_list(payload)
        if models is None:
            issues.append(_issue("live_v1_models", "error", url, "response missing models data list"))
            continue
        live_ids = {mid for item in models if (mid := _model_id(item)) is not None}
        for target in group_targets:
            model_id = target["model"]
            if model_id not in live_ids:
                issues.append(_issue(
                    "live_v1_models",
                    "error",
                    target.get("id", url),
                    f"model {model_id!r} missing from {url}",
                ))

    # 2. live_ua_checks
    policy = targets_data.get("policy") if isinstance(targets_data.get("policy"), dict) else {}
    for idx, ua_rule in enumerate(policy.get("ua_checks") or []):
        if not isinstance(ua_rule, dict):
            continue
        api_id = ua_rule.get("api_id")
        user_agent = ua_rule.get("user_agent")
        allowed_prefixes = list(ua_rule.get("allowed_prefixes") or [])
        forbidden_models = set(ua_rule.get("forbidden_models") or [])
        loc = f"policy.ua_checks[{idx}]:{api_id}"
        route = routes_by_id.get(api_id)
        if not route or len(route) < 7:
            issues.append(_issue("live_ua_checks", "error", loc, f"api_id {api_id!r} missing in api-routes.tsv"))
            continue
        url = _models_url(route)
        if not url:
            issues.append(_issue("live_ua_checks", "error", loc, f"api_id {api_id!r} has no usable base_url"))
            continue
        token = agents_query.resolve_credential_value(route[3].strip(), plugin_dir)
        _, payload, err = agents_query.fetch_live_json(url, token=token, user_agent=user_agent, timeout=timeout)
        if err is not None:
            issues.append(_issue("live_ua_checks", "error", loc, err))
            continue
        models = agents_query.extract_models_list(payload)
        if models is None:
            issues.append(_issue("live_ua_checks", "error", loc, "response missing models data list"))
            continue
        for item in models:
            mid = _model_id(item)
            if mid is None:
                continue
            if mid in forbidden_models:
                issues.append(_issue(
                    "live_ua_checks",
                    "error",
                    loc,
                    f"forbidden model {mid!r} returned for User-Agent {user_agent!r}",
                ))
            elif allowed_prefixes and not any(mid.startswith(prefix) for prefix in allowed_prefixes):
                issues.append(_issue(
                    "live_ua_checks",
                    "error",
                    loc,
                    f"model {mid!r} outside allowed_prefixes {allowed_prefixes!r} for User-Agent {user_agent!r}",
                ))

    # 3. live_tools & 4. live_tool_models
    tool_base_groups = {}
    tool_model_groups = {}
    for target in targets:
        if target.get("kind") != "cpa-tool" or target.get("state") != "available":
            continue
        tool_name = target.get("tool")
        if not isinstance(tool_name, str) or not tool_name.strip():
            continue
        route = routes_by_id.get(target.get("api_id"))
        if not route or len(route) < 7:
            continue
        base_url = route[1].strip()
        if not base_url or base_url == "-":
            continue
        tool_base = base_url.rstrip("/")
        cred_ref = route[3].strip()
        tool_base_groups.setdefault((tool_base, cred_ref), []).append(target)
        if target.get("model"):
            tool_model_groups.setdefault((tool_base, tool_name, cred_ref), []).append(target)

    for (tool_base, cred_ref), group_targets in tool_base_groups.items():
        list_url = f"{tool_base}/"
        token = agents_query.resolve_credential_value(cred_ref, plugin_dir)
        _, payload, err = agents_query.fetch_live_json(list_url, token=token, timeout=timeout)
        if err is not None:
            issues.append(_issue("live_tools", "error", list_url, err))
            continue
        enabled = _extract_enabled_tools(payload)
        if enabled is None:
            issues.append(_issue("live_tools", "error", list_url, "unexpected /tool/ response format"))
            continue
        for target in group_targets:
            if target["tool"] not in enabled:
                issues.append(_issue(
                    "live_tools",
                    "error",
                    target.get("id", target["tool"]),
                    f"tool {target['tool']!r} not enabled in {list_url}",
                ))

    for (tool_base, tool_name, cred_ref), group_targets in tool_model_groups.items():
        models_url = f"{tool_base}/{tool_name}/models"
        token = agents_query.resolve_credential_value(cred_ref, plugin_dir)
        status, payload, err = agents_query.fetch_live_json(models_url, token=token, timeout=timeout)
        if status == 404:
            issues.append(_issue(
                "live_tool_models",
                "warning",
                models_url,
                "HTTP 404 on tool /models endpoint; skipped metadata comparison",
            ))
            continue
        if err is not None:
            issues.append(_issue("live_tool_models", "error", models_url, err))
            continue
        live_models = agents_query.extract_models_list(payload)
        if live_models is None:
            issues.append(_issue("live_tool_models", "error", models_url, "response missing models list"))
            continue
        for target in group_targets:
            _, mismatches, cmp_error = agents_query.compare_tool_model(target, live_models)
            tid_label = target.get("id", models_url)
            if cmp_error:
                issues.append(_issue("live_tool_models", "error", tid_label, cmp_error))
            for mismatch in mismatches:
                issues.append(_issue("live_tool_models", "error", tid_label, mismatch))

    return checks_run, issues


def run_checks(local_dir, *, live=False, timeout=DEFAULT_TIMEOUT):
    """Run offline (and optional live) drift checks against local_dir."""
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError("--timeout must be a positive finite number")
    local_path = Path(local_dir)
    if not local_path.is_dir():
        raise RuntimeError(f"local directory does not exist: {local_path}")

    routes_mod = _load_sibling("agents_routes", "routes.py")
    agents_query = _load_sibling("agents_query", "agents-query.py")

    targets_text = _read_text(local_path / "targets.json", "targets.json")
    try:
        targets_data = json.loads(targets_text)
    except ValueError as exc:
        raise RuntimeError(f"invalid targets.json ({local_path / 'targets.json'}): {exc}") from None
    if not isinstance(targets_data, dict):
        raise RuntimeError(f"invalid targets.json ({local_path / 'targets.json'}): top-level must be an object")

    routes_text = _read_text(local_path / "api-routes.tsv", "api-routes.tsv")
    route_rows = routes_mod.parse(routes_text)
    if not routes_mod.usable(route_rows):
        raise RuntimeError(f"route registry is not usable: {local_path / 'api-routes.tsv'}")

    checks_run = ["targets_schema", "retired_ports", "relative_links"]
    issues = []
    issues.extend(check_targets_schema(targets_data, route_rows, agents_query))
    issues.extend(check_retired_ports(local_path, targets_data))
    issues.extend(check_relative_links(local_path))

    if live:
        plugin_dir = Path(__file__).resolve().parents[3]
        live_checks, live_issues = run_live_checks(targets_data, route_rows, agents_query, plugin_dir, timeout)
        checks_run.extend(live_checks)
        issues.extend(live_issues)

    ok = not any(item["severity"] == "error" for item in issues)
    return {
        "ok": ok,
        "local_dir": str(local_path),
        "checks_run": checks_run,
        "issues": issues,
    }


def main(argv=None):
    routes_mod = _load_sibling("agents_routes", "routes.py")
    skill_dir = Path(__file__).resolve().parents[1]
    default_local = routes_mod.local_dir(str(skill_dir))

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--local-dir", default=default_local, help=f"local inventory directory (default: {default_local})")
    parser.add_argument("--live", action="store_true", help="also run live HTTP model/tool checks")
    parser.add_argument("--json", action="store_true", help="emit JSON report to stdout")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT})")
    args = parser.parse_args(argv)

    try:
        report = run_checks(args.local_dir, live=args.live, timeout=args.timeout)
    except RuntimeError as exc:
        print(f"check-drift: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        status = "OK" if report["ok"] else "DRIFT"
        print(f"{status} ({report['local_dir']}) checks={','.join(report['checks_run'])}")
        for issue in report["issues"]:
            print(f"  [{issue['severity']}] {issue['check']} @ {issue['location']}: {issue['detail']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
