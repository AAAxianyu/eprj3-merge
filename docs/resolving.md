# 冲突裁决文件

合并遇到冲突时不写出文件，但会给每一处冲突一个标识。把决定写进一个 JSON 文件，用 `--resolve` 带上它重新合并就行，不用回去改输入。人和 Agent 用的是同一个入口。

用 [README](../README.md) 里的那个用例走一遍：

```bash
python3 examples/cases.py same-field demo
python3 -m eprj3_merge merge --base demo/base --ours demo/ours --theirs demo/theirs --out demo/out
```

退出码是 1，报告里写着：

```
  1. R3 的 Name 的 value
     sch/Schematic1/02_指示与输出.esch2
     两边改成了不同的值
     base   1k
     ours   10k
     theirs 4.7k
     标识：field-74c3527922，可裁决为 ours / theirs / base
```

标识不用自己抄。报告末尾给出了下一步的命令，就是同一条命令加上 `--resolve-template`：

```bash
python3 -m eprj3_merge merge --base demo/base --ours demo/ours --theirs demo/theirs --out demo/out --resolve-template resolve.json
```

它照样报冲突，另外写出 `resolve.json`，能裁决的冲突每处一行，值空着：

```json
{
  "field-74c3527922": ""
}
```

把空着的值填成那一处「可裁决为」里的一种，例如 `"theirs"`，再照新报告末尾的命令运行：

```bash
python3 -m eprj3_merge merge --base demo/base --ours demo/ours --theirs demo/theirs --out demo/out --resolve resolve.json
```

- **空着的等于没有决定**，照旧报冲突，并写明可以填什么。所以可以先填有把握的几处。
- 改过输入、或者复验又报出新的冲突时，把两个选项写成同一个文件：`--resolve resolve.json --resolve-template resolve.json`。填过的保留，新出现的补上空行。
- 待填的文件只写到新文件、空文件、还没有填过的旧模板，或者 `--resolve` 指的那个文件上。指到别的文件上时退出码是 2，那个文件不变。
- 文件存成 UTF-8；Windows 上记事本或 PowerShell 存成的带 BOM 的 UTF-8、UTF-16 也认。
- 也可以自己从头写，格式就是上面这样。JSON 报告里的 `resolve_template` 是同样的内容。
- 在 Git 仓库里用时，裁决文件建议放在仓库外面，或者把文件名加进 `.git/info/exclude`。放在工作区里，它是一个没有纳入版本库的文件：容易被 `git add -A` 一起提交；对方分支要是也提交过同名的文件，合并会因为「会被盖掉」而拒绝。

## 看冲突在板上哪里

有冲突时不写出文件，没法在编辑器里打开看。加上 `--draw 目录`，PCB 上有坐标的冲突会各画一张 SVG，用浏览器就能打开：

```bash
python3 examples/cases.py crossing demo3
python3 -m eprj3_merge merge --base demo3/base --ours demo3/ours --theirs demo3/theirs --out demo3/out --draw 图
```

- 画三种：走线或过孔碰到一起（`overlap`）、器件叠在一起（`placement`），以及复验报出的新增 DRC 违例，最多画前 20 条。别的冲突没有坐标，不画。复验里没有坐标的问题（多出的飞线、编辑器只说「网表对不上」而没有给位置的违例）画不了图，在标准错误里说一句。
- 两边的对象各用一种颜色，红圈是报告里写的坐标，右上角的小图标出这是板上哪一块。通孔焊盘和过孔的孔只画轮廓，不盖住伸进孔里的东西；违例写的就是孔时，孔用那一边的颜色、半透明、画在最上面，它外面的铜是灰的。两边的器件几乎完全叠在一起时，后列出的那个只画虚线轮廓，图例里也写「虚线」。
- **是按文件里的坐标画的示意，不是编辑器截图**，也不参与任何判定。画的是两边合起来的样子，所以和单独打开某一边的工程比，会多出另一边的改动、少掉被另一边删掉的东西。只画冲突所在的铜层上的走线、焊盘、元件外形，以及过孔、通孔焊盘和板框；别的铜层、铺铜、填充、丝印没有画。参与冲突的对象有一个画不出来（例如铺铜），那一张就不画，在标准错误里说一句。
- 目录不能在工程目录里面。已经有的文件，只有本工具以前画的才会重画，别的不动；以前画的图不会自动删掉，以报告里列出的为准。
- 报告里每处冲突下面写着对应的图，JSON 里在 `drawings`。
- 和编辑器对照过：自带的 `crossing`、`stacked-parts` 两例，用官方客户端打开两边的工程，在示意图的同一范围里取画布渲染图，位置一致，见 [crossing](images/crossing-vs-editor.png)、[stacked-parts](images/stacked-parts-vs-editor.png)。编辑器图里的浅色矩形和小圆是编辑器按示意图的坐标自己画的。

## 可以写什么

| 写法 | 意思 | 用于 |
|---|---|---|
| `ours`、`theirs` | 这一处以这一边为准，放弃另一边的改动 | 字段、记录、整份文件、库文档、走线相交等 |
| `base` | 两边的改动都不要，恢复成基线 | 同上 |
| `accept` | 确认是同一个网络 | 两边各自新建了同名网络（`same-new-net`），两个已有的网络改成了同一个名字（`net-join`） |
| `accept` | 确认就这样放 | 两边摆放的器件叠在一起（`placement`），例如模块有意架在小器件上方 |
| `accept` | 放行 | 改到了自己的认领范围外面（`scope`，见 [claims.md](claims.md)） |
| `stay` | 新接的引脚就该留在原网络 | 一边把引脚挪走、另一边往原网络上接新引脚 |
| `follow` | 新接的引脚该跟去挪去的网络 | 同上。工具不会替你改接，文件里没有这样接就仍然不通过 |

