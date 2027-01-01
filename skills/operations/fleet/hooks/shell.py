"""Reads shell text for the fleet guard: the commands that would run, found through quotes, heredocs, `$(...)`,
backticks, `bash -c`, `eval`, wrappers such as `env`, and `find -exec`.

It is apart from the policy in guard.py so that it can be tested alone. Standard library only.
"""
import codecs
import re

SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
# Words before the real command. The value is the options of that wrapper which take a separate argument.
WRAPPERS = {"env": {"-u", "-C", "-S"}, "command": set(), "exec": {"-a"}, "nohup": set(), "builtin": set(),
            "time": set(), "nice": {"-n"}, "sudo": {"-u", "-g", "-h", "-p", "-C"}, "setsid": set(),
            "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "--arg-file"},
            "timeout": {"-s", "-k"}, "stdbuf": set(), "caffeinate": set(), "ionice": {"-c", "-n"}, "watch": {"-n"}}
KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "{", "}", "!", "case", "esac", "in"}
COMPOUND = {"{", "(", "while", "until", "if", "for", "case", "select"}  # what a coproc name may come before
BRACES = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")  # {a,b} and {1..3}: the shell expands them into several words
DYN = "\x01"  # stands for text that only the shell can work out: $VAR, $(...), `...`
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
NAMECHARS = re.compile(r"[A-Za-z0-9_@*#?$!-]+")


class Unparsable(Exception):
    pass


class Lexer:
    """Splits shell text into simple commands (lists of words), following quotes, substitutions, and heredocs."""

    def __init__(self, text, cmds, depth=0):
        if depth > 8:
            raise Unparsable("nested too deeply")
        self.s, self.i, self.cmds, self.depth = text, 0, cmds, depth

    def sub(self, start):
        """Read a `(...)` substitution that starts at `start`, into the shared list of commands."""
        self.i = start
        self.run(True)

    def dollar(self, buf, quoted):
        s, i = self.s, self.i
        nxt = s[i + 1:i + 2]
        if nxt == "(":
            self.sub(i + 2)
            buf.append(DYN)
        elif nxt == "{":
            end = s.find("}", i)
            if end < 0:
                raise Unparsable("unclosed ${")
            buf.append(DYN)
            self.i = end + 1
        elif nxt == '"' and not quoted:  # $"text" is "text" to bash: leave the quote to the caller
            self.i = i + 1
        elif nxt == "'" and not quoted:
            j = i + 2
            while j < len(s) and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= len(s):
                raise Unparsable("unclosed $'")
            buf.append(codecs.decode(s[i + 2:j].encode("latin-1", "replace"), "unicode_escape", "replace"))
            self.i = j + 1
        elif NAMECHARS.match(s, i + 1):
            buf.append(DYN)
            self.i = NAMECHARS.match(s, i + 1).end()
        else:
            buf.append("$")
            self.i = i + 1

    def backtick(self, buf):
        s, j = self.s, self.i + 1
        while j < len(s) and s[j] != "`":
            j += 2 if s[j] == "\\" else 1
        if j >= len(s):
            raise Unparsable("unclosed backtick")
        Lexer(s[self.i + 1:j].replace("\\`", "`"), self.cmds, self.depth + 1).run()
        buf.append(DYN)
        self.i = j + 1

    def double(self, buf, closing=True):
        """Inside double quotes, where substitutions still run. With closing=False, runs to the end (a heredoc)."""
        s = self.s
        while self.i < len(s):
            c = s[self.i]
            if closing and c == '"':
                self.i += 1
                return
            if c == "\\" and self.i + 1 < len(s):
                if s[self.i + 1] in '$`"\\':
                    buf.append(s[self.i + 1])
                elif s[self.i + 1] != "\n":
                    buf.append(c + s[self.i + 1])
                self.i += 2
            elif c == "$":
                self.dollar(buf, True)
            elif c == "`":
                self.backtick(buf)
            else:
                buf.append(c)
                self.i += 1
        if closing:
            raise Unparsable("unclosed double quote")

    def heredoc(self, delim, quoted, tabs):
        s, body = self.s, []
        while self.i < len(s):
            end = s.find("\n", self.i)
            line = s[self.i:len(s) if end < 0 else end]
            self.i = len(s) if end < 0 else end + 1
            if (line.lstrip("\t") if tabs else line) == delim:
                break
            body.append(line)
        if not quoted:  # an unquoted body still runs $(...) and backticks
            inner = Lexer("\n".join(body), self.cmds, self.depth + 1)
            inner.double([], closing=False)

    def run(self, until_paren=False):
        s, cmds = self.s, self.cmds
        cur, buf, pending = [], [], []
        state = {"started": False, "quoted": False, "redir": 0, "tabs": False, "depth": 0}
        bare = []  # the unquoted text of the word so far, where a brace expansion can happen

        def end_word():
            if state["started"]:
                word = "".join(buf)
                if BRACES.search("".join(bare)):
                    word = DYN + word
                if state["redir"] == 2:
                    pending.append((word, state["quoted"], state["tabs"]))
                elif not state["redir"]:
                    cur.append(word)
                state["redir"] = 0  # the word after a redirection is its file or delimiter, not an argument
            buf.clear()
            bare.clear()
            state["started"] = state["quoted"] = False

        def end_cmd():
            end_word()
            if cur:
                cmds.append(list(cur))
                cur.clear()

        while self.i < len(s):
            c = s[self.i]
            if c in " \t":
                end_word()
                self.i += 1
            elif c == "\n":
                end_cmd()
                self.i += 1
                for delim, quoted, tabs in pending:
                    self.heredoc(delim, quoted, tabs)
                pending.clear()
            elif c == "#" and not state["started"]:
                end = s.find("\n", self.i)
                self.i = len(s) if end < 0 else end
            elif c == "\\":
                if s[self.i + 1:self.i + 2] != "\n":
                    buf.append(s[self.i + 1:self.i + 2])
                    state["started"] = True
                self.i += 2
            elif c == "'":
                end = s.find("'", self.i + 1)
                if end < 0:
                    raise Unparsable("unclosed single quote")
                buf.extend(s[self.i + 1:end])
                state["started"] = state["quoted"] = True
                self.i = end + 1
            elif c == '"':
                self.i += 1
                self.double(buf)
                state["started"] = state["quoted"] = True
            elif c == "$":
                state["started"] = True
                self.dollar(buf, False)
            elif c == "`":
                state["started"] = True
                self.backtick(buf)
            elif c in "<>" and s[self.i + 1:self.i + 2] == "(":
                state["started"] = True
                self.sub(self.i + 2)
                buf.append(DYN)
            elif c in "<>" or (c == "&" and s[self.i + 1:self.i + 2] == ">"):
                if state["started"] and "".join(buf).isdigit():  # 2>&1: the 2 belongs to the redirection
                    buf.clear()
                    state["started"] = False
                end_word()
                j = self.i + 1
                while j < len(s) and s[j] in "<>&|-":
                    j += 1
                op = s[self.i:j]
                self.i = j
                state["redir"] = 2 if op.startswith("<<") and not op.startswith("<<<") else 1
                state["tabs"] = op.startswith("<<-")
            elif c in ";&|()":
                end_cmd()
                state["redir"] = 0
                if c == "(":
                    state["depth"] += 1
                elif c == ")":
                    if state["depth"]:
                        state["depth"] -= 1
                    elif until_paren:
                        self.i += 1
                        return
                elif s[self.i + 1:self.i + 2] in ("&", "|") and c in "&|":
                    self.i += 1
                elif c == ";" and s[self.i + 1:self.i + 2] == ";":
                    self.i += 1
                self.i += 1
            else:
                buf.append(c)
                bare.append(c)
                state["started"] = True
                self.i += 1
        end_cmd()
        if until_paren:
            raise Unparsable("unclosed (")


