#!/usr/bin/env bash
set -euo pipefail
cd /root/telegram_bot
source venv/bin/activate
export FXT_API_SECRET='006b700130d03efe6a1ed90763eef17cbada9e4c2040dd6c986fc1dac7879936'
exec uvicorn bot:app --host 0.0.0.0 --port 8000
