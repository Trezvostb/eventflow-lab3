import contextvars
import json
import logging
import os
import uuid
from datetime import datetime, timezone

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Float, Integer, String, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, declarative_base, sessionmaker

SERVICE_NAME = os.getenv("SERVICE_NAME", "event-service")
DATABASE_URL = os.getenv("DATABASE_URL")
JWT_SECRET = os.getenv("JWT_SECRET", "super-secret-jwt-key-change-me")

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


class Event(Base):
    __tablename__ = "events"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    venue = Column(String, nullable=False)
    event_date = Column(String, nullable=False)
    price = Column(Float, nullable=False)
    total_seats = Column(Integer, nullable=False)
    available_seats = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


Base.metadata.create_all(bind=engine)

app = FastAPI(title="Event Service", root_path="/api/events")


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


def require_auth(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        return jwt.decode(auth.split(" ")[1], JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")


class EventCreate(BaseModel):
    title: str = Field(min_length=2)
    venue: str = Field(min_length=2)
    event_date: str
    price: float = Field(gt=0)
    total_seats: int = Field(gt=0)


class SeatAction(BaseModel):
    seats: int = Field(gt=0)


@app.get("/health")
def health():
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/ready")
def ready(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ready", "service": SERVICE_NAME}


@app.get("/")
def list_events(db: Session = Depends(get_db)):
    events = db.query(Event).all()
    return [
        {
            "id": e.id, "title": e.title, "venue": e.venue,
            "event_date": e.event_date, "price": e.price,
            "total_seats": e.total_seats, "available_seats": e.available_seats,
        }
        for e in events
    ]


@app.get("/{event_id}")
def get_event(event_id: int, db: Session = Depends(get_db)):
    e = db.query(Event).filter(Event.id == event_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="Event not found")
    return {
        "id": e.id, "title": e.title, "venue": e.venue,
        "event_date": e.event_date, "price": e.price,
        "total_seats": e.total_seats, "available_seats": e.available_seats,
    }


@app.post("/", status_code=201)
def create_event(data: EventCreate, _user: dict = Depends(require_auth), db: Session = Depends(get_db)):
    event = Event(
        title=data.title,
        venue=data.venue,
        event_date=data.event_date,
        price=data.price,
        total_seats=data.total_seats,
        available_seats=data.total_seats,
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    logger.info(f"Event created: id={event.id} title={event.title}")
    return {"id": event.id, "title": event.title, "price": event.price, "available_seats": event.available_seats}


@app.post("/{event_id}/reserve")
def reserve_seats(event_id: int, data: SeatAction, db: Session = Depends(get_db)):
    event = db.query(Event).filter(Event.id == event_id).with_for_update().first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    if event.available_seats < data.seats:
        raise HTTPException(status_code=409, detail="Not enough seats available")
    event.available_seats -= data.seats
    db.commit()
    logger.info(f"Reserved {data.seats} seats for event_id={event_id}")
    return {"event_id": event.id, "reserved": data.seats, "unit_price": event.price, "remaining": event.available_seats}


@app.post("/{event_id}/release")
def release_seats(event_id: int, data: SeatAction, db: Session = Depends(get_db)):
    event = db.query(Event).filter(Event.id == event_id).with_for_update().first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    event.available_seats = min(event.total_seats, event.available_seats + data.seats)
    db.commit()
    logger.info(f"Released {data.seats} seats for event_id={event_id}")
    return {"event_id": event.id, "remaining": event.available_seats}