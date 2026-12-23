"""记录流的解析与写回。样例都是为测试构造的，不来自真实工程。"""
import unittest

from eprj3_merge.records import FormatError, Record, SourceFile

HEAD = '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"p1","client":"c"}'
LINE = '{"type":"LINE","ticket":5,"id":"a1"}||{"startX":645.0,"netName":"\\u7535\\u6e90","width": 10}'


def source(*lines, tail=""):
    return ("|\n".join(lines) + tail).encode("utf-8")


def only_doc(*lines):
    return SourceFile.parse(source(HEAD, *lines)).documents[0]


class RoundTrip(unittest.TestCase):
    def assert_same(self, data):
        self.assertEqual(SourceFile.parse(data).dump(), data)

    def test_keeps_original_number_escape_and_spacing(self):
        self.assert_same(source(HEAD, LINE))

    def test_tail_variants(self):
        for tail in ("", "|", "\n", "|\n", "|\n\n"):
            with self.subTest(tail=tail):
                gone = '{"type":"LINE","ticket":6,"id":"a2"}||'
                for last in (LINE, gone) if tail[:1] != "\n" else (LINE,):       # 删除标记后面直接换行，和分隔符分不开，会报错
                    self.assert_same(source(HEAD, last, tail=tail))
                    rec, = SourceFile.parse(source(HEAD, last, tail=tail)).documents[0].records
                    self.assertEqual(rec.deleted, last is not LINE)
                    rec.body

    def test_crlf_and_bom(self):
        self.assert_same(source(HEAD, LINE).replace(b"\n", b"\r\n"))
        self.assert_same(b"\xef\xbb\xbf" + source(HEAD, LINE))

    def test_tombstone_ending_file(self):
        data = source(HEAD, LINE, '{"type":"LINE","ticket":6,"id":"a2"}||')
        self.assert_same(data)
        self.assertTrue(SourceFile.parse(data).documents[0].records[1].deleted)

    def test_separators_inside_strings(self):
        line = '{"type":"ATTR","ticket":2,"id":"b"}||{"value":"a||b|c"}'
        self.assert_same(source(HEAD, line))
        self.assertEqual(only_doc(line).live()["b"].body, {"value": "a||b|c"})

    def test_line_without_separator_is_kept_and_counts_as_deleted(self):
        line = '{"type":"ATTR","ticket":2,"id":"b"}'
        self.assert_same(source(HEAD, line, LINE))
        self.assertEqual(list(only_doc(line, LINE).live()), ["a1"])

    def test_empty_file(self):
        self.assert_same(b"")


class Model(unittest.TestCase):
    def test_documents_are_split_by_dochead(self):
        other = HEAD.replace("p1", "p2")
        src = SourceFile.parse(source(HEAD, LINE, other, LINE))
        self.assertEqual(list(src.by_key()), [("PCB", "p1"), ("PCB", "p2")])
        self.assertEqual([len(d.records) for d in src.documents], [1, 1])

    def test_duplicate_document_is_rejected(self):
        with self.assertRaises(FormatError):
            SourceFile.parse(source(HEAD, LINE, HEAD)).by_key()

    def test_larger_ticket_wins_regardless_of_order(self):
        old = '{"type":"LINE","ticket":4,"id":"a1"}||{"v":"old"}'
        self.assertEqual(only_doc(old, LINE).effective()["a1"].ticket, 5)
        self.assertEqual(only_doc(LINE, old).effective()["a1"].ticket, 5)

    def test_equal_ticket_keeps_first(self):
        again = '{"type":"LINE","ticket":5,"id":"a1"}||{"v":"second"}'
        self.assertIn("startX", only_doc(LINE, again).effective()["a1"].body)

    def test_later_tombstone_removes_record(self):
        doc = only_doc(LINE, '{"type":"LINE","ticket":9,"id":"a1"}||')
        self.assertEqual(doc.live(), {})
        self.assertEqual(doc.max_ticket(), 9)

    def test_new_and_replace(self):
        rec = Record.new("LINE", "n1", 7, {"netName": "电源", "width": 10})
        self.assertEqual(rec.text, '{"type":"LINE","ticket":7,"id":"n1"}||{"netName":"电源","width":10}')
        self.assertEqual(rec.replace(body=None).text, '{"type":"LINE","ticket":7,"id":"n1"}||')
        self.assertEqual(rec.replace(ticket=8).body, rec.body)
        self.assertEqual(rec.ticket, 7)


class Errors(unittest.TestCase):
    def test_message_has_line_number(self):
        cases = {
            "第 2 行：外壳不是合法 JSON": source(HEAD, "<<<<<<< HEAD"),
            "第 2 行：外壳与载荷之间缺少": source(HEAD, '{"type":"LINE","ticket":1,"id":"a"}{}'),
            "第 1 行：第一个 DOCHEAD 之前": source(LINE),
            "不是 UTF-8": b"\xff\xfe\x00",
        }
        for message, data in cases.items():
            with self.subTest(message), self.assertRaisesRegex(FormatError, message):
                SourceFile.parse(data)

    def test_file_cut_short(self):
        """断在最后一条记录中间：后面的内容不见了，不能当成有意删除。"""
        with self.assertRaisesRegex(FormatError, "第 2 行.*没有写完整"):
            SourceFile.parse(source(HEAD, LINE[:-9]))

    def test_bad_payload_reports_line_when_read(self):
        doc = only_doc('{"type":"LINE","ticket":1,"id":"a"}||{"x":', LINE)
        with self.assertRaisesRegex(FormatError, "第 2 行：载荷"):
            doc.records[0].body


if __name__ == "__main__":
    unittest.main()
