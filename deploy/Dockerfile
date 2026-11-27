FROM python:3.12-slim
WORKDIR /app
COPY requirements-app.txt .
RUN pip install --no-cache-dir -r requirements-app.txt
COPY . .
# Build the planner cache at image build time so the app starts in seconds.
RUN python -c "from app.planner import load_network; load_network(rebuild=True)" && chmod -R a+rX /app
EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]
