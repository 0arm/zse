"""Progam that allows file upload to UNSW CSE machines
Useful for autotests and lab submissions
"""

import os
import hashlib
import secrets
import sys
import re
import fnmatch
import shutil
import stat
import configparser
import socket
import subprocess
import shlex
import time
from enum import Enum
from types import SimpleNamespace
import rich_click as click
import paramiko
from paramiko import (
    AuthenticationException,
    SSHException,
)
from colorama import init, Fore, Style

REMOTE_DIR = ".zse/"
IGNORE_DIRS = [
    ".git",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "target",
]
IGNORE_GLOBS = [
    "*.a",
    "*.class",
    "*.dll",
    "*.dylib",
    "*.exe",
    "*.lib",
    "*.o",
    "*.obj",
    "*.pdb",
    "*.pyc",
    "*.pyo",
    "*.rlib",
    "*.rmeta",
    "*.so",
    "*.so.*",
    "a.out",
]
IGNORE_PREFIXES = ["_", "."]
COMPILED_BINARY_MAGICS = (
    b"\x7fELF",  # ELF executables and shared objects
    b"\xce\xfa\xed\xfe",  # 32-bit Mach-O
    b"\xfe\xed\xfa\xce",
    b"\xcf\xfa\xed\xfe",  # 64-bit Mach-O
    b"\xfe\xed\xfa\xcf",
    b"\xca\xfe\xba\xbe",  # universal Mach-O / Java class
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",  # universal 64-bit Mach-O
    b"\xbf\xba\xfe\xca",
    b"MZ",  # PE / DOS executables
    b"\x00asm",  # WebAssembly
    b"BC\xc0\xde",  # LLVM bitcode
    b"!<arch>\n",  # static-library archives
)
VERSION_NO = "2.0.0"
CONFIG_DIR = os.path.expanduser("~/.zse")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.ini")


class Error(Enum):
    """Enum for error types"""

    CONNECTION = 0
    AUTH = 1
    EMPTY = 2
    REMOVAL = 3


class Status(Enum):
    """Enum for satus types"""

    CONNECTING = 0
    AUTHENTICATING = 1
    SFTP = 2
    SYNCING = 3
    SENT = 4
    OUTPUT = 5
    END_OUTPUT = 6
    EXIT_STAT = 7


# Stop parsing zse options at the first positional arg, so anything after the
# command (e.g. `zse 6991 classrun -sturec`) is forwarded verbatim to the remote.
# Leading flags (`zse run -v 6991 ...`) are still parsed as zse's own options.
PASSTHROUGH_CONTEXT = {
    "ignore_unknown_options": True,
    "allow_interspersed_args": False,
}


def _common_options(f):
    """Flags shared by run/fetch/shell."""
    f = click.option(
        "-v", "--verbose", is_flag=True, help="Enable verbose output."
    )(f)
    f = click.option(
        "-e",
        "--exclude",
        type=str,
        default=None,
        help="Exclude files/folders (comma- or whitespace-separated).",
    )(f)
    f = click.option(
        "-f",
        "--force",
        is_flag=True,
        help="Overwrite existing files without prompting.",
    )(f)
    f = click.option(
        "-c",
        "--clear",
        is_flag=True,
        help="Clear the remote zse folder before syncing.",
    )(f)
    f = click.option(
        "-d",
        "--dir",
        "upload_dir",
        type=click.Path(),
        default="./",
        show_default=True,
        help="Local directory to upload.",
    )(f)
    return f


def _build_args(
    *, command, interactive, local, upload_dir, clear, force, exclude, verbose, no_sync
):
    return SimpleNamespace(
        command=list(command),
        interactive=interactive,
        local=local,
        dir=upload_dir,
        clear=clear,
        force=force,
        exclude=exclude,
        verbose=verbose,
        nosync=no_sync,
    )


class _DefaultRunGroup(click.RichGroup):
    """Dispatches anything that isn't a known subcommand to `run` (or `fetch`).

    `zse 6991 autotest lab08` is shorthand for `zse run 6991 autotest lab08`.
    `zse 6991 fetch lab 00` is shorthand for `zse fetch 6991 fetch lab 00` —
    detected when the second positional arg is exactly `fetch`.

    The target command is injected at the FRONT of the arg list (before any
    flags), so leading zse options bind to it instead of the group:
    `zse --dir blah 6991 autotest` -> `zse run --dir blah 6991 autotest`.
    """

    COMMAND_ORDER = ["run", "nosync", "fetch", "shell", "shortcuts", "purge", "config"]
    # Real group-level options — never treated as the start of a shorthand command.
    GROUP_OPTS = {"-h", "--help", "-V", "--version"}

    def list_commands(self, ctx):
        ordered = [c for c in self.COMMAND_ORDER if c in self.commands]
        extras = sorted(c for c in self.commands if c not in self.COMMAND_ORDER)
        return ordered + extras

    def parse_args(self, ctx, args):
        if args and args[0] not in self.commands and args[0] not in self.GROUP_OPTS:
            target = "fetch" if len(args) >= 2 and args[1] == "fetch" else "run"
            args = [target, *args]
        return super().parse_args(ctx, args)


