import sys
import unittest

from .helpers import ROOT

sys.path.insert(0, str(ROOT / "hooks"))

import shell  # noqa: E402


def words(text):
    return list(shell.flat(text))


class ShellTest(unittest.TestCase):
    def test_chains_and_pipes_split_into_commands(self):
        for text in ("a 1; b 2", "a 1 && b 2", "a 1 || b 2", "a 1 | b 2", "a 1 & b 2", "a 1\nb 2", "(a 1); { b 2; }"):
            self.assertEqual(words(text), [["a", "1"], ["b", "2"]], text)

    def test_quotes_join_words_and_hide_separators(self):
        self.assertEqual(words("fleet 'lo'\"gin\" p\\6"), [["fleet", "login", "p6"]])
        self.assertEqual(words("echo 'a; b' \"c && d\" # e; f"), [["echo", "a; b", "c && d"]])
        self.assertEqual(words("echo $'a\\x41'"), [["echo", "aA"]])

    def test_redirections_are_not_arguments(self):
        self.assertEqual(words("a 1 >/dev/null 2>&1 <in"), [["a", "1"]])
        self.assertEqual(words("a <<EOF\nb 2\nEOF\nc 3"), [["a"], ["c", "3"]])
        self.assertEqual(words("a <<-'EOF'\n\tb $(x)\n\tEOF"), [["a"]])

    def test_substitutions_are_read_and_leave_a_marker(self):
        self.assertEqual(words("echo $(a 1) `b 2` \"$(c 3)\" $V"),
                         [["a", "1"], ["b", "2"], ["c", "3"], ["echo", shell.DYN, shell.DYN, shell.DYN, shell.DYN]])
        self.assertIn(["a"], words("cat <<EOF\n$(a)\nEOF"))

    def test_wrappers_and_assignments_come_off(self):
        for text in ("A=1 env -i B=2 nohup a 1", "time sudo -u me a 1", "timeout 5 a 1", "if x; then a 1; fi"):
            self.assertIn(["a", "1"], words(text), text)
        self.assertIn(["a", "1"], words("env -S 'a 1'"))

    def test_scripts_given_to_a_shell_are_read(self):
        for text in ("bash -c 'a 1'", "sh -lc \"a 1\"", "eval 'a 1'", "bash -c \"bash -c 'a 1'\"",
                     "xargs a 1"):
            self.assertIn(["a", "1"], words(text), text)
        self.assertIn(["a", "1", ";"], words("find . -exec a 1 \\;"))
        self.assertEqual(words("bash script.sh"), [["bash", "script.sh"]])

    def test_text_that_cannot_be_read_raises(self):
        for text in ("echo 'open", 'echo "open', "echo `open", "echo $(open", "echo ${open", "echo $'open"):
            with self.assertRaises(shell.Unparsable, msg=text):
                words(text)
