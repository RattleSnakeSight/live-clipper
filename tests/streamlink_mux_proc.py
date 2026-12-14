"""Windows capture stand-in. Exercise Streamlink's own FFmpeg launch with in-memory test media."""

import ctypes
import io
import os
import subprocess
import threading
from types import SimpleNamespace

from streamlink.stream.ffmpegmux import FFMPEGMuxer

from live_clipper.proc import BACKGROUND


def media(source, codec):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-c", codec, "-threads", "1",
         "-f", "mpegts", "pipe:1"],
        capture_output=True, check=True, timeout=10, **BACKGROUND,
    ).stdout


connected = threading.Event()
release = threading.Event()


class Video(io.BytesIO):
    def read(self, size=-1):
        # The copy thread reads only after FFmpeg opens the pipe. Hold it there while
        # checking console membership, before a short synthetic input can finish.
        connected.set()
        release.wait(10)
        return super().read(size)


def main():
    video = Video(media("testsrc2=s=160x96:r=12:d=2", "mpeg2video"))
    audio = io.BytesIO(media("sine=frequency=440:duration=2", "mp2"))
    session = SimpleNamespace(options={"stream-timeout": 2})
    with FFMPEGMuxer(session, video, audio, format="mpegts").open() as mux:
        try:
            assert connected.wait(10)
            kernel = ctypes.windll.kernel32
            kernel.GetConsoleWindow.restype = ctypes.c_void_p
            ids = (ctypes.c_ulong * 64)()
            count = kernel.GetConsoleProcessList(ids, len(ids))
            assert os.getpid() in ids[:count] and mux.process.pid in ids[:count]
            assert not ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(kernel.GetConsoleWindow()))
        finally:
            release.set()
        assert mux.read().startswith(b"\x47")
        assert mux.process.wait(5) == 0
        mux.process.stdin.close()
    print("mux complete")


if __name__ == "__main__":
    main()
