"""Compatibility entrypoint. The main tg_to_both.py now starts the bot bridge itself."""
from pathlib import Path
import runpy

runpy.run_path(str(Path(__file__).resolve().parent / 'tg_to_both.py'), run_name='__main__')
