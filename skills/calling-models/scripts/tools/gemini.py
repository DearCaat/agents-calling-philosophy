"""Tool gemini: Gemini Web sessions via /tool/gemini (delegates turns to cpa-gemini).

Input line: {"id", "prompt"|"text", "model"?, "mode"?, "effort"?, "resume"?, "attach"?,
"on_confirm"?, "title"?}. On the command line, --prompt TEXT (or - for stdin) replaces --in.
Each item invokes `cpa-gemini` in headless `-p - --json` mode, passing the gateway URL via
--cpa-url and the bearer token only through a child environment variable (--token-env).
"""
import json
import os
import shutil
import subprocess
import sys
import time

from tools import ToolError

NAME = 'gemini'
DESCRIPTION = 'Gemini Web sessions via /tool/gemini (delegates turns to cpa-gemini)'
HEALTH_PATH = 'healthz'
DEFAULT_CONCURRENCY = 1
DEFAULT_TIMEOUT = 600
MODES = ('ask', 'task')
CONFIRM_POLICIES = ('fail', 'approve', 'always_allow')
_SUBPROC_TOKEN_VAR = 'CPA_GEMINI_TOOL_CALL_TOKEN'


def add_arguments(parser):
    parser.add_argument('--prompt', default=None, metavar='TEXT',
                        help='single-turn prompt text, or - to read from stdin (instead of --in)')
    parser.add_argument('--model', default='gemini4-h',
                        help='Gemini model name (default: gemini4-h)')
    parser.add_argument('--mode', default='ask',
                        help='session mode: ask or task (default: ask)')
    parser.add_argument('--effort', default=None,
                        help='effort level (e.g. default, high)')
    parser.add_argument('--resume', default=None, metavar='SESSION_ID',
                        help='existing CPA session ID or Gemini app URL to resume')
    parser.add_argument('--attach', action='append', default=[], metavar='PATH',
                        help='local file or image to attach (repeatable)')
    parser.add_argument('--on-confirm', choices=CONFIRM_POLICIES, default='fail',
                        help='action when a turn requires confirmation (default: fail)')
    parser.add_argument('--title', default=None,
                        help='optional session title')
    parser.add_argument('--cpa-gemini-bin', default=None, metavar='PATH',
                        help='path to cpa-gemini executable (overrides CPA_GEMINI_BIN / PATH)')


def _normalize_mode(value, label='--mode'):
    if not isinstance(value, str) or not value.strip():
        raise ToolError('%s must be ask or task' % label)
    mode = value.strip().lower()
    if mode not in MODES:
        raise ToolError('%s must be one of: %s' % (label, ', '.join(MODES)))
    return mode


def _resolve_bin(args):
    candidate = getattr(args, 'cpa_gemini_bin', None) or os.environ.get('CPA_GEMINI_BIN') or 'cpa-gemini'
    if os.path.sep in candidate or (os.altsep and os.altsep in candidate):
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        resolved = None
    else:
        resolved = shutil.which(candidate)
    if not resolved:
        raise ToolError('cpa-gemini binary not found; install gemini-harness or set CPA_GEMINI_BIN / --cpa-gemini-bin')
    return resolved


def check_args(args):
    _resolve_bin(args)
    _normalize_mode(args.mode, '--mode')
    if args.prompt is not None and args.inp:
        raise ToolError('give either --in or --prompt, not both')


def items_from_args(args):
    if args.prompt is None:
        return None
    text = sys.stdin.read() if args.prompt == '-' else args.prompt
    if not isinstance(text, str) or not text.strip():
        raise ToolError('prompt text must not be empty')
    return [{'id': 'prompt-1', 'prompt': text}]


def _optional_string(item, key, default):
    if key not in item:
        return default
    val = item[key]
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise ToolError('"%s" must be a nonempty string or null' % key)
    return val.strip()


