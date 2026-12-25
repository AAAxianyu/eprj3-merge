"""记录流的解析与写回（.esch2 / .epcb2 / .epan2 等同一格式的源文件）。

文件是一串记录，记录之间用 ``|`` 加换行分隔，最后一条记录之后没有分隔符::

    {"type":"LINE","ticket":7,"id":"16b7..."}||{"startX":1,...}|
    {"type":"LINE","ticket":9,"id":"77aa..."}|||        <- 载荷为空：该 id 已删除
    {"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"..."}

一个文件里有多个文档，各以 DOCHEAD 开头；ticket 和 id 都只在文档内有意义。
格式是日志式的：同一文档内同一 id 可以出现多行，ticket 大者生效（见 effective()）。

写回原则：没有改动过的记录输出读入时的原始文本，不重新序列化。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

SEP = "||"
END = "|\n"
END_CRLF = "|\r\n"      # 官方格式是 LF；Windows 上 Git 的 autocrlf 会把文件改成这样


class FormatError(ValueError):
    """源文件不符合记录流格式。"""


def text_of(raw: bytes, where) -> str:
    """人手写的设置文件（裁决、认领、策略）的文字。Windows PowerShell 5 用 > 写出来的是带 BOM 的 UTF-16，也认。
    没有 BOM 的 UTF-16 按 UTF-8 解也不报错，只是满篇零字节，后面的 JSON 报错让人摸不着头脑，所以先认出来。"""
    utf16 = raw[:2] in (b"\xff\xfe", b"\xfe\xff")
    try:
        if not utf16 and b"\x00" in raw:
            raise UnicodeDecodeError("utf-8", raw, 0, 1, "零字节")
        return raw.decode("utf-16" if utf16 else "utf-8-sig")
    except UnicodeDecodeError:
        guess = "（看起来是没有 BOM 的 UTF-16）" if not utf16 and b"\x00" in raw[:64] else ""
        raise FormatError(f"{where} 的文字编码认不出来{guess}，请用编辑器打开它，另存为 UTF-8") from None


def dumps(value) -> str:
    """紧凑 JSON，写法与编辑器落盘一致。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _split(text: str, line: int) -> tuple[dict, str | None]:
    try:
        head, end = json.JSONDecoder().raw_decode(text)
    except ValueError as exc:
        raise FormatError(f"第 {line} 行：外壳不是合法 JSON（{exc}）") from None
    if not isinstance(head, dict) or "type" not in head:
        raise FormatError(f"第 {line} 行：外壳缺少 type")
    if not isinstance(head["type"], str) or not isinstance(head.get("id", ""), (str, type(None))) \
            or not isinstance(head.get("ticket", 0), (int, float, type(None))):
        raise FormatError(f"第 {line} 行：外壳里 type、id、ticket 的类型不对")
    if end == len(text):
        return head, None       # 公开工程里出现过只有外壳的行，编辑器按删除标记处理
    if not text.startswith(SEP, end):
        raise FormatError(f"第 {line} 行：外壳与载荷之间缺少 ||")
    return head, text[end + len(SEP):]


class Record:
    """一条记录。head 立即解析；body 在第一次访问时解析。"""

    __slots__ = ("head", "payload", "line", "_raw", "_body")

    def __init__(self, head: dict, payload: str | None, raw: str | None = None, line: int = 0):
        self.head = head
        self.payload = payload      # 载荷原文；空串是删除标记；None 表示这一行连 || 都没有
        self.line = line            # 读入时的行号，新建记录为 0
        self._raw = raw
        self._body = None

    @classmethod
    def parse(cls, text: str, line: int = 0) -> "Record":
        head, payload = _split(text, line)
        return cls(head, payload, text, line)

    @classmethod
    def new(cls, type_: str, id_: str | None, ticket: int, body) -> "Record":
        """新建记录；body 为 None 表示删除标记。"""
        head = {"type": type_, "ticket": ticket}
        if id_ is not None:
            head["id"] = id_
        return cls(head, "" if body is None else dumps(body))

    @property
    def type(self) -> str:
        return self.head["type"]

    @property
    def id(self) -> str | None:
        return self.head.get("id")

    @property
    def ticket(self):
        return self.head.get("ticket")

    @property
    def deleted(self) -> bool:
        return not self.payload

    @property
    def body(self):
        """载荷的解析结果，只供读取；要改用 replace()。删除标记返回 None。"""
        if self._body is None and self.payload:
            try:
                self._body = json.loads(self.payload)
            except ValueError as exc:
                raise FormatError(f"第 {self.line} 行：载荷不是合法 JSON（{exc}）") from None
        return self._body

    @property
    def fields(self) -> dict:
        """载荷是对象时返回它，否则返回空字典；坏行不报错。"""
        try:
            return self.body if isinstance(self.body, dict) else {}
        except FormatError:
            return {}

    def replace(self, *, ticket=None, body=...) -> "Record":
        """返回改过 ticket 或载荷的新记录，原记录不变。"""
        head = dict(self.head)
        if ticket is not None:
            head["ticket"] = ticket
        payload = self.payload if body is ... else ("" if body is None else dumps(body))
        return Record(head, payload, None, self.line)

    @property
    def text(self) -> str:
        """不含结尾分隔符的一行。"""
        if self._raw is None:
            self._raw = dumps(self.head) + ("" if self.payload is None else SEP + self.payload)
        return self._raw

    def __repr__(self):
        return f"<Record {self.type} {self.id} t={self.ticket}{' 已删除' if self.deleted else ''}>"


