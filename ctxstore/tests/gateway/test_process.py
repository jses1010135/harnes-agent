"""`python -m ctxstore` as a real process: startup refusals, the lock, shutdown, load."""

import json
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing

import httpx
import pytest
from filelock import FileLock

import ctxstore.__main__ as entry
from ctxstore.errors import StorageInitError
from ctxstore.local import LocalStorageClient
from ctxstore_client import StorageClient, StorageInvalidArgument, StorageUnavailableError

WAIT = 30


def free_port() -> int:
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def write_config(root, *, host="127.0.0.1", port=None, extra="embedding_dim: 4\n"):
    """A storage.yaml inside root, which is also the storage root."""
    root.mkdir(parents=True, exist_ok=True)
    port = port or free_port()
    path = root / f"storage-{port}.yaml"
    path.write_text(f"listen: {{host: '{host}', port: {port}}}\nroot: .\n{extra}", encoding="utf-8")
    return path, port


def command(config):
    return [sys.executable, "-m", "ctxstore", "--config", str(config)]


def run_main(root, **options):
    """Run a gateway that is expected to refuse to start."""
    config, _ = write_config(root, **options)
    return subprocess.run(command(config), capture_output=True, text=True, timeout=WAIT)


class GatewayProcess:
    def __init__(self, root):
        self.root = root
        self.config, self.port = write_config(root)
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self.log = root / "gateway.log"
        self.process = None

    def start(self):
        with open(self.log, "ab") as log:
            self.process = subprocess.Popen(command(self.config), stdout=log, stderr=log)
        deadline = time.monotonic() + WAIT
        with httpx.Client(trust_env=False) as http:
            while True:
                try:
                    if http.get(f"{self.url}/health").status_code == 200:
                        return
                except httpx.TransportError:
                    pass
                assert self.process.poll() is None, self.log.read_text(encoding="utf-8")
                assert time.monotonic() < deadline, "the gateway did not come up"
                time.sleep(0.05)

    def stop(self, sig=signal.SIGTERM) -> int:
        if self.process.poll() is None:
            self.process.send_signal(sig)
        try:
            return self.process.wait(WAIT)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()


@pytest.fixture
def gateway_proc(tmp_path):
    gateway = GatewayProcess(tmp_path / "storage")
    gateway.start()
    yield gateway
    gateway.stop()


@pytest.fixture
def client(gateway_proc):
    client = StorageClient(gateway_proc.url, retries=0)
    yield client
    client.close()


def percentile(values, percent):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, len(ordered) * percent // 100)]


def read_latency_under_write_load(url, *, seconds):
    """(search_fts latencies, errors, messages written) while another thread keeps writing."""
    latencies, errors, written = [], [], []
    done = threading.Event()

    def write(client):
        while not done.is_set():
            written.append(client.save_message("load", "user", "持續寫入的訊息"))

    def read(client):
        while not done.is_set():
            started = time.monotonic()
            assert client.search_fts("年假 申請"), "the search found nothing"
            latencies.append(time.monotonic() - started)

    def guarded(work):
        client = StorageClient(url, retries=0)
        try:
            work(client)
        except BaseException as error:
            errors.append(error)
            done.set()
        finally:
            client.close()

    threads = [threading.Thread(target=guarded, args=(work,)) for work in (write, read)]
    for thread in threads:
        thread.start()
    done.wait(seconds)
    done.set()
    for thread in threads:
        thread.join(WAIT)
    return latencies, errors, len(written)


# --- from the brief ---

def test_refuses_non_loopback(tmp_path):
    result = run_main(tmp_path, host="0.0.0.0")
    assert result.returncode == 2
    assert "loopback" in result.stderr


def test_second_gateway_and_local_client_refused(gateway_proc, tmp_path):
    result = run_main(gateway_proc.root, port=free_port())
    assert result.returncode == 3
    assert "in use" in result.stderr
    with pytest.raises(StorageInitError):
        LocalStorageClient(gateway_proc.root, embedding_dim=4)


def test_restart_keeps_data_and_client_recovers(gateway_proc, client):
    sid = client.create_session({"title": "持久"})
    gateway_proc.stop()
    with pytest.raises(StorageUnavailableError):
        client.get_session(sid)
    gateway_proc.start()
    assert client.get_session(sid)["meta"]["title"] == "持久"