@click.group(
    cls=_DefaultRunGroup,
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.version_option(VERSION_NO, "-V", "--version")
@click.pass_context
def cli(ctx):
    """Submit work to UNSW CSE machines over SSH.

    Anything that isn't a known subcommand is treated as `run`, so
    `zse 6991 autotest lab08` is shorthand for `zse run 6991 autotest lab08`.
    """
    init()
    # `config` manages the file itself, and `shortcuts` only emits shell aliases —
    # neither needs an SSH config, so don't trigger interactive setup for them.
    if ctx.invoked_subcommand not in ("config", "shortcuts"):
        check_configs()


@cli.command(context_settings=PASSTHROUGH_CONTEXT)
@_common_options
@click.argument("command", nargs=-1, required=True)
def run(command, upload_dir, clear, force, exclude, verbose):
    """Upload local files and run COMMAND on the remote.

    Example: zse run 6991 autotest lab08
    """
    args = _build_args(
        command=command,
        interactive=False,
        local=False,
        upload_dir=upload_dir,
        clear=clear,
        force=force,
        exclude=exclude,
        verbose=verbose,
        no_sync=False,
    )
    ssh_connect(args)


@cli.command(context_settings=PASSTHROUGH_CONTEXT)
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose output.")
@click.argument("command", nargs=-1, required=True)
def nosync(command, verbose):
    """Run COMMAND on the remote WITHOUT syncing local files.

    Reuses the per-directory remote workspace from a previous `zse run`, so
    nothing is uploaded. Useful for re-running against already-synced files,
    or for commands that don't need your local files at all.

    Example: zse nosync 6991 autotest lab08
    """
    args = _build_args(
        command=command,
        interactive=False,
        local=False,
        upload_dir="./",
        clear=False,
        force=False,
        exclude=None,
        verbose=verbose,
        no_sync=True,
    )
    ssh_connect(args)


@cli.command(context_settings=PASSTHROUGH_CONTEXT)
@click.option(
    "--to",
    "download_dir",
    type=click.Path(),
    default="./",
    show_default=True,
    help="Local directory to download files into.",
)
@_common_options
@click.argument("command", nargs=-1, required=True)
def fetch(command, download_dir, upload_dir, clear, force, exclude, verbose):
    """Run COMMAND on the remote and download the resulting files.

    Example: zse fetch 6991 fetch lab 00
    """
    args = _build_args(
        command=command,
        interactive=False,
        local=download_dir,
        upload_dir=upload_dir,
        clear=clear,
        force=force,
        exclude=exclude,
        verbose=verbose,
        no_sync=False,
    )
    ssh_connect(args)


@cli.command(context_settings=PASSTHROUGH_CONTEXT)
@_common_options
@click.argument("command", nargs=-1, required=False)
def shell(command, upload_dir, clear, force, exclude, verbose):
    """Upload local files and open an interactive ssh -t shell.

    If COMMAND is given, it is run before dropping into the shell.
    Example: zse shell python
    """
    args = _build_args(
        command=command,
        interactive=True,
        local=False,
        upload_dir=upload_dir,
        clear=clear,
        force=force,
        exclude=exclude,
        verbose=verbose,
        no_sync=False,
    )
    ssh_connect(args)


@cli.command()
@click.option("--zid", default=None, help="zID (e.g. z5555555). Triggers non-interactive write.")
@click.option(
    "--key",
    "key_path",
    default=None,
    help="Path to your SSH private key. Default: ~/.ssh/id_ed25519.",
)
@click.option("--passphrase", default=None, help="Key passphrase (blank if none).")
@click.option(
    "-f", "--force", is_flag=True, help="Overwrite an existing config without prompting."
)
def config(zid, key_path, passphrase, force):
    """Open the zse config in VS Code, or write it non-interactively with --zid/--key.

    \b
    Examples:
      zse config                            # open ~/.zse/config.ini in VS Code
      zse config --zid z5555555             # non-interactive setup using defaults
      zse config --zid z5555555 --key /run/secrets/cse_key --force
    """
    non_interactive = any(v is not None for v in (zid, key_path, passphrase))

    if non_interactive:
        if not zid:
            click.echo(
                Fore.RED + "Error: --zid is required for non-interactive setup." + Style.RESET_ALL,
                err=True,
            )
            sys.exit(1)
        if os.path.exists(CONFIG_PATH) and not force:
            click.echo(
                Fore.RED
                + f"{CONFIG_PATH} already exists. Pass --force to overwrite."
                + Style.RESET_ALL,
                err=True,
            )
            sys.exit(1)
        _write_config_file(
            zid=zid,
            key_path=key_path or "~/.ssh/id_ed25519",
            passphrase=passphrase or "",
        )
        click.echo(Fore.GREEN + f"Config written to {CONFIG_PATH}" + Style.RESET_ALL)
        return

    if not os.path.isfile(CONFIG_PATH):
        create_config()
    click.echo(CONFIG_PATH)
    subprocess.run(["code", CONFIG_PATH], check=False)


def _write_config_file(zid, key_path, passphrase):
    """Writes ~/.zse/config.ini with the given values."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    content = (
        "[server]\n"
        "address = login.cse.unsw.edu.au\n"
        "port = 22\n"
        f"username = {zid}\n"
        "\n"
        "[auth]\n"
        f"private_key_path = {key_path}\n"
        f"passphrase = {passphrase}\n"
    )
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(content)


# Sensible default set of UNSW CSE course codes. Override by passing your own.
DEFAULT_COURSES = [
    "1511", "1521", "1531", "2041", "2521",
    "3121", "3141", "3231", "3331", "6991",
    "9024", "9311", "9417", "9444",
]
# Marker block so re-running `--install` replaces the snippet instead of stacking.
_SHORTCUTS_BEGIN = "# >>> zse shortcuts >>>"
_SHORTCUTS_END = "# <<< zse shortcuts <<<"


def _default_rc_path():
    """Best-guess shell rc file from $SHELL. Returns (path, shell_name)."""
    shell = os.path.basename(os.environ.get("SHELL", "")) or "zsh"
    rc = {"zsh": "~/.zshrc", "bash": "~/.bashrc"}.get(shell, "~/.zshrc")
    return os.path.expanduser(rc), shell


@cli.command()
@click.argument("courses", nargs=-1)
@click.option(
    "-i", "--install", is_flag=True,
    help="Append the aliases to your shell rc file instead of printing them.",
)
@click.option(
    "--rc", "rc_path", type=click.Path(), default=None,
    help="Shell rc file to write to (default: ~/.zshrc or ~/.bashrc from $SHELL).",
)
def shortcuts(courses, install, rc_path):
    """Print shell aliases so a bare course code calls zse.

    With the aliases loaded, `6991 autotest lab08` runs
    `zse 6991 autotest lab08`. These are shell aliases — zse can't intercept a
    bare number itself, since your shell decides what to run before zse starts.

    \b
    Examples:
      zse shortcuts                  # print default UNSW course aliases
      zse shortcuts 6991 1521        # only the codes you pass
      zse shortcuts --install        # append the defaults to your shell rc
      eval "$(zse shortcuts)"        # load them in the current session
    """
    codes = list(courses) or DEFAULT_COURSES
    bad = [c for c in codes if not c.isdigit()]
    if bad:
        click.echo(
            Fore.RED + f"Error: course codes must be numeric: {', '.join(bad)}"
            + Style.RESET_ALL,
            err=True,
        )
        sys.exit(1)

    alias_lines = [f"alias {c}='zse {c}'" for c in codes]

    if not install:
        click.echo("\n".join(alias_lines))
        return

    rc = os.path.expanduser(rc_path) if rc_path else _default_rc_path()[0]
    block = "\n".join([_SHORTCUTS_BEGIN, *alias_lines, _SHORTCUTS_END]) + "\n"

    existing = ""
    if os.path.exists(rc):
        with open(rc, encoding="utf-8") as f:
            existing = f.read()

    # Replace an existing managed block, otherwise append a fresh one.
    if _SHORTCUTS_BEGIN in existing and _SHORTCUTS_END in existing:
        head, _, rest = existing.partition(_SHORTCUTS_BEGIN)
        _, _, tail = rest.partition(_SHORTCUTS_END)
        new_content = head + block.rstrip("\n") + tail
    else:
        sep = "" if existing.endswith("\n") or not existing else "\n"
        new_content = existing + sep + "\n" + block

    with open(rc, "w", encoding="utf-8") as f:
        f.write(new_content)

    click.echo(
        Fore.GREEN + f"Wrote {len(codes)} alias(es) to {rc}" + Style.RESET_ALL
    )
    click.echo(f"Reload with: source {rc}")


@cli.command()
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("-v", "--verbose", is_flag=True, help="Print the exact remote command.")
def purge(yes, verbose):
    """Delete the remote ~/.zse/ directory and everything in it.

    Wipes any temp uploads left over from previous runs.
    """
    target = REMOTE_DIR.rstrip("/")
    display_target = f"~/{target}"
    if not yes and not click.confirm(
        f"Permanently delete {display_target} on the remote?", default=False
    ):
        click.echo("Aborted.")
        return

    ssh_client = _open_ssh_client()
    try:
        sftp = ssh_client.open_sftp()
        try:
            try:
                entries = sorted(sftp.listdir(target))
            except FileNotFoundError:
                click.echo(f"Nothing to purge — {display_target} doesn't exist.")
                return
        finally:
            sftp.close()

        size_bytes = _remote_dir_size_bytes(ssh_client, target)
        size_label = _fmt_size(size_bytes)

        if entries:
            click.echo(
                f"Found {len(entries)} item(s) ({size_label}) in {display_target}:"
            )
            for entry in entries:
                click.echo(f"  {Fore.YELLOW}~/{target}/{entry}{Style.RESET_ALL}")
        else:
            click.echo(f"{display_target} is empty.")

        cmd = f"rm -rf {shlex.quote(target)}"
        if verbose:
            click.echo(f"\n$ {cmd}")

        _stdin, stdout, stderr = ssh_client.exec_command(cmd)
        rc = stdout.channel.recv_exit_status()
        if rc != 0:
            err = stderr.read().decode(errors="replace").strip()
            sys.stderr.write(
                Fore.RED
                + f"Purge failed (exit {rc}): {err or 'unknown error'}\n"
                + Style.RESET_ALL
            )
            sys.exit(1)

        click.echo(
            Fore.GREEN
            + f"\nPurged {display_target} ({size_label} cleared)."
            + Style.RESET_ALL
        )
    finally:
        ssh_client.close()


def _remote_dir_size_bytes(ssh_client, path):
    """Returns total size of `path` on the remote in bytes, or None if unknown."""
    _stdin, stdout, _stderr = ssh_client.exec_command(
        f"du -sb {shlex.quote(path)} 2>/dev/null"
    )
    output = stdout.read().decode(errors="replace").strip()
    if not output:
        return None
    try:
        return int(output.split()[0])
    except (ValueError, IndexError):
        return None


def _fmt_size(n_bytes):
    if n_bytes is None:
        return "size unknown"
    if n_bytes < 1024:
        return f"{n_bytes} B"
    kb = n_bytes / 1024
    if kb < 1024:
        return f"{kb:.1f} KB"
    mb = kb / 1024
    if mb < 1024:
        return f"{mb:.1f} MB"
    return f"{mb / 1024:.2f} GB"


def check_configs():
    """Checks if a config file has been setup"""
    if not os.path.isfile(CONFIG_PATH):
        create_config()


def create_config():
    """Interactive first-run setup. Writes ~/.zse/config.ini."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if os.path.exists(CONFIG_PATH):
        return

    click.echo(
        Style.BRIGHT + Fore.GREEN + "Welcome to zse" + Style.RESET_ALL
        + " — let's set up your config."
    )
    click.echo(
        Style.DIM + "One-time setup. Run `zse config` later to edit." + Style.RESET_ALL
        + "\n"
    )

    zid = click.prompt(
        Fore.CYAN + "Your zID" + Style.RESET_ALL
        + Style.DIM + " (e.g. z5555555)" + Style.RESET_ALL,
        type=str,
    ).strip()
    key_path = click.prompt(
        Fore.CYAN + "Path to your SSH private key" + Style.RESET_ALL
        + Style.DIM + " (press Enter for ~/.ssh/id_ed25519)" + Style.RESET_ALL,
        default="~/.ssh/id_ed25519",
        show_default=False,
    ).strip()
    passphrase = click.prompt(
        Fore.CYAN + "Key passphrase" + Style.RESET_ALL
        + Style.DIM + " (press Enter if none)" + Style.RESET_ALL,
        default="",
        show_default=False,
        hide_input=True,
    )

    expanded_key = os.path.expanduser(key_path)
    if not os.path.isfile(expanded_key):
        click.echo(
            Fore.YELLOW
            + f"\nWarning: {expanded_key} doesn't exist yet."
            + Style.RESET_ALL
        )
        click.echo(f"  Generate one: ssh-keygen -t ed25519 -f {key_path}")
        click.echo(f"  Copy it to CSE: ssh-copy-id {zid}@login.cse.unsw.edu.au")

    try:
        _write_config_file(zid=zid, key_path=key_path, passphrase=passphrase)
    except (OSError, IOError) as e:
        click.echo(Fore.RED + f"Error writing config: {e}" + Style.RESET_ALL)
        sys.exit(1)

    click.echo(Fore.GREEN + f"\nConfig saved to {CONFIG_PATH}" + Style.RESET_ALL)
    click.echo("Run your zse command again to start.")
    sys.exit(0)


def _open_ssh_client():
    """Reads config, opens an authenticated SSH connection, returns the client."""
    config = configparser.ConfigParser(inline_comment_prefixes="#")
    config.read(CONFIG_PATH)

    try:
        server_info = config["server"]
        auth_info = config["auth"]
    except (KeyError, TypeError, ValueError):
        print_err_msg(Error.AUTH)

    ssh_client = paramiko.SSHClient()
    ssh_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        print_status(
            Status.CONNECTING, add=server_info["address"], port=server_info["port"]
        )
    except (KeyError, TypeError, ValueError) as config_err:
        print(config_err)
        print_err_msg(Error.EMPTY)

    if auth_info.get("type") == "password":
        sys.stderr.write(
            Fore.YELLOW
            + "Password auth was removed. Delete ~/.zse/config.ini and re-run "
            + "zse to set up key auth.\n"
            + Style.RESET_ALL
        )
        sys.exit(1)

    key_path = os.path.expanduser(auth_info.get("private_key_path", "") or "")
    key_present = bool(key_path) and os.path.isfile(key_path)

    connect_kwargs = {
        "hostname": server_info["address"],
        "username": server_info["username"],
        "port": int(server_info.get("port", 22)),
        "passphrase": auth_info.get("passphrase") or None,
        "allow_agent": True,
        "look_for_keys": True,
    }
    if key_present:
        connect_kwargs["key_filename"] = key_path

    try:
        ssh_client.connect(**connect_kwargs)
    except AuthenticationException:
        _auth_failure(key_path, key_present)
    except (
        SSHException,
        socket.error,
        socket.timeout,
        KeyboardInterrupt,
    ) as e:
        print(e)
        print_err_msg(Error.CONNECTION)

    print_status(Status.AUTHENTICATING, zid=server_info["username"])
    return ssh_client


def _auth_failure(key_path, key_present):
    """Print a clear hint about which auth methods were available, then exit."""
    agent_sock = os.environ.get("SSH_AUTH_SOCK")
    key_line = (
        f"  Configured key: {key_path} ({'found' if key_present else 'not found'})"
        if key_path
        else "  Configured key: (none)"
    )
    agent_line = (
        f"  SSH agent: {agent_sock}"
        if agent_sock
        else "  SSH agent: not detected (SSH_AUTH_SOCK unset)"
    )
    sys.stderr.write(
        Fore.RED
        + "Authentication failed.\n"
        + Style.RESET_ALL
        + f"{key_line}\n"
        + f"{agent_line}\n\n"
        + "Try one of:\n"
        + "  - ssh-add <your key> (then re-run zse)\n"
        + "  - forward your agent into this shell (ssh -A from a host that has the key)\n"
        + "  - point private_key_path in ~/.zse/config.ini at a valid key file\n"
    )
    sys.exit(1)


def _project_token():
    """Stable per-cwd hash used as the remote workspace name.

    Same local directory → same remote dir, so rsync can do incremental syncs
    across runs. Truncated SHA-256 is plenty (we only need uniqueness across a
    student's own projects, not a cryptographic guarantee).
    """
    cwd = os.path.realpath(os.getcwd())
    return hashlib.sha256(cwd.encode()).hexdigest()[:10]


def _rsync_ssh_arg(server_info, auth_info):
    """Builds the `-e ssh ...` arg for rsync, matching our key + port config."""
    port = str(server_info.getint("port", fallback=22))
    parts = ["ssh", "-p", port, "-o", "StrictHostKeyChecking=accept-new"]
    key_path = os.path.expanduser(auth_info.get("private_key_path", "") or "")
    if key_path and os.path.isfile(key_path):
        parts.extend(["-i", key_path])
    # Otherwise system ssh falls back to the agent / default key search,
    # matching the paramiko side of the auth flow.
    return shlex.join(parts)


def _requested_excludes(args):
    """Return the patterns supplied through --exclude."""
    raw_excludes = getattr(args, "exclude", None)
    if not raw_excludes:
        return []
    return [
        pattern
        for pattern in re.split(r"[,\s]+", raw_excludes.strip())
        if pattern
    ]


def _is_default_ignored_name(name):
    """Whether a single path component matches a built-in ignore rule."""
    if name in IGNORE_DIRS:
        return True
    if any(name.startswith(prefix) for prefix in IGNORE_PREFIXES):
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in IGNORE_GLOBS)


