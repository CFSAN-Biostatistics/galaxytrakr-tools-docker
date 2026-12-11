"""``blast-proxy serve``: run the proxy (one process, one worker: the pacer must be global)."""

from __future__ import annotations

import argparse

import uvicorn


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(prog="blast-proxy")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the HTTP API and the NCBI scheduler")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    if args.cmd == "serve":
        # workers=1 is deliberate: a second process would have its own pacer
        # and double the request rate NCBI sees from this host.
        uvicorn.run(
            "blast_proxy.api:app_from_env", factory=True, host=args.host, port=args.port,
            workers=1, proxy_headers=True, log_level="info",
        )


if __name__ == "__main__":
    main()
