# Windows 上实测过什么

2026-12-25 在一台 Windows 11 上人工实测过不带客户端的部分。那台机器没有装嘉立创EDA客户端，所有合并都加了 `--no-verify`，**带客户端的复验在 Windows 上一项都没有测过**。另外，每次推送 GitHub Actions 会在 Windows 上用 Python 3.12 到 3.14 跑离线测试（[offline-tests.yml](../.github/workflows/offline-tests.yml)）。

## 环境

| 项 | 实际 |
|---|---|
| 系统 | Windows 11 家庭版 x64，系统代码页 936（GBK） |
| Python、Git | Python 3.12.7；Git for Windows 2.50.0，系统级 `core.autocrlf=true` |
| 版本 | 0.8.1（`02e6684`）；「发现并修复」两项的复测用 `10c08b5` |
| 客户端 | 没有装，`LCEDA_CLI` 指向不存在的路径 |
| 怎么跑 | 远程用 PowerShell 和 cmd.exe 执行，看的是输出的字节；没有在真实的窗口里看过显示 |
| 对照 | 同一批用例在 macOS 上用同一份代码跑一遍，逐文件比较 |

## 结果

| 项 | 结果 |
|---|---|
| 单元测试 `python -m unittest discover -s tests` | 434 项通过，跳过 19；同一版本在 macOS 上跳过 10，都是没有拉取公开工程。多跳过的 9 项里，7 项用的假客户端是 Windows 不能直接运行的脚本（后来改了，见下），1 项只在 macOS 上有意义，1 项查的是中断信号，Windows 上取消不经过它。用时约 19 分钟（1110 秒；又跑一次 1148 秒，那次公开工程正在拉取），同一版本在 macOS 上、同样没有拉取公开工程时约 2 分钟；慢在哪里没有查 |
| `examples/cases.py` 生成 10 个用例 | 50 个工程文件与 macOS 上生成的逐字节相同 |
| 10 个用例 `merge --no-verify --json --resolve-template --draw` | 退出码与 macOS 一致（5 个是 0，5 个是 1），写出的 35 个工程文件逐字节相同。报告、裁决文件和示意图当时按 CRLF 换行写出：去掉 `\r` 以后，裁决文件和示意图与 macOS 相同，报告只差路径。后来改成一律按 LF 写，见下 |
| MCP 入口 `eprj3-merge mcp` | `initialize`、`tools/list`（4 个工具）正常；`merge_projects` 加 `verify: false` 写出的 5 个文件与命令行的结果逐字节相同；有冲突时返回退出码 1 和冲突列表；`verify: true` 时返回退出码 4「找不到客户端」 |
| Git 策略 `git merge -s eprj3 -X no-verify`（有 `.gitattributes`） | 没有冲突时生成合并提交，工程文件正确；有冲突时 Git 退出码 2，HEAD 不变，写出裁决文件，填好后加 `-X resolve=` 合并成功 |
| 不加 `.gitattributes`，`core.autocrlf=true` | 合并提交里的工程文件字节正确，工作区的副本被 Git 换成了 CRLF，和 [git.md](git.md) 写的一致 |
| `eprj3-merge git-merge` | 生成合并提交；有冲突时退出码 1，工作区和暂存区没有动 |
| 中文、带空格的路径 | 报告、裁决文件、示意图都写出；屏幕上的路径和下一步命令都用双引号包住 |
| 裁决文件的编码 | 带 BOM 的 UTF-8 和 UTF-16 都认，各自按填的裁决合出对应的结果 |
| 就地合并（`--out` 就是 ours 的目录） | 成功，目录里没有多出文件 |
| `roundtrip`、`inspect` | 案例工程 roundtrip 5 个文件、975 条记录，不一致 0 |
| `doctor`，没有客户端 | 退出码 4，写明没有找到客户端和两种修法 |
| 离线档验收 `scripts/acceptance.py`（公开工程和提交历史已拉取） | 通过 21，要客户端 12，没跑成 2。没跑成的两行就是上面在 Windows 上跳过的测试；其余各行的数字与 macOS 入库的[离线档记录](acceptance/offline.md)一致。用时约 67 分钟 |
| `scripts/fetch_projects.py --history` | 那台机器的 Git 全局配置把 https 地址改写成了 SSH，第一次有 3 份历史没取到；不用全局配置再运行，全部取到。后来脚本改成不受这类改写影响，见下 |