@dataclass
class Document:
    """一个 DOCHEAD 及其后的全部记录。"""

    head: Record
    records: list[Record] = field(default_factory=list)

    @property
    def doc_type(self) -> str:
        return self.head.body.get("docType", "")

    @property
    def uuid(self) -> str:
        return self.head.body.get("uuid", "")

    @property
    def key(self) -> tuple[str, str]:
        return self.doc_type, self.uuid

    def effective(self) -> dict[str, Record]:
        """每个 id 当前生效的那一行（含删除标记）。

        官方规则是 ticket 大者胜、type 不参与比较。同一文档内 ticket 也相同时，
        实测编辑器 4.1.128 取先出现的一行，见 docs/format-notes.md。
        """
        best: dict[str, Record] = {}
        for rec in self.records:
            if rec.id is None:
                continue
            old = best.get(rec.id)
            if old is None or (rec.ticket or 0) > (old.ticket or 0):
                best[rec.id] = rec
        return best

    def live(self) -> dict[str, Record]:
        """生效且未删除的记录。"""
        return {k: r for k, r in self.effective().items() if not r.deleted}

    def max_ticket(self) -> int:
        return max([self.head.ticket or 0, *(r.ticket or 0 for r in self.records)])


@dataclass
class SourceFile:
    """一份记录流源文件。"""

    documents: list[Document]
    tail: str = ""      # 最后一条记录之后的原文，编辑器写的文件为空串
    bom: bool = False
    end: str = END

    @classmethod
    def parse(cls, data: bytes) -> "SourceFile":
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FormatError(f"不是 UTF-8 文本（{exc}）") from None
        bom = text.startswith("\ufeff")
        if bom:
            text = text[1:]
        docs: list[Document] = []
        end = END_CRLF if END_CRLF in text else END
        chunks = text.split(end)
        # 有些文件（多为脚本生成）最后一条记录后面还有分隔符或换行
        last = chunks.pop()
        body = last.rstrip("\r\n")
        if body.endswith("|") and (body.endswith("|||") or not body.endswith("||")):       # 有分隔符但没有换行；|| 是删除标记自己的
            body = body[:-1]
        tail = last[len(body):]
        if body:
            chunks.append(body)
        elif chunks:
            tail = end + tail
        for number, chunk in enumerate(chunks, 1):
            rec = Record.parse(chunk, number)
            if rec.type == "DOCHEAD":
                if not isinstance(rec.body, dict):
                    raise FormatError(f"第 {number} 行：DOCHEAD 没有载荷")
                if not all(isinstance(rec.body.get(k, ""), str) for k in ("docType", "uuid")):
                    raise FormatError(f"第 {number} 行：DOCHEAD 里 docType、uuid 的类型不对")
                docs.append(Document(rec))
            elif not docs:
                raise FormatError(f"第 {number} 行：第一个 DOCHEAD 之前出现了 {rec.type}")
            else:
                docs[-1].records.append(rec)
        # 中间的坏行原样保留；最后一条读不出来，多半是文件只写了一半，后面的内容会被误当成删掉了
        if chunks:
            try:
                rec.body
            except FormatError as exc:
                raise FormatError(f"{exc}；这是文件的最后一条记录，文件可能没有写完整") from None
        return cls(docs, tail, bom, end)

    def lines(self):
        for doc in self.documents:
            yield doc.head
            yield from doc.records

    def dump(self) -> bytes:
        text = self.end.join(rec.text for rec in self.lines()) + self.tail
        return (("\ufeff" if self.bom else "") + text).encode("utf-8")

    def by_key(self) -> dict[tuple[str, str], Document]:
        out: dict[tuple[str, str], Document] = {}
        for doc in self.documents:
            if doc.key in out:
                raise FormatError(f"文档重复：{doc.key}")
            out[doc.key] = doc
        return out