def _is_compiled_binary(path):
    """Detect compiled files even when they have no extension (for example a.out)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as binary_file:
            header = binary_file.read(8)
    except OSError:
        return False
    return any(header.startswith(magic) for magic in COMPILED_BINARY_MAGICS)


def _escape_rsync_pattern(path):
    """Escape rsync wildcard characters in a literal project-relative path."""
    escaped = path.replace("\\", "\\\\")
    for character in "*?[]":
        escaped = escaped.replace(character, f"\\{character}")
    return escaped


def _compiled_binary_excludes(local_dir):
    """Build anchored rsync exclusions for extensionless compiled files."""
    binary_excludes = []
    source_root = os.path.realpath(local_dir)
    for current_dir, dir_names, file_names in os.walk(source_root):
        # Do not traverse directories rsync will ignore anyway. In particular,
        # this keeps scanning a Rust project cheap even with a large target/.
        dir_names[:] = sorted(
            name for name in dir_names if not _is_default_ignored_name(name)
        )
        for file_name in sorted(file_names):
            if _is_default_ignored_name(file_name):
                continue
            local_path = os.path.join(current_dir, file_name)
            if not _is_compiled_binary(local_path):
                continue
            relative_path = os.path.relpath(local_path, source_root).replace(
                os.sep, "/"
            )
            binary_excludes.append(
                f"--exclude=/{_escape_rsync_pattern(relative_path)}"
            )
    return binary_excludes


def _rsync_excludes(args, local_dir=None):
    excludes = ["--exclude=.git", "--exclude=.*", "--exclude=_*"]
    excludes.extend(
        f"--exclude={directory}/"
        for directory in IGNORE_DIRS
        if directory != ".git"
    )
    excludes.extend(f"--exclude={pattern}" for pattern in IGNORE_GLOBS)
    excludes.extend(
        f"--exclude={pattern}" for pattern in _requested_excludes(args)
    )
    if local_dir is not None:
        excludes.extend(_compiled_binary_excludes(local_dir))
    # Supplement the safe defaults with each project's own generated-file
    # rules. The '-' modifier treats every .gitignore entry as an exclusion.
    excludes.append("--filter=:- .gitignore")
    return excludes


def _rsync_upload(args, local_dir, remote_dir):
    """Sync local_dir → remote_dir via rsync. Returns the rsync exit code."""
    config = configparser.ConfigParser(inline_comment_prefixes="#")
    config.read(CONFIG_PATH)
    server_info = config["server"]
    auth_info = config["auth"]
    user = server_info["username"]
    host = server_info["address"]

    cmd = ["rsync", "-az", "--delete"]
    if args.verbose:
        cmd.append("-v")
    cmd.extend(["-e", _rsync_ssh_arg(server_info, auth_info)])
    cmd.extend(_rsync_excludes(args, local_dir))
    cmd.extend([
        f"{os.path.realpath(local_dir).rstrip('/')}/",
        f"{user}@{host}:{remote_dir.rstrip('/')}/",
    ])

    if args.verbose:
        click.echo("$ " + shlex.join(cmd))
    return subprocess.call(cmd)


def _rsync_download(args, remote_dir, local_dir):
    """Sync remote_dir → local_dir via rsync. Returns the rsync exit code.

    Never passes --delete, so existing local files outside the fetch payload
    can't be removed. Without --force, --ignore-existing means present local
    files are also never overwritten.
    """
    config = configparser.ConfigParser(inline_comment_prefixes="#")
    config.read(CONFIG_PATH)
    server_info = config["server"]
    auth_info = config["auth"]
    user = server_info["username"]
    host = server_info["address"]

    cmd = ["rsync", "-az"]
    if not args.force:
        cmd.append("--ignore-existing")
    if args.verbose:
        cmd.append("-v")
    cmd.extend(["-e", _rsync_ssh_arg(server_info, auth_info)])
    cmd.extend([
        f"{user}@{host}:{remote_dir.rstrip('/')}/",
        f"{os.path.realpath(local_dir).rstrip('/')}/",
    ])

    if args.verbose:
        click.echo("$ " + shlex.join(cmd))
    return subprocess.call(cmd)


def _validate_fetch_dest(local_dir):
    """Refuse obviously dangerous fetch destinations (~, /, ~/.ssh, ~/.zse)."""
    resolved = os.path.realpath(os.path.expanduser(local_dir))
    blocked = {
        os.path.realpath(os.path.expanduser("~")),
        os.path.realpath(os.path.expanduser("~/.ssh")),
        os.path.realpath(os.path.expanduser("~/.zse")),
        "/",
    }
    if resolved in blocked:
        sys.stderr.write(
            Fore.RED
            + f"Refusing to fetch into {resolved} — pick a subdirectory instead.\n"
            + Style.RESET_ALL
        )
        sys.exit(1)


def _unsafe_sync_source(local_dir):
    """Return the resolved path if syncing from it would upload your whole home
    dir / filesystem root, else None.

    `zse` defaults to syncing the current directory, so running it from ~ (or a
    parent of ~) would try to upload every file you own — almost always a
    mistake.
    """
    resolved = os.path.realpath(os.path.expanduser(local_dir))
    home = os.path.realpath(os.path.expanduser("~"))
    sensitive = {
        home,
        os.path.realpath(os.path.expanduser("~/.ssh")),
        os.path.realpath(os.path.expanduser("~/.zse")),
    }
    # resolved is "/" or home itself, or an ancestor of home (e.g. /Users).
    is_ancestor_of_home = home == resolved or home.startswith(resolved + os.sep)
    if resolved == "/" or resolved in sensitive or is_ancestor_of_home:
        return resolved
    return None


def ssh_connect(args):
    """Sets up SSH connection and dispatches the command."""
    ssh_client = _open_ssh_client()
    read_command(args, ssh_client)
    ssh_client.close()


def read_command(args, ssh_client):
    """Reads the user command, and directs to correct function"""
    try:
        execute_user_command(ssh_client, args)
    except (
        SSHException,
        IOError,
        OSError,
        subprocess.CalledProcessError,
        KeyboardInterrupt,
    ):
        sys.exit(1)


def execute_user_command(ssh_client, args, s=None):
    """Executes the user's command in the remote shell."""
    parent = REMOTE_DIR.rstrip("/")
    # Ensure ~/.zse exists with sane perms (rsync won't create the parent for us).
    _stdin, stdout, _stderr = ssh_client.exec_command(
        f"mkdir -m 700 -p {shlex.quote(parent)}"
    )
    stdout.channel.recv_exit_status()

    print_status(Status.SFTP)
    sftp = ssh_client.open_sftp()
    local_dir = args.dir if args.dir else "./"

    if args.local:
        # fetch: ephemeral temp workspace, sftp-based download afterwards.
        remote_dir = os.path.join(parent, secrets.token_hex(4))
        run_and_download(sftp, remote_dir, ssh_client, args)
    else:
        # run / shell: stable per-cwd workspace so rsync can do incremental syncs.
        remote_dir = os.path.join(parent, _project_token())
        if args.clear:
            if args.verbose:
                print(f"Clearing remote directory {remote_dir}")
            _stdin, stdout, _stderr = ssh_client.exec_command(
                f"rm -rf {shlex.quote(remote_dir)}"
            )
            stdout.channel.recv_exit_status()
        upload_and_run(sftp, local_dir, remote_dir, ssh_client, args)


