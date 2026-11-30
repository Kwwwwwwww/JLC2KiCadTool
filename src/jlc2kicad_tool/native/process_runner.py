# 运行带超时限制的外部命令，并收集输出与可选性能指标。
"""Bounded subprocesses; a timeout must not leave native converter descendants."""
import os
import signal
import subprocess
import time
from .process_metrics import ProcessMetrics


# 超时时按平台终止整个子进程树，避免残留原生进程。
def stop_tree(proc):
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'], capture_output=True, timeout=30)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.poll() is None:
        proc.kill()


# 管理进程生命周期，收集退出码和输出，并在启用时附加用量指标。
def run_process(args, *, timeout=None, check=False, capture_output=False, measure=False, **kwargs):
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if os.name != 'nt':
        kwargs['start_new_session'] = True
    started=time.monotonic()
    with subprocess.Popen(args, **kwargs) as proc:
        observer=ProcessMetrics(proc.pid) if measure else None
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop_tree(proc)
            stdout, stderr = proc.communicate()
            error=subprocess.TimeoutExpired(args, timeout, output=stdout, stderr=stderr)
            if observer:
                error.metrics=observer.finish();error.metrics['wall_seconds']=time.monotonic()-started
                observer=None
            raise error
        finally:
            metrics=observer.finish() if observer else None
        result = subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
        if metrics:
            metrics['wall_seconds']=time.monotonic()-started;result.metrics=metrics
        if check:
            result.check_returncode()
        return result
