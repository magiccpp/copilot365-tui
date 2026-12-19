import unittest

from copilot_tui.vim import INSERT, NORMAL, VISUAL, VISUAL_LINE, VimEngine

SPECIAL = {"<esc>": "escape", "<c-r>": "ctrl+r", "<cr>": "ctrl+j", "<bs>": "backspace"}


def keys(spec):
    out, i = [], 0
    while i < len(spec):
        for name, token in SPECIAL.items():
            if spec.startswith(name, i):
                out.append(token)
                i += len(name)
                break
        else:
            out.append(spec[i])
            i += 1
    return out


def run(text, spec, cursor=(0, 0)):
    engine = VimEngine(text, start_mode=NORMAL)
    engine.set_cursor(cursor)
    for token in keys(spec):
        if engine.mode == INSERT and token != "escape":
            engine.record_insert(token)  # the widget reports keys it handled itself
        engine.feed(token)
    return engine


class VimEngineTests(unittest.TestCase):
    def check(self, text, spec, expected, cursor=(0, 0), end=None, mode=NORMAL):
        engine = run(text, spec, cursor)
        self.assertEqual(engine.text, expected, spec)
        self.assertEqual(engine.mode, mode, spec)
        if end is not None:
            self.assertEqual(engine.cursor, end, spec)
        return engine

    def test_motions(self):
        text = "foo bar.baz  qux\n\n  second line"
        for spec, end in [
            ("l", (0, 1)), ("3l", (0, 3)), ("h", (0, 0)), ("$", (0, 15)), ("$l", (0, 15)),
            ("w", (0, 4)), ("2w", (0, 7)), ("3w", (0, 8)), ("W", (0, 4)), ("2W", (0, 13)),
            ("e", (0, 2)), ("2e", (0, 6)), ("$b", (0, 13)), ("$2b", (0, 8)), ("$B", (0, 13)), ("$2B", (0, 4)),
            ("4w", (0, 13)), ("5w", (1, 0)), ("6w", (2, 2)),
            ("j", (1, 0)), ("2j", (2, 0)), ("G", (2, 2)), ("Ggg", (0, 0)), ("2G", (1, 0)), ("G^", (2, 2)), ("G0", (2, 0)),
            ("fb", (0, 4)), ("2fb", (0, 8)), ("tb", (0, 3)), ("fb;", (0, 8)), ("fb;,", (0, 4)), ("$Fb", (0, 8)),
            ("$Tb", (0, 9)), ("fz", (0, 10)), ("fZ", (0, 0)), ("tb;", (0, 7)),
        ]:
            self.assertEqual(run(text, spec).cursor, end, spec)
        self.assertEqual(run("a (b [c] d) e", "fb%", (0, 0)).cursor, (0, 7))
        self.assertEqual(run("a (b [c] d) e", "%").cursor, (0, 10))
        self.assertEqual(run("a (b [c] d) e", "%%").cursor, (0, 2))

    def test_delete_change_yank(self):
        self.check("foo bar baz", "dw", "bar baz", end=(0, 0))
        self.check("foo bar baz", "2dw", "baz")
        self.check("foo bar baz", "d2w", "baz")
        self.check("foo bar baz", "wde", "foo  baz", end=(0, 4))
        self.check("foo bar baz", "wd$", "foo ", end=(0, 3))
        self.check("foo bar baz", "wD", "foo ", end=(0, 3))
        self.check("foo bar baz", "$db", "foo bar z")
        self.check("foo bar baz", "wd0", "bar baz")
        self.check("foo bar\nbaz", "wdw", "foo \nbaz")  # no line join
        self.check("foo bar baz", "dfa", "r baz")
        self.check("foo bar baz", "dta", "ar baz")
        self.check("foo bar baz", "x", "oo bar baz")
        self.check("foo bar baz", "3x", " bar baz")
        self.check("foo bar baz", "lX", "oo bar baz")
        self.check("one\ntwo\nthree", "dd", "two\nthree", end=(0, 0))
        self.check("one\ntwo\nthree", "2dd", "three")
        self.check("one\ntwo\nthree", "jdd", "one\nthree", end=(1, 0))
        self.check("one\ntwo\nthree", "dj", "three")
        self.check("one\ntwo\nthree", "Gdk", "one")
        self.check("one\ntwo\nthree", "dG", "")
        self.check("one\ntwo\nthree", "Gdgg", "")
        self.check("only", "dd", "", end=(0, 0))
        self.check("foo bar baz", "cwxy<esc>", "xy bar baz", end=(0, 1))
        self.check("foo bar baz", "wcwX", "foo X baz", mode=INSERT)
        self.check("one\ntwo", "ccnew<esc>", "new\ntwo")
        self.check("foo bar", "wCzz<esc>", "foo zz")
        self.check("foo bar", "sX<esc>", "Xoo bar")
        self.check("foo bar", "SX<esc>", "X")
        self.check("foo bar", "rX", "Xoo bar", end=(0, 0))
        self.check("foo bar", "3rX", "XXX bar", end=(0, 2))
        self.check("foo bar", "9rX", "foo bar")
        self.check("foo bar", "~~", "FOo bar", end=(0, 2))
        self.check("foo bar", "4~", "FOO bar")
        self.check("one\n  two\nthree", "J", "one two\nthree", end=(0, 3))
        self.check("one\n  two\nthree", "3J", "one two three")
        self.check("a (b [c] d) e", "fbd%", "a ( d) e")

    def test_put(self):
        self.check("foo bar", "yiwP", "foofoo bar")
        self.check("foo bar", "yiwwp", "foo bfooar")
        self.check("foo bar", "xp", "ofo bar", end=(0, 1))
        self.check("foo bar", "yw$p", "foo barfoo ")
        self.check("one\ntwo", "yyp", "one\none\ntwo", end=(1, 0))
        self.check("one\ntwo", "yyjP", "one\none\ntwo", end=(1, 0))
        self.check("one\ntwo", "ddp", "two\none", end=(1, 0))
        self.check("one\ntwo", "yy3p", "one\none\none\none\ntwo")
        self.check("one\ntwo", "Yjp", "one\ntwo\none")
        self.check("one\ntwo", "yjGp", "one\ntwo\none\ntwo")

    def test_text_objects(self):
        self.check("foo bar baz", "wdiw", "foo  baz")
        self.check("foo bar baz", "wdaw", "foo baz")
        self.check("foo bar", "wdaw", "foo")
        self.check("foo.bar baz", "diW", " baz")
        self.check('say "hi there" now', 'fhdi"', 'say "" now')
        self.check('say "hi there" now', 'ci"X<esc>', 'say "X" now')
        self.check('say "hi there" now', 'fhda"', "say now")
        self.check("f(a, (b), c) x", "fbdi(", "f(a, (), c) x")
        self.check("f(a, (b), c) x", "fadi(", "f() x")
        self.check("f(a, (b), c) x", "fadab", "f x")
        self.check("x [1, 2] y", "f1di[", "x [] y")
        self.check("x {1, 2} y", "f1daB", "x  y")
        self.check("x <a b> y", "fbci<Q<esc>", "x <Q> y")
        self.check("call(\n  arg\n)", "jdi(", "call()")
        self.check("no parens", "di(", "no parens")

    def test_insert_entry(self):
        self.check("foo", "iX<esc>", "Xfoo", end=(0, 0))
        self.check("foo", "aX<esc>", "fXoo", end=(0, 1))
        self.check("  foo", "$IX<esc>", "  Xfoo")
        self.check("foo", "AX<esc>", "fooX", end=(0, 3))
        self.check("foo", "oX<esc>", "foo\nX", end=(1, 0))
        self.check("foo", "OX<esc>", "X\nfoo", end=(0, 0))
        self.check("foo", "Aab<bs><cr>c<esc>", "fooa\nc")

    def test_undo_redo_repeat(self):
        self.check("foo bar baz", "dwu", "foo bar baz")
        self.check("foo bar baz", "dwdwuu", "foo bar baz")
        self.check("foo bar baz", "dwdwuu<c-r>", "bar baz")
        self.check("foo bar baz", "dwu<c-r><c-r>", "bar baz")
        self.check("foo", "Abar<esc>u", "foo")
        self.check("foo", "i<esc>u", "foo")
        self.check("foo", "ccX<esc>u", "foo")
        self.check("foo bar baz", "dw.", "baz")
        self.check("foo bar baz qux", "dw..", "qux")
        self.check("foo bar baz", "x..", " bar baz")
        self.check("a\nb\nc\nd", "dd.", "c\nd")
        self.check("foo bar baz", "cwX<esc>w.", "X X baz")
        self.check("foo", "A!<esc>..", "foo!!!")
        self.check("a\nb", "ox<esc>j.", "a\nx\nb\nx")
        self.check("foo bar baz", "ciwX<esc>ww.", "X bar X")
        self.check("foo bar baz", "cwX<esc>w.u", "X bar baz")
        self.check("foo bar", "ifoo<esc>w.", "foofoo foobar")

    def test_visual(self):
        engine = run("foo bar baz", "vee")
        self.assertEqual(engine.mode, VISUAL)
        self.assertEqual(engine.selection(), ((0, 0), (0, 7)))
        self.check("foo bar baz", "veed", " baz")
        self.check("foo bar baz", "wvly$p", "foo bar bazba")
        self.check("foo bar baz", "$vbbd", "foo ")
        self.check("foo bar baz", "wviwd", "foo  baz")
        self.check("foo bar baz", "wviwcX<esc>", "foo X baz")
        self.check("foo bar baz", "vey$vbp", "foo bar foo")
        self.check("foo bar baz", "ve~", "FOO bar baz")
        self.check("foo bar baz", "wvo0d", "ar baz")
        self.check("one\ntwo\nthree", "Vjd", "three")
        self.check("one\ntwo\nthree", "jVyGp", "one\ntwo\nthree\ntwo")
        self.check("one\ntwo\nthree", "VjJ", "one two\nthree")
        self.check("one\ntwo", "vjD", "")
        self.assertEqual(run("one\ntwo", "Vj").selection(), ((0, 0), (1, 3)))
        self.assertEqual(run("one", "V").mode, VISUAL_LINE)
        self.assertEqual(run("one", "Vv").mode, VISUAL)
        self.assertEqual(run("one", "vv").mode, NORMAL)
        self.assertEqual(run("one", "v<esc>").mode, NORMAL)

    def test_pending_escape_and_unhandled_keys(self):
        engine = VimEngine("foo bar", start_mode=NORMAL)
        self.assertTrue(engine.feed("d"))
        self.assertEqual(engine.pending, "d")
        self.assertTrue(engine.feed("escape"))
        self.assertEqual(engine.pending, "")
        self.assertFalse(engine.feed("escape"))  # bubbles to the app
        self.assertFalse(engine.feed("ctrl+n"))
        engine.feed("2"); engine.feed("d")
        self.assertEqual(engine.pending, "2d")
        engine.feed("w")
        self.assertEqual((engine.text, engine.pending), ("", ""))
        self.check("", "xdwddJ~rxdiwdi(u.", "")  # nothing to do, must not crash
        self.check("foo", "dzgqZ", "foo")


if __name__ == "__main__":
    unittest.main()
