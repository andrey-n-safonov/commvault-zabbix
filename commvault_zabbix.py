#!/usr/bin/env python3
"""
Commvault Backup & Recovery → Zabbix monitoring integration.
Queries Commvault REST API v2 and sends metrics via zabbix_sender.

Usage:
  commvault_zabbix.py discover        # LLD: output subclient JSON for Zabbix
  commvault_zabbix.py collect         # collect all metrics and send via zabbix_sender
  commvault_zabbix.py test            # print all collected metrics to stdout

Config: config.ini (see config.ini.example)
"""

import argparse
import base64
import configparser
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config(path: str) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    if not cfg.read(path):
        print(f"ERROR: config file not found: {path}", file=sys.stderr)
        sys.exit(1)
    return cfg


# ---------------------------------------------------------------------------
# Commvault API client
# ---------------------------------------------------------------------------

class CommvaultAPI:
    def __init__(self, host: str, port: int, username: str, password: str):
        self.base = f"http://{host}:{port}/SearchSvc/CVWebService.svc"
        self.webconsole = f"https://{host}/webconsole/api"
        self.token = None
        self._login(username, password)

    def _curl(self, url: str, method: str = "GET", data: str = None, headers: dict = None) -> str:
        cmd = ["curl", "-s", "--max-time", "30"]
        if url.startswith("https"):
            cmd.append("-k")
        cmd += ["-X", method]
        if headers:
            for k, v in headers.items():
                cmd += ["-H", f"{k}: {v}"]
        if self.token:
            cmd += ["-H", f"Authtoken: {self.token}"]
        if data:
            cmd += ["-d", data]
        cmd.append(url)
        result = subprocess.run(cmd, capture_output=True, text=True)
        return result.stdout

    def _login(self, username: str, password: str):
        b64 = base64.b64encode(password.encode()).decode()
        body = json.dumps({"username": username, "password": b64})
        resp = self._curl(
            f"{self.base}/Login",
            method="POST",
            headers={"Content-Type": "application/json"},
            data=body,
        )
        m = re.search(r'token="(QSDK [^"]+)"', resp)
        if not m:
            print(f"ERROR: login failed. Response: {resp[:200]}", file=sys.stderr)
            sys.exit(1)
        self.token = m.group(1)

    def _get_xml(self, url: str) -> ET.Element:
        resp = self._curl(url)
        try:
            return ET.fromstring(resp)
        except ET.ParseError:
            return ET.Element("empty")

    def _get_webconsole(self, path: str) -> ET.Element:
        resp = self._curl(f"{self.webconsole}/{path}")
        try:
            return ET.fromstring(resp)
        except ET.ParseError:
            return ET.Element("empty")

    def get_clients(self) -> list:
        root = self._get_xml(f"{self.base}/Client")
        clients = []
        for cp in root.findall("clientProperties"):
            ce = cp.find("client/clientEntity")
            props = cp.find("clientProps")
            if ce is None:
                continue
            if props is not None and props.get("IsDeletedClient") == "1":
                continue
            clients.append({
                "clientId": ce.get("clientId"),
                "clientName": ce.get("clientName"),
                "hostName": ce.get("hostName"),
                "displayName": ce.get("displayName"),
            })
        return clients

    def get_subclients(self, client_id: str) -> list:
        root = self._get_webconsole(f"Subclient?clientId={client_id}")
        result = []
        for sc in root.findall("subClientProperties"):
            e = sc.find("subClientEntity")
            if e is None:
                continue
            result.append({
                "subclientId": e.get("subclientId"),
                "subclientName": e.get("subclientName"),
                "clientId": e.get("clientId"),
                "clientName": e.get("clientName"),
                "appName": e.get("appName"),
                "backupsetName": e.get("backupsetName"),
            })
        return result

    def get_active_jobs(self) -> list:
        root = self._get_webconsole("Job?jobCategory=Active")
        return self._parse_jobs(root)

    def get_finished_jobs(self, lookup_seconds: int = 86400) -> list:
        root = self._get_webconsole(
            f"Job?jobCategory=Finished&completedJobLookupTime={lookup_seconds}&jobFilter=backup"
        )
        return self._parse_jobs(root)

    def _parse_jobs(self, root: ET.Element) -> list:
        jobs = []
        for js in root.findall(".//jobSummary"):
            sc = js.find("subclient")
            jobs.append({
                "jobId": js.get("jobId"),
                "status": js.get("status", ""),
                "jobType": js.get("jobType", ""),
                "backupLevel": js.get("backupLevelName", ""),
                "percentComplete": int(js.get("percentComplete", 0)),
                "jobElapsedTime": int(js.get("jobElapsedTime", 0)),
                "jobStartTime": int(js.get("jobStartTime", 0)),
                "jobEndTime": int(js.get("jobEndTime", 0)),
                "sizeOfApplication": int(js.get("sizeOfApplication", 0)),
                "sizeOfMediaOnDisk": int(js.get("sizeOfMediaOnDisk", 0)),
                "errorCode": js.get("pendingReasonErrorCode", ""),
                "subclientName": sc.get("subclientName", "") if sc is not None else js.get("subclientName", ""),
                "clientName": sc.get("clientName", "") if sc is not None else "",
                "appName": sc.get("appName", "") if sc is not None else js.get("appTypeName", ""),
            })
        return jobs

    def get_recent_events(self, from_time: int, severity_filter: int = 6) -> list:
        """severity: 0=INFO, 3=WARN, 6=ERROR, 9=CRIT. Returns events >= severity_filter."""
        root = self._get_webconsole(f"Events?fromTime={from_time}&level={severity_filter}")
        events = []
        for e in root.findall("commservEvents"):
            sev = int(e.get("severity", 0))
            if sev < severity_filter:
                continue
            events.append({
                "id": e.get("id"),
                "severity": sev,
                "eventCode": e.get("eventCodeString", ""),
                "description": e.get("description", ""),
                "jobId": e.get("jobId", ""),
                "timeSource": int(e.get("timeSource", 0)),
            })
        return events


