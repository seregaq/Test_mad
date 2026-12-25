FROM python:3.13-slim
WORKDIR /tests
ENV PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir httpx==0.28.1 pytest==9.2.0
COPY test_http.py .
USER 10001
CMD ["pytest", "-p", "no:cacheprovider", "-v", "test_http.py"]
