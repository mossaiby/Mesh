import argparse
import asyncio
import os
import sys
from engine import MeshEngine
from glyphs import set_ascii_mode


def set_terminal_title(title: str) -> None:
    """Set the terminal window/tab title across Windows, macOS, and Linux."""
    if not sys.stdout.isatty():
        return

    if sys.platform == "win32":
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW(title)
    else:
        # OSC 0 sets both window title and icon/tab name in Unix terminals
        sys.stdout.write(f"\033]0;{title}\007")
        sys.stdout.flush()


def main():
    set_terminal_title("Mesh")

    parser = argparse.ArgumentParser(description="Mesh - Modern AI Harness CLI")
    parser.add_argument("script", nargs="?", help="Optional path to a script file to execute on launch")
    parser.add_argument("-f", "--file", help="Path to a script file to execute on launch")
    parser.add_argument("-n", "--non-interactive", action="store_true", help="Exit automatically after running script file")
    parser.add_argument("-C", "--cwd", "--dir", dest="cwd", help="Set the initial working directory before starting Mesh (defaults to the directory Mesh was launched from)")

    # Logging and Session CLI flags
    parser.add_argument("-l", "--log", nargs="?", const="session.md", help="Enable Markdown session logging to specified file (default: session.md)")
    parser.add_argument("-s", "--session", help="Load or create a named disk session under sessions/")
    parser.add_argument("-r", "--resume", action="store_true", help="Resume the most recently saved disk session")
    parser.add_argument("--ascii", action="store_true", help="Replace all emoji/Unicode symbols in Mesh's output with plain-ASCII equivalents, for terminals that can't render Unicode")

    # Front end
    parser.add_argument("-g", "--gui", action="store_true", help="Use the graphical interface in its own window instead of the terminal")
    parser.add_argument("--browser", action="store_true", help="Like --gui, but in a tab of your web browser")

    parsed_args = parser.parse_args()
    script_path = parsed_args.file or parsed_args.script

    # Must happen before anything is printed: every symbol Mesh prints reads
    # this flag at print time to decide between its Unicode form and its
    # plain-ASCII fallback (see glyphs.py).
    set_ascii_mode(parsed_args.ascii)

    if parsed_args.cwd:
        target_dir = os.path.abspath(os.path.expanduser(parsed_args.cwd))
        if not os.path.isdir(target_dir):
            print(f"[Error] Working directory '{parsed_args.cwd}' does not exist or is not a directory.", file=sys.stderr)
            sys.exit(1)
        os.chdir(target_dir)

    engine = MeshEngine()
    run_args = dict(
        script_file=script_path,
        non_interactive=parsed_args.non_interactive,
        log_file=parsed_args.log,
        session_name=parsed_args.session,
        resume_latest=parsed_args.resume
    )
    if parsed_args.gui or parsed_args.browser:
        from ui.web import run_gui  # needs aiohttp, which the terminal does not
        session = run_gui(engine, use_browser=parsed_args.browser, **run_args)
    else:
        session = engine.run(**run_args)
    try:
        asyncio.run(session)
    except (KeyboardInterrupt, EOFError):
        pass


if __name__ == "__main__":
    main()
