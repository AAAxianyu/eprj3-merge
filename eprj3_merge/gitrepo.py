"""在 Git 仓库里合并两个分支上的同一个工程。

三份内容都直接从提交里读，结果也先写成 Git 的对象，最后一步才更新工作区。
所以在那之前无论停在哪里，工作区、暂存区和分支都没有动过，不需要恢复。
工程目录以外的文件按整份取舍：只有一边改的取那一边，两边都改的报冲突。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .merge import Conflict
from .programs import on_path
from .project import ASIDE, HalfWritten, Project
from .records import FormatError

FILES = ("100644", "100755")        # 普通文件；符号链接和子模块不进工程，按整份取舍


class GitError(FormatError):
    """仓库的状态不允许合并，或者 git 命令失败。"""


@dataclass
class Entry:
    mode: str
    sha: str


Tree = dict[str, Entry]


def program() -> str:
    if found := on_path("git.exe" if os.name == "nt" else "git"):
        return found
    raise GitError("找不到 git，请装上 Git，并让它所在的目录在 PATH 里")


class Repo:
    def __init__(self, where: str | Path = "."):
        self.where = str(where)
        self.root = Path(self.text("rev-parse", "--show-toplevel"))
        self.where = str(self.root)

    def run(self, *args: str, stdin: bytes | None = None, env: dict | None = None, ok=(0,)) -> subprocess.CompletedProcess:
        # 工程目录本身可以同时是一个裸仓库，普通克隆就能带来，git 会认它，并执行它的配置里写的命令。
        # 这里只在有工作区的仓库里合并，用不着裸仓库；git 2.38 才有这一项，更早的会当作没看见
        command = [program(), "-c", "safe.bareRepository=explicit", "-C", self.where, *args]
        try:
            done = subprocess.run(command, input=stdin, capture_output=True, env={**os.environ, **(env or {})})
        except OSError as exc:
            raise GitError(f"运行 git 失败：{exc}") from None
        if done.returncode not in ok:
            said = (done.stderr or done.stdout).decode("utf-8", "replace").strip()
            raise GitError(f"git {args[0]} 失败：{said or f'退出码 {done.returncode}'}")
        return done

    def text(self, *args: str, **more) -> str:
        return self.run(*args, **more).stdout.decode("utf-8", "surrogateescape").strip()

    def commit(self, name: str) -> str:
        try:
            return self.text("rev-parse", "--verify", "--quiet", "--end-of-options", name + "^{commit}")
        except GitError:
            raise GitError(f"找不到分支或提交：{name}") from None

    def branch(self) -> str | None:
        """当前分支名；不在分支上时为 None。"""
        return self.text("symbolic-ref", "--quiet", "--short", "HEAD", ok=(0, 1)) or None

    def merge_base(self, ours: str, theirs: str, given: str | None = None) -> str:
        """共同基线。given 是用户写明的那一个，要真的是两边共同的祖先。"""
        if given:
            base = self.commit(given)
            if any(self.run("merge-base", "--is-ancestor", base, side, ok=(0, 1)).returncode for side in (ours, theirs)):
                raise GitError(f"{given} 不是两个分支共同的祖先，不能当共同基线")
            return base
        found = self.text("merge-base", "--all", ours, theirs, ok=(0, 1)).split()
        if not found:
            raise GitError("两个分支没有共同的历史，找不到共同基线")
        if len(found) > 1:
            raise GitError("两个分支有不止一个共同基线（互相合并过），选错会漏掉改动或恢复旧内容，工具不替你选；"
                           "确认以后用 --base 写明：" + "、".join(sha[:12] for sha in found))
        return found[0]

    def tree(self, commit: str) -> Tree:
        out = {}
        for line in self.run("ls-tree", "-r", "-z", "--full-tree", commit).stdout.split(b"\0"):
            if line:
                meta, name = line.split(b"\t", 1)
                mode, _, sha = meta.decode().split()
                out[name.decode("utf-8", "surrogateescape")] = Entry(mode, sha)
        return out

    def blobs(self, shas: list[str]) -> list[bytes]:
        """直接读提交里的内容，不经过检出时的换行转换。"""
        data = self.run("cat-file", "--batch", stdin="".join(s + "\n" for s in shas).encode()).stdout
        out, at = [], 0
        for _ in shas:
            end = data.index(b"\n", at)
            size = int(data[at:end].split()[2])
            out.append(data[end + 1:end + 1 + size])
            at = end + 1 + size + 1
        return out

    def store(self, data: bytes) -> str:
        return self.text("hash-object", "-w", "--stdin", stdin=data)

    def write_tree(self, tree: Tree) -> str:
        with tempfile.TemporaryDirectory(prefix="eprj3-merge-") as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            lines = b"".join(f"{e.mode} {e.sha}\t".encode() + name.encode("utf-8", "surrogateescape") + b"\0" for name, e in tree.items())
            self.run("update-index", "-z", "--add", "--index-info", stdin=lines, env=env)
            return self.text("write-tree", env=env)

    def project(self, tree: Tree, root: str, where: str) -> Project:
        files = {name: tree[name].sha for name in _inside(tree, root)}
        for name, data in zip(files, blobs := self.blobs(list(files.values()))):
            if data.startswith(b"version https://git-lfs.github.com/spec/"):
                raise GitError(f"{where} 的 {name} 存在 Git LFS 里，提交里只有指针，读不到内容")
        cut = len(root) + 1 if root else 0
        try:
            return Project.from_files({name[cut:]: data for name, data in zip(files, blobs)}, None, f"{where} 的 {root or '仓库根目录'}")
        except HalfWritten as exc:
            raise HalfWritten(f"{exc}。这是提交里的内容，恢复以后要重新提交，再合并；有问题的是共同基线时，用 --base 换一个更早的共同祖先") from None

    def check_clean(self) -> None:
        """没有做到一半的合并，也没有未提交的改动。没有纳入版本库的文件不管。"""
        for name, what, command in (("MERGE_HEAD", "合并", "merge"), ("CHERRY_PICK_HEAD", "拣选", "cherry-pick"), ("REVERT_HEAD", "还原", "revert")):
            if self.run("rev-parse", "--verify", "--quiet", name, ok=(0, 1)).returncode == 0:
                raise GitError(f"仓库里有一次没有做完的{what}，先用 git commit 做完，或者用 git {command} --abort 放弃")
        dirty = self.run("status", "--porcelain", "-z", "--untracked-files=no", "--ignore-submodules=dirty").stdout.split(b"\0")
        names = [d[3:].decode("utf-8", "replace") for d in dirty if d]
        if names:
            raise GitError(f"有没提交的改动，先提交或者用 git stash 收起来再合并：{'、'.join(names[:5])}"
                           + (f" 等 {len(names)} 个文件" if len(names) > 5 else ""))


def _roots(tree: Tree) -> set[str]:
    """有工程的目录。索引被挪到一边、还没放回来的也算，不然写到一半的工程会被当成删掉了。"""
    return {name.rpartition("/")[0] for name, e in tree.items() if name.endswith((".eprj3", ".eprj3" + ASIDE)) and e.mode in FILES}


def _inside(tree: Tree, root: str) -> list[str]:
    """工程目录里的普通文件；里面还套着别的工程时，套着的不算。"""
    inner = [r for r in _roots(tree) if r != root and (not root or r.startswith(root + "/"))]
    return [name for name, e in tree.items() if e.mode in FILES and (not root or name.startswith(root + "/"))
            and not any(name.startswith(r + "/") for r in inner)]


@dataclass
class Plan:
    """一次合并要做的事：哪个工程要交给合并引擎，其余文件取哪一边。"""
    trees: tuple[Tree, Tree, Tree]
    root: str | None                    # 要合并的工程目录，仓库根目录是空字符串；没有工程改动时为 None
    both: bool                          # 两边都改过这个工程
    rest: Tree = field(default_factory=dict)
    conflicts: list[Conflict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def plan(repo: Repo, commits: tuple[str, str, str]) -> Plan:
    trees = tuple(map(repo.tree, commits))
    base, ours, theirs = trees
    changed: dict[str, list[bool]] = {}
    for root in sorted(set.intersection(*map(_roots, trees))):
        before = {n: base[n] for n in _inside(base, root)}
        moved = [{n: t[n] for n in _inside(t, root)} != before for t in (ours, theirs)]
        if any(moved):
            changed[root] = moved
    for root in sorted(set.union(*map(_roots, trees)) - set.intersection(*map(_roots, trees))):
        before, *sides = ({n: t[n] for n in _inside(t, root)} if root in _roots(t) else {} for t in trees)
        if before not in sides and sides[0] != sides[1]:
            raise GitError(f"工程目录 {root or '（仓库根目录）'} " + ("一边改过，另一边删除或移走了；先在一个分支上统一它的位置并提交，再合并" if before
                           else "是两边各自新建的，内容不同，没有共同的起点，没法合并"))
    both = [root for root, moved in changed.items() if all(moved)]
    if len(both) > 1:
        raise GitError("两边都改过的工程不止一个，一次只能合并一个：" + "、".join(r or "仓库根目录" for r in both))
    root = both[0] if both else next(iter(changed)) if len(changed) == 1 else None
    out = Plan(trees, root, bool(both))
    others = [r for r in changed if r != root]
    if others:
        out.notes.append("另有工程只有一边改过，直接取那一边，没有检查：" + "、".join(r or "仓库根目录" for r in others))
    mine = set().union(*(_inside(t, root) for t in trees)) if root is not None else set()
    for name in sorted({*base, *ours, *theirs} - mine):
        b, o, t = (tree.get(name) for tree in trees)
        if o != t and b not in (o, t):
            shas = [e and f"{e.mode} {e.sha}" for e in (b, o, t)]
            out.conflicts.append(Conflict(
                "outside", name, name, "工程目录以外的文件，两边都改过，内容不同；本工具不合并它",
                hint="先在其中一个分支上把这个文件改成一致并提交，再重新合并", target=("outside", name), evidence=shas))
        kept = t if o == b else o
        if kept:
            out.rest[name] = kept
    return out


def merged_tree(repo: Repo, todo: Plan, project: Project | None) -> str:
    """合并结果写成 Git 的树，返回它的哈希。只往对象库里加东西。"""
    tree = dict(todo.rest)
    if project is not None:
        for rel, data in project.files().items():
            name = f"{todo.root}/{rel}" if todo.root else rel
            sha = blob_id(data, todo.trees)
            known = [e for t in todo.trees[1:] for e in [t.get(name)] if e]
            same = [e for e in known if e.sha == sha]
            tree[name] = same[0] if same else Entry(known[0].mode if known else FILES[0], repo.store(data))
    return repo.write_tree(tree)


def blob_id(data: bytes, trees: tuple[Tree, ...]) -> str:
    """git 给这份内容的标识，用来认出没变的文件；仓库可能用 SHA-1 或 SHA-256。"""
    wide = any(len(e.sha) == 64 for t in trees for e in list(t.values())[:1])
    return (hashlib.sha256 if wide else hashlib.sha1)(b"blob %d\0" % len(data) + data).hexdigest()


def blocked(repo: Repo, base: Tree, head: Tree, theirs: Tree) -> list[str]:
    """合并会新写出、而工作区里已经有同名文件（没有纳入版本库）的路径。提早发现，不用等复验做完。"""
    return [name for name in theirs if name not in head and name not in base and os.path.lexists(repo.root / name)]


def advance(repo: Repo, tree: str, parents: tuple[str, str], message: str) -> str:
    """生成合并提交，再让当前分支快进到它。快进由 git 自己做：会盖掉别的文件时它整个拒绝，什么都不动。"""
    sign = ["-S"] if repo.text("config", "--type=bool", "--default=false", "commit.gpgsign") == "true" else []
    commit = repo.text("commit-tree", *sign, tree, *(a for p in parents for a in ("-p", p)), "-F", "-", stdin=message.encode("utf-8"))
    repo.run("merge", "--ff-only", "--quiet", commit)
    return commit