def upload_and_run(sftp, local_dir, remote_dir, ssh_client, args, *, s=None):
    """Syncs local files via rsync, then runs the user command (or shell)."""
    skip_sync = args.nosync
    if not skip_sync:
        unsafe = _unsafe_sync_source(local_dir)
        if unsafe:
            # Syncing your whole home dir is almost always a mistake — skip the
            # upload but still run the command the user asked for.
            sys.stderr.write(
                Fore.YELLOW
                + f"Not uploading {unsafe} — that would sync your whole home "
                + "directory. Running without syncing.\n"
                + Style.RESET_ALL
                + "Use `zse nosync ...` to silence this, or run from / pass "
                + "--dir a project folder to sync it.\n"
            )
            skip_sync = True

    if skip_sync:
        # Skip the upload; just make sure the workspace exists so the `cd` into
        # it (and any prior synced files) still works.
        if args.verbose:
            print(f"Skipping file sync; using {remote_dir}")
        _stdin, stdout, _stderr = ssh_client.exec_command(
            f"mkdir -m 700 -p {shlex.quote(remote_dir)}"
        )
        stdout.channel.recv_exit_status()
    else:
        if args.verbose:
            print(f"Files will be synced to: {remote_dir}")

        rc = _rsync_upload(args, local_dir, remote_dir)
        if rc != 0:
            sys.stderr.write(
                Fore.RED + f"\nrsync failed (exit {rc}). Aborting.\n" + Style.RESET_ALL
            )
            sys.exit(rc)
        print_status(Status.SYNCING)

    if not args.interactive:
        ssh_client.exec_command("export TERM=xterm-256color")
        # `give`, `give-crate`, `<course> give …` etc. all prompt for "yes" to
        # confirm submission. exec_command doesn't forward our stdin, so auto-answer.
        wants_give_bypass = any(
            arg.split()[0].startswith("give") for arg in args.command if arg
        )
        give_bypassed_user_cmd = (
            "yes | " + " ".join(args.command)
            if wants_give_bypass
            else " ".join(args.command)
        )
        command = f'cd "{remote_dir}" && {give_bypassed_user_cmd}'
        if args.verbose:
            print(f"Running command: {command}")
        print_status(Status.SENT, command=" ".join(args.command))
        print_status(Status.OUTPUT)

        _stdin, stdout, stderr = ssh_client.exec_command(command, get_pty=True)
        try:
            read_terminal(stdout, stderr)
        except KeyboardInterrupt:
            pass

        # Stable per-cwd dir stays put — next run will rsync only the diff.
        ssh_client.close()
        sys.exit(0)

    # --- Interactive shell: system ssh -t session ---
    try:
        sftp.close()
    except Exception:
        pass
    try:
        ssh_client.close()
    except Exception:
        pass

    config = configparser.ConfigParser(inline_comment_prefixes="#")
    config.read(CONFIG_PATH)
    server_info = config["server"]

    user = server_info["username"]
    host = server_info["address"]
    port = str(server_info.getint("port", fallback=22))

    remote_cmd = (
        shlex.join(["cd", remote_dir])  # cd into per-project dir
        + (
            (" && " + " ".join(args.command)) if args.command else ""
        )
        + "; bash"  # launch shell, keep workspace for next sync
    )

    ssh_cmd = ["ssh", "-t", "-p", port, f"{user}@{host}", remote_cmd]

    if args.verbose:
        print(f"Launching interactive session: {' '.join(ssh_cmd)}")

    print_status(Status.SENT, command=" ".join(args.command))
    print_status(Status.OUTPUT)

    proc = subprocess.Popen(ssh_cmd, stdin=None, stdout=None, stderr=None)
    rc = proc.wait()

    print_status(Status.END_OUTPUT)
    print_status(Status.EXIT_STAT, exit_stat=rc)
    sys.exit(rc)


