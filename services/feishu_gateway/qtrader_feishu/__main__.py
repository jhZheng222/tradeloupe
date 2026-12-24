import logging
import sys

from .core import ConfigurationError, GatewayConfig
from .gateway import FeishuGateway


def main() -> int:
    try:
        config = GatewayConfig.from_env()
    except ConfigurationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    FeishuGateway(config).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
