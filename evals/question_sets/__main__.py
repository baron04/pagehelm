"""CLI for validating and viewing evaluation question sets.

Examples:
    python -m evals.question_sets --check path/to/set-dir
    python -m evals.question_sets --list path/to/eval-sets-root
    python -m evals.question_sets --serve --root path/to/eval-sets-root
"""
from __future__ import annotations

import argparse
import http.server
from pathlib import Path

from evals.question_sets.format import (
    GOLD,
    INPUTS,
    SKIP_DIRS,
    check_set,
    discover_sets,
    render_viewer_html,
)


def _scan_root(root: Path) -> list[tuple[str, Path, Path | None]]:
    root = root.resolve()
    folders: set[Path] = set()
    for name in (GOLD, *INPUTS):
        for candidate in root.rglob(name):
            rel = candidate.relative_to(root)
            if SKIP_DIRS & set(rel.parts):
                continue
            parent = candidate.parent
            if parent.name == "private" and parent.parent != root.parent:
                folders.add(parent.parent)
            else:
                folders.add(parent)
    out: list[tuple[str, Path, Path | None]] = []
    for folder in sorted(folders):
        rel_parts = folder.relative_to(root).parts
        group = rel_parts[0] if len(rel_parts) > 1 else root.name
        out.append((group, folder, None))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and inspect evaluation question sets.")
    parser.add_argument("--check", metavar="DIR", help="Validate one question-set directory against the format")
    parser.add_argument(
        "--list",
        nargs="?",
        const="",
        default=None,
        metavar="DIR",
        help="List discovered sets under DIR (or --root) and check format",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Root directory to scan for --list / --serve / --output")
    parser.add_argument("--output", type=Path, default=None, help="Write static HTML viewer to this path")
    parser.add_argument("--serve", action="store_true", help="Serve live HTML viewer on 127.0.0.1:--port")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    if args.check is not None:
        target = Path(args.check).resolve()
        problems = check_set(target)
        for line in problems:
            print("NOT TO FORMAT:", line)
        print(f"{args.check}: {'ok' if not problems else str(len(problems)) + ' problem(s)'}")
        return 1 if problems else 0

    root = (Path(args.list) if args.list else args.root).resolve()
    entries = _scan_root(root)
    if args.list is not None:
        sets, problems = discover_sets(entries, base_root=root)
        for one in sets:
            print(f"{one['phase']:16} {len(one['questions']):4}  {'gold' if one['gold'] else 'no gold':7}  {one['path']}")
        print(f"{len(sets)} sets, {sum(len(s['questions']) for s in sets)} questions")
        for line in problems:
            print("NOT TO FORMAT:", line)
        return 1 if problems else 0

    if args.serve:
        class LiveHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                sets, _ = discover_sets(_scan_root(root), base_root=root)
                body = render_viewer_html(sets).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *log_args):
                return

        print(f"http://127.0.0.1:{args.port}  (reads the files on every load; Ctrl-C to stop)")
        http.server.ThreadingHTTPServer(("127.0.0.1", args.port), LiveHandler).serve_forever()
        return 0

    if args.output is not None:
        sets, _ = discover_sets(entries, base_root=root)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(render_viewer_html(sets), encoding="utf-8")
        print(f"wrote {args.output}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
