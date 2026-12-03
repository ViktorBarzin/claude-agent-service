"""``python -m app.error_bridge``: one Error bridge run, as the daily CronJob."""
import datetime
import logging
import sys

from app.error_bridge import bridge
from app.error_bridge.config import ConfigError, load
from app.error_bridge.glitchtip import GlitchTipClient


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    log = logging.getLogger("error_bridge")
    try:
        cfg = load()
    except ConfigError as exc:
        log.error("error bridge: bad config: %s", exc)
        return 2
    if not cfg.glitchtip_token or not cfg.forgejo_token:
        log.error("error bridge: GLITCHTIP_TOKEN and ERROR_BOT_FORGEJO_TOKEN are required")
        return 2
    glitchtip = GlitchTipClient(cfg.glitchtip_url, cfg.glitchtip_token, cfg.org)
    outcome = bridge.run(cfg, glitchtip, bridge.BridgeForgejo(cfg),
                         datetime.datetime.now(datetime.timezone.utc))
    mode = "dry run" if cfg.dry_run else "run"
    for line in outcome.lines:
        print(line, flush=True)
    log.info("error bridge %s: %d lines, %d failures", mode, len(outcome.lines),
             outcome.failures)
    return 1 if outcome.failures else 0


if __name__ == "__main__":
    sys.exit(main())
