import unittest

from live.transcript_revision import compare_transcripts

def rec(id_, text, start=0, end=1000):
    return {"id": id_, "text": text, "source": "asr", "audio_start_ms": start, "audio_end_ms": end}

def joined(value):
    return "".join(x["text"] for x in value) if isinstance(value, list) else value["text"]

class TranscriptRevisionRegression(unittest.TestCase):
    def test_formatting_only_change_is_unchanged(self):
        before = [rec("a", "你 好，世 界", 0, 1200)]
        after = [rec("a", "你好世界", 0, 1200)]
        rows = compare_transcripts(before, after)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "same")

    def test_support_versus_not_support_is_disputed(self):
        before = [rec("n", "支持", 0, 800)]
        after = [rec("n", "不支持", 0, 800)]
        rows = compare_transcripts(before, after)
        self.assertEqual([row["status"] for row in rows], ["disputed"])
        self.assertEqual(joined(rows[0]["before"]), "支持")
        self.assertEqual(joined(rows[0]["after"]), "不支持")

    def test_split_and_merge_keep_unchanged_words(self):
        split_rows = compare_transcripts(
            [rec("s", "今天天气很好", 0, 2000)],
            [rec("s1", "今天天气", 0, 800), rec("s2", "很好", 800, 2000)],
        )
        self.assertEqual([row["status"] for row in split_rows], ["same"])
        self.assertEqual(joined(split_rows[0]["before"]), "今天天气很好")
        self.assertEqual(joined(split_rows[0]["after"]), "今天天气很好")
        merge_rows = compare_transcripts(
            [rec("m1", "今天天气", 0, 800), rec("m2", "很好", 800, 2000)],
            [rec("m", "今天天气很好", 0, 2000)],
        )
        self.assertEqual([row["status"] for row in merge_rows], ["same"])
        self.assertEqual(joined(merge_rows[0]["before"]), "今天天气很好")
        self.assertEqual(joined(merge_rows[0]["after"]), "今天天气很好")

    def test_changes_to_chinese_objects_counts_and_decisions_are_disputed(self):
        for before, after in [
            ("北区项目进入试产", "南区项目进入试产"),
            ("审核三台设备", "审核五台设备"),
            ("保留原合同", "撤回原合同"),
        ]:
            with self.subTest(before=before, after=after):
                rows = compare_transcripts([rec("a", before)], [rec("b", after)])
                self.assertEqual([row["status"] for row in rows], ["disputed"])

if __name__ == "__main__":
    unittest.main()