# ---------------------------------------------------------------------------
# Metrics collection
# ---------------------------------------------------------------------------

def collect_metrics(api: CommvaultAPI, cfg: configparser.ConfigParser) -> list:
    """Returns list of (host, key, value) tuples for zabbix_sender."""
    zabbix_host = cfg["zabbix"]["host"]
    stale_hours = int(cfg.get("commvault", "stale_job_hours", fallback="4"))
    now = int(time.time())
    metrics = []

    def m(key, value):
        metrics.append((zabbix_host, key, value))

    # Active jobs
    active = api.get_active_jobs()
    m("commvault.jobs.active.count", len(active))
    m("commvault.jobs.active.stale.count",
      sum(1 for j in active if j["jobElapsedTime"] > stale_hours * 3600))
    m("commvault.jobs.active.pending.count",
      sum(1 for j in active if j["status"] == "Pending"))

    active_lld = []
    for j in active:
        sc = j["subclientName"]
        cl = j["clientName"]
        m(f"commvault.job.status[{cl},{sc}]", j["status"])
        m(f"commvault.job.percent[{cl},{sc}]", j["percentComplete"])
        m(f"commvault.job.elapsed_hours[{cl},{sc}]", round(j["jobElapsedTime"] / 3600, 2))
        active_lld.append({"{#CLIENT_NAME}": cl, "{#SUBCLIENT_NAME}": sc})
    m("commvault.activejobs.discovery", json.dumps({"data": active_lld}, separators=(",", ":")))

    # Finished jobs (last 24h)
    finished = api.get_finished_jobs(86400)
    total = len(finished)
    completed = sum(1 for j in finished if j["status"] == "Completed")
    errors = sum(1 for j in finished if "error" in j["status"].lower())
    failed = sum(1 for j in finished if j["status"] in ("Failed", "Killed", "Failed to Start"))

    m("commvault.jobs.24h.total", total)
    m("commvault.jobs.24h.completed", completed)
    m("commvault.jobs.24h.errors", errors)
    m("commvault.jobs.24h.failed", failed)
    m("commvault.jobs.24h.success_rate",
      round(completed / total * 100, 1) if total > 0 else 100.0)

    # Last job status per subclient (LLD)
    seen = {}
    for j in sorted(finished, key=lambda x: -x["jobEndTime"]):
        key = (j["clientName"], j["subclientName"])
        if key not in seen:
            seen[key] = j
            # 1=Completed, 2=Completed with errors, 3=Failed/other
            if j["status"] == "Completed":
                status_num = 1
            elif "error" in j["status"].lower():
                status_num = 2
            else:
                status_num = 3
            cl, sc = key
            m(f"commvault.lastjob.status[{cl},{sc}]", status_num)
            m(f"commvault.lastjob.status_text[{cl},{sc}]", j["status"])
            m(f"commvault.lastjob.elapsed_hours[{cl},{sc}]",
              round(j["jobElapsedTime"] / 3600, 2))

    # Critical events (last 1h)
    events = api.get_recent_events(now - 3600, severity_filter=6)
    m("commvault.events.critical.1h", len(events))
    m("commvault.events.mediaagent_errors.1h",
      sum(1 for e in events if e["eventCode"] == "30:316"))
    m("commvault.events.vcenter_errors.1h",
      sum(1 for e in events if e["eventCode"].startswith("91:")))
    m("commvault.events.snapshot_nospace.1h",
      sum(1 for e in events if e["eventCode"] == "91:146"))

    return metrics


