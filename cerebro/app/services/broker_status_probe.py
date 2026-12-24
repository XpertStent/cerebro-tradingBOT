"""Read-only OpenD state probe. Run in a bounded subprocess, not the API worker."""
import json
import sys

from moomoo import OpenQuoteContext, RET_OK, SysConfig


def main():
    SysConfig.set_all_thread_daemon(True)
    ctx = OpenQuoteContext(host=sys.argv[1], port=int(sys.argv[2]))
    try:
        ret, data = ctx.get_global_state()
        if ret != RET_OK:
            return 1
        status = {
            "connected": True,
            "quote_server": bool(data.get("qot_logined", False)),
            "trade_server": bool(data.get("trd_logined", False)),
            "version": data.get("server_ver"),
            "program_status": str(data.get("program_status_type", "UNKNOWN")),
        }
    finally:
        ctx.close()
    print("BROKER_STATUS " + json.dumps(status, default=str), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
