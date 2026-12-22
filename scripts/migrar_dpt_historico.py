from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "totalweb.settings")

import django

django.setup()

from django.core.management import call_command

if __name__ == "__main__":
    call_command("migrar_dpt_historico", *sys.argv[1:])
