# 在编辑器里改动

嘉立创EDA专业版客户端可以由程序打开工程、执行脚本。有两条路，做的是同样的事。

## 经官方 MCP 服务（接了就用这条）

客户端能当 MCP 服务用（`LCEDA-Pro --mcp stdio`），工具是 `help`、`discover`、`call`；服务叫什么名字由宿主的配置决定。`call` 的参数是 `path` 和 `input`，结果在 `data` 里：

| 顺序 | `path` | `input` |
|---|---|---|
| 1 | `open` | `{"path": "/绝对路径/我的副本/工程.eprj3", "headless": true}` |
| 2 | `invoke` | `{"session": "会话标识", "code": "脚本全文", "args": {"page": "图页或PCB的uuid", "part": "R1", "value": "12k"}, "timeout": 120000}` |
| 3 | `session.close` | `{"session": "会话标识", "destroy": true}` |

会话标识是 `open` 返回的 `data.sessionId`。脚本直接写在 `code` 里。

## 经 shell（没有接官方 MCP 服务，并且用户同意时）

先问用户允不允许用 shell 运行客户端，同意了才用这条路。宿主拒绝了、或者没有人能回答时，不要用，停下来，见 SKILL.md 第 2 步。

macOS 上客户端在 `/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro`；别处看环境变量 `LCEDA_CLI`，或者 `PATH` 里的 `lceda-pro`。路径里有括号，要加引号。

```bash
export TMPDIR="$(getconf DARWIN_USER_TEMP_DIR)"
LCEDA="/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro"
"$LCEDA" open --path "/绝对路径/我的副本/工程.eprj3" --headless true
"$LCEDA" invoke --session 会话标识 --timeout 120000 --args '{"page": "图页或PCB的uuid", "part": "R1", "value": "12k"}' --code-file edit.js
"$LCEDA" session close --session 会话标识 --destroy true
```

- 第一行只有 macOS 需要，每次新开 shell 都要写。CLI 靠 `TMPDIR` 找正开着的客户端，有的宿主会换掉它，这时 CLI 会另起一个用不了的客户端，报 `BRIDGE_NOT_READY`。
- 会话标识是 `open` 返回的 `value.sessionId`。`--headless true` 不弹窗口。

## 两条路都要注意

- 每次调用都返回一个 JSON。`ok: true` 只说明代码跑完了，没有说明改动生效，所以脚本里要自己重新读一遍，不对就 `throw`。
- 图页和 PCB 的 `uuid` 用 `inspect_project` 查。
- 不管成败，最后都要关掉自己打开的会话，而且只关这一个。
- 改完以后再用 `inspect_project` 或 `check_scope` 看磁盘上的文件，确认已经保存。
- `SESSION_DEAD`、`REQUEST_TIMEOUT` 是客户端不稳定。关掉这个会话，先看磁盘上改了没有，再决定要不要重做，不要直接重跑脚本。

## 脚本

脚本是一段异步函数体，`__CLI__.args` 是 `args` 传进来的对象。把「公共部分」放在最前面，后面接一段具体的改动。

公共部分：

```js
const args = __CLI__.args;
const sleep = ms => new Promise(done => setTimeout(done, ms));
// 打开一份文档。工程刚打开时还没有就绪，要先等；文档刚打开时第一次读取可能是空的，所以下面的读取都要重试
async function show(uuid) {
  for (let i = 0; !await eda.dmt_Project.waitForReady(); i++) {     // 头一两秒会直接返回 false
    if (i > 60) throw new Error('工程没有就绪');
    await sleep(500);
  }
  const tab = await eda.dmt_EditorControl.openDocument(uuid);
  if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab, 60000)) throw new Error('打不开 ' + uuid);
  await eda.dmt_EditorControl.activateDocument(tab);
}
async function until(what, read) {
  for (let i = 0; i < 20; i++) {
    const got = await read();
    if (got && got.length) return got;
    await sleep(500);
  }
  throw new Error('一直读不到 ' + what);
}
// 保存以后等一会儿，让文件写完
async function save(module) {
  await sleep(1000);
  if (!await module.save()) throw new Error('没有保存');
  await sleep(1500);
}
```

改一个器件的值（图页）。`args`：`page`、`part`、`value`

