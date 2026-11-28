import json
import logging

from functools import lru_cache
from logging.handlers import RotatingFileHandler
from typing import Any

import structlog

from src.core.config import config


def setup_logging(level: int | str) -> None:
    handlers = []

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    handlers.append(console_handler)

    if config.LOG_TO_FILE:
        file_handler = RotatingFileHandler(
            config.LOGS_DIR / f'{config.APP_NAME}_{config.APP_VERSION}.log',
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding='utf-8',
        )

        file_handler.setLevel(level)
        handlers.append(file_handler)

    logging.basicConfig(
        format='%(message)s',
        handlers=handlers,
        level=level,
    )


@lru_cache(maxsize=1)
def _configure_logging() -> None:
    setup_logging(config.LOG_LEVEL)
    render_method = structlog.dev.ConsoleRenderer() if config.DEBUG else structlog.processors.JSONRenderer()
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt=config.LOG_DATE_FORMAT, utc=True),
            structlog.processors.CallsiteParameterAdder(
                parameters=[
                    structlog.processors.CallsiteParameter.MODULE,
                    structlog.processors.CallsiteParameter.FUNC_NAME,
                    structlog.processors.CallsiteParameter.LINENO,
                ]
            ),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            mask_sensitive_data,
            render_method,
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def get_logger(name: str, level: int | str = config.LOG_LEVEL) -> structlog.BoundLogger:
    _configure_logging()
    logging.getLogger(name).setLevel(level)
    return structlog.get_logger(name)


def mask_sensitive_data(
    logger,
    method_name,
    event_dict: dict[str, Any],
) -> dict[str, Any]:
    sensitive = {
        'password',
        'newpassword',
        'passwordhash',
        'code',
        'token',
        'accesstoken',
        'refreshtoken',
        'idtoken',
        'authorization',
        'clientsecret',
        'secret',
        'state',
        *(key.replace('_', '').replace('-', '').lower() for key in config.SENSITIVE_DATA),
    }

    def _mask(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                key: '***MASKED***' if str(key).replace('_', '').replace('-', '').lower() in sensitive else _mask(value)
                for key, value in obj.items()
            }
        if isinstance(obj, list):
            return [_mask(item) for item in obj]
        if isinstance(obj, str) and obj.strip().startswith(('{', '[')):
            try:
                return _mask(json.loads(obj))
            except json.JSONDecodeError:
                return '[unparsed data omitted]'
        return obj

    return _mask(event_dict)
