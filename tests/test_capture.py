"""Log budgets retain actionable output on both channels."""
import base64
import os
import unittest

from bloodbox import Box


class LogCapture(unittest.TestCase):
    def test_exact_bytes(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                out, err = os.urandom(612583), os.urandom(328711)
                box.put("out", out)
                box.put("err", err)
                for capture in ("head", "tail", "head_tail"):
                    for limit in (1, 2, 9, 127, 8192, 8193, 65541, 262144):
                        response = box.exec(["sh", "-c", "cat out; cat err >&2; exit 31"],
                                            limit=limit, capture=capture, base64=True)
                        self.assertEqual(response["code"], 31)
                        for stream, payload in (("stdout", out), ("stderr", err)):
                            self.assertTrue(response[stream + "_truncated"])
                            self.assertEqual(response[stream + "_total_bytes"], len(payload))
                            self.assertEqual(response[stream + "_bytes"], limit)
                            if capture == "head_tail":
                                split = limit // 2
                                self.assertEqual(response[stream + "_split"], split)
                                expected = payload[:split] + payload[split - limit:]
                            else:
                                self.assertNotIn(stream + "_split", response)
                                expected = payload[-limit:] if capture == "tail" else payload[:limit]
                            self.assertEqual(base64.b64decode(response[stream]), expected)

    def test_text_inputs_timeout_and_failures(self):
        with Box() as box:
            for mode in ("head", "tail", "head_tail"):
                for text in ("", "123", "12345"):
                    r = box.exec("cat", capture=mode, limit=5, stdin=text)
                    self.assertTrue(r["ok"], r)
                    self.assertEqual(r["stdout"], text)
                    self.assertFalse(r["stdout_truncated"])
                    self.assertNotIn("stdout_total_bytes", r)
            r = box.exec("cat; echo error >&2", stdin="abcdefghij", capture="head_tail", limit=5)
            self.assertEqual(r["stdout"], "abhij")
            self.assertEqual(r["stderr"], "eror\n")
            self.assertEqual(r["stderr_total_bytes"], 6)
            self.assertEqual(r["stdout_total_bytes"], 10)
            r = box.exec("printf begin; yes data | head -n 10000; printf FAILURE; sleep 20",
                         timeout_ms=300, capture="tail", limit=7)
            self.assertTrue(r["timed_out"], r)
            self.assertEqual(r["stdout"], "FAILURE")
            r = box.exec(["no-such-bin-for-logs"], capture="tail", limit=1)
            self.assertEqual(r["code"], 127)
            self.assertFalse(box.exec("true", capture="mystery")["ok"])
            self.assertTrue(box.exec("true")["ok"])