```js
await show(args.page);
const read = async () => (await eda.sch_PrimitiveComponent.getAll() || []).filter(c => c.getState_Designator() === args.part);
const [part] = await until(args.part, read);
const tags = () => until('属性', async () => eda.sch_PrimitiveAttribute.get(await eda.sch_PrimitiveAttribute.getAllPrimitiveId(part.getState_PrimitiveId())));
const pick = (all, key) => all.find(a => a.getState_Key() === key);
const all = await tags();
const name = pick(all, 'Name')?.getState_Value() || '';
const key = name.startsWith('=') ? /^=\{([^{}]+)\}$/.exec(name)?.[1] : 'Name';     // 「={Value}」是引用，真正的值在 Value 里
const tag = key && pick(all, key);
if (!tag) throw new Error('不知道该改哪一条属性：Name 是 ' + name);
await eda.sch_PrimitiveAttribute.modify(tag.getState_PrimitiveId(), {value: args.value});
await save(eda.sch_Document);
const now = pick(await tags(), key).getState_Value();
if (now !== args.value) throw new Error('没有改成：' + now);
return {part: args.part, key, value: now};
```

`sch_PrimitiveAttribute` 的这几个方法在官方文档里标着 beta，换了客户端版本可能会变。脚本改完会重新读一遍，值不对就报错。

改值不要用 `sch_PrimitiveComponent.modify`：它会把整个器件重写一遍，挪动位号和值的文字、多出几条属性，还可能清空写明的封装。

挪动、旋转器件，或者翻到另一面（PCB）。`args`：`page`、`part`、`to`，`to` 里写要改的几项：`x`、`y`、`rotation`、`layer`（1 顶层，2 底层）

```js
await show(args.page);
const read = async () => (await eda.pcb_PrimitiveComponent.getAll() || []).filter(c => c.getState_Designator() === args.part);
const [part] = await until(args.part, read);
await eda.pcb_PrimitiveComponent.modify(part.getState_PrimitiveId(), args.to);
await save(eda.pcb_Document);
const [now] = await until(args.part, read);
const at = {x: now.getState_X(), y: now.getState_Y(), rotation: now.getState_Rotation(), layer: now.getState_Layer()};
for (const key in args.to) if (Math.abs(at[key] - args.to[key]) > 0.01) throw new Error('没有改成：' + JSON.stringify(at));
return at;
```

挪动器件不会带着走线一起走，原来接在焊盘上的走线要自己补画或重画。

画一段走线（PCB）。`args`：`page`、`net`、`layer`、`from`、`to`、`width`，坐标和线宽的单位是 mil

```js
await show(args.page);
await until('器件', () => eda.pcb_PrimitiveComponent.getAll());
const line = await eda.pcb_PrimitiveLine.create(args.net, args.layer, ...args.from, ...args.to, args.width);
if (!line) throw new Error('没有画上');
await save(eda.pcb_Document);
const [now] = await until('新画的走线', async () => (await eda.pcb_PrimitiveLine.getAll(args.net) || []).filter(l => l.getState_PrimitiveId() === line.getState_PrimitiveId()));
return {net: now.getState_Net(), from: [now.getState_StartX(), now.getState_StartY()], to: [now.getState_EndX(), now.getState_EndY()]};
```

改网络名（图页）。同一个网络在别的图页上也有时，每张图页都要改。`args`：`pages`、`old`、`new`

```js
let count = 0;
for (const page of args.pages) {
  await show(page);
  const wires = await until('网络 ' + args.old, async () => (await eda.sch_PrimitiveWire.getAll() || []).filter(w => w.getState_Net() === args.old));
  for (const wire of wires) await eda.sch_PrimitiveWire.modify(wire.getState_PrimitiveId(), {net: args.new}), count++;
  await save(eda.sch_Document);
}
return count;
```

别的改动先查接口再写。经 MCP：`call` 的 `path` 写 `doc.api`，`input` 写 `{"search": "关键词"}` 找方法，写 `{"className": "PCB_PrimitiveVia", "methodName": "create"}` 看参数和例子。经 shell：`doc api --search 关键词`，`doc api --class-name PCB_PrimitiveVia --method-name create`。
