"""起别的程序时用哪一个文件、在哪个目录里起。

合并时的当前目录常常是别人的仓库，里面的文件不能被当成程序执行，所以程序一律用完整路径起，也不从当前目录找。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

# 包所在的上级目录。起客户端的命令行时用它当工作目录：不用用户的仓库，客户端会再按名字起别的程序；
# 也不用临时目录，Windows 上客户端带出来的辅助进程会占着它几秒，删不掉
HOME = Path(__file__).resolve().parents[1]


def on_path(name: str) -> str | None:
    """在 PATH 里找可执行文件，返回完整路径，只认 PATH 里写成绝对路径的项。
    不交给系统按名字找：Windows 会先看当前目录；PATH 里空的一项在 macOS 和 Linux 上也等于当前目录。"""
    for folder in os.environ.get("PATH", os.defpath).split(os.pathsep):
        folder = folder.strip('"')
        if os.path.isabs(folder) and (found := shutil.which(os.path.join(folder, name))):
            return found
    return None
