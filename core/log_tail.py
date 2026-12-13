# -*- coding: utf-8 -*-
"""有界读取日志尾部：从打开的文件取快照，不依赖可能失效的路径 stat。"""
import os


def read_log_tail(path, max_bytes: int) -> str:
    limit = max(0, int(max_bytes))
    if not limit:
        return ""
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            end = stream.tell()
            stream.seek(max(0, end - limit))
            data = stream.read(min(end, limit))
    except FileNotFoundError:
        return ""
    return data.decode("utf-8", errors="replace")
