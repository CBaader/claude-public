#!/usr/bin/env python3
"""
Dangerous Command Blocker Hook
Multi-level security system for blocking dangerous shell commands
"""

import ast
import glob
import json
import os
import re
import subprocess
import sys


def stop_on_error(kind, error, _):
    """An error in this guard stops the command: exit 1, Python's own answer, would let it run unchecked."""
    print(f'🛑 BLOCKED: the command guard failed on this command ({kind.__name__}: {error}).\n'
          'If every command fails, put dangerous-command-blocker.py and shell_words.py back side by side\n'
          'in the hooks folder. If only this one fails, write it another way.', file=sys.stderr, flush=True)
    os._exit(2)


sys.excepthook = stop_on_error

from shell_words import CARRIERS, SHELLS, arguments, commands, resolve, without_assignments  # noqa: E402

# Load command from stdin
data = json.load(sys.stdin)
cmd = data.get('tool_input', {}).get('command', '')
start_dir = data.get('cwd') or os.getcwd()


def is_command(word, names):
    """True when a word calls one of the named commands: rm, \rm, /bin/rm, ../bin/rm."""
    return os.path.basename(word.lstrip('\\')) in names


def plain_commands(line):
    """Each command of a line without redirections and leading assignments: (its words, its folder)."""
    for words, folder, *_ in commands(line, start_dir):
        words = without_assignments(arguments(words))
        if words:
            yield words, folder


def command_targets(line, *names):
    """The arguments of every rm or mv in a line: (the word as written, the path it means).

    Behind git, sudo, xargs, find -exec and the like the name is looked for in every word;
    elsewhere only the first word of a command counts, so "grep rm notes.md" is not an rm.
    """
    targets = []
    for words, folder in plain_commands(line):
        first = os.path.basename(words[0])
        if first == 'git' and {'-n', '--dry-run', '--cached'} & set(words):  # git rm that leaves the files alone
            continue
        collecting = options = False
        for k, word in enumerate(words):
            if not collecting:
                collecting = options = (k == 0 or first == 'git' or first in CARRIERS) and is_command(word, names)
            elif first == 'find' and word in (';', '+'):  # the end of this -exec; another may follow
                collecting = False
            elif options and word == '--':
                options = False
            elif not (options and word.startswith('-')):
                targets.append((word, resolve(word, folder)))
    return targets


# Claude's own scratch folders. What is there is Claude's to throw away, such as a changed copy of a repo.
SCRATCHPADS = ('/tmp/claude-', '/private/tmp/claude-')


# === LEVEL 0: UNCOMMITTED WORK PROTECTION ===
# Block rm on files with uncommitted changes in git repos

