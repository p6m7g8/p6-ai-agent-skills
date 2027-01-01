import io
import os
import subprocess
import sys
import tarfile
import unittest
from unittest import mock

from .helpers import RealmCase, SandboxCase

from fleet import handover, sandbox


def entry(name, kind=tarfile.REGTYPE, link="", data=b"x"):
    item = tarfile.TarInfo(name)
    item.type, item.linkname, item.size = kind, link, len(data) if kind == tarfile.REGTYPE else 0
    return item, data


class RestoreTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        (self.outside / "secret").write_text("canary")
        self.top = entry("work", tarfile.DIRTYPE)

    def restore(self, *items, **more):
        path = self.tmp / "a.tar"
        with tarfile.open(path, "w") as tar:
            for item, data in items:
                tar.addfile(item, io.BytesIO(data))
        dest = self.tmp / f"out{len(list(self.tmp.iterdir()))}"
        handover.restore(path, "work", dest, **more)
        return dest

    def test_normal_work_arrives_whole(self):
        run = entry("work/d/run")
        run[0].mode = 0o755
        dest = self.restore(self.top, entry("work/d", tarfile.DIRTYPE), run, entry("work/ln", tarfile.SYMTYPE, "d/run"),
                            entry("work/hard", tarfile.LNKTYPE, "work/d/run"), entry("requests/r"),
                            entry("work/pipe", tarfile.FIFOTYPE))
        self.assertEqual(sorted(p.name for p in dest.rglob("*")), ["d", "hard", "ln", "run"])
        self.assertTrue(os.access(dest / "d/run", os.X_OK))
        self.assertEqual(((dest / "ln").read_text(), (dest / "hard").read_text()), ("x", "x"))

    def test_hostile_archives_write_nothing_outside(self):
        out = str(self.outside)
        link = entry("work/l", tarfile.SYMTYPE, out)
        for attack in ([entry("work/../../outside/new")], [link, entry("work/l/new")],
                       [link, entry("work/l/new", tarfile.SYMTYPE, "x")],
                       [entry("work/h", tarfile.LNKTYPE, out + "/secret")],
                       [entry("work//outside")], [entry("work/a"), entry("work/a")]):
            with self.assertRaises(handover.HandoverError):
                self.restore(self.top, *attack)
        with self.assertRaises(handover.HandoverError):
            self.restore(entry("work", tarfile.SYMTYPE, out))
        self.assertEqual(os.listdir(self.outside), ["secret"])
        self.assertEqual(list(self.tmp.glob("out[0-9]*")), [])

    def test_file_limit_is_exact(self):
        with mock.patch.object(handover, "MAX_FILES", 2):
            self.restore(self.top, entry("work/a"))
            with self.assertRaises(handover.HandoverError):
                self.restore(self.top, entry("work/a"), entry("work/b"))

    def test_skips_folders_at_any_depth(self):
        dirs = [entry(f"work/{d}", tarfile.DIRTYPE) for d in ("a", "a/.git", ".git")]
        dest = self.restore(self.top, *dirs, entry("work/a/.git/config"), entry("work/a/ok"), skip=(".git",))
        self.assertEqual(sorted(p.name for p in dest.rglob("*")), ["a", "ok"])

    def test_second_name_of_a_skipped_file_is_skipped(self):
        dest = self.restore(self.top, entry("work/.git", tarfile.DIRTYPE), entry("work/.git/a"),
                            entry("work/b", tarfile.LNKTYPE, "work/.git/a"), entry("work/ok"), skip=(".git",))
        self.assertEqual([p.name for p in dest.rglob("*")], ["ok"])

    def test_clean_drops_what_a_person_cannot_see(self):
        hidden = "\u200b\u202e\u00ad\ufe0f\u3164\U000e0072\U000e0101\x1b"
        self.assertEqual(handover.clean(f"a{hidden}b\n"), "ab\n")

    def test_read_takes_only_small_plain_files(self):
        self.restore(self.top, entry("work/f", data=b"12345"), entry("work/l", tarfile.SYMTYPE, "/etc/hosts"))
        path = self.tmp / "a.tar"
        self.assertEqual(handover.read(path, "work/f", 5), b"12345")
        self.assertEqual(handover.read(path, "work/none", 5), b"")
        for name, limit in (("work/f", 4), ("work/l", 999)):
            with self.assertRaises(handover.HandoverError):
                handover.read(path, name, limit)
        with self.assertRaises(handover.HandoverError):
            handover.read(self.tmp / "none.tar", "work/f", 5)
        with self.assertRaises(handover.HandoverError):
            self.restore(entry("work/f"), entry("work/f"))
        with self.assertRaises(handover.HandoverError):
            handover.read(path, "work/f", 5)


