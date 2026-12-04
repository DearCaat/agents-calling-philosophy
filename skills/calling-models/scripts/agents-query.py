#!/usr/bin/env python3
"""Query the current model entry table in the private agents-local repository."""

import argparse
import importlib.util
import json
import locale
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request


REMOTE = "git@github.com:DearCaat/agents-local.git"
REMOTE_HTTPS = "https://github.com/DearCaat/agents-local.git"  # SSH 不通的机器（只配了 https Git 认证）
SOURCE = "https://github.com/DearCaat/agents-local/blob"
TABLES = {
    "entries": "local/entries.md",
    "routes": "local/api-routes.tsv",
    "harnesses": "local/harnesses.md",
    "gateway": "local/gateway.md",
    "targets": "local/targets.json",
}
DEFAULT_LIVE_TIMEOUT = 5.0


class MissingFile(RuntimeError):
    """The fetched commit has no file at the requested path (checked with git ls-tree)."""


def _kill_tree(process):
    """Kill the process and everything it started (its process group, or its tree on Windows), then reap it.
    Bounded to about one second in total, so that the next transport still gets most of its share."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=0.7)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=0.3)
    except subprocess.TimeoutExpired:
        pass


def _newlines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _run(args, *, timeout, env, check=True, encoding="utf-8"):
    """subprocess.run for Git steps. Output goes to temporary files, not pipes, so a descendant that keeps a
    handle open cannot hold the caller past the timeout; on timeout or interrupt (Ctrl-C) the whole process
    tree is killed. Output is decoded only after the command finished, so a timeout is always reported as
    TimeoutExpired. Returns CompletedProcess with text stdout/stderr."""
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(args, env=env, stdout=out, stderr=err, **group)
        try:
            process.wait(timeout=timeout)
        except BaseException:  # TimeoutExpired, KeyboardInterrupt
            _kill_tree(process)
            raise
        out.seek(0)
        err.seek(0)
        # same newline handling as text=True (universal newlines): \r\n and \r become \n
        stdout = _newlines(out.read().decode(encoding))
        stderr = _newlines(err.read().decode(encoding, "replace"))
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, args, stdout, stderr)
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def read_tables(paths, deadline=None):
    """Return (commit, {path: text}). deadline is a time.monotonic() value bounding all Git steps together;
    SSH may use at most half of what is left, so https still gets a chance when SSH hangs."""

    def left(share=1.0):
        if deadline is None:
            return 20
        remain = deadline - time.monotonic()
        if remain <= 0:
            raise subprocess.TimeoutExpired("git", 0)
        return min(20, remain * share)

    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    ssh_config = next(
        (
            Path(env[key]) / ".git/config"
            for key in ("AGENTS_DATA_ROOT", "CLAUDE_PLUGIN_DATA", "PLUGIN_DATA", "GROK_PLUGIN_DATA")
            if env.get(key)
        ),
        None,
    )
    if "GIT_SSH_COMMAND" not in env and "GIT_SSH" not in env and ssh_config and ssh_config.is_file():
        # Reuse the configured Git authentication without opening the local inventory.
        ssh = _run(
            ["git", "config", "--file", str(ssh_config), "--get", "core.sshCommand"],
            env=env, timeout=min(5, left()), check=False,
            encoding=locale.getpreferredencoding(False),  # git config prints values in the local encoding
        )
        if ssh.returncode == 0 and ssh.stdout.strip():
            env["GIT_SSH_COMMAND"] = ssh.stdout.strip()
    if "GIT_SSH" not in env:
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=5")

    with tempfile.TemporaryDirectory(prefix="agents-query-") as directory:
        git = ["git", "--git-dir", directory]
        _run(git + ["init", "--bare", "--quiet"], env=env, timeout=left())
        try:
            _run(git + ["fetch", "--quiet", "--depth=1", "--no-tags", REMOTE, "refs/heads/main"],
                 env=env, timeout=left(0.5))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            _run(git + ["fetch", "--quiet", "--depth=1", "--no-tags", REMOTE_HTTPS, "refs/heads/main"],
                 env=env, timeout=left())
        commit = _run(git + ["rev-parse", "FETCH_HEAD"], env=env, timeout=left()).stdout.strip()
        listed = _run(git + ["ls-tree", "--name-only", commit, "--", *paths], env=env, timeout=left()).stdout
        listed_paths = {line.strip() for line in listed.splitlines() if line.strip()}
        tables = {}
        for path in paths:
            if path not in listed_paths:
                raise MissingFile(f"该提交里没有这个文件。\n{SOURCE}/{commit}/{path}")
            try:
                tables[path] = _run(git + ["show", f"{commit}:{path}"], env=env, timeout=left()).stdout
            except subprocess.CalledProcessError:
                raise RuntimeError(f"无法读取该提交中的文件。\n{SOURCE}/{commit}/{path}") from None
    return commit, tables


def read_table(path, deadline=None):
    """Return (commit, text). See read_tables() for deadline and transport rules."""
    commit, tables = read_tables([path], deadline=deadline)
    return commit, tables[path]


_ORIG_READ_TABLE = read_table


def normalize(value):
    value = unicodedata.normalize("NFKC", value).casefold().strip()
    return re.sub(r"[\s-]+", " ", value)


def matching_entries(table, query):
    heading = ""
    fields = []
    has_entries = False
    for number, line in enumerate(table.splitlines(), 1):
        if line.startswith("## "):
            heading = line.removeprefix("## ")
            fields = []
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip("|"))]
        if cells[0] == "说法":
            fields = cells
            continue
        if not fields or re.fullmatch(r"[:\-]+", cells[0]):
            continue
        aliases = [quoted or code for quoted, code in re.findall(r"「([^」]+)」|`([^`]+)`", cells[0])]
        if len(cells) != len(fields) or not aliases:
            raise RuntimeError(f"入口表第 {number} 行格式无法识别。")
        has_entries = True
        if query in {normalize(alias) for alias in aliases}:
            yield number, heading, dict(zip(fields, cells))
    if not has_entries:
        raise RuntimeError("入口表缺少可识别的登记行。")


def matching_pending_notes(table, query):
    in_pending_section = False
    for number, line in enumerate(table.splitlines(), 1):
        if line.startswith("## "):
            in_pending_section = line == "## 待核"
        if not in_pending_section or not line.startswith("- "):
            continue
        label, separator, detail = line[2:].partition("：")
        if separator and normalize(label.removesuffix(" 裸名").strip("`「」")) == query:
            yield number, detail.strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _load_routes_module():
    path = Path(__file__).resolve().with_name("routes.py")
    spec = importlib.util.spec_from_file_location("agents_routes", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_local_file(path, label):
    try:
        return Path(path).read_bytes().decode("utf-8")
    except FileNotFoundError:
        if os.path.lexists(path):
            raise RuntimeError(f"{label} is not readable: {path} (link target missing)") from None
        raise RuntimeError(f"{label} is missing: {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"{label} is not readable: {path} ({type(exc).__name__})") from None


def _parse_targets_json(text, source_label):
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RuntimeError(f"invalid targets.json ({source_label}): {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("targets"), list):
        raise RuntimeError(f"invalid targets.json ({source_label}): missing targets list")
    return data


def _parse_routes_text(routes_mod, text, source_label):
    rows = routes_mod.parse(text)
    if not routes_mod.usable(rows):
        raise RuntimeError(f"route registry is not usable: {source_label}")
    return rows


def targets_cache_path(routes_mod=None):
    if routes_mod is None:
        routes_mod = _load_routes_module()
    return Path(routes_mod.cache_path()).parent / "targets.json"


def _read_targets_cache(routes_mod, path):
    """Return (record, problem) for cached targets+routes; record is None when missing or invalid."""
    try:
        rec = json.loads(Path(path).read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return None, f"cache {path} unreadable ({type(exc).__name__})"

    ok = (
        isinstance(rec, dict)
        and isinstance(rec.get("commit"), str)
        and routes_mod.COMMIT_RE.fullmatch(rec["commit"])
        and isinstance(rec.get("targets_text"), str)
        and isinstance(rec.get("routes_text"), str)
        and isinstance(rec.get("fetched_at"), (int, float))
        and not isinstance(rec["fetched_at"], bool)
    )
    if ok:
        try:
            ok = math.isfinite(float(rec["fetched_at"]))
        except OverflowError:
            ok = False
    if ok:
        try:
            _parse_targets_json(rec["targets_text"], str(path))
            _parse_routes_text(routes_mod, rec["routes_text"], str(path))
        except RuntimeError:
            ok = False
    if not ok:
        return None, f"cache {path} incomplete or invalid"
    return rec, None


def _fetch_remote_tables(deadline):
    if read_table is _ORIG_READ_TABLE:
        commit, tables = read_tables((TABLES["targets"], TABLES["routes"]), deadline=deadline)
        return commit, tables[TABLES["targets"]], tables[TABLES["routes"]]
    t_commit, targets_text = read_table(TABLES["targets"], deadline=deadline)
    r_commit, routes_text = read_table(TABLES["routes"], deadline=deadline)
    if r_commit != t_commit:
        raise RuntimeError(
            f"remote targets and routes came from different commits ({t_commit[:7]} vs {r_commit[:7]})"
        )
    return t_commit, targets_text, routes_text


def _remote_failure_note(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return "remote agents-local timed out"
    if isinstance(exc, subprocess.CalledProcessError):
        return "remote agents-local unreadable"
    if isinstance(exc, FileNotFoundError):
        return "git not found"
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__


def _parse_remote_bundle(routes_mod, commit, targets_text, routes_text):
    source_str = f"{SOURCE}/{commit}/{TABLES['targets']}"
    targets_data = _parse_targets_json(targets_text, source_str)
    route_rows = _parse_routes_text(routes_mod, routes_text, f"{SOURCE}/{commit}/{TABLES['routes']}")
    return targets_data, route_rows, source_str


def load_targets_data(source=None, local_root=None, refresh=False):
    """Load (targets_data, route_rows, source_str) from local override or cached remote origin/main."""
    if source not in (None, "local", "remote"):
        raise RuntimeError(f"unsupported source: {source}")
    routes_mod = _load_routes_module()
    script_dir = Path(__file__).resolve().parent
    skill_dir = script_dir.parent
    override = routes_mod.local_override_dir()
    use_local = source == "local" or (source is None and (local_root is not None or override is not None))

    if use_local:
        local_dir = Path(local_root) if local_root is not None else Path(routes_mod.local_dir(str(skill_dir)))
        targets_path = local_dir / "targets.json"
        routes_path = local_dir / "api-routes.tsv"
        targets_text = _read_local_file(targets_path, "targets.json")
        source_str = str(targets_path)
        targets_data = _parse_targets_json(targets_text, source_str)
        routes_text = _read_local_file(routes_path, "api-routes.tsv")
        route_rows = _parse_routes_text(routes_mod, routes_text, str(routes_path))
        return targets_data, route_rows, source_str

    cache_file = targets_cache_path(routes_mod)
    now = time.time()
    rec, cache_problem = _read_targets_cache(routes_mod, cache_file)
    if not refresh and rec is not None and 0 <= now - rec["fetched_at"] < routes_mod.CACHE_TTL:
        commit = rec["commit"]
        bundle = _parse_remote_bundle(routes_mod, commit, rec["targets_text"], rec["routes_text"])
        print(
            f"agents-query: target registry from cache {cache_file} "
            f"(agents-local@{commit[:7]}, {routes_mod._age_text(rec, now)})",
            file=sys.stderr,
        )
        return bundle

    try:
        commit, targets_text, routes_text = _fetch_remote_tables(
            deadline=time.monotonic() + routes_mod.DISCOVERY_TIMEOUT
        )
        bundle = _parse_remote_bundle(routes_mod, commit, targets_text, routes_text)
    except Exception as exc:
        if rec is not None:
            commit = rec["commit"]
            bundle = _parse_remote_bundle(routes_mod, commit, rec["targets_text"], rec["routes_text"])
            print(
                f"agents-query: target registry from STALE cache {cache_file} "
                f"(agents-local@{commit[:7]}, {routes_mod._age_text(rec, now)}); "
                f"{_remote_failure_note(exc)}",
                file=sys.stderr,
            )
            return bundle
        if cache_problem:
            if isinstance(exc, RuntimeError):
                raise RuntimeError(f"{exc}; {cache_problem}") from None
            print(f"agents-query: {cache_problem}", file=sys.stderr)
        raise

    record = {
        "commit": commit,
        "targets_text": targets_text,
        "routes_text": routes_text,
        "fetched_at": now,
    }
    try:
        routes_mod._write_cache(str(cache_file), record, prefix=".targets_")
    except OSError as exc:
        print(
            f"agents-query: target registry from agents-local@{commit[:7]} "
            f"(not cached: {cache_file}: {type(exc).__name__})",
            file=sys.stderr,
        )
    return bundle


def resolve_credential_value(ref, plugin_dir=None):
    """Resolve a credential_ref cleanly without failing or printing secrets."""
    if not isinstance(ref, str):
        return None
    ref = ref.strip()
    if not ref or ref in ("-", "host-managed", "managed-session") or any(ch.isspace() for ch in ref):
        return None
    if ref.startswith("file:"):
        path = os.path.expanduser(os.path.expandvars(ref[len("file:"):]))
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return value or None

    name = ref[len("env:"):] if ref.startswith("env:") else ref
    env_val = os.environ.get(name, "").strip()
    if env_val:
        return env_val

    routes_mod = _load_routes_module()
    if plugin_dir is None:
        plugin_dir = Path(__file__).resolve().parents[3]
    creds_path = routes_mod.credentials_file(str(plugin_dir))
    try:
        with open(creds_path, encoding="utf-8") as handle:
            for line in handle:
                match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
                if match and match.group(1) == name:
                    value = match.group(2).strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                        value = value[1:-1]
                    if value:
                        return value
    except OSError:
        return None
    return None


def redact_token(text, token):
    if token and isinstance(text, str):
        return text.replace(token, "[REDACTED]")
    return text


def fetch_live_json(url, *, token=None, user_agent=None, timeout=DEFAULT_LIVE_TIMEOUT):
    """GET JSON bypassing ambient proxies and redirects; returns (status, data, error)."""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if user_agent:
        headers["User-Agent"] = user_agent
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.getcode()
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read()
        except OSError:
            raw = b""
        finally:
            exc.close()
        detail = raw.decode("utf-8", "replace").strip()
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                detail = json.dumps(
                    parsed.get("error") or parsed.get("message") or parsed.get("detail") or parsed,
                    ensure_ascii=False,
                )
        except ValueError:
            pass
        msg = f"HTTP {status}" + (f": {detail}" if detail else "")
        return status, None, redact_token(msg, token)[:600]
    except urllib.error.URLError as exc:
        return None, None, redact_token(str(exc.reason), token)[:600]
    except OSError as exc:
        return None, None, redact_token(str(exc), token)[:600]

    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text), None
    except ValueError as exc:
        return status, None, redact_token(f"invalid JSON: {exc}", token)[:600]


def extract_models_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            return payload["data"]
        if isinstance(payload.get("models"), list):
            return payload["models"]
    return None


def compare_tool_model(target, live_models):
    """Compare target capabilities against live /models records -> (verified, mismatches, error)."""
    model_id = target.get("model")
    if not model_id:
        return True, [], None
    rec = None
    for item in live_models:
        if item == model_id:
            rec = item
            break
        if isinstance(item, dict) and item.get("id") == model_id:
            rec = item
            break
    if rec is None:
        return False, [], f"model {model_id!r} not found in live /models"
    if not isinstance(rec, dict):
        return True, [], None

    mismatches = []
    checks = (
        ("allowed_modes", "modes", True),
        ("allowed_efforts", "efforts", True),
        ("default_effort", "default_effort", False),
        ("timeout_s", "timeout_s", False),
    )
    for target_key, live_key, is_list in checks:
        if target.get(target_key) is None:
            continue
        expected = target[target_key]
        actual = rec.get(live_key)
        if is_list:
            if not isinstance(actual, list) or sorted(map(str, expected)) != sorted(map(str, actual)):
                mismatches.append(f"{target_key}: target={expected} live={actual}")
        elif actual != expected:
            mismatches.append(f"{target_key}: target={expected!r} live={actual!r}")
    return len(mismatches) == 0, mismatches, None


def _compact_dict(data, keep_keys=("id", "kind", "state", "ask_first", "source")):
    out = {}
    for key, value in data.items():
        if isinstance(value, dict):
            nested = _compact_dict(value, keep_keys=())
            if nested or key in keep_keys:
                out[key] = nested
            continue
        if key in keep_keys or value not in (None, "", [], {}):
            out[key] = value
    return out


def _routes_index(route_rows):
    index = {}
    for row in route_rows:
        if not row or row[0] == "api_id":
            continue
        index.setdefault(row[0], row)
    return index


def _verify_cpa_tool_live(resolved, timeout):
    tool_base = resolved.get("tool_base_url")
    if resolved.get("kind") != "cpa-tool" or not tool_base:
        return None
    token = resolve_credential_value(resolved.get("credential_ref"))
    status, payload, error = fetch_live_json(f"{tool_base}/models", token=token, timeout=timeout)
    if error is not None:
        return {"verified": False, "error": error}
    models = extract_models_list(payload)
    if models is None:
        return {"verified": False, "error": "live /models response missing models list"}
    verified, mismatches, cmp_error = compare_tool_model(resolved, models)
    live = {"verified": verified}
    if resolved.get("model"):
        live["model"] = resolved["model"]
    else:
        live["models_count"] = len(models)
    if mismatches:
        live["mismatches"] = mismatches
    if cmp_error:
        live["error"] = cmp_error
    return _compact_dict(live, keep_keys=("verified",))


def resolve_target(name, *, source=None, live=False, refresh=False, timeout=DEFAULT_LIVE_TIMEOUT, local_root=None):
    """Resolve a target by id or alias and enrich it from api-routes.tsv."""
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError("--timeout must be a positive finite number")
    targets_data, route_rows, source_str = load_targets_data(source=source, local_root=local_root, refresh=refresh)
    query = normalize(name)
    matches = []
    for target in targets_data["targets"]:
        if not isinstance(target, dict):
            continue
        candidates = set()
        if isinstance(target.get("id"), str) and target["id"].strip():
            candidates.add(normalize(target["id"]))
        for alias in target.get("aliases") or []:
            if isinstance(alias, str) and alias.strip():
                candidates.add(normalize(alias))
        if query in candidates:
            matches.append(target)

    if not matches:
        return {"status": "not_found", "source": source_str}
    if len(matches) > 1:
        return {
            "status": "ambiguous",
            "matches": [m.get("id", "") for m in matches],
            "source": source_str,
        }

    target = matches[0]
    resolved = dict(target)
    resolved["ask_first"] = bool(target.get("ask_first", False))
    route = _routes_index(route_rows).get(target.get("api_id"))
    if route and len(route) >= 7:
        base_url = route[1].strip()
        wire = route[2].strip()
        cred_ref = route[3].strip()
        auth_scheme = route[5].strip()
        route_state = route[6].strip()
        if base_url and base_url != "-":
            resolved["base_url"] = base_url
            if target.get("kind") == "cpa-tool" and target.get("tool"):
                resolved["tool_base_url"] = f"{base_url.rstrip('/')}/{target['tool']}"
        if wire and wire != "-":
            resolved["wire_protocol"] = wire
        if cred_ref and cred_ref != "-":
            resolved["credential_ref"] = cred_ref
        if auth_scheme and auth_scheme != "-":
            resolved["auth_scheme"] = auth_scheme
        if route_state and route_state != "-":
            resolved["route_state"] = route_state

    resolved["source"] = source_str
    if live:
        live_info = _verify_cpa_tool_live(resolved, timeout)
        if live_info is not None:
            resolved["live"] = live_info
    return _compact_dict(resolved)


def _format_resolved_text(resolved):
    lines = []
    for key, value in resolved.items():
        if isinstance(value, (list, dict, bool)):
            formatted = json.dumps(value, ensure_ascii=False)
        else:
            formatted = str(value)
        lines.append(f"{key}  {formatted}")
    return "\n".join(lines)


def _run_resolve(args):
    result = resolve_target(
        args.name,
        source=args.source,
        live=args.live,
        refresh=args.refresh,
        timeout=args.timeout,
    )
    status = result.get("status")
    if status == "not_found":
        print(f"未找到目标：{args.name}\n{result['source']}", file=sys.stderr)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        return 1
    if status == "ambiguous":
        print(
            f"名称对应多个目标：{', '.join(result['matches'])}\n{result['source']}",
            file=sys.stderr,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        return 1

    if result.get("state") != "available":
        reason = result.get("reason") or f"state={result.get('state')}"
        replacement = result.get("replacement")
        msg = f"目标不可用 ({result.get('state')}): {reason}"
        if replacement:
            msg += f" -> replacement={replacement}"
        print(msg, file=sys.stderr)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(_format_resolved_text(result))
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(_format_resolved_text(result))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("ask", help="look up a registered name or alias")
    ask.add_argument("name")
    show = commands.add_parser("show", help="read a reference table")
    show.add_argument("table", choices=TABLES)
    resolve = commands.add_parser("resolve", help="resolve a target from targets.json and api-routes.tsv")
    resolve.add_argument("name")
    resolve.add_argument("--json", action="store_true", help="emit compact JSON to stdout")
    resolve.add_argument("--live", action="store_true", help="verify cpa-tool targets against live /models")
    resolve.add_argument(
        "--source",
        choices=("remote", "local"),
        default=None,
        help="where to read targets.json and api-routes.tsv (default: local if AGENTS_LOCAL_ROOT is set, else remote)",
    )
    resolve.add_argument(
        "--refresh",
        action="store_true",
        help="bypass the 300s remote cache and fetch live origin/main",
    )
    resolve.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_LIVE_TIMEOUT,
        help=f"HTTP timeout in seconds for --live (default: {DEFAULT_LIVE_TIMEOUT})",
    )
    args = parser.parse_args()

    try:
        if args.command == "resolve":
            return _run_resolve(args)

        path = TABLES["entries" if args.command == "ask" else args.table]
        commit, table = read_table(path)
        source = f"{SOURCE}/{commit}/{path}"
        if args.command == "show":
            print(source, file=sys.stderr)
            print(table, end="")
            return 0

        query = normalize(args.name)
        try:
            matches = list(matching_entries(table, query))
        except RuntimeError as error:
            raise RuntimeError(f"{error}\n{source}") from None
        pending = list(matching_pending_notes(table, query))
        if not matches:
            if pending:
                for number, detail in pending:
                    print(f"待核  {detail}\n{source}#L{number}", file=sys.stderr)
            else:
                print(f"入口表未登记该名称。\n{source}", file=sys.stderr)
            return 1
        if len(matches) > 1:
            print("该名称对应多条入口。请用其中更具体的登记名查询。", file=sys.stderr)
            for number, _, entry in matches:
                print(f"{entry['说法']}  {source}#L{number}", file=sys.stderr)
            return 1

        number, heading, entry = matches[0]
        print(f"状态  {heading}")
        for key, value in entry.items():
            if key != "说法" and value:
                print(f"{key}  {value}")
        print(f"来源  {source}#L{number}")
        for number, detail in pending:
            print(f"待核  {detail}\n{source}#L{number}")
        return 0
    except FileNotFoundError:
        print("当前环境找不到 Git，无法查询入口表。", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print("读取入口表超时。", file=sys.stderr)
    except subprocess.CalledProcessError as error:
        if "Permission denied (publickey)" in (error.stderr or ""):
            print("GitHub SSH 认证失败。请检查私有仓库的读取授权。", file=sys.stderr)
        else:
            print("读取 GitHub 私有仓库失败。请检查网络和仓库读取授权。", file=sys.stderr)
    except UnicodeError:
        print("入口表无法按 UTF-8 读取。", file=sys.stderr)
    except RuntimeError as error:
        print(error, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