def commands(text):
    cmds = []
    Lexer(text, cmds).run()
    return cmds


def base(word):
    return word.rsplit("/", 1)[-1]


def flat(text, depth=0):
    """Every command in the text, each nested one too, as a list of words with the wrappers taken off."""
    if depth > 8:
        raise Unparsable("nested too deeply")
    for words in commands(text):
        yield from unwrap(words, depth)


def unwrap(words, depth):
    fed = set()  # set once xargs is seen: the words it may replace with its input
    while words:
        head = words[0]
        if ASSIGN.match(head) or base(head) in KEYWORDS:
            words = words[1:]
            continue
        if head == "function":  # function NAME { ...; }: the body follows the name
            words = words[2:]
            continue
        if head == "coproc":  # coproc [NAME] COMMAND: the name only comes before a compound command
            words = words[2:] if len(words) > 2 and words[2] in COMPOUND else words[1:]
            continue
        if head.startswith(DYN) and BRACES.search(head) and any(
                base(alt) == "fleet" for alt in re.findall(r"[^{},]+", head)):
            yield ["fleet", DYN] + words[1:]  # {fleet,login} p6 runs fleet login p6
            return
        wrap = WRAPPERS.get(base(head))
        if wrap is None:
            break
        rest, at = words[1:], 0
        while at < len(rest) and (rest[at].startswith("-") or (base(head) in ("timeout", "nice") and
                                                               re.match(r"^[0-9.]+[smhd]?$", rest[at]))
                                  or (base(head) == "env" and ASSIGN.match(rest[at]))):
            if base(head) == "env" and rest[at] == "-S" and at + 1 < len(rest):
                yield from flat(rest[at + 1], depth + 1)
            if base(head) == "xargs":
                if rest[at][:2] in ("-I", "-J", "-R") and len(rest[at]) > 2:
                    fed.add(rest[at][2:])
                elif rest[at] in ("-I", "-J", "-R") and at + 1 < len(rest):
                    fed.add(rest[at + 1])
            at += 2 if rest[at] in wrap and at + 1 < len(rest) else 1
        if base(head) == "xargs":
            fed.add("{}")
        words = rest[at:]
    if fed and words:  # `xargs fleet` takes its subcommand from the input: look at that command too
        words = [DYN if w in fed else w for w in words]
        yield words + [DYN]
    if not words:
        return
    for at, word in enumerate(words):  # find -exec fleet login ...
        if word in ("-exec", "-execdir", "-ok", "-okdir") and at:
            yield from unwrap(words[at + 1:], depth)
    name = base(words[0])
    if name in SHELLS or name == "eval":
        script = shell_script(name, words[1:])
        if script is not None:
            yield from flat(script, depth + 1)
    yield words


def shell_script(name, args):
    if name == "eval":
        return " ".join(args)
    at, has_c = 0, False
    while at < len(args) and args[at][:1] in "-+" and len(args[at]) > 1:
        word = args[at]
        at += 1
        if word == "--":
            break
        if word.startswith("--"):
            at += word in ("--rcfile", "--init-file")
        else:  # a cluster such as -ec: each o or O in it takes the next word as its option name
            has_c = has_c or (word[0] == "-" and "c" in word)
            at += word.count("o") + word.count("O")
    return args[at] if has_c and at < len(args) else None
