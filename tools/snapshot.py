"""Render every screen of a zone as a self-contained static page.

Why this exists: the app's output is HTML pushed over a live stream, which makes
it awkward to look at without a running IOC and a browser on the same network.
`python tools/snapshot.py` freezes one render of each screen — values and all —
into a folder of plain files that open anywhere, so a layout can be reviewed,
diffed against an earlier snapshot, or sent to someone for comment.

    python tools/snapshot.py --zone TESTZ --out /tmp/snapshot

The stream is removed (`data-init`), so nothing tries to connect and the page
stays exactly as it was rendered. Everything else — the markup, the stylesheet,
the tones — is byte-for-byte what an operator's browser receives.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


async def render_all(out: Path) -> list[tuple[str, str]]:
    """One frozen render of every screen, signed in as the built-in account.

    Quart's test client drives the app in-process — no socket, no browser —
    which is all a layout review needs. `app.test_app()` runs the startup and
    shutdown hooks, so the hub is warm and the pages have real values on them.
    """
    from core.server import create_app

    app = create_app()
    pages: list[tuple[str, str]] = []
    async with app.test_app():
        client = app.test_client()
        # DEV=1 is set below, so this account exists; without a session every
        # screen would render as a redirect to the login form.
        await client.post("/login", form={"username": "test", "password": "test"})
        stats = await (await client.get("/stats")).get_json()
        screens: dict[str, str] = {}
        for slug, screen in stats["screens"].items():
            screens[slug] = (await (await client.get(f"/{slug}")).get_data()).decode()
            write(out, slug, screens[slug], screen["title"], pages)
        # The detail views components own, each frozen open: its screen with
        # the view patched into its slot, the way Datastar would. A register
        # tree is layout too, and it is laid out in its laser's column.
        for slug in stats.get("detail_views", []):
            response = await client.get(f"/{slug}")
            fragment = await open_first_module(client, (await response.get_data()).decode())
            slot = response.headers["datastar-selector"].removeprefix("#")
            empty = f'id="{slot}"></div>'
            screen = screens[slug.split("/", 1)[0]]
            assert empty in screen, f"no slot for {slug} on its screen"
            write(out, slug, screen.replace(empty, f'id="{slot}">{fragment}</div>', 1), slug, pages)
    return pages


async def open_first_module(client, fragment: str) -> str:
    """A register tree frozen with its first module open, as an operator sees
    it after one click: its rows are fetched when it is opened (`/api/module`),
    and a tree of headers alone has no rows to review. The rest stay shut, as
    the view arrives."""
    found = re.search(r'<div class="register-list" id="(?P<key>[^"]+)-m0"[^>]*>', fragment)
    if found is None:
        return fragment
    response = await client.get(f"/api/module?component={found['key']}&module=0")
    rows = (await response.get_data()).decode()
    shown = found.group(0).replace(' style="display:none"', "")
    head = fragment.rindex('<button type="button" class="module-head"', 0, found.start())
    opened = (
        fragment[:head]
        + '<button type="button" aria-expanded="true"'
        + fragment[head + len('<button type="button"') : found.start()]
    )
    return opened + shown + rows + fragment[found.end() :]


def write(out: Path, slug: str, html: str, title: str, pages: list[tuple[str, str]]) -> None:
    """Freeze one render into a file that opens from anywhere."""
    # No stream, no vendored JS: a frozen page, and one less thing that has to
    # resolve for it to open from a file:// URL.
    html = re.sub(r'\s*data-init="[^"]*"', "", html)
    html = re.sub(r"\s*<script[^>]*></script>", "", html)
    html = re.sub(r'href="/static/css/hmi\.css(\?v=\w+)?"', 'href="css/hmi.css"', html)
    # A detail view's slug has the screen in it, so the file is named flat
    # rather than nested in a folder nobody would look in.
    name = slug.replace("/", "-")
    (out / f"{name}.html").write_text(html)
    pages.append((name, title))
    print(f"{out / (name + '.html')}  ({len(html)} bytes)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--zone", default=os.environ.get("ZONE_CODE", "TESTZ"))
    ap.add_argument("--out", default="snapshot", type=Path)
    args = ap.parse_args()

    os.environ["ZONE_CODE"] = args.zone
    os.environ.setdefault("EPICS_BACKEND", "sim")
    # The snapshot signs in with the built-in account, so it needs it.
    os.environ.setdefault("DEV", "1")

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    static = HERE / "core" / "static"
    shutil.copytree(static / "css", out / "css", dirs_exist_ok=True)

    pages = asyncio.run(render_all(out))

    index = out / "index.html"
    links = "\n".join(
        f'    <li><a href="{slug}.html">{title}</a></li>' for slug, title in pages
    )
    index.write_text(
        "<!doctype html>\n<html><head><meta charset='utf-8'>"
        f"<title>{args.zone} screens</title></head><body>\n"
        f"  <h1>zone {args.zone}</h1>\n  <ul>\n{links}\n  </ul>\n</body></html>\n"
    )
    print(index)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
