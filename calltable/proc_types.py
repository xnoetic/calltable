"""进程树抽象（避免 proc/proc_linux/proc_windows 之间的循环导入）。"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from dataclasses import dataclass

#: close() 关任务 stdout 最多等这么久（见 TreeProcess.close）。
STDOUT_CLOSE_SECONDS = 2.0


@dataclass
class Sample:
    cpu_usec: int = 0
    mem_current: int = 0
    mem_peak: int = 0
    tasks: int = 0


class TreeProcess:
    """一个任务进程（可能带 systemd scope 或 Windows Job Object）。"""

    def __init__(self, popen: subprocess.Popen, job_id: str):
        self.popen = popen
        self.job_id = job_id
        self._impl = None

    def attach_impl(self, impl) -> None:
        self._impl = impl

    def poll(self) -> int | None:
        return self.popen.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self.popen.wait(timeout=timeout)

    def sample(self) -> Sample:
        if self._impl is None:
            return Sample()
        try:
            return self._impl.sample()
        except Exception:
            return Sample()

    @property
    def soft_limit_exceeded(self) -> bool:
        """direct 模式的软内存上限已被连续采样确认超限。"""
        return bool(getattr(self._impl, "exceeded", False))

    def terminate(self, grace: float = 5.0) -> None:
        """先温和终止，grace 秒后强杀整棵树。可重复调用。"""
        if self._impl is not None:
            try:
                self._impl.terminate(grace)
            except Exception:
                pass
        if self.popen.poll() is None:
            # 没有可用实现（或实现杀不动）时按平台兜底：整个进程树。
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/T", "/F", "/PID",
                                    str(self.popen.pid)],
                                   capture_output=True, timeout=20)
                else:
                    os.killpg(self.popen.pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                self.popen.kill()
            except Exception:
                pass

    def close(self, close_stdout: bool = True) -> None:
        """收掉实现持有的资源并关 stdout；任何一步出错都不往外抛。

        ``close_stdout=False``：读日志的线程已经放弃等这条管道（还有进程占着
        写端），它读到头时自己关；这里就不再起一个线程陪它一起卡着。
        """
        if self._impl is not None:
            try:
                self._impl.close()
            except Exception:
                pass
        try:
            if self.popen.poll() is None:
                self.popen.kill()
                self.popen.wait(timeout=10)
        except Exception:
            pass
        stream = self.popen.stdout
        if stream is not None and close_stdout:
            # 还有进程（脱离了进程组、没被杀掉的后代）占着管道的写端时，读日志
            # 的线程卡在 read 里并握着缓冲对象的锁，close() 会一直等它——任务
            # 就挂在收尾上了。放到后台线程里关，等一小会儿就走；管道读到头之后
            # 那个线程自己把它关掉。
            try:
                closer = threading.Thread(target=_close_quietly, args=(stream,),
                                          daemon=True,
                                          name=f"close-stdout-{self.job_id}")
                closer.start()
                closer.join(timeout=STDOUT_CLOSE_SECONDS)
            except Exception:
                # 起不了线程（线程数到了上限）：不关了，对象回收时会关。close()
                # 在任务收尾的 finally 里被调用，不能往外抛。
                pass


def _close_quietly(stream) -> None:
    try:
        stream.close()
    except Exception:
        pass
