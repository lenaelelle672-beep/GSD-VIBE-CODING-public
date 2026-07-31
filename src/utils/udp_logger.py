import os
import logging
import logging.handlers
import socket

_udp_hijacked = False

def hijack_root_logger():
    """
    Optional UDP log forwarding.

    Set ``GSD_ENABLE_UDP_LOGS=true`` to send logs to the collector configured by
    ``GSD_UDP_LOG_HOST``. The collector defaults to the local loopback address.
    """
    global _udp_hijacked
    if _udp_hijacked:
        return

    collector_host = os.environ.get("GSD_UDP_LOG_HOST", "127.0.0.1")
    if "@" in collector_host:
        # Accept either a bare host or an SSH-style user@host value.
        target_ip = collector_host.rsplit("@", 1)[1]
    else:
        target_ip = collector_host

    if os.environ.get("GSD_ENABLE_UDP_LOGS", "false").lower() != "true":
        return

    port = int(os.environ.get("GSD_UDP_LOG_PORT", "5514"))

    try:
        # UDP syslog is fire-and-forget; delivery is not guaranteed.
        udp_handler = logging.handlers.SysLogHandler(
            address=(target_ip, port),
            facility=logging.handlers.SysLogHandler.LOG_USER,
            socktype=socket.SOCK_DGRAM
        )
        udp_formatter = logging.Formatter('GSD[%(process)d]: %(name)s - %(levelname)s - %(message)s')
        udp_handler.setFormatter(udp_formatter)
        udp_handler.setLevel(logging.DEBUG)

        # Avoid forwarding records emitted by a collector back to itself.
        class NoCollectorLoopFilter(logging.Filter):
            def filter(self, record):
                return record.name != "GSD-Log-Collector"

        udp_handler.addFilter(NoCollectorLoopFilter())

        root_logger = logging.getLogger()
        root_logger.addHandler(udp_handler)

        # Use print here to avoid forwarding this status message recursively.
        print(f"[GSD LOG] UDP forwarding enabled: {target_ip}:{port}")
        _udp_hijacked = True
    except Exception as e:
        print(f"[GSD LOG] UDP forwarding unavailable; using local logging: {e}")
