import gzip
import tempfile
import unittest
from pathlib import Path

from popdex_taker.storage import HOUR_US, Recorder, RotatingJsonlGz, file_path, read_rows, stream_files

T0 = 1_766_102_400_000_000  # 2025-12-19T00:00:00Z in microseconds


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_file_names_follow_the_utc_hour(self):
        self.assertEqual(file_path(self.root, "bn_bbo", T0 // HOUR_US + 3),
                         self.root / "2025-12-19" / "bn_bbo_2025-12-19T03.jsonl.gz")

    def test_rotates_on_the_hour_and_reads_back(self):
        writer = RotatingJsonlGz(self.root, "bn_bbo", ["recv_us", "x"])
        writer.write([T0 + 1, "a"], T0 + 1)
        writer.write([T0 + HOUR_US - 1, "b"], T0 + HOUR_US - 1)
        writer.write([T0 + HOUR_US, "c"], T0 + HOUR_US)
        writer.close()
        files = stream_files(self.root, "bn_bbo")
        self.assertEqual([f.name for f in files], ["bn_bbo_2025-12-19T00.jsonl.gz", "bn_bbo_2025-12-19T01.jsonl.gz"])
        self.assertEqual(list(read_rows(files[0])), [[T0 + 1, "a"], [T0 + HOUR_US - 1, "b"]])
        self.assertEqual(list(read_rows(files[1])), [[T0 + HOUR_US, "c"]])
        with gzip.open(files[0], "rt") as fh:
            self.assertIn('"schema":"bn_bbo"', fh.readline())
        self.assertEqual(stream_files(self.root, "bn_bbo", "2025-12-19"), files)
        self.assertEqual(stream_files(self.root, "bn_bbo", "2025-12-20"), [])

    def test_restart_in_the_same_hour_appends(self):
        for value in ("first", "second"):
            writer = RotatingJsonlGz(self.root, "events", None)
            writer.write({"recv_us": T0, "v": value}, T0)
            writer.close()
        files = stream_files(self.root, "events")
        self.assertEqual(len(files), 1)
        self.assertEqual([row["v"] for row in read_rows(files[0])], ["first", "second"])

    def test_flushed_data_is_readable_while_the_file_is_open(self):
        writer = RotatingJsonlGz(self.root, "bn_bbo", None)
        for i in range(100):
            writer.write([T0 + i, i], T0 + i)
        writer.flush()
        rows = list(read_rows(stream_files(self.root, "bn_bbo")[0]))
        self.assertEqual(len(rows), 100)
        writer.close()

    def test_a_cut_off_file_is_read_up_to_the_damage(self):
        writer = RotatingJsonlGz(self.root, "bn_bbo", None)
        for i in range(2000):
            writer.write([T0 + i, "x" * 20], T0 + i)
        writer.close()
        path = stream_files(self.root, "bn_bbo")[0]
        data = path.read_bytes()
        path.write_bytes(data[: len(data) - 40])  # lose the end, as after a crash
        rows = list(read_rows(path))
        self.assertLess(len(rows), 2000)
        self.assertTrue(all(isinstance(r, list) and len(r) == 2 for r in rows))

    def test_recorder_counts_per_stream(self):
        rec = Recorder(self.root, fields_by_stream={"bn_bbo": ["recv_us"]})
        rec.write("bn_bbo", [T0], T0)
        rec.write("bn_bbo", [T0 + 1], T0 + 1)
        rec.write("pd_trade", [T0], T0)
        rec.flush_all()
        rec.close_all()
        self.assertEqual(rec.counts(), {"bn_bbo": 2, "pd_trade": 1})


if __name__ == "__main__":
    unittest.main()
