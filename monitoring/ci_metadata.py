"""Версии и текущие запуски GitHub Actions для Prometheus."""

import json
import re
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import ClassVar
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPOSITORY = "DevSecArs/InventoryAccountment"
GITHUB = f"https://github.com/{REPOSITORY}"
API = f"https://api.github.com/repos/{REPOSITORY}"
WORKFLOWS = {"ci.yml": "CI", "ansible.yml": "Ansible Infrastructure"}
VERSION_METRICS = ("inventory_ci_run_info", "inventory_ci_metadata_last_success_timestamp_seconds")
STATUS_METRICS = ("inventory_ci_status_info", "inventory_ci_status_last_success_timestamp_seconds")
PR_RUN_NAME = re.compile(
    r"Ansible Infrastructure \| PR #([1-9][0-9]*) \| head ([0-9a-f]{40}) \| run ([0-9a-f]{40})"
)


class GitHub:
    def __init__(self, token):
        self.headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "inventory-ci-metadata",
        }
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.previous_attempt = lru_cache(maxsize=4096)(self._previous_attempt)
        self.commit_pulls = lru_cache(maxsize=256)(self._commit_pulls)

    def get(self, path):
        with urlopen(Request(API + path, headers=self.headers), timeout=10) as response:
            return json.load(response), 'rel="next"' in response.headers.get("Link", "")

    def pages(self, path, key):
        page = 1
        while True:
            data, has_next = self.get(f"{path}?per_page=100&page={page}")
            yield from data[key]
            if not has_next:
                return
            page += 1

    def _previous_attempt(self, run_id, attempt):
        return self.get(f"/actions/runs/{run_id}/attempts/{attempt}")[0]

    def _commit_pulls(self, sha, _window):
        # Окно кеша позволяет обнаружить связь, появившуюся после push.
        return self.get(f"/commits/{sha}/pulls?per_page=100")


def version_fields(github, workflow, run, window):
    event = run["event"]
    branch = run["head_branch"] or "—"
    api_sha = run["head_sha"]
    run_sha = "" if event == "pull_request" else api_sha
    pull_number, pr_head = None, ""

    if workflow == "ansible.yml" and event == "pull_request":
        name = PR_RUN_NAME.fullmatch(run.get("display_title", ""))
        if name and api_sha in (name[2], name[3]):
            pull_number, pr_head, run_sha = name.groups()

    if not pull_number and event in {"push", "pull_request"}:
        pulls = run.get("pull_requests", []) if event == "pull_request" else []
        if not pulls:
            pulls, has_next = github.commit_pulls(api_sha, window)
            if has_next:
                pulls = []
            if event == "push":
                pulls = [pull for pull in pulls if pull["base"]["ref"] == branch]
            else:
                pulls = [
                    pull
                    for pull in pulls
                    if pull["head"]["ref"] == branch and pull["head"]["sha"] == api_sha
                ]
        if len(pulls) == 1:
            pull_number, pr_head = pulls[0]["number"], pulls[0]["head"]["sha"]

    return {
        "event": event,
        "branch": branch,
        "run_sha": run_sha or "Не подтверждён",
        "pr_head": pr_head[:7] or "—",
        "pr_link": f"[#{pull_number}]({GITHUB}/pull/{pull_number})"
        if pull_number
        else "Нет однозначной связи с PR",
    }


def run_fields(workflow, run_id, attempt):
    return {
        "workflow": workflow,
        "run_id": str(run_id),
        "attempt": str(attempt),
        "run_link": f"[{run_id}]({GITHUB}/actions/runs/{run_id}/attempts/{attempt})",
    }