def test_reads_not_blocked_by_writes(gateway_proc, client):
    client.upsert_item({"uri": "doc://leave", "module": "doc", "kind": "chunk"})
    client.replace_chunks("doc://leave", [
        {"text": f"第 {n} 條 年假申請辦法", "span": None, "embedding": None} for n in range(200)])
    latencies, errors, written = read_latency_under_write_load(gateway_proc.url, seconds=5)
    assert not errors and percentile(latencies, 95) < 0.5
    assert written >= 500, "too little write load to mean anything"


# --- startup failures ---

def test_a_database_of_another_dimension_is_an_init_failure(gateway_proc):
    gateway_proc.stop()
    result = run_main(gateway_proc.root, extra="embedding_dim: 8\n")
    assert result.returncode == 4
    assert "embedding_dim" in result.stderr


def test_a_port_in_use_is_an_init_failure_not_a_held_lock(tmp_path):
    with closing(socket.socket()) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        result = run_main(tmp_path, port=taken.getsockname()[1])
    assert result.returncode == 4, result.stderr
    with FileLock(tmp_path / ".gateway.lock", timeout=0):
        pass


@pytest.mark.parametrize("extra", [
    "nonsense: 1\n", "embedding_dim: many\n", ": [\n",
    "tokenizer: {dictionary: missing.txt}\nembedding_dim: 4\n",
    "listen: {port: 70000}\n", "listen: {port: 0}\n",
    "readers: {pool_size: 0}\n", "writer: {queue_max: 0}\n",
    "call_timeout_seconds: .inf\n", "call_timeout_seconds: .nan\n", "call_timeout_seconds: 0\n",
    "backup_timeout_seconds: .inf\n", "backup_timeout_seconds: -1\n",
    "jobs: {requeue_interval_seconds: 0}\n", "jobs: {requeue_stale_seconds: 0}\n",
    "batch_max_ops: 0\n", "max_body_mb: 0\n", "embedding_dim: 0\n"])
def test_a_bad_config_is_an_init_failure(tmp_path, extra):
    result = run_main(tmp_path, extra=extra)
    assert result.returncode == 4, result.stderr
    assert result.stderr.strip() and "Traceback" not in result.stderr


def test_a_missing_config_is_an_init_failure(tmp_path, capsys):
    assert entry.main(["--config", str(tmp_path / "none.yaml")]) == 4
    assert "none.yaml" in capsys.readouterr().err


def lock_is_free(root) -> bool:
    with FileLock(root / ".gateway.lock", timeout=0):
        return True


@pytest.fixture
def closed_managers(monkeypatch):
    """The managers main() has closed."""
    closed = []
    close = entry.StorageManager.close

    def recording(manager):
        closed.append(manager)
        close(manager)

    monkeypatch.setattr(entry.StorageManager, "close", recording)
    return closed


def logged_tracebacks(caplog):
    return [str(r.exc_info[1]) for r in caplog.records if r.exc_info]


def test_an_unexpected_error_before_serving_is_an_init_failure(
        tmp_path, monkeypatch, caplog, closed_managers):
    config, _ = write_config(tmp_path)

    def start(executor):
        raise RuntimeError("no threads")

    monkeypatch.setattr(entry.Executor, "start", start)
    assert entry.main(["--config", str(config)]) == 4
    assert logged_tracebacks(caplog) == ["no threads"]
    assert len(closed_managers) == 1 and lock_is_free(tmp_path)


def test_an_unexpected_error_while_serving_is_a_runtime_failure(
        tmp_path, monkeypatch, caplog, closed_managers):
    config, _ = write_config(tmp_path)
    executors = []

    async def serve(server, executor):
        executors.append(executor)
        server.started = True
        raise RuntimeError("boom while serving")

    monkeypatch.setattr(entry, "_serve", serve)
    assert entry.main(["--config", str(config)]) == 1
    assert logged_tracebacks(caplog) == ["boom while serving"]
    assert not executors[0]._running
    assert len(closed_managers) == 1 and lock_is_free(tmp_path)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_while_opening_the_storage_stops_cleanly(
        tmp_path, monkeypatch, caplog, closed_managers, sig):
    config, _ = write_config(tmp_path)

    def unhandled(signum, frame):
        raise RuntimeError("main() had not taken over the signal")

    class Interrupted(entry.StorageManager):
        def __init__(self, *args, **kwargs):
            signal.raise_signal(sig)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(entry, "StorageManager", Interrupted)
    previous = signal.signal(sig, unhandled)
    try:
        assert entry.main(["--config", str(config)]) == 0
        assert signal.getsignal(sig) is unhandled  # put back
    finally:
        signal.signal(sig, previous)
    assert not logged_tracebacks(caplog)
    assert len(closed_managers) == 1 and lock_is_free(tmp_path)


