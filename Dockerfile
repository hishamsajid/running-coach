FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# uid 1000 must own .tokens.json on the host so refreshed tokens can be saved
RUN useradd --uid 1000 --create-home coach
USER coach

CMD ["python", "bot.py"]
