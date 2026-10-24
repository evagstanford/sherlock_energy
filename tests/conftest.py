import os
import pathlib

os.environ.setdefault("SHERLOCK_ENERGY_FAKE", "1")
os.environ.setdefault("SHERLOCK_ENERGY_USER", "jdoe")
os.chdir(pathlib.Path(__file__).resolve().parent.parent)   # so tests can open examples/