def run_and_download(sftp, remote_dir, ssh_client, args):
    """Runs the remote command, then rsyncs the resulting files back to local."""
    local_dir = args.local if args.local else "./"
    _validate_fetch_dest(local_dir)

    sftp.mkdir(remote_dir)
    ssh_client.exec_command("export TERM=xterm-256color")
    command = f'cd "{remote_dir}" && {" ".join(args.command)}'
    print_status(Status.SENT, command=" ".join(args.command))
    _stdin, stdout, stderr = ssh_client.exec_command(command, get_pty=True)

    print_status(Status.OUTPUT)
    try:
        read_terminal(stdout, stderr)
    except KeyboardInterrupt:
        pass

    os.makedirs(os.path.expanduser(local_dir), exist_ok=True)
    rc = _rsync_download(args, remote_dir, local_dir)
    if rc != 0:
        sys.stderr.write(
            Fore.RED + f"\nrsync failed (exit {rc}). Aborting.\n" + Style.RESET_ALL
        )
        sys.exit(rc)
    if not args.force and not args.verbose:
        click.echo(
            Style.DIM
            + "  (skipped any pre-existing local files — use --force to overwrite)"
            + Style.RESET_ALL
        )

    ssh_client.exec_command(f"rm -rf ~/{shlex.quote(remote_dir)}")
    if args.verbose:
        print(f"Cleared remote directory {remote_dir}")

    sys.exit(0)


