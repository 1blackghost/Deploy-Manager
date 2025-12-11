import eventlet
eventlet.monkey_patch()
    
import os
import subprocess
import threading
import time
import sqlite3
import shutil
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, redirect, url_for, render_template, flash
from flask_socketio import SocketIO, emit


app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="eventlet")
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret")

# Basic configuration - adjust BASE_DIR if necessary
BASE_DIR = os.environ.get("DEPLOY_BASE_DIR", "/home/softechsmartsolutions/Desktop")
DB_PATH = os.path.join(os.path.dirname(__file__), "config.db")
WEBHOOK_SERVICE_NAME = os.environ.get("WEBHOOK_SERVICE_NAME", "webhook.service")
RESTART_WEBHOOK_ON_DEPLOY = os.environ.get("RESTART_WEBHOOK_ON_DEPLOY", "1") in ("1", "true", "yes", "True")

# Thread pool for background deploys
executor = ThreadPoolExecutor(max_workers=4)

# locks for per-repo concurrency
repo_locks = {}
repo_locks_mod_lock = threading.Lock()


def get_repo_lock(repo_name):
    with repo_locks_mod_lock:
        if repo_name not in repo_locks:
            repo_locks[repo_name] = threading.Lock()
        return repo_locks[repo_name]


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS configs (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE,
            git_url TEXT,
            path TEXT,
            container TEXT,
            container_path TEXT,
            branch TEXT,
            env_content TEXT,
            status TEXT DEFAULT 'ready'
        )
        """
    )
    conn.commit()
    
    # Migration: add env_content column if it doesn't exist
    try:
        cur.execute("SELECT env_content FROM configs LIMIT 1")
    except sqlite3.OperationalError:
        print("Adding env_content column to configs table...")
        cur.execute("ALTER TABLE configs ADD COLUMN env_content TEXT")
        conn.commit()
    
    # Migration: add status column if it doesn't exist
    try:
        cur.execute("SELECT status FROM configs LIMIT 1")
    except sqlite3.OperationalError:
        print("Adding status column to configs table...")
        cur.execute("ALTER TABLE configs ADD COLUMN status TEXT DEFAULT 'ready'")
        conn.commit()
    
    conn.close()


def add_config(name, git_url, path, container, container_path, branch="staging", env_content="", status="ready"):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO configs (name, git_url, path, container, container_path, branch, env_content, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (name, git_url, path, container, container_path, branch, env_content, status),
    )
    conn.commit()
    conn.close()
def get_configs():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name, git_url, path, container, container_path, branch, env_content, status FROM configs ORDER BY name")
    rows = cur.fetchall()
    conn.close()
    return [dict(name=r[0], git_url=r[1], path=r[2], container=r[3], container_path=r[4], branch=r[5], env_content=r[6] or "", status=r[7] or "ready") for r in rows]


def get_config(name):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name, git_url, path, container, container_path, branch, env_content, status FROM configs WHERE name = ?", (name,))
    r = cur.fetchone()
    conn.close()
    if not r:
        return None
    return dict(name=r[0], git_url=r[1], path=r[2], container=r[3], container_path=r[4], branch=r[5], env_content=r[6] or "", status=r[7] or "ready")


def remove_config(name):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM configs WHERE name = ?", (name,))
    conn.commit()
    conn.close()


def update_status(name, status):
    """Update config status and broadcast via WebSocket."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE configs SET status = ? WHERE name = ?", (status, name))
    conn.commit()
    conn.close()
    # Emit to all clients
    socketio.emit('status_update', {'name': name, 'status': status})


def run_cmd(cmd, cwd=None, timeout=300):
    try:
        result = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return 255, "", "Timeout"


LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(LOG_DIR, exist_ok=True)


def write_deploy_log(name, ok, message):
    path = os.path.join(LOG_DIR, f"{name}.log")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a") as f:
        f.write(f"[{ts}] {'OK' if ok else 'FAIL'}: {message}\n")


def _watch_future(fut, name):
    try:
        res = fut.result()
        # res expected as (bool, message)
        if isinstance(res, tuple) and len(res) >= 2:
            ok, msg = res[0], res[1]
        else:
            ok, msg = True, str(res)
    except Exception as e:
        ok, msg = False, f"Exception: {e}"
    write_deploy_log(name, ok, msg)
    # Update status and broadcast
    if ok:
        update_status(name, "ready")
        socketio.emit('deploy_log', {'name': name, 'log': f"✓ Deploy completed: {msg}"})
    else:
        update_status(name, "failed")
        socketio.emit('deploy_log', {'name': name, 'log': f"✗ Deploy failed: {msg}"})


