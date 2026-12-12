"""Tests for the bridge's message handling (no radio or Signal needed)."""

import unittest

import bridge


class Cfg:
    mesh_prefix = ""
    name_max = 12


GROUP = "abc123=="


class SplitTests(unittest.TestCase):
    def test_short_message_unchanged(self):
        self.assertEqual(bridge.split_for_mesh("hello there", 130, 4), ["hello there"])

    def test_whitespace_collapsed(self):
        self.assertEqual(bridge.split_for_mesh("a\n\nb   c", 130, 4), ["a b c"])

    def test_long_message_split_and_fits(self):
        text = " ".join(f"word{i}" for i in range(60))
        parts = bridge.split_for_mesh(text, 130, 4)
        self.assertGreater(len(parts), 1)
        self.assertTrue(parts[0].startswith("(1/"))
        for p in parts:
            self.assertLessEqual(bridge.utf8_len(p), 130)
        # nothing lost when it fits in max_parts
        rebuilt = " ".join(p.split(") ", 1)[1] for p in parts)
        self.assertEqual(rebuilt, text)

    def test_too_long_is_truncated_with_ellipsis(self):
        text = "x " * 1000
        parts = bridge.split_for_mesh(text, 130, 3)
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[-1].endswith("…"))
        for p in parts:
            self.assertLessEqual(bridge.utf8_len(p), 130)

    def test_multibyte_characters_not_broken(self):
        text = "😀" * 200
        parts = bridge.split_for_mesh(text, 130, 4)
        for p in parts:
            self.assertLessEqual(bridge.utf8_len(p), 130)
            p.encode("utf-8")  # must be valid


class SignalParsingTests(unittest.TestCase):
    def test_group_message(self):
        env = {"sourceName": "Alex", "dataMessage": {"message": "hi", "groupInfo": {"groupId": GROUP}}}
        self.assertEqual(bridge.parse_signal_envelope(env, GROUP, True), ("Alex", "hi", [], False))

    def test_other_group_ignored(self):
        env = {"sourceName": "Alex", "dataMessage": {"message": "hi", "groupInfo": {"groupId": "other"}}}
        self.assertIsNone(bridge.parse_signal_envelope(env, GROUP, True))

    def test_direct_message_ignored(self):
        env = {"sourceName": "Alex", "dataMessage": {"message": "hi"}}
        self.assertIsNone(bridge.parse_signal_envelope(env, GROUP, True))

    def test_reaction_ignored(self):
        env = {"sourceName": "Alex", "dataMessage": {"reaction": {"emoji": "👍"}, "groupInfo": {"groupId": GROUP}}}
        self.assertIsNone(bridge.parse_signal_envelope(env, GROUP, True))

    def test_sync_sent_message(self):
        env = {"sourceNumber": "+15550000000",
               "syncMessage": {"sentMessage": {"message": "from phone", "groupInfo": {"groupId": GROUP}}}}
        self.assertEqual(bridge.parse_signal_envelope(env, GROUP, True), ("+15550000000", "from phone", [], True))
        self.assertIsNone(bridge.parse_signal_envelope(env, GROUP, False))


class FormatTests(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(bridge.signal_to_mesh_text("Alex", "hi", [], Cfg()), "Alex: hi")

    def test_long_name_shortened(self):
        self.assertEqual(bridge.signal_to_mesh_text("Alexandria Smithson", "hi", [], Cfg()), "Alexandria …: hi")

    def test_attachment_only(self):
        att = [{"contentType": "image/jpeg"}]
        self.assertEqual(bridge.signal_to_mesh_text("Alex", "", att, Cfg()), "Alex: [photo]")

    def test_prefix_filter(self):
        cfg = Cfg()
        cfg.mesh_prefix = "!mesh"
        self.assertIsNone(bridge.signal_to_mesh_text("Alex", "normal chat", [], cfg))
        self.assertEqual(bridge.signal_to_mesh_text("Alex", "!mesh at the gate", [], cfg), "Alex: at the gate")
        self.assertIsNone(bridge.signal_to_mesh_text("Alex", "!mesh", [], cfg))


if __name__ == "__main__":
    unittest.main()
