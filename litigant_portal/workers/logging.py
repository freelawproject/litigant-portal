import logging

from litigant_portal.lp_logger import EVENTS, lp_logger


class ProcrastinateHandler(logging.Handler):
    """
    Procrastinate includes task arguments in its messages. Forward only
    the exception to lp_logger so it can report sanitized stack locations.
    """

    def emit(self, record: logging.LogRecord) -> None:
        error = record.exc_info[1] if record.exc_info else None
        if isinstance(error, Exception):
            lp_logger(source="worker", type=error, msg="Chat worker failed")
        else:
            level = (
                EVENTS.error
                if record.levelno >= logging.ERROR
                else EVENTS.warning
            )
            lp_logger(source="worker", type=level, msg="Chat worker issue")
