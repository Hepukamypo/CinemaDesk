# CinemaDesk

Автоматизированная информационная система управления работой кинотеатра (афиша, сеансы, продажа билетов и аналитическая отчётность).

## Быстрый запуск (прототип)

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

После запуска веб-интерфейс доступен по адресу: `http://<IP_сервера>:8000`  
Документация REST API (Swagger): `http://<IP_сервера>:8000/docs`
