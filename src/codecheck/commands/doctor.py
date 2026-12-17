import sys

from codecheck.config import deprecated_keys, telemetry_on

NAME = "doctor"
HELP = "Check prerequisites (python, git, gh or glab, its auth, claude)"
MIN_PY = (3, 14, 10)


def python_check(version_info=sys.version_info) -> dict:
    ok = tuple(version_info[:3]) >= MIN_PY
    have = ".".join(str(p) for p in version_info[:3])
    detail = f"python {have}" + ("" if ok else f" is older than {'.'.join(map(str, MIN_PY))}; upgrade for security fixes")
    return {"name": "python", "ok": ok, "required": False, "detail": detail}


def add_arguments(p) -> None:
    pass


def run(args, ctx) -> dict:
    checks = [python_check()]
    host = "glab" if ctx.provider.name == "gitlab" else "gh"  # an unknown provider keeps the GitHub checks
    for name, argv, required in (
        ("git", ["git", "--version"], True),
        (host, [host, "--version"], True),
        (f"{host} auth", [host, "auth", "status"], True),
        ("claude", ["claude", "--version"], False),
    ):
        res = ctx.runner.run(argv, cwd=ctx.cwd)
        text = (res.stdout or res.stderr).strip()
        checks.append({"name": name, "ok": res.returncode == 0, "required": required,
                       "detail": text.splitlines()[0] if text else ""})
    old = deprecated_keys(ctx.config)
    checks.append({"name": "telemetry", "ok": not old, "required": False,
                   "detail": ("on" if telemetry_on(ctx.config) else "off")
                   + (f"; {', '.join(old)} is deprecated: set telemetry = true instead" if old else "")})
    return {"ok": all(c["ok"] or not c["required"] for c in checks), "checks": checks}
