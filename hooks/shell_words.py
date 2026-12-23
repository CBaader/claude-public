"""Read a Bash command line as a shell would: which commands it runs, and in which folder.

Used by the two PreToolUse hooks that judge a command before it runs,
dangerous-command-blocker.py and git-freshness-gate.py. shlex.split is not enough
for them. It leaves a semicolon stuck to the word before it, so "rm notes.md; ls"
names a file "notes.md;" that does not exist, and it reads a line break as a
space, so everything after an rm looks like something to delete.

Known here: quotes, backslashes, comments, line breaks, ; & && | ||, (subshells),
$(commands) and `commands` also inside double quotes, redirections, which stay in
the list as words of their own ("2>", ">>"), cd, and variables set earlier in the
same command or in the environment. The body of a heredoc is text and is left out,
unless a shell on the same line reads it.

Not known: loops over a variable, brace lists ({a,b}), $(commands) in the body of a
heredoc, and a path that a script builds for itself.
"""
import os
import re
from typing import NamedTuple

SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
# Words that take another command after them. "function" opens "function name { ...".
CARRIERS = {"sudo", "doas", "env", "command", "builtin", "exec", "nohup", "time", "timeout", "nice",
            "caffeinate", "xargs", "find", "uv", "do", "then", "else", "elif", "if", "while", "until",
            "!", "{", "function"}
DECLARERS = {"export", "declare", "typeset", "local", "readonly"}
HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([\w.+-]+))")
OPERATOR = re.compile(r"&>>|&>|<<<|<>|<&|<|>>|>&|>\||>")
REDIRECTION = re.compile(rf"\d*(?:{OPERATOR.pattern})")
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")


class Command(NamedTuple):
    words: list   # redirections included; drop them with arguments()
    folder: str   # the folder the command runs in
    piped: bool = False   # it stands behind a pipe: b in a | b
    nested: bool = False  # it stands inside another command: b in a "$(b)"


def commands(line, folder, env=None):
    """The commands of a command line, in order. Those of a $(...) come before the one it stands in."""
    return _Reader(line).read(folder, dict(os.environ if env is None else env))


def resolve(path, folder):
    """The path that a command run in folder means. Symbolic links in it stay as they are."""
    return os.path.normpath(os.path.join(folder, os.path.expanduser(path)))


def arguments(words):
    """The words of one command without its redirections and the files they name."""
    kept, skip = [], False
    for word in words:
        if skip:
            skip = False
        elif REDIRECTION.fullmatch(word):
            skip = True
        else:
            kept.append(word)
    return kept


def without_assignments(words):
    """The words of one command from the first that is not NAME=value."""
    for k, word in enumerate(words):
        if not ASSIGNMENT.fullmatch(word):
            return words[k:]
    return []


def runs_shell(words):
    """True when a command is a shell, or hands its work to one: bash, sudo sh, env bash."""
    words = without_assignments(arguments(words))
    names = [os.path.basename(word) for word in words]
    return any(name in SHELLS for name in (names if names and names[0] in CARRIERS else names[:1]))


