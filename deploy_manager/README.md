# Deploy Manager

Minimal Flask app to manage repository configs, clone GitHub repos, trigger zero-downtime deploys (by copying files into Docker containers), and view Docker logs.

Quick start

1. Install dependencies (preferably in a virtualenv):

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r deploy_manager/requirements.txt
```

2. (Optional) Set `DEPLOY_BASE_DIR` environment variable if your repos should be cloned somewhere else. Default is `/home/softechsmartsolutions/Desktop`.

3. Run the server:

```bash
python deploy_manager/app.py
```

4. Open: `http://localhost:5000` in your browser. Use the form to paste a Git URL and provide the container name. The server will:

- Derive the repository directory name from the Git URL (e.g. `https://github.com/org/repo.git` → `repo`).
- Always use `staging` branch for clone and deploy operations; you do not need to enter a branch.
- Clone the repo into `DEPLOY_BASE_DIR/<repo>` (default `/home/softechsmartsolutions/Desktop`).
- Save config and allow you to trigger deploys or view logs.

Notes

- This is a minimal proof-of-concept. In production you should:
  - Add authentication and CSRF protection.
  - Harden subprocess calls and validate inputs.
  - Consider using `docker-py` for Docker interactions.
  - Add proper logging and persistent job queue if needed.
