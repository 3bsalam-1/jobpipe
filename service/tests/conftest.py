"""Tests run against the fictional example profile, never a real person's file. Set JOBPIPE_PROFILE to test your own."""
import os
from pathlib import Path

os.environ.setdefault("JOBPIPE_POLICY", str(Path(__file__).resolve().parents[2] / "profile" / "policy.example.yaml"))
os.environ.setdefault("JOBPIPE_PROFILE", str(Path(__file__).resolve().parents[2] / "profile" / "profile.example.yaml"))