def read_terminal(stdout, stderr):
    """
    Stream stdout/stderr in (semi) real-time without blocking forever on readline().
    Interleaves both streams and allows KeyboardInterrupt to be raised promptly.
    """
    chan = stdout.channel  # same channel backs both stdout/stderr
    chan.settimeout(0.1)  # short timeout makes the loop interruptible

    try:
        while True:
            try:
                if chan.recv_ready():
                    sys.stdout.buffer.write(chan.recv(4096))
                    sys.stdout.flush()
                if chan.recv_stderr_ready():
                    sys.stderr.buffer.write(chan.recv_stderr(4096))
                    sys.stderr.flush()
            except socket.timeout:
                pass  # just poll again

            if chan.exit_status_ready():
                break

            time.sleep(0.03)  # keep CPU calm
    except KeyboardInterrupt:
        print()
        chan.send("\x03")  # Ctrl c
        chan.send("\x04")  # Ctrl d
    finally:
        print_status(Status.END_OUTPUT)
        # print("Sent CTRL-C to server")
        # Send CTRL-C to the server so we dont have infinite loop if server is in a loop.
        exit_status = chan.recv_exit_status()

        print_status(Status.EXIT_STAT, exit_stat=exit_status)


def download_dir(sftp, remote_path, local_path, args):
    """Recursively download remote directories and their files."""
    try:
        os.makedirs(local_path, exist_ok=True)

        for item in sftp.listdir_attr(remote_path):
            remote_item_path = f"{remote_path}/{item.filename}"
            local_item_path = os.path.join(local_path, item.filename)

            if stat.S_ISDIR(item.st_mode):
                if args.verbose:
                    print(f"Entering directory: {remote_item_path}")
                download_dir(sftp, remote_item_path, local_item_path, args)

                if args.clear:
                    sftp.rmdir(remote_item_path)
                    if args.verbose:
                        print(f"Deleted remote directory: {remote_item_path}")
            else:
                handle_file(sftp, item, remote_item_path, local_item_path, args)
    except KeyboardInterrupt:
        print(Fore.RED + "\nConnection closed by user." + Style.RESET_ALL)
        sys.exit(0)


