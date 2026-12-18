import logging
import shutil
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
ML_DIR = BASE_DIR / "ml"
ARTIFACTS_DIR = ML_DIR / "artifacts"
BACKUP_DIR = ML_DIR / "artifacts_backup"
LOG_DIR = ML_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    filename=LOG_DIR / "refresh_pipeline.log",
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

def _run_script(script_name: str) -> None:
    script_path = ML_DIR / script_name
    logging.info("Starting %s ...", script_name)
    proc = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
    )
    if proc.stdout:
        logging.info("%s stdout:\n%s", script_name, proc.stdout.strip())
    if proc.returncode != 0:
        err_msg = proc.stderr.strip() or f"{script_name} exited with code {proc.returncode}"
        logging.error("%s failed: %s", script_name, err_msg)
        raise RuntimeError(err_msg)
    logging.info("Completed %s successfully.", script_name)

def run_refresh_pipeline() -> dict:
    logging.info("=== ML Refresh Pipeline Started ===")
    had_artifacts = ARTIFACTS_DIR.exists()
    if BACKUP_DIR.exists():
        shutil.rmtree(BACKUP_DIR)
    if had_artifacts:
        shutil.copytree(ARTIFACTS_DIR, BACKUP_DIR)

    try:
        _run_script("extract_training_data.py")
        _run_script("train_models.py")
        logging.info("=== ML Refresh Pipeline Succeeded ===")
        return {"status": "ok", "artifacts_dir": str(ARTIFACTS_DIR)}
    except Exception as exc:
        logging.exception("ML refresh failed; restoring previous artifacts: %s", exc)
        if had_artifacts and BACKUP_DIR.exists():
            if ARTIFACTS_DIR.exists():
                shutil.rmtree(ARTIFACTS_DIR)
            shutil.copytree(BACKUP_DIR, ARTIFACTS_DIR)
        raise
    finally:
        if BACKUP_DIR.exists():
            shutil.rmtree(BACKUP_DIR)

if __name__ == "__main__":
    run_refresh_pipeline()
