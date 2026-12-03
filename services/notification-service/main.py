import contextvars
import json
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pika
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Column, DateTime, Integer, String, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, declarative_base, sessionmaker

SERVICE_NAME = os.getenv("SERVICE_NAME", "notification-service")
DATABASE_URL = os.getenv("DATABASE_URL")
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")

request_id_var = contextvars.ContextVar("request_id", default="-")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": SERVICE_NAME,
            "level": record.levelname,
            "request_id": request_id_var.get(),
            "message": record.getMessage(),
        })


logger = logging.getLogger(SERVICE_NAME)
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logger.addHandler(handler)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


class Notification(Base):
    __tablename__ = "notifications"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=False)
    event_type = Column(String, nullable=False)
    message = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


Base.metadata.create_all(bind=engine)


def consume_events():
    while True:
        try:
            conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
            ch = conn.channel()
            ch.exchange_declare(exchange="eventflow_events", exchange_type="topic", durable=True)
            ch.queue_declare(queue="notifications_queue", durable=True)
            ch.queue_bind(exchange="eventflow_events", queue="notifications_queue", routing_key="#")

            def callback(ch, method, properties, body):
                data = json.loads(body.decode())
                db = SessionLocal()
                try:
                    event_type = data.get("event_type", method.routing_key)
                    msg = f"Event {event_type}: booking #{data.get('booking_id')} processed."
                    notif = Notification(user_id=data.get("user_id", 0), event_type=event_type, message=msg)
                    db.add(notif)
                    db.commit()
                    logger.info(f"Notification saved for user_id={notif.user_id}: {event_type}")
                finally:
                    db.close()
                ch.basic_ack(delivery_tag=method.delivery_tag)

            ch.basic_consume(queue="notifications_queue", on_message_callback=callback)
            logger.info("Connected to RabbitMQ, waiting for events...")
            ch.start_consuming()
        except Exception as e:
            logger.error(f"RabbitMQ consumer reconnecting after error: {e}")
            time.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    t = threading.Thread(target=consume_events, daemon=True)
    t.start()
    yield


app = FastAPI(title="Notification Service", root_path="/api/notifications", lifespan=lifespan)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    rid = request.headers.get("X-Request-ID", str(uuid.uuid4()))
    token = request_id_var.set(rid)
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        return response
    finally:
        request_id_var.reset(token)


@app.exception_handler(SQLAlchemyError)
async def db_error_handler(request: Request, exc: SQLAlchemyError):
    logger.error(f"Database error: {exc}")
    return JSONResponse(status_code=503, content={"error": "Database unavailable"})


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/health")
def health():
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/ready")
def ready(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ready", "service": SERVICE_NAME}


@app.get("/")
def list_notifications(user_id: int | None = None, db: Session = Depends(get_db)):
    q = db.query(Notification)
    if user_id is not None:
        q = q.filter(Notification.user_id == user_id)
    items = q.order_by(Notification.id.desc()).all()
    return [
        {"id": n.id, "user_id": n.user_id, "event_type": n.event_type, "message": n.message, "created_at": n.created_at.isoformat()}
        for n in items
    ]