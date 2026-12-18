import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

SCHEMA = Path(__file__).with_name("schema.sql").read_text()
schema_lock = threading.Lock()
schema_ready = False


def connect():
    return psycopg.connect(row_factory=dict_row, options="-c statement_timeout=3000 -c lock_timeout=2000")


def ensure_schema():
    global schema_ready
    with schema_lock:
        if not schema_ready:
            with connect() as connection:
                connection.execute(SCHEMA)
            schema_ready = True


def serialize(row):
    return {
        "id": str(row["id"]),
        "subject": row["subject"],
        "created_at": row["created_at"].isoformat(),
    }


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/api/requests":
            return self.respond(404, {"error": "Маршрут не найден."})
        try:
            ensure_schema()
            with connect() as connection:
                rows = connection.execute(
                    "SELECT id, subject, created_at FROM public.requests ORDER BY created_at DESC, id"
                ).fetchall()
            self.respond(200, [serialize(row) for row in rows])
        except psycopg.Error:
            logging.exception("Request list unavailable")
            self.respond(503, {"error": "Список заявок временно недоступен. Повторите попытку."})

    def do_POST(self):
        if self.path != "/api/requests":
            return self.respond(404, {"error": "Маршрут не найден."})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:
                raise ValueError()
            data = json.loads(self.rfile.read(size))
            subject = data.get("subject") if isinstance(data, dict) else None
            if not isinstance(subject, str) or not 1 <= len(subject.strip()) <= 500:
                raise ValueError()
        except (ValueError, UnicodeError):
            return self.respond(400, {"error": "Введите тему заявки (от 1 до 500 символов)."})
        try:
            ensure_schema()
            with connect() as connection:
                row = connection.execute(
                    "INSERT INTO public.requests (id, subject) VALUES (%s, %s) RETURNING id, subject, created_at",
                    (uuid4(), subject.strip()),
                ).fetchone()
            self.respond(201, serialize(row))
        except psycopg.Error:
            logging.exception("Request creation unavailable")
            self.respond(503, {"error": "Не удалось подтвердить создание заявки. Обновите список перед повторной попыткой."})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
