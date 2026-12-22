"""An independent watchdog can take over an abandoned intent, never start an entry."""

import time

from bybit_agent.storage.control import alert, exclusive_writer, health


def watchdog(settings, confirmed, emit):
    from bybit_agent.exchange.demo import DemoBroker
    from bybit_agent.execution.monitor import resume
    from bybit_agent.scheduler import for_symbol
    from bybit_agent.storage.intents import active, recovery_input

    if confirmed and not settings.execution.demo_enabled:
        raise ValueError("Enable Demo execution before confirming recovery")
    path = settings.storage.database_path
    last = None
    while True:
        try:
            report = health(settings)
            marker = (
                report["reasons"],
                report.get("warnings"),
                report.get("mode"),
                report.get("active"),
            )
            if marker != last:
                emit(report)
                last = marker
            if (
                report.get("active")
                and "STALE_SUPERVISOR" in report["reasons"]
                and confirmed
            ):
                with exclusive_writer(settings):
                    item = active(path)
                    if item and "STALE_SUPERVISOR" in health(settings)["reasons"]:
                        emit(alert(path, "WATCHDOG_TAKEOVER", item["id"]))
                        s = for_symbol(settings, item["symbol"])
                        broker = DemoBroker(
                            s,
                            confirmed=True,
                            recovery=recovery_input(path, item),
                        )
                        resume(s, broker, emit)
                        last = None
        except Exception as exc:  # noqa: BLE001 - keep watchdog independent
            emit(
                {
                    "severity": "CRITICAL",
                    "code": "WATCHDOG_CHECK_FAILED",
                    "error_type": type(exc).__name__,
                }
            )
        time.sleep(10)