# ---------------------------------------------------------------------------
# LLD discovery
# ---------------------------------------------------------------------------

def discover_subclients(api: CommvaultAPI) -> str:
    """Returns Zabbix LLD JSON for all active subclients."""
    clients = api.get_clients()
    items = []
    for client in clients:
        for sc in api.get_subclients(client["clientId"]):
            items.append({
                "{#CLIENT_NAME}": sc["clientName"],
                "{#SUBCLIENT_NAME}": sc["subclientName"],
                "{#APP_NAME}": sc["appName"],
                "{#BACKUPSET}": sc["backupsetName"],
                "{#CLIENT_ID}": sc["clientId"],
                "{#SUBCLIENT_ID}": sc["subclientId"],
            })
    return json.dumps({"data": items}, indent=2)


# ---------------------------------------------------------------------------
# Zabbix sender
# ---------------------------------------------------------------------------

def send_to_zabbix(metrics: list, cfg: configparser.ConfigParser):
    zabbix_server = cfg["zabbix"]["server"]
    zabbix_port = cfg.get("zabbix", "port", fallback="10051")
    zabbix_host = cfg["zabbix"]["host"]
    docker_container = cfg.get("zabbix", "docker_container", fallback="").strip()

    lines = "\n".join(f"{zabbix_host} {key} {value}" for _, key, value in metrics)

    if docker_container:
        cmd = [
            "docker", "exec", "-i", docker_container,
            "zabbix_sender", "-z", zabbix_server, "-p", zabbix_port, "-i", "-",
        ]
    else:
        cmd = ["zabbix_sender", "-z", zabbix_server, "-p", zabbix_port, "-i", "-"]

    result = subprocess.run(cmd, input=lines, capture_output=True, text=True)

    if result.returncode not in (0, 2):  # 2 = some items failed but partial success
        print(f"ERROR: zabbix_sender failed:\n{result.stderr}", file=sys.stderr)
        sys.exit(1)

    print(result.stdout.strip())


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Commvault → Zabbix monitoring integration")
    parser.add_argument("mode", choices=["discover", "collect", "test"],
                        help="discover: LLD JSON | collect: send to Zabbix | test: print to stdout")
    parser.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "config.ini"),
                        help="Path to config.ini (default: ./config.ini)")
    args = parser.parse_args()

    cfg = load_config(args.config)

    api = CommvaultAPI(
        host=cfg["commvault"]["host"],
        port=int(cfg.get("commvault", "port", fallback="81")),
        username=cfg["commvault"]["username"],
        password=cfg["commvault"]["password"],
    )

    if args.mode == "discover":
        print(discover_subclients(api))

    elif args.mode == "test":
        metrics = collect_metrics(api, cfg)
        for _, key, value in sorted(metrics, key=lambda x: x[1]):
            print(f"  {key} = {value}")

    elif args.mode == "collect":
        metrics = collect_metrics(api, cfg)
        send_to_zabbix(metrics, cfg)


if __name__ == "__main__":
    main()