def run_rows(github, now):
    for filename, workflow in WORKFLOWS.items():
        runs, _ = github.get(f"/actions/workflows/{filename}/runs?per_page=20")
        for latest in runs["workflow_runs"]:
            run_id, latest_attempt = latest["id"], latest["run_attempt"]
            for attempt in range(1, latest_attempt + 1):
                run = (
                    latest
                    if attempt == latest_attempt
                    else github.previous_attempt(run_id, attempt)
                )
                yield {
                    **run_fields(workflow, run_id, attempt),
                    "started_at": run.get("run_started_at") or run["created_at"],
                    **version_fields(github, filename, run, int(now) // 900),
                }


def visible_runs(github):
    active = []
    latest = None
    seen = set()
    for run in github.pages("/actions/runs", "workflow_runs"):
        filename = run["path"].split("@", 1)[0].removeprefix(".github/workflows/")
        if filename not in WORKFLOWS or run["id"] in seen:
            continue
        seen.add(run["id"])
        entry = (WORKFLOWS[filename], run)
        if run["status"] != "completed":
            active.append(entry)
        elif latest is None or run["updated_at"] > latest[1]["updated_at"]:
            latest = entry
    return active or ([latest] if latest else [])


def state(item):
    if item["status"] == "completed":
        return item.get("conclusion") or "completed"
    return item["status"]


def status_rows(github, _now):
    for workflow, run in visible_runs(github):
        run_id, attempt = run["id"], run["run_attempt"]
        completed = run["status"] == "completed"
        row = {
            **run_fields(workflow, run_id, attempt),
            "run_state": state(run),
            "finished_at": run["updated_at"] if completed else "—",
        }
        if not completed:
            jobs = list(github.pages(f"/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs"))
            for job in jobs:
                yield {
                    **row,
                    "job_id": str(job["id"]),
                    "job_name": job["name"],
                    "job_state": state(job),
                }
            if jobs:
                continue
        yield {**row, "job_id": "", "job_name": "—", "job_state": "—"}


def prometheus_label(value):
    return '"' + value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"') + '"'


def render(metrics, rows, last_success):
    info, freshness = metrics
    lines = [f"{freshness} {last_success}"]
    for row in rows:
        labels = ",".join(f"{key}={prometheus_label(value)}" for key, value in row.items())
        lines.append(f"{info}{{{labels}}} 1")
    return ("\n".join(lines) + "\n").encode()


class MetricsHandler(BaseHTTPRequestHandler):
    payloads: ClassVar[dict[tuple[str, str], bytes]] = {
        source: render(source, [], 0) for source in (VERSION_METRICS, STATUS_METRICS)
    }

    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        payload = b"".join(self.payloads.values())
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_request(self, *args):
        pass


def retry_delay(error, backoff):
    if isinstance(error, HTTPError):
        retry_after = error.headers.get("Retry-After", "")
        reset = error.headers.get("X-RateLimit-Reset", "")
        if retry_after.isdecimal():
            return max(backoff, int(retry_after))
        if error.headers.get("X-RateLimit-Remaining") == "0" and reset.isdecimal():
            return max(backoff, int(reset) - int(time.time()) + 1)
    return backoff


def poll(github, source, read_rows, interval):
    backoff = 60
    while True:
        started = time.monotonic()
        try:
            rows = list(read_rows(github, time.time()))
            MetricsHandler.payloads[source] = render(source, rows, int(time.time()))
        except (OSError, ValueError, KeyError, TypeError) as error:
            # Не выводим тело ответа, заголовки запроса и содержимое токена.
            status = f" HTTP {error.code}" if isinstance(error, HTTPError) else ""
            delay = retry_delay(error, backoff)
            print(
                f"Ошибка чтения GitHub Actions ({type(error).__name__}{status}), повтор через {delay} с"
            )
            backoff = min(backoff * 2, 900)
        else:
            backoff = 60
            delay = max(0, interval - (time.monotonic() - started))
        time.sleep(delay)


def main():
    token_file = Path("/run/secrets/github-token")
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise SystemExit("Не удалось прочитать файл токена GitHub") from None
    if not token:
        raise SystemExit("Файл токена GitHub пуст")
    with HTTPServer(("0.0.0.0", 9101), MetricsHandler) as server:
        github = GitHub(token)
        Thread(target=poll, args=(github, VERSION_METRICS, run_rows, 60), daemon=True).start()
        Thread(target=poll, args=(github, STATUS_METRICS, status_rows, 15), daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
