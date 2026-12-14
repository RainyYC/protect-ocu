"""CLI：serve（默认）/ demo。"""

from __future__ import annotations

import argparse
import os
import sys

from .audit import Audit
from .gateway import LogGateway
from .ncet import Inventory, NceTClient, NceTGateway
from .server import make_server
from .service import OcuService


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ocu", description="OCU 保护交叉收敛（先删后建，日志可审查）"
    )
    parser.add_argument(
        "mode",
        nargs="?",
        default="serve",
        choices=["serve", "demo"],
        help="serve=起服务；demo=一键演示",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--ncet",
        choices=["off", "on"],
        default="off",
        help="off=不连 NCE-T，交叉增删只写审计日志（演示）；on=真实下发并逐条回查",
    )
    parser.add_argument(
        "--ncet-base", default=os.environ.get("NCET_BASE", ""), help="https://{ip}:26335"
    )
    parser.add_argument("--ncet-user", default=os.environ.get("NCET_USER", ""))
    parser.add_argument(
        "--ncet-password", default=os.environ.get("NCET_PASSWORD", "")
    )
    parser.add_argument(
        "--audit-log", default="", help="审计日志文件；不填只写 stdout"
    )
    return parser


def _build_gateway(args: argparse.Namespace):
    if args.ncet == "off":
        return LogGateway()
    if not args.ncet_base:
        raise SystemExit("--ncet on 需要 --ncet-base（或环境变量 NCET_BASE）")
    if not args.ncet_user or not args.ncet_password:
        raise SystemExit("--ncet on 需要账号与口令（或 NCET_USER / NCET_PASSWORD）")
    client = NceTClient(args.ncet_base, args.ncet_user, args.ncet_password)
    return NceTGateway(client, Inventory(client))


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.mode == "demo":
        from .demo import run_demo

        return run_demo()

    gateway = _build_gateway(args)
    audit = Audit(args.audit_log or None)
    service = OcuService(gateway, audit)
    server = make_server(args.host, args.port, service)
    host, port = server.server_address[:2]
    audit.emit(
        "server_start",
        host=host,
        port=port,
        mode=gateway.mode,
        auditLog=args.audit_log or None,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
