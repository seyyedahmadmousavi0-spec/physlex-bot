FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY physvocab ./physvocab
COPY data/words.csv ./data/words.csv
COPY data/pronunciations_fa.csv ./data/pronunciations_fa.csv
ENV DB_PATH=/data/bot.sqlite3
CMD ["python", "-m", "physvocab"]
