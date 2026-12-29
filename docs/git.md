# 在 Git 仓库里合并两个分支

共同基线不用自己找，也不用把三份工程导出来。在仓库里切到要合进去的分支，然后：

```bash
eprj3-merge git-merge 对方分支
```

没有装成命令时，先设好 `PYTHONPATH` 和 `PYTHONSAFEPATH`（见 [README](../README.md#用你自己的工程)），再写成 `python3 -m eprj3_merge git-merge 对方分支`。当前分支是 ours，对方是 theirs。选项和 `merge` 相同，另有 `-m` 写提交说明、`--base` 指定共同基线。

## 先加上 `.gitattributes`

Windows 上 Git 默认（`core.autocrlf=true`）会在检出时把换行改成 CRLF。官方格式用的是 LF，工程文件应当按字节原样存取。在仓库根目录的 `.gitattributes` 里写上：

```gitattributes
*.eprj3 -text
*.esch2 -text
*.epcb2 -text
*.epan2 -text
*.ecfg -text
```

提交以后，已经检出的副本要重新检出一次才会换回来：确认没有未提交的改动，再运行 `git rm --cached -r -q .` 和 `git reset --hard`。不加这个文件，`git-merge` 也能正确合并，因为它读的是提交里的内容；受影响的是工作区里的文件和编辑器打开的那一份。

## 做了什么

1. 从提交里直接读出共同基线、当前分支、对方分支三份工程，不经过检出，所以不受换行转换的影响。
2. 用同一套合并和复验处理工程目录。工程目录是放着 `.eprj3` 的那个目录，可以是仓库根目录，也可以在子目录里。
3. 工程目录以外的文件按整份取舍：只有一边改的取那一边，两边改得一样的照取，两边都改且不同的报冲突（`outside`）。工具不合并它们的内容，要先在一个分支上改成一致。
4. 全部通过后生成一个有两个父提交的合并提交，再让当前分支前进到它。提交说明里写着有没有复验、按裁决处理了哪几处。

**前三步只读仓库，加上往对象库里存新内容；工作区、暂存区和分支只在第 4 步更新。** 有冲突、复验不过、客户端不可用时停在第 4 步之前，什么都没有动过，不需要 `git merge --abort`。看着报告写好裁决文件，再运行一次就行：

```bash
eprj3-merge git-merge 对方分支 --resolve-template resolve.json      # 写出待填的裁决文件，每处冲突一行
eprj3-merge git-merge 对方分支 --resolve resolve.json               # 填好以后
```

退出码和 `merge` 相同。

在 Git 仓库里用时，裁决文件建议放在仓库外面，或者把文件名加进 `.git/info/exclude`。放在工作区里，它是一个没有纳入版本库的文件：容易被 `git add -A` 一起提交；对方分支要是也提交过同名的文件，合并会因为「会被盖掉」而拒绝。

## 什么时候拒绝

退出码都是 2，仓库不变：

- 有没提交的改动，或者有一次没做完的合并、拣选或还原。
- 工作区里没有纳入版本库的文件，会被合并结果盖掉。
- 两边都改过的工程不止一个。一次只能合并一个。
- 一边改过工程，另一边把工程目录删除或移走了；或者两边各自新建了同一个目录的工程。
- 两个分支没有共同的历史，或者有不止一个共同基线（互相合并过）。后一种确认以后用 `--base` 写明，写的提交必须真的是两边共同的祖先。
- 工程文件存在 Git LFS 里，提交里只有指针。

只有一边改过工程时直接取那一边，不开编辑器复验，因为结果和那一边逐字节相同。当前分支没有新提交时直接快进，和 `git merge` 一样。

## 用 `git merge -s eprj3`

装成命令（`pip install .`）以后，`PATH` 上会多一个 `git-merge-eprj3`，Git 把它认作一种合并策略：

```bash
git merge -s eprj3 对方分支
git merge -s eprj3 -X resolve-template=resolve.json 对方分支
git merge -s eprj3 -X resolve=resolve.json -X renumber 对方分支
```

`-X` 后面写的就是上面那些选项，去掉开头的 `--`。合并和复验是同一套代码，提交由 Git 生成，所以 `--no-commit`、提交前的钩子、`git merge --abort` 都照常。

提交说明也由 Git 生成，**里面不写有没有复验**，加了 `-X no-verify` 时从历史里看不出来；想留下记录，就用 `-m` 自己写上，或者改用 `eprj3-merge git-merge`。

有冲突或复验不过时，Git 会恢复到合并之前，退出码不是 0，提示「Merge with strategy eprj3 failed」。这里不会像文本合并那样停在合并到一半：冲突没有写进文件，停下来的话，接着一个 `git commit` 就会把对方的改动悄悄丢掉。

当前分支没有新提交时，Git 会直接快进，不调用策略，也就不检查认领范围；加上 `--no-ff` 就会检查。

不需要也不建议把它设成默认策略；本工具不改任何 Git 配置。

## 仓库自己的钩子和配置

合并要更新工作区和分支，这几步由 Git 做，所以和自己敲 `git merge` 一样，会运行这个仓库 `.git` 里的东西：`post-merge`、`reference-transaction`、`post-index-change` 这些钩子，`.gitattributes` 指到的过滤器（Git LFS 就是这样工作的），还有 `core.fsmonitor`。工具不替你关掉它们。越界自查（`scope`）只读提交里的内容，实测一个都不触发。

普通的 `git clone` 不会带来这些：钩子和配置在 `.git` 里，不在提交里。但是别人直接给的、带 `.git` 的文件夹或压缩包会带来。这种仓库先重新克隆一份再合并：

```bash
git clone 别人给的文件夹 干净的副本
```

也可以不用 Git，把几份工程目录交给 `merge`。

另有一种是普通克隆也能带来的：仓库的某个目录本身就是一个裸仓库，在那里运行 Git，会执行它配置里写的命令。0.9.4 起，工具调用 Git 时不认这种仓库（`safe.bareRepository=explicit`，Git 2.38 起才有），`git merge -s eprj3` 是你自己运行的 Git，管不到。

## 没有测过的和做不到的

- 网页上的合并按钮（GitHub、Gitee 等）不会运行本地的策略。
- 图形界面的 Git 客户端没有测过。
- `eprj3-merge git-merge` 自己生成提交，不运行 `pre-merge-commit`、`commit-msg` 一类的钩子；要用钩子就走 `git merge -s eprj3`。
- 一次合并多个分支（章鱼合并）、变基和拣选（`rebase`、`cherry-pick`）不支持。
- 实测的是 Git 2.55。