def git(args, folder):
    """Output of a git command, or an empty text when it fails or takes too long."""
    try:
        r = subprocess.run(['git', '-C', folder, *args], capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return ''
    return r.stdout if r.returncode == 0 else ''


def uncommitted_files(targets):
    """The files an rm would take that git holds no committed copy of: (path, what git says)."""
    by_repo = {}
    for word, path in targets:
        # A pattern that matches nothing deletes nothing.
        matches = glob.glob(path) if re.search(r'[*?\[]', word) and not os.path.lexists(path) else [path]
        for match in matches:
            if not os.path.lexists(match) or os.path.realpath(match).startswith(SCRATCHPADS):
                continue
            # Resolve the folder, not the file: git rejects a path that reaches the repo through a link (~/todo).
            real = os.path.join(os.path.realpath(os.path.dirname(match)), os.path.basename(match))
            inside = real if os.path.isdir(real) and not os.path.islink(real) else os.path.dirname(real)
            top = git(['rev-parse', '--show-toplevel'], inside).rstrip('\n')
            if top:
                by_repo.setdefault(top, []).append(real)
    found = []
    for top, paths in by_repo.items():
        entries = iter(git(['status', '--porcelain', '-z', '--', *paths], top).split('\0'))
        for entry in entries:
            code, name = entry[:2], entry[3:]
            if code[:1] in ('R', 'C'):
                next(entries, None)  # the old name of a renamed file follows as an entry of its own
            if name and os.path.lexists(os.path.join(top, name)):  # what is gone already cannot be lost
                found.append((name, 'untracked file' if code == '??' else 'changes not committed'))
    return found


uncommitted = uncommitted_files(command_targets(cmd, 'rm'))
if uncommitted:
    print('🛡️  BLOCKED: Uncommitted work protection!', file=sys.stderr)
    print('', file=sys.stderr)
    print('Git holds no committed copy of these, so rm could not be undone:', file=sys.stderr)
    for filepath, status in uncommitted[:12]:
        print(f'  • {filepath} ({status})', file=sys.stderr)
    if len(uncommitted) > 12:
        print(f'  • and {len(uncommitted) - 12} more', file=sys.stderr)
    print('', file=sys.stderr)
    print('To proceed, commit them first, narrow the rm to other files, or give the user the', file=sys.stderr)
    print('command to run in their own terminal. Do not git stash: when several sessions share', file=sys.stderr)
    print('a folder, a stash takes the changes of the others too.', file=sys.stderr)
    sys.exit(2)

# === LEVEL 1: CATASTROPHIC COMMANDS (ALWAYS BLOCK) ===
# Regex patterns for non-path-based checks
catastrophic_patterns = [
    (r'\b(dd\s+if=|dd\s+of=/dev)', 'dd disk operations'),
    (r'\b(mkfs\.|mkswap\s|fdisk\s)', 'filesystem formatting'),
    (r'\b:(\(\))?\s*\{\s*:\s*\|\s*:\s*&\s*\}', 'fork bomb'),
    (r'>\s*/dev/sd[a-z]', 'direct disk write'),
    (r'\bchmod\s+(-R\s+)?777\s+/', 'chmod 777 on root'),
    (r'\bchown\s+(-R\s+)?.*\s+/$', 'chown on root directory'),
]

for pattern, desc in catastrophic_patterns:
    if re.search(pattern, cmd, re.IGNORECASE):
        print(f'❌ BLOCKED: Catastrophic command detected!', file=sys.stderr)
        print(f'', file=sys.stderr)
        print(f'Reason: {desc}', file=sys.stderr)
        print(f'Command: {cmd[:100]}', file=sys.stderr)
        print(f'', file=sys.stderr)
        print(f'This command could cause IRREVERSIBLE system damage or data loss.', file=sys.stderr)
        print(f'', file=sys.stderr)
        print(f'Safety tips:', file=sys.stderr)
        print(f'  • Never use rm -rf with /, ~, or * wildcards', file=sys.stderr)
        print(f'  • Avoid recursive operations on system directories', file=sys.stderr)
        print(f'  • Use specific file paths instead of wildcards', file=sys.stderr)
        print(f'  • For cleanup, target specific directories: rm -rf /tmp/myproject', file=sys.stderr)
        sys.exit(2)

# A download piped into something that would run it.
PIPE_INTO = r'(?<!\|)\|(?!\|)&?\s*(?P<root>(sudo|doas)\s+)?(?P<program>(\S*/)?((bash|sh|zsh|dash)\b|python|perl|ruby))'
INTERPRETER = r'(bash|sh|zsh|dash|ksh)|(python|perl|ruby)[\w.]*'

# What a Python program given with the command (-c) may import when a download is piped into it:
# modules that work on text and numbers.
TEXT_MODULES = {
    'base64', 'binascii', 'bz2', 'codecs', 'collections', 'csv', 'datetime', 'decimal', 'difflib', 'email',
    'functools', 'gzip', 'hashlib', 'html', 'io', 'itertools', 'json', 'math', 'operator', 'pathlib', 'pprint',
    'random', 're', 'statistics', 'string', 'struct', 'sys', 'textwrap', 'time', 'tomllib', 'unicodedata',
    'urllib', 'xml', 'zlib', 'zoneinfo',
}
RUNS_TEXT = {'exec', 'eval', 'compile', 'breakpoint', '__import__', '__builtins__'}


def only_reads(program):
    """True when a Python program can only treat its input as data."""
    if re.search(r'\$[({]|`', program):  # the shell puts something into the program that is not known here
        return False
    try:
        nodes = list(ast.walk(ast.parse(program)))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    for node in nodes:
        if isinstance(node, ast.Name) and node.id in RUNS_TEXT:
            return False
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
            [node.module or ''] if isinstance(node, ast.ImportFrom) else []
        if any(name.split('.')[0] not in TEXT_MODULES for name in names):
            return False
    return True


def has_fixed_program(words):
    """True for a Python 3 that is told what to do and gets only data from its input:
    python3 -c "..." that only reads, python3 -m json.tool or base64, python3 parse.py."""
    words = arguments(words)
    if not words or not re.fullmatch(r'python3(\.\d+)?', os.path.basename(words[0])):
        return False
    rest = words[1:]
    while rest and re.fullmatch(r'-[IuBEsS]+', rest[0]):
        rest = rest[1:]
    if len(rest) > 1 and re.fullmatch(r'-[IuBEsS]*c', rest[0]):
        return only_reads(rest[1])
    if rest[:1] == ['-m']:
        return rest[1:2] in (['json.tool'], ['base64'])
    return bool(rest) and rest[0].endswith('.py') and not re.search(r'^-|[*?\[{$`]', rest[0])


def runs_its_input(words):
    """True for an interpreter without a fixed program, also behind env, sudo -u root or uv run."""
    first = os.path.basename(words[0]) if words else ''
    if first == 'xargs':  # it turns its input into arguments and hands none of it on
        return False
    for k in range(len(words) if first in CARRIERS else len(words[:1])):
        name = os.path.basename(words[k])
        if re.fullmatch(INTERPRETER, name, re.IGNORECASE):
            name = 'python3' if (first, name) == ('uv', 'python') else words[k]
            return not has_fixed_program([name, *words[k + 1:]])
    return False


def runs_a_download(line):
    """True when a download is piped into an interpreter, unless that is a Python with a fixed
    program. In doubt the answer is True."""
    line = re.sub(r'\\\n\s*', ' ', line)              # a line that ends in a backslash goes on
    line = re.sub(r'(\|&?)\s*\n\s*', r'\1 ', line)    # and so does one that ends in a pipe
    # The text as written, so that a pipe inside quotes counts too (ssh host "curl ... | sh").
    if re.search(r'\b(curl|wget)\b.*' + PIPE_INTO, line, re.IGNORECASE):
        for pipe in re.finditer(PIPE_INTO, line, re.IGNORECASE):
            behind = next((c for c in commands(line[pipe.start('program'):], start_dir) if not c.nested), None)
            if pipe['root'] or not behind or not has_fixed_program(behind.words):
                return True
    # The commands as read, each pipeline followed from the download on; those inside $(...) apart.
    fetched = {}
    for command in commands(line, start_dir):
        words, level = without_assignments(arguments(command.words)), command.nested
        fetched[level] = command.piped and fetched.get(level, False)
        if fetched[level] and runs_its_input(words):
            return True
        # A command line handed on in quotes (ssh host "...") is read the same way; it is shorter than this one.
        if any('|' in word and len(word) < len(line) and runs_a_download(word) for word in words):
            return True
        fetched[level] = fetched[level] or any(os.path.basename(w).lower() in ('curl', 'wget') for w in words)
    return False


if runs_a_download(cmd):
    print('❌ BLOCKED: this would run a download as a program.', file=sys.stderr)
    print('', file=sys.stderr)
    print(f'Command: {cmd[:100]}', file=sys.stderr)
    print('', file=sys.stderr)
    print('What passes: jq, python3 -m json.tool, python3 parse.py, or python3 -c "..." that only reads', file=sys.stderr)
    print('the download (imports such as json, re and sys; no exec, no subprocess). To run a downloaded', file=sys.stderr)
    print('script, save it to a file and read it first.', file=sys.stderr)
    sys.exit(2)

# Path-based catastrophic checks using parsed words (handles quoted paths)
def script_of(words):
    """The script that a shell is handed as text (bash -c "...", eval "..."), or an empty text."""
    for k, word in enumerate(words):
        if word == 'eval':
            return ' '.join(words[k + 1:])
        if os.path.basename(word) in SHELLS:
            options = [n for n in range(k + 1, len(words) - 1) if re.fullmatch(r'-[a-z]*c', words[n])]
            return words[options[0] + 1] if options else ''
        if os.path.basename(words[0]) not in CARRIERS:
            return ''
    return ''


def check_catastrophic_rm_targets(line):
    """Check for rm on catastrophic paths, and for rm in a script handed to a shell."""
    for words, _ in plain_commands(line):
        script = re.sub(r'\b(command\s+-[vV]|which|type|hash)\s+rm\b', '', script_of(words))  # asks where rm is
        if re.search(r'\brm\s', script):
            return 'rm inside subshell'

    for target, path in command_targets(line, 'rm'):
        # Root directory
        if path == '/':
            return 'rm on root directory'

        # Home directory
        if path == os.path.expanduser('~'):
            return 'rm on home directory'

        # Bare wildcard (just * or patterns like /*)
        if target == '*' or target.endswith('/*'):
            return 'rm with dangerous wildcard'

        # Wildcard at root level
        if target.startswith('/*') or target.startswith('/tmp/../*'):
            return 'rm with root-level wildcard'

    return None

catastrophic_reason = check_catastrophic_rm_targets(cmd)
if catastrophic_reason:
    print(f'❌ BLOCKED: Catastrophic command detected!', file=sys.stderr)
    print(f'', file=sys.stderr)
    print(f'Reason: {catastrophic_reason}', file=sys.stderr)
    print(f'Command: {cmd[:100]}', file=sys.stderr)
    print(f'', file=sys.stderr)
    print(f'This command could cause IRREVERSIBLE system damage or data loss.', file=sys.stderr)
    sys.exit(2)

# === LEVEL 2: CRITICAL PATH PROTECTION ===
# Protected paths/filenames and their descriptions
CRITICAL_PATHS = {
    # Directories (checked as path component)
    '.claude': 'Claude Code configuration',
    '.git': 'Git repository',
    'node_modules': 'Node.js dependencies',
    # Files (checked as basename or suffix)
    '.env': 'Environment variables',
    'package.json': 'Package manifest',
    'package-lock.json': 'Lock file',
    'yarn.lock': 'Yarn lock file',
    'Cargo.toml': 'Rust manifest',
    'go.mod': 'Go module file',
    'requirements.txt': 'Python dependencies',
    'Gemfile': 'Ruby dependencies',
    'Gemfile.lock': 'Ruby lock file',
    'composer.json': 'PHP dependencies',
}

def check_critical_paths(line):
    """Check if a line removes or moves critical paths."""
    for target, _ in command_targets(line, 'rm', 'mv'):
        basename = os.path.basename(target.rstrip('/'))
        path_parts = os.path.normpath(target).split(os.sep)

        for protected, description in CRITICAL_PATHS.items():
            # A component of the path, or for the names with a dot the end of the file name (prod.env)
            if protected in path_parts or (protected.startswith('.') and basename.endswith(protected)):
                return (target, description)

    return None

critical_match = check_critical_paths(cmd)
if critical_match:
    target, desc = critical_match
    print(f'🛑 BLOCKED: Critical path protection activated!', file=sys.stderr)
    print(f'', file=sys.stderr)
    print(f'Protected resource: {desc}', file=sys.stderr)
    print(f'Target: {target}', file=sys.stderr)
    print(f'Command: {cmd[:100]}', file=sys.stderr)
    print(f'', file=sys.stderr)
    print(f'This path contains critical project files that should not be deleted accidentally.', file=sys.stderr)
    print(f'', file=sys.stderr)
    print('If it has to go, give the user the command to run in their own terminal. Leave this hook on.', file=sys.stderr)
    sys.exit(2)

# Check for mv to /dev/null (data destruction)
def check_mv_to_dev_null(command):
    """Check if mv command targets /dev/null."""
    targets = [target for target, _ in command_targets(command, 'mv')]
    if '/dev/null' in targets[1:]:
        return targets[targets.index('/dev/null', 1) - 1]  # Return the source file
    return None

mv_dev_null_source = check_mv_to_dev_null(cmd)
if mv_dev_null_source:
    print(f'❌ BLOCKED: Data destruction detected!', file=sys.stderr)
    print(f'', file=sys.stderr)
    print(f'Reason: mv to /dev/null destroys data', file=sys.stderr)
    print(f'Source: {mv_dev_null_source}', file=sys.stderr)
    print(f'Command: {cmd[:100]}', file=sys.stderr)
    print(f'', file=sys.stderr)
    print(f'If you want to delete the file, use rm instead (with proper review).', file=sys.stderr)
    sys.exit(2)

# Command is safe
sys.exit(0)