## 在 Windows 上发现并修复的

### 打印的 Git 下一步命令在 cmd.exe 里跑不通

0.8.1 用 Git 策略合并遇到冲突时，打印的下一步命令是 `git merge -s eprj3 -X no-verify -X 'resolve=…' theirs`。cmd.exe 不把单引号当引号：原样运行时 Git 说参数不认识；路径带空格时，参数还会被拆成两个。`10c08b5` 起，Windows 上按 cmd.exe 和 PowerShell 都认的规则加双引号。

复现：仓库按 [git.md](git.md) 配好策略，放在带空格和括号的目录里，对方分支叫 `feature(甲)`，在 cmd.exe 里运行：

```bat
git merge -s eprj3 -X no-verify -X "resolve-template=D:\合并 (测试)\裁决 (1).json" "feature(甲)"
```

有冲突，Git 退出码 2，打印出下一步命令。填好裁决文件，把这条命令原样粘进 cmd.exe：`10c08b5` 上打印的是 `git merge -s eprj3 -X no-verify -X "resolve=D:\合并 (测试)\裁决 (1).json" "feature(甲)"`，退出码 0，生成合并提交；0.8.1 上用单引号，合并没有发生。

### 文件被别的程序开着时，就地合并留下临时文件，提示也不对

0.8.1 上，ours 的一个工程文件被别的程序以只读共享方式开着时，就地合并退出码 2，提示「没有权限读写 ….eprj3-merge.tmp」，目录里留下这个临时文件。Windows 上「文件正被另一个程序使用」也算权限错误，所以提示会把人引去查权限。`10c08b5` 起换不掉时提示「换不掉（另一个程序正在使用此文件…）。输出目录里的文件都没有动过」，并请用户关掉那个程序再运行；已经换好的文件放回原样，不留临时文件。

复现：在 PowerShell 里先占住 ours 的 PCB，再就地合并，最后松开：

```powershell
$f = [IO.File]::Open("$PWD\ours\pcb\PCB1.epcb2", [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
eprj3-merge merge --base base --ours ours --theirs theirs --out ours --no-verify
$f.Close()
```

`10c08b5` 上退出码 2，目录里的文件逐字节不变，没有临时文件；有两个文件要换、第二个被占住时，第一个也放回了原样。松开以后再运行，合并成功。

## 之后又改的，还没在 Windows 上人工复测

下面几项是根据这次实测改的。每一项都有离线测试，GitHub Actions 每次推送在 Windows 上跑；还没有在那台 Windows 机器上人工复测。

- 报告、裁决文件、示意图一律按 LF 换行写出，同一输入在 Windows 和 macOS 上写出同一串字节。
- Git Bash 的窗口按 UTF-8 显示，Python 却按系统编码（GBK）往里写；看到 Git Bash 设的环境变量 `MSYSTEM` 或者 `TERM_PROGRAM=mintty` 时改用 UTF-8。
- 工程文件被别的程序独占打开（连读都不让）或者锁住一段时，读那一步也提示「正被别的程序占用」，指向那个文件；以前分别说「没有权限读写」和只有一句「Permission denied」。
- 一键验收起的子进程按父进程标准错误的编码写，同一个窗口或日志文件里只有一种编码。
- `fetch_projects.py` 不受 Git 配置里 `url.*.insteadOf` 改写的影响；还是取不到时，提示可以设 `GIT_CONFIG_GLOBAL=NUL`（macOS 和 Linux 上是 `/dev/null`），不用自己的全局 Git 配置再试。
- 测试用的假客户端改成 Python 写的，Windows 上用一个 `.cmd` 启动它。护栏的 5 项测试和 MCP 取消的 2 项测试在 Windows 上也跑了；「宿主忽略中断信号时取消仍然生效」那一项 Windows 上仍然跳过，因为 Windows 上取消是直接结束做合并的进程，不经过中断信号。

## 没有测过的

- 带客户端的一切：复验、`doctor` 连客户端、编辑器测试、完整档验收。客户端开着工程时会不会锁住工程文件，也没有测过。
- 真实窗口里的显示：cmd、PowerShell 5 和 7、Windows Terminal、VS Code 终端、Git Bash 都没有看过。
- 用户自己的真实工程；`trials/` 下的 Agent 实测。
