import contextvars
import json
import logging
import os
import uuid
from datetime import datetime, timezone

import httpx
import jwt
import pika
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Float, Integer, String, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, declarative_base, sessionmaker

SERVICE_NAME = os.getenv("SERVICE_NAME", "booking-service")
DATABASE_URL = os.getenv("DATABASE_URL")
JWT_SECRET = os.getenv("JWT_SECRET", "super-secret-jwt-key-change-me")
EVENT_SERVICE_URL = os.getenv("EVENT_SERVICE_URL", "http://event-service:8003")
PAYMENT_SERVICE_URL = os.getenv("PAYMENT_SERVICE_URL", "http://payment-service:8005")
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


class Booking(Base):
    __tablename__ = "bookings"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=False)
    event_id = Column(Integer, nullable=False)
    seats = Column(Integer, nullable=False)
    total_amount = Column(Float, nullable=False)
    status = Column(String, default="CONFIRMED", nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


Base.metadata.create_all(bind=engine)

app = FastAPI(title="Booking Service", root_path="/api/bookings")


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


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"error": "Validation error", "details": exc.errors()})


@app.exception_handler(SQLAlchemyError)
async def db_error_handler(request: Request, exc: SQLAlchemyError):
    logger.error(f"Database error: {exc}")
    return JSONResponse(status_code=503, content={"error": "Database unavailable"})


@app.exception_handler(Exception)
async def generic_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled error: {exc}")
    return JSONResponse(status_code=500, content={"error": "Internal server error"})


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_current_user(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        return jwt.decode(auth.split(" ")[1], JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")


def publish_event(routing_key: str, payload: dict):
    try:
        conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
        ch = conn.channel()
        ch.exchange_declare(exchange="eventflow_events", exchange_type="topic", durable=True)
        ch.basic_publish(
            exchange="eventflow_events",
            routing_key=routing_key,
            body=json.dumps(payload),
            properties=pika.BasicProperties(delivery_mode=2),
        )
        conn.close()
        logger.info(f"Published RabbitMQ event: {routing_key}")
    except Exception as e:
        logger.error(f"RabbitMQ publish failed: {e}")


class BookingCreate(BaseModel):
    event_id: int
    seats: int = Field(gt=0, le=10)


@app.get("/health")
def health():
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/ready")
def ready(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ready", "service": SERVICE_NAME}


@app.post("/", status_code=201)
async def create_booking(
    data: BookingCreate,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    headers = {"X-Request-ID": request_id_var.get()}
    user_id = int(user["sub"])

    # 1. Резервируем места в event-service
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.post(
                f"{EVENT_SERVICE_URL}/{data.event_id}/reserve",
                json={"seats": data.seats},
                headers=headers,
            )
            if res.status_code == 404:
                raise HTTPException(status_code=404, detail="Event not found")
            if res.status_code == 409:
                raise HTTPException(status_code=409, detail="Not enough seats available")
            res.raise_for_status()
            unit_price = res.json()["unit_price"]
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Event service timeout")
    except httpx.HTTPError as e:
        logger.error(f"Event service error: {e}")
        raise HTTPException(status_code=502, detail="Event service unavailable")

    total_amount = round(unit_price * data.seats, 2)
    booking = Booking(user_id=user_id, event_id=data.event_id, seats=data.seats, total_amount=total_amount, status="PENDING")
    db.add(booking)
    db.commit()
    db.refresh(booking)

    # 2. Проводим оплату в payment-service (при сбое возвращаем места)
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            pay = await client.post(
                f"{PAYMENT_SERVICE_URL}/",
                json={"booking_id": booking.id, "user_id": user_id, "amount": total_amount},
                headers=headers,
            )
            pay.raise_for_status()
    except httpx.HTTPError as e:
        logger.error(f"Payment failed for booking_id={booking.id}: {e}")
        booking.status = "CANCELLED"
        db.commit()
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(f"{EVENT_SERVICE_URL}/{data.event_id}/release", json={"seats": data.seats}, headers=headers)
        raise HTTPException(status_code=502, detail="Payment failed, seats released")

    booking.status = "CONFIRMED"
    db.commit()

    # 3. Асинхронное событие в RabbitMQ
    publish_event("booking.created", {
        "event_type": "booking.created",
        "booking_id": booking.id,
        "user_id": user_id,
        "email": user["email"],
        "event_id": data.event_id,
        "seats": data.seats,
        "total_amount": total_amount,
    })

    logger.info(f"Booking confirmed: id={booking.id}")
    return {
        "id": booking.id, "event_id": booking.event_id, "seats": booking.seats,
        "total_amount": booking.total_amount, "status": booking.status,
    }


@app.get("/")
def list_my_bookings(user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    items = db.query(Booking).filter(Booking.user_id == int(user["sub"])).all()
    return [
        {"id": b.id, "event_id": b.event_id, "seats": b.seats, "total_amount": b.total_amount, "status": b.status}
        for b in items
    ]