class SaveTest(SandboxCase):
    """Uses the real sandbox, so a link the worker planted is packed as a link and its target stays unread."""

    def setUp(self):
        super().setUp()
        self.box = sandbox.prepare(self.realm, 1, 1)
        self.other = self.tmp / "s/beta"
        self.other.mkdir()
        (self.other / "secret").write_text("canary-file")

    def test_links_out_of_the_box_bring_nothing_back(self):
        os.symlink(self.other, self.box / "work/peek")
        (self.box / "work/ok").write_text("fine")
        handover.save(self.realm, self.box)
        self.assertNotIn(b"canary-file", handover.archive_of(self.box).read_bytes())
        handover.restore(handover.archive_of(self.box), "work", self.tmp / "next")
        self.assertEqual((self.tmp / "next/ok").read_text(), "fine")
        self.assertTrue((self.tmp / "next/peek").is_symlink())

    def test_swapping_the_work_folder_for_a_link_fails(self):
        (self.box / "work").rmdir()
        os.symlink(self.other, self.box / "work")
        with self.assertRaises(handover.HandoverError):
            handover.save(self.realm, self.box)
            handover.restore(handover.archive_of(self.box), "work", self.tmp / "next")

    def test_a_cut_off_archive_is_refused(self):
        (self.box / "work/locked").write_text("x")
        (self.box / "work/locked").chmod(0)
        with self.assertRaises(handover.HandoverError):
            handover.save(self.realm, self.box)
        self.assertFalse(handover.archive_of(self.box).exists())

    def test_size_limit(self):
        (self.box / "work/big").write_bytes(b"x" * 3_000_000)
        with self.assertRaises(handover.HandoverError):
            handover.save(self.realm, self.box, limit=2_000_000)
        self.assertFalse(handover.archive_of(self.box).exists())


class QuietGitTest(RealmCase):
    def test_ignores_the_callers_git_config(self):
        os.environ["GIT_CONFIG_GLOBAL"] = str(self.tmp / "global")
        self.addCleanup(os.environ.pop, "GIT_CONFIG_GLOBAL")
        (self.tmp / "global").write_text("[alias]\n\towned = !echo owned\n")
        control = subprocess.run(["git", "owned"], capture_output=True, text=True, check=False)
        self.assertEqual(control.stdout.strip(), "owned")
        with self.assertRaises(handover.HandoverError):
            handover.quiet_git(self.tmp, "owned")


class PartTest(RealmCase):
    """save writes to a temporary name and renames it, so nobody reads half an archive. tar runs without a sandbox."""

    def save(self, **more):
        box = self.tmp / "58.1"
        (box / "work").mkdir(parents=True)
        (box / "work/f").write_text("data")
        def popen(realm, box, argv, **how):
            if sys.platform != "darwin":
                argv = [a for a in argv if a not in ("--no-mac-metadata", "--no-read-sparse")]
            return subprocess.Popen(argv, **how)

        with mock.patch.object(handover.sandbox, "popen", popen):
            handover.save(None, box, **more)
        return box

    def test_the_archive_appears_whole_and_no_part_is_left(self):
        box = self.save()
        self.assertEqual(handover.read(handover.archive_of(box), "work/f", 99), b"data")
        self.assertFalse((self.tmp / "58.1.part").exists())

    def test_a_failed_save_leaves_neither(self):
        with self.assertRaises(handover.HandoverError):
            self.save(limit=10)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if p.name.startswith("58")), ["58.1"])


if __name__ == "__main__":
    unittest.main()