def repo_name_from_url(git_url):
    # Examples:
    # https://github.com/org/repo.git -> repo
    # git@github.com:org/repo.git -> repo
    if not git_url:
        return None
    # strip trailing /
    u = git_url.rstrip('/')
    # handle scp-like urls
    if ':' in u and '//' not in u:
        # git@github.com:org/repo.git
        u = u.split(':', 1)[1]
    # take last path segment
    name = u.split('/')[-1]
    if name.endswith('.git'):
        name = name[:-4]
    return name


def write_env_file(repo_path, env_content):
    """Write .env file to repo path if content is provided."""
    if not env_content or not env_content.strip():
        return True, "No .env content to write"
    try:
        env_path = os.path.join(repo_path, ".env")
        with open(env_path, "w") as f:
            f.write(env_content)
        return True, f"Wrote .env to {env_path}"
    except Exception as e:
        return False, f"Error writing .env: {e}"


def clone_repo(git_url, branch="staging", env_content=""):
    name = repo_name_from_url(git_url)
    if not name:
        return False, "Could not derive repo name from URL"
    dest = os.path.join(BASE_DIR, name)
    if os.path.exists(dest):
        # existing repo: fetch & reset
        cmds = [
            "git fetch --all",
            f"git reset --hard origin/{branch}",
            "git clean -fd",
        ]
        for cmd in cmds:
            code, out, err = run_cmd(cmd, cwd=dest)
            if code != 0:
                return False, f"Error updating existing repo: {err}"
        # write .env if provided
        if env_content:
            ok, msg = write_env_file(dest, env_content)
            if not ok:
                return False, msg
        return True, dest

    clone_cmd = f"git clone --depth 1 --branch {branch} {git_url} {dest}"
    code, out, err = run_cmd(clone_cmd)
    if code != 0:
        return False, err
    # write .env file after clone
    if env_content:
        ok, msg = write_env_file(dest, env_content)
        if not ok:
            return False, msg
    return True, dest


def deploy_project(repo_name, repo_info):
    branch = repo_info.get('branch', 'staging')
    repo_path = repo_info["path"]
    container = repo_info["container"]
    dest_path = repo_info.get("container_path", "/app")

    if not os.path.exists(repo_path):
        return False, f"Repo path missing → {repo_path}"

    lock = get_repo_lock(repo_name)
    with lock:
        # GIT SYNC
        cmds = [
            "git fetch --all",
            f"git reset --hard origin/{branch}",
            "git clean -fd",
        ]
        for cmd in cmds:
            code, out, err = run_cmd(cmd, cwd=repo_path)
            if code != 0:
                return False, f"Git error: {err}"


        # RESTART webhook.service
        restart_cmd = "sudo systemctl restart webhook.service"
        code, out, err = run_cmd(restart_cmd)
        if code != 0:
            return True, f"Deployed but restart failed: {err}"

        return True, "Deployed successfully (webhook.service restarted)"



@app.route("/", methods=["GET"])
def index():
    configs = get_configs()
    return render_template("index.html", configs=configs)


@app.route("/clone", methods=["POST"])
def clone():
    git_url = request.form.get("git_url")
    container = request.form.get("container")
    container_path = request.form.get("container_path") or "/app"
    env_content = request.form.get("env_content") or ""

    if not git_url or not container:
        flash("git_url and container are required", "error")
        return redirect(url_for("index"))

    name = repo_name_from_url(git_url)
    # Mark as cloning
    path = os.path.join(BASE_DIR, name)
    add_config(name, git_url, path, container, container_path, "staging", env_content, "cloning")
    socketio.emit('status_update', {'name': name, 'status': 'cloning'})

    # Clone in background
    def _clone_bg():
        success, msg = clone_repo(git_url, "staging", env_content)
        if success:
            update_status(name, "ready")
            socketio.emit('clone_log', {'name': name, 'log': f"✓ Clone completed: {msg}"})
        else:
            update_status(name, "clone_failed")
            socketio.emit('clone_log', {'name': name, 'log': f"✗ Clone failed: {msg}"})
    
    threading.Thread(target=_clone_bg, daemon=True).start()
    flash(f"Cloning {name}...", "info")
    return redirect(url_for("index"))


