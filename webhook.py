import os
import subprocess
import threading
import time
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify

app = Flask(__name__)

# --- Configuration from deploy_manager database ---
DEPLOY_MANAGER_DIR = "/home/softechsmartsolutions/deploy_manager"
DB_PATH = os.path.join(DEPLOY_MANAGER_DIR, "config.db")

# Default path inside the container where repo will be synced.
# You can change this value if your app lives in a different path.
DEFAULT_TARGET_PATH = "/app"

def get_configs_from_db():
    """Load all configurations from the deploy_manager config.db.

    Expected schema: configs(name, path, container, [status])
    Note: If your DB contains a 'target' column, this function can be extended
    to read it and populate per-repo target locations inside containers.
    """
    if not os.path.exists(DB_PATH):
        print(f"ERROR: Database not found at {DB_PATH}")
        return {}

    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        # Try to read optional 'target' column if exists
        try:
            cur.execute("SELECT name, path, container, target FROM configs WHERE status != 'disabled'")
            rows = cur.fetchall()
            has_target = True
        except sqlite3.OperationalError:
            # fallback: no target column
            cur.execute("SELECT name, path, container FROM configs WHERE status != 'disabled'")
            rows = cur.fetchall()
            has_target = False
        conn.close()

        config = {}
        for row in rows:
            if has_target:
                name, path, container, target = row
            else:
                name, path, container = row
                target = None

            if path and container:
                compose_file = os.path.join(path, "docker-compose.yml")
                config[name] = {
                    "path": path,
                    "compose": compose_file,
                    "container": container,
                    "target": target or DEFAULT_TARGET_PATH
                }

        return config
    except Exception as e:
        print(f"ERROR loading configs from database: {e}")
        return {}

# Load config from DB
CONFIG = get_configs_from_db()

# --- Concurrent Job Management ---
MAX_WORKERS = 4
executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)

repo_locks = {}
repo_locks_mod_lock = threading.Lock()

config_lock = threading.Lock()


def reload_config():
    """Reload configuration from the database."""
    global CONFIG
    with config_lock:
        CONFIG = get_configs_from_db()
        print(f"Config reloaded. Found {len(CONFIG)} active projects.")


def get_repo_lock(repo_name):
    """Get/create a lock for the repo."""
    with repo_locks_mod_lock:
        if repo_name not in repo_locks:
            repo_locks[repo_name] = threading.Lock()
        return repo_locks[repo_name]


def run_cmd(cmd, cwd=None, check=False):
    """Run a shell command and stream output to stdout/stderr."""
    t = threading.current_thread().name
    print(f"\n[{t}] >>> {cmd}")
    result = subprocess.run(
        cmd,
        shell=True,
        cwd=cwd,
        capture_output=True,
        text=True
    )
    if result.stdout:
        print(f"[{t}] STDOUT:\n{result.stdout}")
    if result.stderr:
        print(f"[{t}] STDERR:\n{result.stderr}")
    if check and result.returncode != 0:
        raise RuntimeError(f"Command failed: {cmd}")
    return result.returncode == 0


def is_container_running(name):
    """Check if container is running by exact name match."""
    result = subprocess.run(
        f"docker ps -q -f name=^{name}$ -f status=running",
        shell=True,
        capture_output=True,
        text=True
    )
    return bool(result.stdout.strip())


def ensure_containers():
    """Start all configured containers if not running."""
    print("Running initial container check...")

    for repo, info in CONFIG.items():
        container = info["container"]
        compose = info["compose"]
        path = info["path"]

        if not os.path.exists(path):
            print(f"ERROR: Missing repo path {path}")
            continue

        if not is_container_running(container):
            print(f"Container '{container}' not running → starting (compose up -d --build)...")
            # initial bring-up: allow build
            run_cmd(f"docker compose -f {compose} up -d --build")
        else:
            print(f"Container '{container}' already running.")


