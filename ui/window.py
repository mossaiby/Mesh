"""The native window of the web UI, run as `python -m ui.window` by ui/web.py.

Reads the page address from stdin. Exits with 0 when the user closes the window.
"""
import sys


def main() -> None:
    url = sys.stdin.readline().strip()
    import webview
    webview.create_window("Mesh", url, width=1100, height=820, min_size=(480, 360), text_select=True)
    webview.start()


if __name__ == "__main__":
    main()