@app.route("/deploy/<name>", methods=["POST"])
def deploy(name):
    cfg = get_config(name)
    if not cfg:
        return ("Not found", 404)
    update_status(name, "deploying")
    socketio.emit('status_update', {'name': name, 'status': 'deploying'})
    future = executor.submit(deploy_project, name, cfg)
    # start a watcher thread to record result when done
    watcher = threading.Thread(target=_watch_future, args=(future, name), daemon=True)
    watcher.start()
    time.sleep(0.05)
    if future.running():
        flash(f"Deployment started for {name}", "info")
    else:
        flash(f"Deployment queued for {name}", "info")
    # Optionally restart a systemd service (e.g. webhook.service) to ensure containers are (re)created
    if RESTART_WEBHOOK_ON_DEPLOY:
        svc = WEBHOOK_SERVICE_NAME
        code, out, err = run_cmd(f"sudo systemctl restart {svc}")
        if code == 0:
            flash(f"Restarted service {svc}", "success")
        else:
            flash(f"Failed restarting {svc}: {err or out}", "error")
    return redirect(url_for("index"))


@app.route("/fetch/<name>", methods=["POST"])
def fetch(name):
    """Pull latest from staging for the repo and restart webhook.service."""
    cfg = get_config(name)
    if not cfg:
        flash(f"Configuration {name} not found", "error")
        return redirect(url_for("index"))

    repo_path = cfg.get("path")
    if not repo_path or not os.path.exists(repo_path):
        flash(f"Repo path missing for {name}", "error")
        return redirect(url_for("index"))

    update_status(name, "deploying")
    socketio.emit('status_update', {'name': name, 'status': 'deploying'})

    # Run git fetch/reset
    cmds = [
        "git fetch --all",
        "git reset --hard origin/staging",
        "git clean -fd",
    ]
    for cmd in cmds:
        code, out, err = run_cmd(cmd, cwd=repo_path)
        if code != 0:
            update_status(name, "failed")
            socketio.emit('deploy_log', {'name': name, 'log': f"✗ Fetch failed: {err or out}"})
            flash(f"Git operation failed: {err or out}", "error")
            return redirect(url_for("index"))

    # Restart webhook.service
    svc = WEBHOOK_SERVICE_NAME
    code, out, err = run_cmd(f"sudo systemctl restart {svc}")
    if code == 0:
        flash(f"Pulled staging and restarted {svc}", "success")
        socketio.emit('deploy_log', {'name': name, 'log': f"✓ Pulled staging and restarted {svc}"})
        update_status(name, "ready")
        socketio.emit('status_update', {'name': name, 'status': 'ready'})
    else:
        flash(f"Pulled staging but failed to restart {svc}: {err or out}", "error")
        socketio.emit('deploy_log', {'name': name, 'log': f"✗ Restart failed: {err or out}"})
        update_status(name, "failed")
    return redirect(url_for("index"))


@app.route("/delete/<name>", methods=["POST"])
def delete(name):
    cfg = get_config(name)
    if not cfg:
        flash(f"Configuration {name} not found", "error")
        return redirect(url_for("index"))

    container = cfg.get("container")
    path = cfg.get("path")

    # Attempt to stop and remove docker container (force)
    code, out, err = run_cmd(f"docker rm -f {container}")
    if code != 0:
        # warn but continue
        flash(f"Warning: docker rm failed for {container}: {err}", "error")
    else:
        flash(f"Docker container {container} removed", "success")

    # Remove repository path only if it is inside BASE_DIR for safety
    try:
        if path:
            real_base = os.path.abspath(BASE_DIR)
            real_path = os.path.abspath(path)
            if real_path.startswith(real_base):
                if os.path.exists(real_path):
                    shutil.rmtree(real_path)
                    flash(f"Removed path {real_path}", "success")
                else:
                    flash(f"Path {real_path} does not exist", "info")
            else:
                flash(f"Refusing to remove path outside base dir: {real_path}", "error")
    except Exception as e:
        flash(f"Error removing path: {e}", "error")

    # Remove DB entry
    remove_config(name)
    flash(f"Configuration {name} deleted", "success")
    return redirect(url_for("index"))


@app.route("/logs/<container>")
def logs(container):
    # fetch last 200 lines of docker logs
    code, out, err = run_cmd(f"docker logs --tail 200 {container}")
    if code != 0:
        return f"Error fetching logs: {err}", 500
    return "<pre>" + (out.replace("<", "&lt;").replace(">", "&gt;")) + "</pre>"


@socketio.on('connect')
def handle_connect():
    print('Client connected')
    emit('response', {'data': 'Connected'})


@socketio.on('disconnect')
def handle_disconnect():
    print('Client disconnected')


if __name__ == "__main__":
    init_db()
    print("Deploy manager running on 0.0.0.0:5000")
    socketio.run(app, host="0.0.0.0", port=5000)