# ============================================================
#  NEW DEPLOYMENT LOGIC (SYNC INTO RUNNING CONTAINER)
# ============================================================
def deploy_project(repo_name, repo_info, branch):
    """
    Deploy flow:
    1) git fetch/checkout/pull on host
    2) tar up repo (excluding .git) and pipe into container -> extract into target path
    3) optionally run /app/reload.sh inside container if exists
    This avoids building images, recreating containers, and avoids downtime.
    """
    repo_path = repo_info["path"]
    container = repo_info["container"]
    target_path = repo_info.get("target", DEFAULT_TARGET_PATH)

    lock = get_repo_lock(repo_name)
    tname = threading.current_thread().name

    if not os.path.exists(repo_path):
        print(f"[{tname}] ERROR: Repo path missing → {repo_path}")
        return False

    print(f"\n[{tname}] Waiting for lock on {repo_name}...")

    with lock:
        print(f"[{tname}] Lock acquired. Deploying {repo_name} (target: {target_path})...")

        # 1) Git update
        if not run_cmd("git fetch --all", cwd=repo_path):
            print(f"[{tname}] Git fetch failed")
            return False
        if not run_cmd(f"git checkout {branch}", cwd=repo_path):
            print(f"[{tname}] Git checkout {branch} failed")
            return False
        if not run_cmd("git pull", cwd=repo_path):
            print(f"[{tname}] Git pull failed")
            return False

        # 2) Ensure container is running
        if not is_container_running(container):
            print(f"[{tname}] ERROR: container '{container}' is not running; cannot sync files.")
            return False

        # 3) Ensure target path exists inside container
        if not run_cmd(f"docker exec {container} mkdir -p {target_path}"):
            print(f"[{tname}] Failed to ensure target path {target_path} inside container {container}")
            return False

        # 4) Stream repo contents into container using tar pipeline (exclude .git)
        #    This approach avoids intermediate archives on disk and preserves filenames.
        tar_cmd = (
            f"cd {repo_path} && "
            # create gzipped tar of repo contents but exclude .git and deploy_manager/config.db just in case
            f"tar --numeric-owner -cz --exclude='.git' --exclude='{os.path.basename(DB_PATH)}' -C {repo_path} . | "
            f"docker exec -i {container} sh -c \"tar -xzf - -C {target_path}\""
        )
        if not run_cmd(tar_cmd):
            print(f"[{tname}] Failed to stream files into container {container}")
            return False

        # 5) Optional: trigger app reload if a reload script exists inside container
        #    You should create /app/reload.sh (or change the path) to gracefully reload your app.
        reload_cmd = f"docker exec {container} sh -c \"[ -x {target_path}/reload.sh ] && {target_path}/reload.sh || echo 'no-reload-script'\""
        if not run_cmd(reload_cmd):
            # not a hard failure — still return success because files copied; but log it
            print(f"[{tname}] Warning: reload command returned non-zero for {container}")

        print(f"[{tname}] Deployment (sync) complete for {repo_name}")
        return True


# ============================================================
#  WEBHOOK
# ============================================================
@app.post("/webhook")
def webhook():
    global CONFIG

    # reload config on each request so admin UI / DB changes take effect immediately
    reload_config()

    data = request.json or {}
    repo = data.get("repository", {}).get("name")
    ref = data.get("ref", "") or ""
    branch = ref.split("/")[-1] if ref else ""

    if not repo or not ref:
        return jsonify({"status": "Error", "reason": "Missing repo/ref"}), 400

    with config_lock:
        if repo not in CONFIG:
            return jsonify({"status": "Ignored", "reason": "Repo not configured"}), 404

        if branch != "staging":
            return jsonify({"status": "Ignored", "reason": "Not staging branch"}), 200

        repo_info = CONFIG[repo]

    future = executor.submit(deploy_project, repo, repo_info, branch)

    # Small wait to detect queued vs started
    time.sleep(0.1)

    if future.running():
        return jsonify({"status": "started"}), 200
    else:
        return jsonify({"status": "queued"}), 200


# ============================================================
#  start
# ============================================================
if __name__ == "__main__":
    print(f"Loading config from {DB_PATH}...")
    CONFIG = get_configs_from_db()
    print(f"Loaded {len(CONFIG)} projects.")

    ensure_containers()

    print("Webhook server running at 127.0.0.1:5050")
    app.run(host="127.0.0.1", port=5050, debug=False)

    executor.shutdown(wait=False)
