"""Spike: watch the shared browser while a person clicks, then write what it saw.

    uv run python scripts/spike_capture.py OUT_DIR [--url URL] [--profile DIR] [--headless]

Prints each API call as it settles. Type a step name and press Enter to start a new step.
Ctrl+C takes a last screenshot, writes OUT_DIR/summary.json and leaves the browser open.
"""

import argparse
import asyncio
import json
import signal
import sys
from pathlib import Path

from playwright.async_api import Error as PlaywrightError

from voiceqa import chrome
from voiceqa.capture import NetworkCall, Recorder


def print_call(call: NetworkCall) -> None:
    if not call.is_api:
        return
    outcome = call.failure or call.status
    took = f"{(call.finished - call.time) * 1000:.0f}ms" if call.finished else ""
    print(f"  tab {call.tab}  {call.method} {outcome}  {call.url}  {took}", flush=True)


async def record(endpoint: chrome.Endpoint, out: Path) -> None:
    recorder = Recorder(on_call=print_call)
    await recorder.attach(endpoint.http_url)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGINT, stop.set)

    def read_step() -> None:
        line = sys.stdin.readline()
        if not line:
            loop.remove_reader(sys.stdin)
        elif name := line.strip():
            recorder.start_step(name)
            print(f"step: {name}", flush=True)

    loop.add_reader(sys.stdin, read_step)
    print(f"recording {endpoint.browser} at {endpoint.http_url}; Ctrl+C to stop", flush=True)
    await stop.wait()
    loop.remove_reader(sys.stdin)

    recorder.end_step()
    try:
        await recorder.screenshot(out / "last.png")
    except (PlaywrightError, RuntimeError) as e:
        print(f"no screenshot: {e}", file=sys.stderr)
    await recorder.flush()
    summary = recorder.summary()
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    await recorder.close()
    print(f"{len(summary['calls'])} calls, {len(summary['errors'])} page errors -> {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path, help="folder for summary.json and screenshots")
    parser.add_argument("--url", default="about:blank", help="first page when launching")
    parser.add_argument("--profile", type=Path, default=chrome.PROFILE_DIR)
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    endpoint = chrome.ensure_running(args.profile, url=args.url, headless=args.headless)
    asyncio.run(record(endpoint, args.out))


if __name__ == "__main__":
    main()
