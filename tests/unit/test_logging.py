import json
import logging

from app.core.logging import JsonFormatter, request_id_var


def test_log_lines_are_json_with_request_id_and_extra_fields():
    record = logging.makeLogRecord(
        {"name": "app", "levelname": "INFO", "msg": "hello %s", "args": ("world",), "status": 200}
    )
    token = request_id_var.set("req-1")
    try:
        entry = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert entry["message"] == "hello world"
    assert entry["request_id"] == "req-1"
    assert entry["status"] == 200
    assert entry["timestamp"].endswith("+00:00")