def handle_file(sftp, item, remote_item_path, local_item_path, args):
    """Handles downloading a single file and optionally clearing it."""
    if args.verbose:
        print(f"Processing file: {remote_item_path}")

    if os.path.isfile(local_item_path) and not args.force:
        user_input = input(
            f"{item.filename} already exists. Replace it? (y/n): "
        ).lower()
        if user_input not in ["y", "yes"]:
            if args.verbose:
                print(f"Skipped: {remote_item_path}")
            return

    sftp.get(remote_item_path, local_item_path)
    if args.verbose:
        print(f"Downloaded: {remote_item_path} to {local_item_path}")

    if args.clear:
        sftp.remove(remote_item_path)
        if args.verbose:
            print(f"Deleted remote file: {remote_item_path}")


def should_ignore(path, args):
    """Helper function to determine what files/folders to ignore when syncing"""
    base_name = os.path.basename(path)
    if _is_default_ignored_name(base_name):
        return True
    if _is_compiled_binary(path):
        return True
    normalized_path = os.fspath(path).replace(os.sep, "/")
    for pattern in _requested_excludes(args):
        normalized_pattern = pattern.rstrip("/")
        if fnmatch.fnmatchcase(base_name, normalized_pattern):
            return True
        if fnmatch.fnmatchcase(normalized_path, normalized_pattern):
            return True
    return False