def prepare(item, args):
    if 'prompt' in item:
        prompt = item.get('prompt')
    else:
        prompt = item.get('text')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError('needs a nonempty string "prompt" (or "text")')

    model = item.get('model', args.model)
    if not isinstance(model, str) or not model.strip():
        raise ToolError('"model" must be a nonempty string')
    model = model.strip()

    mode = _normalize_mode(item.get('mode', args.mode), '"mode"')
    effort = _optional_string(item, 'effort', args.effort)
    resume = _optional_string(item, 'resume', args.resume)
    title = _optional_string(item, 'title', args.title)

    on_confirm = item.get('on_confirm', args.on_confirm)
    if not isinstance(on_confirm, str) or on_confirm not in CONFIRM_POLICIES:
        raise ToolError('"on_confirm" must be one of: %s' % ', '.join(CONFIRM_POLICIES))

    raw_attach = item.get('attach', args.attach)
    if raw_attach is None:
        raw_attach = []
    if not isinstance(raw_attach, list) or not all(isinstance(p, str) and p.strip() for p in raw_attach):
        raise ToolError('"attach" must be a list of file paths')
    attach = []
    for raw_path in raw_attach:
        expanded = os.path.expanduser(raw_path.strip())
        if not os.path.isfile(expanded):
            raise ToolError('attachment file not found: %s' % expanded)
        attach.append(expanded)

    preview = {
        'command': 'cpa-gemini',
        'model': model,
        'mode': mode,
        'on_confirm': on_confirm,
        'prompt_chars': len(prompt),
    }
    if effort:
        preview['effort'] = effort
    if resume:
        preview['resume'] = resume
    if title:
        preview['title'] = title
    if attach:
        preview['attach'] = attach

    return {
        'prompt': prompt,
        'model': model,
        'mode': mode,
        'effort': effort,
        'resume': resume,
        'attach': attach,
        'on_confirm': on_confirm,
        'title': title,
        'preview': preview,
    }


def _format_error_field(err_val):
    if err_val is None:
        return None
    if isinstance(err_val, dict):
        code = err_val.get('code')
        detail = err_val.get('detail') or err_val.get('message')
        if code and detail:
            return '%s: %s' % (code, detail)
        if detail:
            return str(detail)
        if code:
            return str(code)
        return json.dumps(err_val, ensure_ascii=False)
    return str(err_val)


def run_one(client, prepared, args):
    started = time.monotonic()
    bin_path = _resolve_bin(args)
    cmd = [
        bin_path,
        '--cpa-url', '%s/gemini' % client.base.rstrip('/'),
        '--token-env', _SUBPROC_TOKEN_VAR,
        '--model', prepared['model'],
        '--mode', prepared['mode'],
        '--on-confirm', prepared['on_confirm'],
        '-p', '-',
        '--json',
    ]
    if prepared.get('effort'):
        cmd.extend(['--effort', prepared['effort']])
    if prepared.get('resume'):
        cmd.extend(['--resume', prepared['resume']])
    if prepared.get('title'):
        cmd.extend(['--title', prepared['title']])
    for path in prepared.get('attach') or ():
        cmd.extend(['--attach', path])

    env = dict(os.environ)
    env[_SUBPROC_TOKEN_VAR] = client.key

    try:
        proc = subprocess.run(
            cmd,
            input=prepared['prompt'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=args.timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {
            'ok': False,
            'status': 'timeout',
            'attempts': 1,
            'latency_s': round(time.monotonic() - started, 3),
            'error': client.scrub('cpa-gemini timed out after %ss' % args.timeout),
        }
    except OSError as exc:
        return {
            'ok': False,
            'status': None,
            'attempts': 1,
            'latency_s': round(time.monotonic() - started, 3),
            'error': client.scrub('failed to invoke cpa-gemini: %s' % exc),
        }

    parsed = None
    stdout_text = (proc.stdout or '').strip()
    if stdout_text:
        try:
            candidate = json.loads(stdout_text)
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None

    tool_status = parsed.get('status') if parsed else None
    err_str = _format_error_field(parsed.get('error')) if parsed else None
    ok = proc.returncode == 0 and parsed is not None and (tool_status in (None, 'complete')) and not err_str

    record = {
        'ok': ok,
        'status': proc.returncode,
        'attempts': 1,
        'latency_s': round(time.monotonic() - started, 3),
    }
    if parsed is not None:
        if tool_status is not None:
            record['tool_status'] = tool_status
        for field in ('session_id', 'request_id', 'reply', 'external_url', 'validation', 'confirmation'):
            val = parsed.get(field)
            if val is not None:
                record[field] = val

    if not ok:
        if not err_str:
            stderr_text = (proc.stderr or '').strip()
            if parsed is None and stdout_text:
                err_str = 'non-JSON output from cpa-gemini: %s' % stdout_text[:400]
            elif stderr_text:
                err_str = stderr_text[:600]
            else:
                err_str = 'cpa-gemini exited with code %d' % proc.returncode
        record['error'] = client.scrub(err_str)
    else:
        record['error'] = None
    return record
