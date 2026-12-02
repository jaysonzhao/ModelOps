"""Run the selected checkout's single-benchmark S3, EvalHub and viewer acceptance test."""
import argparse
from pathlib import Path
import subprocess
import sys


def check(checkout):
    script = checkout / "model_onboarding_pipeline/garak-benchmarks/tests/check_single_publication.py"
    if not script.is_file():
        raise SystemExit(f"The checkout does not contain the single-benchmark patch: {script}")
    subprocess.run([sys.executable, str(script)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    check(parser.parse_args().checkout.resolve())
