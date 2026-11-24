"""Structured JSON logs (Cloud Logging reads `severity` and `message`) carrying run_id."""
import json
import logging as _logging
import sys
import time


class _JsonFormatter(_logging.Formatter):
    def format(self, record):
        d = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "service": getattr(record, "service", None),
            "run_id": getattr(record, "run_id", None),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        extra = getattr(record, "fields", None)
        if extra:
            d.update(extra)
        return json.dumps({k: v for k, v in d.items() if v is not None}, default=str)


class _Adapter(_logging.LoggerAdapter):
    def process(self, msg, kwargs):
        extra = kwargs.pop("extra", {}) or {}
        run_id = kwargs.pop("run_id", None)
        fields = kwargs.pop("fields", None)
        kwargs["extra"] = {**self.extra, **extra, "run_id": run_id, "fields": fields}
        return msg, kwargs


def get_logger(service: str) -> _logging.LoggerAdapter:
    lg = _logging.getLogger(f"stockpoc.{service}")
    if not lg.handlers:
        h = _logging.StreamHandler(sys.stdout)
        h.setFormatter(_JsonFormatter())
        lg.addHandler(h)
        lg.setLevel(_logging.INFO)
        lg.propagate = False
    return _Adapter(lg, {"service": service})
