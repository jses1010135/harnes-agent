"""The plan's smoke test: L4, the worker, the server and the CLI, each a real process."""

import json
import signal
import subprocess
import sys
import time

import yaml

from procs import TIMEOUT, free_port, read_until, write_config

REPO = b'''def compute_invoice_total(lines, tax_rate):
    """Sum the invoice lines and add tax."""
    return sum(lines) * (1 + tax_rate)


def format_name(first, last):
    return f"{last}, {first}"
'''


def test_add_a_repo_then_find_a_function(tmp_path, process, repo_factory):
    repo = repo_factory({"billing.py": REPO})
    l4_port, port = free_port(), free_port()
    storage = tmp_path / "storage.yaml"
    storage.write_text(yaml.safe_dump(
        {"listen": {"port": l4_port}, "root": "./data", "embedding_dim": 4}))
    config = write_config(tmp_path, f"http://127.0.0.1:{l4_port}/v1", port=port,
                          allowed_roots=[str(tmp_path)])

    l4 = process("-m", "ctxstore", "--config", storage)
    read_until(l4, "Uvicorn running")
    worker = process("-m", "agentknow.worker", "--config", config)
    read_until(worker, "started")
    server = process("-m", "agentknow.server", "--config", config)
    read_until(server, "Uvicorn running")

    def cli(*args) -> dict:
        done = subprocess.run(
            [sys.executable, "-m", "agentknow.cli", "--url",
             f"http://127.0.0.1:{port}/admin-mcp", "call", *args],
            capture_output=True, text=True, timeout=TIMEOUT)
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    cli("code_add_repo", "name=demo", f"path={repo}")
    wanted = "code://demo/billing.py#compute_invoice_total"
    deadline = time.monotonic() + TIMEOUT
    while (first := [h["uri"] for h in cli("search", "query=compute_invoice_total")["hits"]][:1]
           ) != [wanted]:
        assert time.monotonic() < deadline, f"the first hit is {first}"
        time.sleep(0.2)

    for child in (server, worker, l4):
        child.send_signal(signal.SIGTERM)
        assert child.wait(TIMEOUT) == 0
