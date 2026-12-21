#!/bin/bash
# Aja Wilma-haku. Käyttää eristettyä .venv-ympäristöä.
cd "$(dirname "$0")"
exec ./.venv/bin/python fetch_wilma.py "$@"
