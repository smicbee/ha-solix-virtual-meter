FROM python:3.13-alpine

WORKDIR /app
COPY server.py /app/server.py
COPY run.sh /app/run.sh
RUN chmod 0755 /app/run.sh && python -m py_compile /app/server.py

CMD ["/app/run.sh"]
