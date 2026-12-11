"""Запускає модуль Python зі змінними середовища з .env (значення не друкуються).

    python run_env.py server.processor
    python run_env.py uvicorn server.api:create_app --factory --port 8000
"""
import os
import runpy
import sys
from pathlib import Path

env_file = Path(__file__).with_name(".env")
if not env_file.exists():
    sys.exit("Немає файлу .env: скопіюйте config.example.env у .env і заповніть його.")
for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
    line = raw.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        os.environ[key.strip()] = value.strip()

unfilled = [k for k in ("MQTT_PASSWORD", "API_KEY") if os.environ.get(k, "").startswith("CHANGE_ME")]
if unfilled:
    sys.exit(f"У .env не заповнено: {', '.join(unfilled)}")
if len(sys.argv) < 2:
    sys.exit(__doc__)

sys.argv = sys.argv[1:]
runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
