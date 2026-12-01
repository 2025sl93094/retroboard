FROM python:3.11-slim

WORKDIR /app

COPY microservices/board-service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY microservices/board-service/app.py .
COPY microservices/board-service/templates/ templates/
COPY static/ static/

EXPOSE 5001
CMD ["python", "app.py"]