class _Reader:
    def __init__(self, text):
        self.text, self.i = text, 0

    def read(self, folder, env, closing=""):
        """The commands up to the closing character, or to the end of the text."""
        text, found, words, word = self.text, [], [], None
        previous = folder  # where "cd -" goes
        piped = False
        heredocs = []  # opened on this line: (end mark, drop leading tabs, how many commands came before)

        def end_word():
            nonlocal word
            if word is not None:
                words.append(word)
            word = None

        def end_command():
            nonlocal words, folder, previous, piped
            end_word()
            if words:
                found.append(Command(words, folder, piped))
                piped = False
                plain = arguments(words)
                command = without_assignments(plain)
                if not command or command[0] in DECLARERS:  # NAME=value before a command holds for that one only
                    env.update(m.groups() for m in map(ASSIGNMENT.fullmatch, plain) if m)
                elif command[0] == "cd":
                    to = next((w for w in command[1:] if w == "-" or not w.startswith("-")), "~")
                    folder, previous = previous if to == "-" else resolve(to, folder), folder
            words = []

        def scope():
            """Variables as this word sees them: in A=1 B=$A, B sees the new A; in A=1 echo $A, echo sees the old one."""
            given = [ASSIGNMENT.fullmatch(w) for w in words]
            if given and all(given) and word and ASSIGNMENT.fullmatch(word):
                return {**env, **dict(m.groups() for m in given)}
            return env

        while self.i < len(text):
            c = text[self.i]
            if c == closing:
                self.i += 1
                break
            if c == "\\":
                if text[self.i + 1:self.i + 2] != "\n":  # a backslash before a line break joins the two lines
                    word = (word or "") + text[self.i + 1:self.i + 2]
                self.i += 2
            elif c == "'":
                end = text.find("'", self.i + 1)
                end = len(text) if end < 0 else end
                word = (word or "") + text[self.i + 1:end]
                self.i = end + 1
            elif c == '"':
                word = (word or "") + self.double_quoted(folder, scope(), found)
            elif c in "$`" or text.startswith(("<(", ">("), self.i):
                word = (word or "") + self.expansion(folder, scope(), found)
            elif c == "#" and word is None:
                end = text.find("\n", self.i)
                self.i = len(text) if end < 0 else end
            elif c in " \t\r":
                end_word()
                self.i += 1
            elif c == "<" and not text.startswith("<<<", self.i) and HEREDOC.match(text, self.i):
                end_word()
                opened = HEREDOC.match(text, self.i)
                heredocs.append((opened[2] or opened[3] or opened[4], bool(opened[1]), len(found)))
                self.i = opened.end()
            elif c in "<>" or text.startswith("&>", self.i):
                operator = OPERATOR.match(text, self.i)[0]
                number = word if word and word.isdigit() else ""
                word = None if number else word
                end_word()
                words.append(number + operator)
                self.i += len(operator)
            elif text.startswith("((", self.i) and word is None and not words:
                self.i = self.after("))")  # arithmetic
            elif c == "(":
                self.i += 1
                inside = self.read(folder, dict(env), ")")
                found += inside
                piped = False
                if word is not None and not inside:  # the head of a function: name()
                    words, word = [], None
            elif c in ";&|)\n":
                end_command()
                if text.startswith("||", self.i):
                    self.i += 1
                elif c == "|":
                    piped = True
                self.i += 1
                if c == "\n":
                    for mark, tabs, before in heredocs:
                        body = self.heredoc_body(mark, tabs)
                        if any(runs_shell(cmd.words) for cmd in found[before:]):
                            found += commands(body, folder, env)
                    heredocs = []
            else:
                word = (word or "") + c
                self.i += 1
        end_command()
        return found

    def after(self, end):
        """The place after the next occurrence of end, or the end of the text."""
        place = self.text.find(end, self.i)
        return len(self.text) if place < 0 else place + len(end)

    def expansion(self, folder, env, found):
        """The text that $NAME stands for; for $(...), `...` and <(...) the text as written, their commands added to found."""
        text, start = self.text, self.i
        variable = VARIABLE.match(text, start)
        if variable:
            self.i = variable.end()
            return env.get(variable[1] or variable[2], variable[0])
        if text.startswith("$((", start):
            self.i = self.after("))")
        elif text[start] == "`" or text[start + 1:start + 2] == "(":
            closing = "`" if text[start] == "`" else ")"
            self.i += len(closing) if closing == "`" else 2
            found += [c._replace(nested=True) for c in self.read(folder, dict(env), closing)]
        else:
            self.i += 1
        return text[start:self.i]

    def double_quoted(self, folder, env, found):
        """The text between double quotes. The reader stands on the opening one."""
        text, out = self.text, ""
        self.i += 1
        while self.i < len(text) and text[self.i] != '"':
            c = text[self.i]
            if c == "\\" and self.i + 1 < len(text):
                following = text[self.i + 1]
                if following != "\n":
                    out += following if following in '"\\$`' else c + following
                self.i += 2
            elif c in "$`":
                out += self.expansion(folder, env, found)
            else:
                out += c
                self.i += 1
        self.i += 1
        return out

    def heredoc_body(self, mark, tabs):
        """The lines up to the end mark; the reader moves on to the line after it."""
        lines = []
        while self.i < len(self.text):
            end = self.text.find("\n", self.i)
            end = len(self.text) if end < 0 else end
            line = self.text[self.i:end]
            self.i = end + 1
            if (line.lstrip("\t") if tabs else line) == mark:
                break
            lines.append(line)
        return "\n".join(lines)
