FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY physvocab ./physvocab
COPY data/words.csv ./data/words.csv
ENV DB_PATH=/data/bot.sqlite3
VOLUME /data
CMD ["python", "-m", "physvocab"]
