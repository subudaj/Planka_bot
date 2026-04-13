#!/usr/bin/env bash
# Запуск бота без путаницы с версией Python: всегда использует .venv
set -e
cd "$(dirname "$0")"
exec .venv/bin/python -m src.main