# --- running and stopping ---

def test_the_config_reaches_the_manager_and_the_executor(tmp_path, monkeypatch):
    (tmp_path / "words.txt").write_text("年假 100 n\n", encoding="utf-8")
    config, port = write_config(tmp_path, extra=(
        "embedding_dim: 4\nwriter: {queue_max: 7}\nreaders: {pool_size: 2}\n"
        "call_timeout_seconds: 3\nbackup_timeout_seconds: 9\nbatch_max_ops: 5\n"
        "jobs: {requeue_stale_seconds: 11, requeue_interval_seconds: 13}\n"
        "tokenizer: {dictionary: words.txt}\n"))
    seen = {}

    async def serve(server, executor):
        manager = executor.manager
        seen.update(
            port=server.config.port, host=server.config.host, dim=manager.embedding_dim,
            backup=manager.backup_timeout_seconds, words=manager._tokenizer.dictionary,
            queue=executor._queue.maxsize, pool=executor._pool_size, timeout=executor._timeout,
            stale=executor._requeue_stale_seconds, every=executor._requeue_interval_seconds)
        server.started = True
        executor.stop()

    monkeypatch.setattr(entry, "_serve", serve)
    assert entry.main(["--config", str(config)]) == 0
    assert seen == {
        "port": port, "host": "127.0.0.1", "dim": 4, "backup": 9,
        "words": str(tmp_path / "words.txt"), "queue": 7, "pool": 2, "timeout": 3,
        "stale": 11, "every": 13}


def test_batch_max_ops_comes_from_the_config(tmp_path):
    gateway = GatewayProcess(tmp_path / "storage")
    with open(gateway.config, "a", encoding="utf-8") as file:
        file.write("batch_max_ops: 1\n")
    gateway.start()
    client = StorageClient(gateway.url)
    try:
        with pytest.raises(StorageInvalidArgument):
            with client.batch() as b:
                b.save_message("s", "user", "a")
                b.save_message("s", "user", "b")
    finally:
        client.close()
        gateway.stop()


def test_each_request_writes_a_json_log_line(gateway_proc, client):
    client.job_stats()
    gateway_proc.stop()
    lines = gateway_proc.log.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines if line.startswith("{")]
    assert {"health", "job_stats"} <= {record["method"] for record in records}


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_stops_cleanly_and_releases_the_lock(gateway_proc, client, sig):
    client.save_message("s", "user", "a")
    assert gateway_proc.stop(sig) == 0
    # Closing the last connection removes the WAL, so the manager really was closed.
    assert not (gateway_proc.root / "db" / "agent_system.db-wal").exists()
    with FileLock(gateway_proc.root / ".gateway.lock", timeout=0):
        pass
    assert "Traceback" not in gateway_proc.log.read_text(encoding="utf-8")


# --- a second signal during a slow start (FR8) ---

def test_a_second_signal_before_serving_forces_the_exit():
    exits = []
    stop = entry._StopSignal(force_exit=lambda: exits.append(130))
    stop(signal.SIGINT, None)
    assert (stop.received, exits) == (True, [])
    stop(signal.SIGINT, None)
    assert exits == [130]


def test_a_second_signal_while_serving_is_left_to_the_server():
    exits = []
    stop = entry._StopSignal(force_exit=lambda: exits.append(130))

    class Server:
        started = True
        should_exit = False

    stop.server = Server()
    stop(signal.SIGTERM, None)
    stop(signal.SIGTERM, None)
    assert exits == [] and stop.server.should_exit


_SLOW_START = """
import sys, time
import ctxstore.__main__ as entry

def slow_init(self, *args, **kwargs):
    print("opening", flush=True)
    time.sleep(60)

entry.StorageManager.__init__ = slow_init
raise SystemExit(entry.main(["--config", sys.argv[1]]))
"""


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_second_signal_during_a_slow_start_exits_at_once(tmp_path, sig):
    config, _ = write_config(tmp_path)
    process = subprocess.Popen([sys.executable, "-c", _SLOW_START, str(config)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline() == "opening\n"
        process.send_signal(sig)
        time.sleep(0.2)
        assert process.poll() is None  # the first signal waits for the start to finish
        process.send_signal(sig)
        assert process.wait(10) == 130
        assert "forced" in process.stderr.read()
        assert lock_is_free(tmp_path)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()
        process.stderr.close()
