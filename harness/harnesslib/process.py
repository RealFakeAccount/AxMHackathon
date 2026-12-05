"""Run child process groups with a deadline, including on Ctrl-C."""
import os
import shlex
import signal
import subprocess
import tempfile
from pathlib import Path


class Failure(RuntimeError):
    pass


class CommandFailure(Failure):
    def __init__(self, args, exit_code, output):
        self.exit_code = exit_code
        self.output = output
        super().__init__(f"{shlex.join(map(str, args))} exited {exit_code}\n{output}")


class CommandTimeout(Failure):
    def __init__(self, args, timeout, exit_code):
        self.exit_code = exit_code
        super().__init__(f"Timed out after {timeout}s: {shlex.join(map(str, args))}")


def invoke(args, cwd, *, timeout=60, stdin=None, stdout=None, stderr=None, env=None):
    with subprocess.Popen(args, cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr,
                          env=env, start_new_session=True) as child:
        try:
            return child.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise CommandTimeout(args, timeout, child.returncode) from exc


def command(args, cwd, *, timeout=60, env=None):
    with tempfile.TemporaryFile() as log:
        status = invoke(args, cwd, timeout=timeout, stdout=log, stderr=subprocess.STDOUT, env=env)
        log.seek(0, os.SEEK_END)
        log.seek(max(0, log.tell() - 16000))
        output = log.read().decode(errors="replace").strip()
    if status:
        raise CommandFailure(args, status, output)
    return output


def atomic_text(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as tmp:
        tmp.write(contents)
    Path(tmp.name).replace(path)