每一处能写哪几种，看报告里的「可裁决为」，或者 JSON 里的 `choices`：

- 位号重复只能写 `ours`：保留 ours 的位号，把 theirs 的改号，和 `--renumber` 对这一处的效果相同。
- 一边删掉或改名、另一边又用到它（`reference`），只能写删掉或改名的那一边，意思是放弃另一边新接上来的那段连接。要保留新接的连接，得先在输入里改接。
- 器件叠在一起（`placement`）或者摆成了不同的样子时取一边，只取器件的摆法和它的文字的位置，别的改动照常合并。只有落选的那一边才有的新器件整个去掉。落选的一边为它改过的走线不会跟着放弃，可能有一端悬空，报告里会提示。
- 两条默认规则（`rule-default`）取一边，只定哪一条是默认，两条规则都留着。
- 越界的改动（`scope`）写 `base` 时，只有越界的那一边在这个对象上退回基线，另一边对它的改动照常合并。
- `choices` 是空的，裁决解决不了，例如两边新建的文件同名，要改其中一份输入。

## 规则

- **标识随内容走。** 同样的三份输入，每次得到同样的标识。冲突的内容变了，标识就变，旧的裁决不会套到新的冲突上。
- **对不上就拒绝。** 标识在这次的冲突里找不到，或者写了不适用的裁决，退出码是 2，不写出文件。
- **裁决不放松检查。** 取 ours、theirs、base 的做法，是把落选的一边在这一处改成与选中的一致，再从头合并，后面的检查和复验照常。例如两段走线相交时只取一边，另一边被放弃的那一段可能让网络断开，复验会报多了飞线，仍然不写出。
- **对象整个取舍。** 一边删掉器件、另一边改了它，取改了的那一边时，器件的属性和焊盘网络一起恢复；取删掉的那一边时一起删除。同一个器件有几处冲突，裁决一处就够。
- **互相矛盾就拒绝。** 例如一段走线和对方两段走线都相交，一条裁决要留下它，另一条要放弃它，退出码是 2。
- **可以分几次写。** 没有写、或者空着的冲突照旧报出来。`net-split`、`net-join` 有时要等复验才发现，会在复验那一步给出标识。
- 报告里单列「按裁决文件处理」一节，写明每一处取了什么、放弃了哪些改动。

## 冲突的种类

JSON 报告里 `conflicts` 和 `confirm` 的每一条都有 `id`、`kind`、`where`、`what`、`detail`、`choices`。报告的其他字段见 [report.md](report.md)。

`detail` 里写的是 ours 和 theirs；终端里的报告在给了 `--ours-as`、`--theirs-as` 时写成「甲（ours）」「乙（theirs）」。

| `kind` | 含义 | 另外给出 |
|---|---|---|
| `field` | 同一个字段改成了不同的值 | `record`、`field`、三份的值 |
| `delete-modify` | 一边删，一边改 | `record`、三份的内容 |
| `both-added` | 两边新增的记录标识相同、内容不同 | `record`、两边不同的字段 |
| `file`、`library` | 面板等不做内部合并的文件，或内嵌的符号、封装，两边都改了 | |
| `designator` | 位号重复 | 改号命令见 `renumber_command` |
| `reference` | 用到了另一边已经删掉或改名的东西 | `record`、`field` |
| `overlap` | 两边的走线或过孔在同一层碰到一起，网络不同 | `layers`、`x`、`y`、`nets`、`records`、`from` |
| `placement` | 两边各自摆放的器件叠在一起 | `touching`（`pads` 或 `outlines`）、`designators`、`records`、`from`、`places`（每一对的层、坐标和焊盘） |
| `rule-default` | 同一类设计规则合出来不是一条默认 | `rule`、`defaults` |
| `net-split` | 一边把几个引脚一起挪到新网络，或者把原来的引脚全挪走，另一边同时往原网络上接新引脚 | `net`、`new_net`、`moved_by`、`moved`、`attached_by`、`attached`；`listed` 说明列的是引脚还是标签 |
| `net-join` | 两边把基线里不同的网络改成了同一个新名字 | `net`、`old_nets`、`scope`、`pins`。`pins` 同下 |
| `same-new-net` | 两边各自新建了同名网络；或者一边在原理图上、另一边在 PCB 上把网络改成了同一个名字（`where` 是 `原理图与 PCB`） | `net`、`places`、`pins`。`pins` 要等编辑器给出网表，没有复验时是 `null`。`原理图与 PCB` 那种只有复验时才有，`places` 每项是哪一边（`side`）、改在哪里（`view`）、原来的网络（`old`，空字符串是原来没有接）和引脚（`pins`） |
| `scope` | 改到了自己的认领范围外面 | `side`、`person`、`owners`（属于谁，空的是没有人认领）、`at`（坐标，设置和整份文档是 `null`）、`page` |
| `outside` | Git 仓库里，工程目录以外的文件两边都改了 | |

`same-new-net` 默认在 `confirm` 里，不拦；加 `--strict` 时在 `conflicts` 里。两种情况标识相同。