def sftp_recursive_put(sftp, local_path, remote_path, args):
    """Recursively looks through directories to find files to sync"""
    try:
        if should_ignore(local_path, args):
            if args.verbose:
                print(f"Ignoring: {local_path}")
            return

        if os.path.isdir(local_path):
            try:
                sftp.stat(remote_path)
            except FileNotFoundError:
                if args.verbose:
                    print(f"Creating remote directory: {remote_path}")
                sftp.mkdir(remote_path)

            for item in os.listdir(local_path):
                sftp_recursive_put(
                    sftp,
                    os.path.join(local_path, item),
                    f"{remote_path}/{item}".replace("\\", "/"),
                    args,
                )
        else:
            loading_symbols = ["⠋", "⠙", "⠸", "⠴", "⠦", "⠇"]
            for i in range(len(loading_symbols) * 3):
                terminal_length = shutil.get_terminal_size().columns
                print(
                    f"\r\033[KSyncing file: "
                    f"{loading_symbols[i % len(loading_symbols)]} "
                    f"{local_path} -> "
                    f"{remote_path}"[:terminal_length],
                    flush=True,
                    end="",
                )
            print(
                f"\r\033[KTransferring file: {local_path} -> {remote_path}"[
                    :terminal_length
                ],
                flush=True,
                end="",
            )
            sftp.put(local_path, remote_path)
    except KeyboardInterrupt:
        print(Fore.RED + "\nConnection closed by user." + Style.RESET_ALL)
        sys.exit(0)


def print_err_msg(errno):
    """Helper function that prints error messages"""
    if errno == Error.CONNECTION:
        sys.stderr.write(
            f"{Fore.RED}"
            + "Error: Cannot connect to CSE server. Review config file @ "
            + f"{CONFIG_PATH}."
            + f"{Fore.RESET}\n"
        )
    elif errno == Error.AUTH:
        sys.stderr.write(
            Fore.RED
            + "Error: Reading authentication method failed."
            + Fore.RESET
            + "\n"
        )
    elif errno == Error.EMPTY:
        sys.stderr.write(
            f"{Fore.RED}"
            + "Error: Reading config.ini failed. Review config file @ "
            + f"{CONFIG_PATH}"
            + f"{Fore.RESET}"
        )
    elif Error.REMOVAL:
        sys.stderr.write(
            f"{Fore.RED}"
            + "Error: Cannot delete remote directory. Please review file permissions."
            + f"{Fore.RESET}"
        )
    sys.exit(1)


def create_status_printer():
    """Helper function to generate satus messages"""
    counter = 0

    def _print_status(status_num, **kwargs):
        nonlocal counter

        non_increment = {Status.OUTPUT, Status.END_OUTPUT, Status.EXIT_STAT}

        if status_num not in non_increment:
            counter += 1
            total_steps = 5
            sys.stdout.write(f"\r\033[K\033[1;90m[{counter}/{total_steps}]\033[0m\t")

        command = kwargs.get("command")
        add = kwargs.get("add")
        port = kwargs.get("port")
        zid = kwargs.get("zid")
        exit_stat = kwargs.get("exit_stat")

        if status_num == Status.CONNECTING:
            sys.stdout.write(
                f"Connecting to: \033[3;36m{add}:\033[3;35m{port}\033[0m\n"
            )
        elif status_num == Status.AUTHENTICATING:
            sys.stdout.write(f"Authenticated as: \033[3;32m{zid}\033[0m\n")
        elif status_num == Status.SFTP:
            sys.stdout.write("Preparing remote workspace\033[0m\n")
        elif status_num == Status.SYNCING:
            sys.stdout.write("Synced local files to remote\n")
        elif status_num == Status.SENT:
            sys.stdout.write(f"Command sent: \033[33m{command}\033[0m\n")
        elif status_num == Status.OUTPUT:
            sys.stdout.write(
                "\033[1;35m=============== Output ===============\033[0m\n"
            )
        elif status_num == Status.END_OUTPUT:
            sys.stdout.write(f"\033[1;35m{'=' * 38}\033[0m\n")
        elif status_num == Status.EXIT_STAT:
            colour = "32" if exit_stat == 0 else "31"
            sys.stdout.write(f"\033[1;{colour}mExit status: {exit_stat}\033[0m\n")

    return _print_status


print_status = create_status_printer()

if __name__ == "__main__":
    cli()
