# Лабораторная работа №3. Контейнеризация и оркестрация в Kubernetes (Minikube)

## 1. Описание проекта
В рамках третьей лабораторной работы микросервисная backend-платформа бронирования мероприятий **EventFlow** (из лабораторной работы №2) контейнеризирована с учётом требований безопасности и оптимизации образов и развёрнута в локальном кластере **Kubernetes (Minikube)** в изолированном пространстве имён `eventflow`.

## 2. Архитектура
Система состоит из единой точки входа на базе **Nginx**, шести бизнес-микросервисов на **Python / FastAPI**, брокера сообщений **RabbitMQ** и реляционной СУБД **PostgreSQL** по паттерну *Database per Service*:

* **gateway** (`Nginx`) — единая точка входа (`NodePort 30080`), маршрутизация по префиксам `/api/*`, ограничение частоты запросов (`limit_req_zone`) и генерация сквозного заголовка `X-Request-ID`.
* **auth-service** (`:8001`, БД `auth_db`) — регистрация, проверка паролей (`bcrypt`) и выдача `JWT`-токенов.
* **user-service** (`:8002`, БД `user_db`) — управление профилями пользователей и валидация `JWT`.
* **event-service** (`:8003`, БД `event_db`) — каталог мероприятий и резервирование мест с блокировкой строки в БД от гонки запросов.
* **booking-service** (`:8004`, БД `booking_db`) — оркестрация бронирования, синхронные вызовы `event-service` и `payment-service`, базовая компенсация при ошибке оплаты и публикация событий в RabbitMQ.
* **payment-service** (`:8005`, БД `payment_db`) — проведение платежей и публикация событий об оплате.
* **notification-service** (`:8006`, БД `notification_db`) — фоновое чтение событий из очереди RabbitMQ и сохранение уведомлений.
* **postgres** (`PostgreSQL 16`) — хранение 6 изолированных баз данных (`auth_db`, `user_db`, `event_db`, `booking_db`, `payment_db`, `notification_db`), создаваемых при инициализации через `ConfigMap`.
* **rabbitmq** (`RabbitMQ 3 Management`) — асинхронный обмен событиями между сервисами.

## 3. Используемые технологии
* **Язык и фреймворк:** Python 3.12, FastAPI, Uvicorn, SQLAlchemy, Pydantic, `psycopg2-binary`, `pika`, `PyJWT`, `bcrypt`.
* **Контейнеризация:** Docker, Docker Compose.
* **Оркестрация:** Kubernetes, Minikube, `kubectl`.
* **Хранилища и брокер:** PostgreSQL 16 (`alpine`), RabbitMQ 3 (`management-alpine`), Nginx (`alpine`).

## 4. Установка
На Fedora Linux (при необходимости установки `minikube` и `kubectl`):

```bash
curl -LO [https://storage.googleapis.com/minikube/releases/latest/minikube-latest.x86_64.rpm](https://storage.googleapis.com/minikube/releases/latest/minikube-latest.x86_64.rpm)
sudo rpm -Uvh minikube-latest.x86_64.rpm
rm -f minikube-latest.x86_64.rpm

sudo dnf install -y kubernetes-client
sudo systemctl start docker