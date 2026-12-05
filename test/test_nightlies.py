#!/usr/bin/env python3

from __future__ import annotations

import importlib
from pathlib import Path
import configparser
import datetime
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.parse
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest import mock

# Ensure direct execution (uv run test/test_nightlies.py) resolves project modules from repo root.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nightlies import NightlyRunner
import nightlies
import northflank
import apt
import cli
import config
import runner


def log_name(name: str, url: str | None = None) -> str:
    return name


class FakeRunner:
    def __init__(self, dryrun: bool = False) -> None:
        self.dryrun = dryrun
        self.logs: list[tuple[int, str]] = []
        self.commands: list[list[str]] = []

    def log(self, level: int, message: str) -> None:
        self.logs.append((level, message))

    def exec(self, level: int, cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        self.commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")


class FakeResponse:
    def __init__(self, data: bytes, status: int = 200) -> None:
        self.data = data
        self.status = status
        self.offset = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self.data) - self.offset
        start = self.offset
        end = min(len(self.data), start + size)
        self.offset = end
        return self.data[start:end]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        return False


class FakeOpener:
    def __init__(self, responses: dict[str, bytes]) -> None:
        self.responses = responses
        self.requests: list[str] = []

    def open(self, request: str | object) -> FakeResponse:
        if isinstance(request, str):
            url = request
        else:
            url = cast(str, getattr(request, "full_url"))
        self.requests.append(url)
        return FakeResponse(self.responses[url])


class TestApt(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="apt-test-"))
        self.source_list = self.tmpdir / "sources.list"
        self.sources_dir = self.tmpdir / "sources.list.d"
        self.sources_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_add_repositories_skips_existing_ppa(self) -> None:
        (self.sources_dir / "owner-name.list").write_text(
            "deb https://ppa.launchpadcontent.net/owner/name/ubuntu noble main\n"
        )
        runner = FakeRunner()

        with mock.patch.object(apt, "_has_repository", return_value=True):
            failed = apt.add_repositories(cast(NightlyRunner, runner), ["ppa:owner/name"])

        self.assertEqual(failed, [])
        self.assertEqual(runner.commands, [])
        self.assertIn((1, "Apt repository ppa:owner/name already present; skipping"), runner.logs)

    def test_add_repositories_adds_missing_ppa(self) -> None:
        runner = FakeRunner()

        with mock.patch.object(apt, "_has_repository", return_value=False):
            failed = apt.add_repositories(cast(NightlyRunner, runner), ["ppa:owner/name"])

        self.assertEqual(failed, [])
        self.assertEqual(
            runner.commands,
            [["sudo", "add-apt-repository", "--yes", "ppa:owner/name"]],
        )

    def test_has_repository_matches_launchpad_sources(self) -> None:
        (self.source_list).write_text(
            "Types: deb\n"
            "URIs: https://ppa.launchpadcontent.net/owner/name/ubuntu\n"
            "Suites: noble\n"
            "Components: main\n"
        )

        self.assertTrue(apt._has_repository("ppa:owner/name", self.source_list, self.sources_dir))
        self.assertFalse(apt._has_repository("ppa:other/name", self.source_list, self.sources_dir))


class TestNorthflank(unittest.TestCase):
    def test_start_job_posts_runtime_environment(self) -> None:
        response = FakeResponse(b'{"data":{"id":"run-id","runName":"run-name"}}')
        secrets = configparser.ConfigParser()
        secrets["northflank"] = {"token": "secret"}
        job = northflank.Runner(secrets, "project/job")

        with mock.patch.object(northflank.urllib.request, "urlopen", return_value=response) as urlopen:
            result = job.start_job(
                "owner/repo",
                "feature/test",
                "deadbeef",
                timeout="6hr",
                ppa="ppa:owner/name",
                apt="racket",
            )

        self.assertEqual(result, "run-name")
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://api.northflank.com/v1/projects/project/jobs/job/runs",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertEqual(
            json.loads(cast(bytes, request.data)),
            {
                "runtimeEnvironment": {
                    "NIGHTLIES_REPO": "owner/repo",
                    "NIGHTLIES_BRANCH": "feature/test",
                    "NIGHTLIES_COMMIT": "deadbeef",
                    "NIGHTLIES_TIMEOUT": "6hr",
                    "NIGHTLIES_PPA": "ppa:owner/name",
                    "NIGHTLIES_APT": "racket",
                },
            },
        )


class TestRepository(unittest.TestCase):
    def test_list_pr_branches_maps_forks_to_pull_refs(self) -> None:
        runner = FakeRunner()
        runner.dir = Path("/tmp/nightlies-test")
        runner.secrets = configparser.ConfigParser()
        runner.northflank = None
        conf = configparser.ConfigParser()
        conf["owner/repo"] = {}
        repo = nightlies.Repository(cast(NightlyRunner, runner), "owner/repo", conf["owner/repo"])

        def pull(number: int, head_repo: str, head_ref: str) -> dict[str, Any]:
            return {
                "number": number,
                "head": {"repo": {"full_name": head_repo}, "ref": head_ref},
            }

        response = FakeResponse(json.dumps([
            pull(1, "owner/repo", "feature"),
            pull(2, "contributor/repo", "feature"),
        ]).encode())
        with mock.patch.object(nightlies.urllib.request, "urlopen", return_value=response):
            branches = repo.list_pr_branches()

        self.assertEqual(branches, {"feature": 1, "pr/2": 2})
        self.assertEqual(runner.commands, [])


class TestCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cli-test-"))
        self.old_cwd = Path.cwd()
        self.env_patch = mock.patch.dict(os.environ, {"HOME": str(self.tmpdir)}, clear=False)
        self.env_patch.start()
        self.client_env_names = ("NIGHTLIES_URL", "NIGHTLIES_USERNAME", "NIGHTLIES_PASSWORD")
        self.client_env = {name: os.environ.get(name) for name in self.client_env_names}
        for name in self.client_env_names:
            os.environ.pop(name, None)
        os.chdir(self.tmpdir)

    def tearDown(self) -> None:
        os.chdir(self.old_cwd)
        for name, value in self.client_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.env_patch.stop()
        shutil.rmtree(self.tmpdir)

    def client_config(self, base_url: str = "https://nightly.cs.washington.edu/") -> cli.ClientConfig:
        return cli.ClientConfig(base_url, "uwplse", "uwplse")

    def absolute_url(self, client_config: cli.ClientConfig, path: str) -> str:
        return urllib.parse.urljoin(client_config.index_url, path)

    def report_url(self, client_config: cli.ClientConfig, path: str) -> str:
        return urllib.parse.urljoin(client_config.index_url, cli.REPORTS_PATH + path)

    def client_open_patch(self, opener: object) -> Any:
        return mock.patch.object(
            cli.ClientConfig,
            "open",
            autospec=True,
            side_effect=lambda _client_config, request: cast(Any, opener).open(request),
        )

    def fake_curl_run(
        self,
        responses: dict[str, bytes],
    ) -> mock.Mock:
        def run(cmd: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
            self.assertTrue(check)
            config_path = Path(cmd[cmd.index("--config") + 1])
            lines = [line.strip() for line in config_path.read_text().splitlines() if line.strip()]
            for i in range(0, len(lines), 2):
                url = lines[i].removeprefix('url = "').removesuffix('"')
                output = Path(lines[i + 1].removeprefix('output = "').removesuffix('"'))
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(responses[url])
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        return mock.Mock(side_effect=run)

    def test_cmd_download_fetches_manifest_and_ungzips_files(self) -> None:
        report_name = "1713570000:taylor-order0:deadbeef"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {
            "files": [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
                {"path": "results.json.gz", "gzip": True},
            ]
        }
        opener = FakeOpener(
            {
                self.absolute_url(
                    client_config,
                    cli.log_url(client_config, "2026-04-19-123456-1-herbie-taylor-order0.log"),
                ): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
                report_url + "/index.html": b"<h1>ok</h1>\n",
                report_url + "/results.json.gz": gzip.compress(b"{\"ok\":true}\n"),
            }
        )
        entry = log_name(
            name="2026-04-19-123456-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.subprocess, "run", self.fake_curl_run({
                report_url + "/index.html": b"<h1>ok</h1>\n",
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
                report_url + "/results.json.gz": gzip.compress(b"{\"ok\":true}\n"),
            })),
        ):
            rc = cli.cmd_download(
                client_config,
                "herbie",
                cli.RunSelector("taylor-order0", "2026-04-19", "12:34:56"),
            )

        self.assertEqual(rc, 0)
        report_dir = self.tmpdir / report_name
        self.assertEqual((report_dir / "index.html").read_text(), "<h1>ok</h1>\n")
        self.assertEqual(json.loads((report_dir / "nightly_info.json").read_text())["files"][2]["path"], "results.json.gz")
        self.assertEqual((report_dir / "results.json").read_text(), "{\"ok\":true}\n")

    def test_download_report_files_accepts_logical_manifest_paths_for_gzip(self) -> None:
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/1713570001:taylor-order0:feedface")

        with mock.patch.object(cli.subprocess, "run", self.fake_curl_run({
            report_url + "/results.json.gz": gzip.compress(b"{\"ok\":true}\n"),
        })):
            manifest = cli.parse_manifest(json.dumps({"files": [{"path": "results.json", "gzip": True}]}))
            file_count = cli.download_report_files(
                report_url,
                manifest.files,
                self.tmpdir / "downloaded",
                client_config,
            )

        self.assertEqual(file_count, 1)
        self.assertEqual((self.tmpdir / "downloaded" / "results.json").read_text(), "{\"ok\":true}\n")

    def test_cmd_download_reports_curl_failures_cleanly(self) -> None:
        report_name = "1713570002:taylor-order0:badc0de"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {"files": [{"path": "results.json", "gzip": False}]}
        entry = log_name(
            name="2026-04-19-123456-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
            }
        )
        error = subprocess.CalledProcessError(22, ["curl", "--fail"])

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.subprocess, "run", side_effect=error),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["download", "taylor-order0", "2026-04-19", "12:34:56"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: curl failed with exit status 22\n")

    def test_cmd_list_accepts_branch_date_and_time_filters(self) -> None:
        entries = [
            log_name(
                name="2026-04-19-123456-1-herbie-main.log",
                url="/logs/main.log",
            ),
            log_name(
                name="2026-04-19-123456-1-herbie-taylor-order0.log",
                url="/logs/taylor-old.log",
            ),
            log_name(
                name="2026-04-20-090832-1-herbie-taylor-order0.log",
                url="/logs/taylor-new.log",
            ),
        ]

        with (
            mock.patch.object(cli, "iter_entries", return_value=iter(reversed(entries))),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            args = cli.build_parser().parse_args(["list", "taylor-order0", "2026-04-20", "090832"])
            rc = cli.cmd_list(
                self.client_config(),
                "herbie",
                cli.RunSelector(args.branch, args.date, args.time),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "2026-04-20 09:08:32 taylor-order0\n")

    def test_cmd_list_accepts_partial_date_filters(self) -> None:
        entries = [
            log_name(
                name="2026-08-19-123456-1-herbie-taylor-order0.log",
                url="/logs/august.log",
            ),
            log_name(
                name="2026-09-20-123456-1-herbie-taylor-order0.log",
                url="/logs/september.log",
            ),
            log_name(
                name="2027-08-21-123456-1-herbie-taylor-order0.log",
                url="/logs/next-year.log",
            ),
        ]

        with mock.patch.object(
            cli,
            "iter_entries",
            side_effect=lambda *_args: iter(reversed(entries)),
        ):
            for date, expected in (
                ("2026", "2026-08-19 12:34:56 taylor-order0\n2026-09-20 12:34:56 taylor-order0\n"),
                ("2026-08", "2026-08-19 12:34:56 taylor-order0\n"),
            ):
                with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    args = cli.build_parser().parse_args(["list", "taylor-order0", date])
                    rc = cli.cmd_list(
                        self.client_config(),
                        "herbie",
                        cli.RunSelector(args.branch, args.date, args.time),
                    )

                self.assertEqual(rc, 0)
                self.assertEqual(stdout.getvalue(), expected)

    def test_cmd_list_branch_lists_all_matching_runs(self) -> None:
        entries = [
            log_name(
                name="2026-04-19-123456-1-herbie-taylor-order0.log",
                url="/logs/taylor-old.log",
            ),
            log_name(
                name="2026-04-20-090832-1-herbie-taylor-order0.log",
                url="/logs/taylor-new.log",
            ),
        ]

        with (
            mock.patch.object(cli, "iter_entries", return_value=iter(reversed(entries))),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_list(self.client_config(), "herbie", cli.RunSelector("taylor-order0", None, None))

        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout.getvalue(),
            "2026-04-19 12:34:56 taylor-order0\n"
            "2026-04-20 09:08:32 taylor-order0\n",
        )

    def test_cmd_list_decodes_escaped_branch_names_for_filtering_and_display(self) -> None:
        entry = log_name(
            name="2026-04-20-090832-1-herbie-feature_2ftest_25branch.log",
            url="/logs/feature-test.log",
        )

        with (
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_list(
                self.client_config(),
                "herbie",
                cli.RunSelector("feature/test%branch", None, None),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "2026-04-20 09:08:32 feature/test%branch\n")

    def test_main_log_without_branch_defaults_to_current_branch(self) -> None:
        entries = [
            log_name(
                name="2026-04-20-090832-1-herbie-taylor-order0.log",
                url="/logs/taylor-new.log",
            ),
            log_name(
                name="2026-04-19-123456-1-herbie-main.log",
                url="/logs/main.log",
            ),
        ]
        opener = FakeOpener({self.absolute_url(self.client_config(), cli.log_url(self.client_config(), entries[1])): b"main log\n"})

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="main"),
            mock.patch.object(cli, "iter_entries", return_value=iter(entries)),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.main(["log"])

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "main log\n")

    def test_cmd_status_prints_manifest_metadata(self) -> None:
        report_name = "1776697200:taylor-order0:deadbeef"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {
            "repo": "herbie",
            "branch": "taylor-order0",
            "branch_filename": "taylor-order0",
            "commit": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            "commit_short": "deadbeef",
            "status": "success",
            "started_at": "2026-04-20T15:00:00Z",
            "finished_at": "2026-04-20T15:04:30Z",
            "duration_seconds": 270.0,
            "duration_human": "4.5m",
            "log": "taylor-order0.log",
            "log_url": "https://nightly.cs.washington.edu/logs/taylor-order0.log",
            "report_url": report_url,
            "image_url": None,
            "files": [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
            ],
        }
        entry = log_name(
            name="2026-04-20-150000-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            args = cli.build_parser().parse_args(["status", "taylor-order0", "2026-04-20", "150000"])
            rc = cli.cmd_status(
                client_config,
                "herbie",
                cli.RunSelector(args.branch, args.date, args.time),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout.getvalue(),
            "herbie / taylor-order0\n"
            "\n"
            "Status   success\n"
            "Commit   deadbeef\n"
            "Started  2026-04-20 15:00:00 UTC\n"
            "Finished 2026-04-20 15:04:30 UTC\n"
            "Duration 4.5m\n"
            "Files    2\n"
            f"Report   {report_url}\n"
            "Log      https://nightly.cs.washington.edu/logs/taylor-order0.log\n",
        )

    def test_main_status_without_branch_defaults_to_current_branch(self) -> None:
        report_name = "1713570003:feature:decafbad"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {
            "repo": "herbie",
            "branch": "feature",
            "status": "success",
            "files": [],
        }
        entry = log_name(
            name="2026-04-21-150000-1-herbie-feature.log",
            url="/logs/feature.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="feature"),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.main(["status"])

        self.assertEqual(rc, 0)
        self.assertIn("herbie / feature\n", stdout.getvalue())

    def test_cmd_status_allows_missing_report(self) -> None:
        entry = log_name(
            name="2026-04-20-150000-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener({self.absolute_url(self.client_config(), cli.log_url(self.client_config(), entry)): b"still running\n"})

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            args = cli.build_parser().parse_args(["status", "taylor-order0", "2026-04-20", "150000"])
            rc = cli.cmd_status(
                self.client_config(),
                "herbie",
                cli.RunSelector(args.branch, args.date, args.time),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "No report. Run `uvx nightlies log` to view log details\n")

    def test_cmd_status_explains_old_missing_report(self) -> None:
        entry = log_name(
            name="2025-08-30-030107-1-herbie-main.log",
            url="/logs/main.log",
        )
        opener = FakeOpener({self.absolute_url(self.client_config(), cli.log_url(self.client_config(), entry)): b"old log\n"})

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            args = cli.build_parser().parse_args(["status", "main", "2025-08-30", "030107"])
            rc = cli.cmd_status(
                self.client_config(),
                "herbie",
                cli.RunSelector(args.branch, args.date, args.time),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout.getvalue(),
            "No report (run is too old). Run `uvx nightlies log` to view log details\n",
        )

    def test_cmd_open_opens_published_report(self) -> None:
        report_name = "1713625200:taylor-order0:deadbeef"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        entry = log_name(
            name="2026-04-20-150000-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.webbrowser, "open_new", return_value=True) as open_new,
        ):
            rc = cli.cmd_open(
                client_config,
                "herbie",
                cli.RunSelector("taylor-order0", "2026-04-20", "15:00:00"),
            )

        self.assertEqual(rc, 0)
        open_new.assert_called_once_with(report_url)

    def test_main_open_without_branch_defaults_to_current_branch(self) -> None:
        report_name = "1713570003:feature:decafbad"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        entry = log_name(
            name="2026-04-21-150000-1-herbie-feature.log",
            url="/logs/feature.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="feature"),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.webbrowser, "open_new", return_value=True) as open_new,
        ):
            rc = cli.main(["open"])

        self.assertEqual(rc, 0)
        open_new.assert_called_once_with(report_url)


    def test_cmd_setup_saves_client_config(self) -> None:
        state = cli.IndexState(False, [cli.StartTarget("herbie", "main", False)])

        with (
            mock.patch("builtins.input", return_value="alice"),
            mock.patch.object(cli.getpass, "getpass", return_value="secret"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": state.sync_disabled,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_setup("https://nightlies.example")

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), f"Saved CLI config to {cli.client_state_path()}\n")
        self.assertEqual(
            json.loads(cli.client_state_path().read_text()),
            {
                "nightly_url": "https://nightlies.example",
                "username": "alice",
                "password": "secret",
            },
        )
        self.assertEqual(cli.load_client_config(), cli.ClientConfig("https://nightlies.example", "alice", "secret"))

    def test_load_client_config_uses_environment_variables(self) -> None:
        cli.save_client_config(cli.ClientConfig("https://saved.example", "saved-user", "saved-pass"))

        with mock.patch.dict(
            os.environ,
            {
                "NIGHTLIES_URL": "https://env.example",
                "NIGHTLIES_USERNAME": "env-user",
                "NIGHTLIES_PASSWORD": "env-pass",
            },
        ):
            self.assertEqual(
                cli.load_client_config(),
                cli.ClientConfig("https://env.example", "env-user", "env-pass"),
            )

    def test_load_client_config_rejects_incomplete_environment_variables(self) -> None:
        with mock.patch.dict(os.environ, {"NIGHTLIES_URL": "https://env.example"}):
            with self.assertRaisesRegex(
                cli.InvalidClientConfig,
                "environment configuration requires NIGHTLIES_URL",
            ):
                cli.load_client_config()

    def test_cmd_setup_refuses_page_without_nightly_controls(self) -> None:
        state = cli.IndexState(False, [])

        with (
            mock.patch("builtins.input", return_value="alice"),
            mock.patch.object(cli.getpass, "getpass", return_value="secret"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": state.sync_disabled,
                "start_targets": [],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["setup", "https://nightlies.example"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: could not find nightly controls at https://nightlies.example\n")
        self.assertFalse(cli.client_state_path().exists())

    def test_main_requires_setup_before_other_commands(self) -> None:
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            rc = cli.main(["list"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: client is not configured. Run `cli setup <url>` to fix.\n")

    def test_main_list_without_branch_does_not_default_to_current_branch(self) -> None:
        entries = [
            log_name(
                name="2026-04-19-123456-1-herbie-main.log",
                url="/logs/main.log",
            ),
            log_name(
                name="2026-04-20-090832-1-herbie-feature.log",
                url="/logs/feature.log",
            ),
        ]

        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch") as current_branch,
            mock.patch.object(cli, "iter_entries", return_value=iter(reversed(entries))),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.main(["list"])

        self.assertEqual(rc, 0)
        current_branch.assert_not_called()
        self.assertEqual(
            stdout.getvalue(),
            "2026-04-19 12:34:56 main\n"
            "2026-04-20 09:08:32 feature\n",
        )

    def test_parse_log_entries_reads_api_response(self) -> None:
        entries = cli.parse_log_entries({
            "logs": [{
                "name": "2026-04-20-090832-1-herbie-main.log",
                "url": "/logs/2026-04-20-090832-1-herbie-main.log",
            }],
        })

        self.assertEqual(entries, ["2026-04-20-090832-1-herbie-main.log"])

    def test_log_url_is_derived_when_api_returns_names_only(self) -> None:
        self.assertEqual(
            cli.log_url(self.client_config(), "run space.log"),
            "https://nightly.cs.washington.edu/logs/run%20space.log",
        )

    def test_iter_entries_fetches_log_api(self) -> None:
        client_config = self.client_config()
        payload = json.dumps({"logs": [{"name": "run.log", "url": "/logs/run.log"}]}).encode()
        logs_url = self.absolute_url(
            client_config,
            cli.API_LOGS_PATH + "?repo=herbie&branch=main&date=2026-04-20&time=09%3A08%3A32&limit=10",
        )
        opener = FakeOpener({logs_url: payload})

        with self.client_open_patch(opener):
            self.assertEqual(list(cli.iter_entries(
                client_config,
                "herbie",
                cli.RunSelector("main", "2026-04-20", "09:08:32"),
            )), ["run.log"])

        self.assertEqual(opener.requests, [logs_url])

    def test_infer_repo_returns_short_github_repo_name(self) -> None:
        result = subprocess.CompletedProcess(
            ["git", "-C", ".", "remote", "-v"],
            0,
            stdout="origin\tgit@github.com:uwplse/herbie.git (fetch)\n",
        )

        with mock.patch.object(cli.subprocess, "run", return_value=result):
            self.assertEqual(cli.infer_repo("."), "herbie")

    def test_parse_control_state_reads_api_response(self) -> None:
        state = cli.parse_control_state({
            "sync_disabled": True,
            "start_targets": [
                {"repo": "herbie", "branch": "main", "disabled": False},
                {"repo": "ruler", "branch": "feature/test", "disabled": True},
            ],
        })

        self.assertTrue(state.sync_disabled)
        self.assertEqual(
            state.start_targets,
            [
                cli.StartTarget("herbie", "main", False),
                cli.StartTarget("ruler", "feature/test", True),
            ],
        )

    def test_parse_running_jobs_reads_api_response(self) -> None:
        jobs = cli.parse_running_jobs({
            "jobs": [{"repo": "herbie", "branch": "feature/test", "job_id": "123"}],
        })

        self.assertEqual(jobs, [cli.RunningJob("herbie", "feature/test", "123")])

    def test_cmd_stop_posts_only_the_matching_running_job(self) -> None:
        client_config = self.client_config()
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        payload = {
            "jobs": [
                {"repo": "ruler", "branch": "feature/test", "job_id": "111"},
                {"repo": "herbie", "branch": "main", "job_id": "222"},
                {"repo": "herbie", "branch": "feature/test", "job_id": "333"},
            ],
        }

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value=payload) as fetch_json,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_stop(client_config, "herbie", "feature/test")

        self.assertEqual(rc, 0)
        fetch_json.assert_called_once_with(cli.API_JOBS_PATH)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].full_url, self.absolute_url(client_config, cli.STOP_PATH))
        self.assertEqual(requests[0].get_method(), "POST")
        self.assertEqual(requests[0].data, b"job_id=333")
        self.assertEqual(stdout.getvalue(), "Stopped nightly for branch feature/test on herbie.\n")

    def test_cmd_stop_refuses_when_branch_is_not_running(self) -> None:
        client_config = self.client_config()
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "jobs": [{"repo": "herbie", "branch": "main", "job_id": "123"}],
            }),
        ):
            with self.assertRaisesRegex(cli.CliError, "No running nightly for branch feature/test on herbie"):
                cli.cmd_stop(client_config, "herbie", "feature/test")

        self.assertEqual(requests, [])

    def test_main_stop_requires_an_explicit_branch(self) -> None:
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["stop"])

        self.assertEqual(ctx.exception.code, 2)

    def test_main_stop_uses_the_explicit_branch(self) -> None:
        client_config = self.client_config()
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch("sys.stdout", new_callable=io.StringIO),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch") as current_branch,
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "jobs": [{"repo": "herbie", "branch": "feature/test", "job_id": "123"}],
            }),
        ):
            rc = cli.main(["stop", "feature/test"])

        self.assertEqual(rc, 0)
        current_branch.assert_not_called()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].data, b"job_id=123")

    def test_cmd_sync_refuses_when_ui_disables_sync(self) -> None:
        state = cli.IndexState(True, [])

        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": True,
                "start_targets": [],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["sync"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: Nightly sync already running\n")

    def test_cmd_sync_posts_to_dryrun_endpoint(self) -> None:
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [],
            }),
        ):
            rc = cli.cmd_sync(self.client_config())

        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.full_url, urllib.parse.urljoin(self.client_config().index_url, cli.SYNC_PATH))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b"")

    def test_cmd_start_posts_server_repo_token(self) -> None:
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        state = cli.IndexState(False, [cli.StartTarget("herbie", "feature/test", False, 3661.6, "main")])

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
        ):
            rc = cli.cmd_start(self.client_config(), "herbie", "feature/test")

        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.full_url, urllib.parse.urljoin(self.client_config().index_url, cli.START_PATH))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b"repo=herbie&branch=feature%2Ftest")
        self.assertEqual(stdout.getvalue(), "Nightly started; last run on main took 61.0m.\n")

    def test_cmd_start_refuses_queued_branch(self) -> None:
        state = cli.IndexState(False, [cli.StartTarget("herbie", "feature/test", True)])

        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["start", "feature/test"])

        self.assertEqual(rc, 1)
        self.assertEqual(
            stderr.getvalue(),
            "error: Branch feature/test on herbie already queued\n",
        )

    def test_cmd_start_explains_that_sync_may_add_a_missing_branch(self) -> None:
        state = cli.IndexState(False, [cli.StartTarget("herbie", "main", False)])

        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["start", "feature/test"])

        self.assertEqual(rc, 1)
        self.assertEqual(
            stderr.getvalue(),
            "error: branch 'feature/test' is not available for repo 'herbie'; "
            "if you just pushed it to GitHub, run `nightlies sync` and try again\n",
        )

    def test_main_start_without_branch_defaults_to_current_branch(self) -> None:
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        state = cli.IndexState(False, [cli.StartTarget("herbie", "feature/test", False)])

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch("sys.stdout", new_callable=io.StringIO),
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="feature/test"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
        ):
            rc = cli.main(["start"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].data, b"repo=herbie&branch=feature%2Ftest")

    def test_cmd_start_surfaces_http_error_message(self) -> None:
        client_config = self.client_config()

        class ErrorOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                raise urllib.error.HTTPError(
                    urllib.parse.urljoin(client_config.index_url, cli.START_PATH),
                    409,
                    "Conflict",
                    hdrs=None,
                    fp=io.BytesIO(b"Nightly sync already running"),
                )

        state = cli.IndexState(False, [cli.StartTarget("herbie", "main", False)])

        with (
            self.client_open_patch(ErrorOpener()),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["start", "main"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: Nightly sync already running\n")


class TestNightlyRunnerHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="nr-harness-"))
        self.repos_dir = self.tmpdir / "repos"
        self.logs_dir = self.tmpdir / "logs"
        self.reports_dir = self.tmpdir / "reports"
        self.work_dir = self.tmpdir / "work"
        self.remote_dir = self.tmpdir / "origin.git"
        self.subrepo_dir = self.tmpdir / "subrepo"
        self.config_file = self.tmpdir / "nightlies.conf"
        self.pid_file = self.tmpdir / "running.pid"
        self.old_git_allow_protocol = os.environ.get("GIT_ALLOW_PROTOCOL")
        os.environ["GIT_ALLOW_PROTOCOL"] = "file"

        self.repos_dir.mkdir()
        self.logs_dir.mkdir()
        self.reports_dir.mkdir()

        self.git(["init", "--initial-branch=main", str(self.work_dir)], repo=self.tmpdir)
        self.git(["config", "user.name", "NR Harness"], repo=self.work_dir)
        self.git(["config", "user.email", "nr-harness@example.com"], repo=self.work_dir)
        self.commit(self.work_dir, "README.md", "seed\n", "initial main commit")

        self.git(["init", "--bare", "--initial-branch=main", str(self.remote_dir)], repo=self.tmpdir)
        self.git(["remote", "add", "origin", str(self.remote_dir)], repo=self.work_dir)
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.git(["init", "--initial-branch=main", str(self.subrepo_dir)], repo=self.tmpdir)
        self.git(["config", "user.name", "NR Harness"], repo=self.subrepo_dir)
        self.git(["config", "user.email", "nr-harness@example.com"], repo=self.subrepo_dir)
        self.commit(self.subrepo_dir, "sub.txt", "i am a submodule\n", "initial submodule commit")

    def tearDown(self) -> None:
        if self.old_git_allow_protocol is None:
            os.environ.pop("GIT_ALLOW_PROTOCOL", None)
        else:
            os.environ["GIT_ALLOW_PROTOCOL"] = self.old_git_allow_protocol
        shutil.rmtree(self.tmpdir)

    def with_cwd(self, path: Path) -> tuple[str, Path]:
        old = os.getcwd()
        os.chdir(path)
        return old, path

    def test_nr_dryrun_vanilla(self) -> None:
        first = self.nightly(repo_updates={}, complete=True)
        self.assertEqual(first, ["main"])

        second = self.nightly()
        self.assertEqual(second, [])

        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")

        third = self.nightly()
        self.assertEqual(third, ["feature/test"])

    def test_fork_pull_request_gets_scheduled(self) -> None:
        self.git(["checkout", "-b", "fork-feature"], repo=self.work_dir)
        self.commit(self.work_dir, "fork.txt", "from a fork\n", "fork pull request")
        self.git(["push", "origin", "HEAD:refs/pull/17/head"], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

        response = FakeResponse(json.dumps([
            {
                "number": 17,
                "head": {"repo": {"full_name": "contributor/testrepo"}, "ref": "fork-feature"},
                "base": {"repo": {"full_name": "owner/testrepo"}},
            },
        ]).encode())
        with mock.patch.object(nightlies.urllib.request, "urlopen", return_value=response):
            ran = self.nightly(github_name="owner/testrepo")

        self.assertEqual(ran, ["main", "pr/17"])
        branch_dir = self.repos_dir / "testrepo" / "pr_2f17"
        self.assertEqual((branch_dir / "fork.txt").read_text(), "from a fork\n")
        self.assertIn('"pr": 17', (self.repos_dir / "testrepo" / "pr_2f17.json").read_text())

    def test_nr_dryrun_baseline(self) -> None:
        first = self.nightly(repo_updates={"baseline": "main"}, complete=True)
        self.assertEqual(first, ["main"])

        second = self.nightly()
        self.assertEqual(second, [])

        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")

        third = self.nightly()
        self.assertEqual(third, ["main", "feature/test"])

    def test_brand_new_repo_creates_checkout_and_worktrees(self) -> None:
        ran = self.nightly(repo_updates={})
        self.assertEqual(ran, ["main"])

        repo_dir = self.repos_dir / "testrepo"
        self.assertTrue((repo_dir / ".checkout").is_dir())
        self.assertTrue((repo_dir / "main").is_dir())
        self.assertFalse((repo_dir / "feature_2ftest").exists())

    def test_new_slash_branch_works_with_stale_prefix_branch(self) -> None:
        self.create_branch("foo", "foo.txt", "foo\n", "add foo branch")
        first = self.nightly(repo_updates={"branches": "foo"}, complete=True)
        self.assertEqual(first, ["foo"])

        repo_dir = self.repos_dir / "testrepo"
        checkout = repo_dir / ".checkout"
        self.git(["branch", "foo", "origin/foo"], repo=checkout)

        # Simulate the upstream replacing foo with foo/bar, while the local
        # branch foo left by an older nightly version remains in .checkout.
        self.git(["push", "origin", "--delete", "foo"], repo=self.work_dir)
        self.git(["branch", "-D", "foo"], repo=self.work_dir)
        self.git(["checkout", "-b", "foo/bar"], repo=self.work_dir)
        self.commit(self.work_dir, "foo-bar.txt", "foo/bar\n", "add foo/bar branch")
        self.git(["push", "origin", "foo/bar"], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

        ran = self.nightly(repo_updates={"branches": "foo/bar"})
        self.assertEqual(ran, ["foo/bar"])

        worktree = repo_dir / "foo_2fbar"
        self.assertFalse((repo_dir / "foo").exists())
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(checkout), "branch", "--list", "foo"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip(),
            "foo",
        )
        symbolic_head = subprocess.run(
            ["git", "-C", str(worktree), "symbolic-ref", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(symbolic_head.returncode, 0)
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip(),
            subprocess.run(
                ["git", "-C", str(checkout), "rev-parse", "origin/foo/bar"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip(),
        )
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(checkout), "branch", "--list", "foo/bar"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip(),
            "",
        )

    def test_deleting_branch_removes_worktree_directory(self) -> None:
        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")
        self.nightly(repo_updates={}, complete=True)

        repo_dir = self.repos_dir / "testrepo"
        deleted_branch_dir = repo_dir / "feature_2ftest"
        self.assertTrue(deleted_branch_dir.is_dir())

        self.git(["branch", "-D", "feature/test"], repo=self.remote_dir)
        ran = self.nightly()

        self.assertEqual(ran, [])
        self.assertFalse(deleted_branch_dir.exists())

    def test_commits_only_schedule_changed_branches(self) -> None:
        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")
        self.nightly(repo_updates={}, complete=True)

        self.git(["checkout", "main"], repo=self.work_dir)
        self.commit(self.work_dir, "README.md", "seed\nmain v2\n", "update main")
        self.git(["push", "origin", "main"], repo=self.work_dir)

        ran_main = self.nightly()
        self.assertEqual(ran_main, ["main"])
        self.nightly(complete=True)

        self.git(["checkout", "feature/test"], repo=self.work_dir)
        self.commit(self.work_dir, "feature.txt", "v4\n", "update feature")
        self.git(["push", "origin", "feature/test"], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

        ran_feature = self.nightly()
        self.assertEqual(ran_feature, ["feature/test"])

    def test_runner_publishes_reports(self) -> None:
        self.makefile(
            "add report-producing nightly target",
            ["printf '<h1>ok</h1>\\n' > report/index.html"],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report"},
            complete=True,
        )
        result = self.run_runner("main", "publish-report.log")
        report_dir = self.published_report(result)
        published = report_dir / "index.html"
        self.assertTrue(published.exists())
        self.assertEqual(published.read_text(), "<h1>ok</h1>\n")
        info = json.loads((report_dir / "nightly_info.json").read_text())
        self.assertEqual(info["repo"], "testrepo")
        self.assertEqual(info["branch"], "main")
        self.assertEqual(info["branch_filename"], "main")
        self.assertEqual(info["status"], "success")
        self.assertRegex(info["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(info["commit_short"], info["commit"][:8])
        self.assertEqual(info["log"], "publish-report.log")
        started_at = datetime.datetime.fromisoformat(info["started_at"].replace("Z", "+00:00"))
        self.assertEqual(report_dir.name.split(":", maxsplit=1)[0], str(int(started_at.timestamp())))
        self.assertEqual(
            info["report_url"],
            "https://nightlies.example/reports/testrepo/" + report_dir.name,
        )
        self.assertEqual(
            info["log_url"],
            "https://nightlies.example/logs/publish-report.log",
        )
        self.assertIsNone(info["image_url"])
        self.assertEqual(
            info["files"],
            [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
            ],
        )
        # Published reports should be moved out of the worktree so later runs start clean.
        self.assertFalse((self.repos_dir / "testrepo" / "main" / "report").exists())

    def test_runner_records_gzipped_files_in_nightly_info(self) -> None:
        self.makefile(
            "add gzipped report-producing nightly target",
            [
                "printf '<h1>ok</h1>\\n' > report/index.html",
                "printf '{\"ok\":true}\\n' > report/results.json",
            ],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report", "gzip": "*.json"},
            complete=True,
        )
        result = self.run_runner("main", "publish-gzip-report.log")
        report_dir = self.published_report(result)
        info = json.loads((report_dir / "nightly_info.json").read_text())

        self.assertEqual(
            info["files"],
            [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
                {"path": "results.json.gz", "gzip": True},
            ],
        )

    def test_runner_handles_invalid_report_destination(self) -> None:
        invalid_reports = self.tmpdir / "reports-file"
        invalid_reports.write_text("not a directory\n")

        self.makefile(
            "add nightly report for invalid destination case",
            ["printf 'broken publish path\\n' > report/index.txt"],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report"},
            default_updates={"reports": str(invalid_reports)},
            complete=True,
        )
        result = self.run_runner("main", "invalid-report.log")
        self.assertIn("Error saving report for `main`", result.stdout)
        self.assertTrue((self.repos_dir / "testrepo" / "main" / "report" / "index.txt").exists())

    def test_runner_publishes_nested_report_directory(self) -> None:
        self.makefile(
            "add nested report-producing nightly target",
            [
                "mkdir -p nested/out/report",
                "printf '<h1>nested</h1>\\n' > nested/out/report/index.html",
            ],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "nested/out/report"},
            complete=True,
        )
        result = self.run_runner("main", "publish-nested-report.log")
        report_dir = self.published_report(result)
        published = report_dir / "index.html"
        self.assertTrue(published.exists())
        self.assertEqual(published.read_text(), "<h1>nested</h1>\n")

    def test_runner_tracks_remote_feature_branch_tip(self) -> None:
        self.create_branch(
            "feature/test",
            "Makefile",
            self.makefile_text(["printf '<h1>feature-v1</h1>\\n' > report/index.html"]),
            "feature v1",
        )

        self.nightly(
            repo_updates={"branches": "feature/test", "report": "report"},
            complete=True,
        )
        first = self.run_runner("feature/test", "feature-tip-v1.log")
        first_dir = self.published_report(first)
        self.assertEqual((first_dir / "index.html").read_text(), "<h1>feature-v1</h1>\n")

        self.git(["checkout", "feature/test"], repo=self.work_dir)
        self.commit(
            self.work_dir,
            "Makefile",
            self.makefile_text(["printf '<h1>feature-v2</h1>\\n' > report/index.html"]),
            "feature v2",
        )
        self.git(["push", "origin", "feature/test"], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

        # Refresh origin refs in the branch worktree before rerunning branch runner.
        self.nightly(repo_updates={"branches": "feature/test", "report": "report"})
        second = self.run_runner("feature/test", "feature-tip-v2.log")
        second_dir = self.published_report(second)
        self.assertEqual((second_dir / "index.html").read_text(), "<h1>feature-v2</h1>\n")

    def test_submodule_regression(self) -> None:
        # Initial NR checkout/worktree setup without submodules.
        self.nightly(repo_updates={"branches": "main"}, complete=True)

        self.git(["checkout", "main"], repo=self.work_dir)
        (self.work_dir / "Makefile").write_text(self.makefile_text(["echo nightly-ok"]))
        self.git(["add", "Makefile"], repo=self.work_dir)
        self.git(
            [
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "add",
                str(self.subrepo_dir),
                "sub1",
            ],
            repo=self.work_dir,
        )
        self.git(["commit", "-m", "add local submodule"], repo=self.work_dir)
        self.git(["push", "origin", "main"], repo=self.work_dir)

        # This mirrors the repro's post-submodule-add fetch path.
        self.assertEqual(self.nightly(), ["main"])

        # This mirrors the repro's reset+submodule-update in a worktree path.
        self.run_runner("main", "submodule-regression.log")

    def test_nightly_clears_transient_runner_state(self) -> None:
        self.write_config(repo_updates={})
        runner = NightlyRunner(str(self.config_file))
        runner.load()
        old_cwd, _ = self.with_cwd(self.tmpdir)
        try:
            runner.run()
        finally:
            os.chdir(old_cwd)
        self.assertNotIn("repo", runner.data)
        self.assertIn("pid", runner.data)
        self.assertIn("log", runner.data)

    def test_nightly_writes_log_under_configured_logs_dir(self) -> None:
        self.nightly(repo_updates={})
        logs = sorted(self.logs_dir.glob("*.log"))
        self.assertGreaterEqual(len(logs), 1)
        self.assertTrue(all(p.parent == self.logs_dir for p in logs))

    def test_clean_removes_unknown_files_but_keeps_branch_metadata(self) -> None:
        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")
        self.nightly(repo_updates={}, complete=True)
        repo_dir = self.repos_dir / "testrepo"
        junk_dir = repo_dir / "junk-dir"
        junk_file = repo_dir / "junk.txt"
        junk_dir.mkdir()
        junk_file.write_text("junk\n")

        self.nightly(repo_updates={})

        self.assertFalse(junk_dir.exists())
        # Dry-run keeps unknown files but should still remove unknown directories.
        self.assertTrue(junk_file.exists())
        self.assertTrue((repo_dir / "main.json").exists())
        self.assertTrue((repo_dir / "feature_2ftest.json").exists())

    def test_runner_timeout_returns_failure_and_writes_metadata(self) -> None:
        self.makefile(
            "add timeout nightly target",
            [
                "sleep 1",
                "printf '<h1>late</h1>\\n' > report/index.html",
            ],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report", "timeout": "0.1s"},
            complete=True,
        )
        result = self.run_runner("main", "timeout.log", expected_returncode=1)
        self.assertIn("timed out", result.stdout.lower())
        metadata = self.repos_dir / "testrepo" / "main.json"
        self.assertTrue(metadata.exists())
        contents = metadata.read_text()
        self.assertIn('"commit"', contents)
        self.assertIn('"time"', contents)
        self.assertGreater(json.loads(contents)["duration_seconds"], 0)
        report_dir = self.published_report(result)
        self.assertFalse((report_dir / "nightly_info.json").exists())

    def test_runner_writes_metadata_for_successful_run(self) -> None:
        self.makefile("add simple nightly target", ["sleep 0.2", "echo ok"])
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(repo_updates={"branches": "main"}, complete=True)
        self.run_runner("main", "metadata-success.log")
        metadata = self.repos_dir / "testrepo" / "main.json"
        self.assertTrue(metadata.exists())
        contents = metadata.read_text()
        self.assertIn('"commit"', contents)
        self.assertIn('"time"', contents)
        self.assertGreaterEqual(json.loads(contents)["duration_seconds"], 0.15)

    def test_northflank_runner_clones_and_runs_requested_commit(self) -> None:
        self.makefile(
            "add successful nightly target",
            [
                "test -f sub1/sub.txt",
                "test \"$$(git rev-parse --abbrev-ref HEAD)\" = feature/test",
                "echo northflank-ok",
            ],
        )
        self.git(
            [
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "add",
                str(self.subrepo_dir),
                "sub1",
            ],
            repo=self.work_dir,
        )
        self.git(["commit", "-m", "add submodule"], repo=self.work_dir)
        requested_commit = subprocess.run(
            ["git", "-C", str(self.work_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.makefile("replace with failing nightly target", ["false"])
        self.git(["push", "origin", "main"], repo=self.work_dir)

        env = os.environ.copy()
        env["NIGHTLIES_REPO"] = self.remote_dir.as_uri()
        env["NIGHTLIES_BRANCH"] = "feature/test"
        env["NIGHTLIES_COMMIT"] = requested_commit
        result = subprocess.run(
            ["python3", "runner.py", "--mode", "northflank"],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            env=env,
        )

        self.assertEqual(result.returncode, 0, msg=result.stdout + "\n" + result.stderr)
        self.assertIn("northflank-ok", result.stdout)
        self.assertIn("git init --quiet --initial-branch=feature/test", result.stdout)
        self.assertIn(f"fetch --quiet --depth=1 origin {requested_commit}", result.stdout)
        self.assertIn(f"reset --hard {requested_commit}", result.stdout)
        self.assertIn("submodule update --init --recursive --force --depth=1", result.stdout)

    def test_northflank_scheduler_starts_configured_job(self) -> None:
        secrets_dir = self.tmpdir / "secrets"
        secrets_dir.mkdir()
        (secrets_dir / "northflank.conf").write_text("[northflank]\ntoken = secret\n")
        self.write_config(
            repo_updates={
                "branches": "main",
                "runner": "northflank",
                "timeout": "6hr",
                "ppa": "ppa:owner/name",
                "apt": "racket",
            },
            default_updates={
                "secrets": str(secrets_dir),
                "northflank": "project/job",
            },
        )
        nightly_runner = NightlyRunner(str(self.config_file))
        nightly_runner.load()
        nightly_runner.dryrun = False

        with (
            mock.patch.object(nightlies.apt, "add_repositories", return_value=[]),
            mock.patch.object(nightlies.apt, "check_updates", return_value=[]),
            mock.patch.object(
                northflank.Runner,
                "start_job",
                autospec=True,
                return_value="run-name",
            ) as start_job,
        ):
            old_cwd, _ = self.with_cwd(self.tmpdir)
            try:
                nightly_runner.run()
            finally:
                os.chdir(old_cwd)

        self.assertEqual(nightly_runner.secrets["northflank"]["token"], "secret")
        self.assertIs(start_job.call_args.args[0], nightly_runner.northflank)
        self.assertEqual(start_job.call_args.args[1:4], (
            str(self.remote_dir),
            "main",
            nightly_runner.repos[0].branches["main"].current_commit,
        ))
        self.assertEqual(start_job.call_args.kwargs, {
            "timeout": "6hr",
            "ppa": "ppa:owner/name",
            "apt": "racket",
        })

    def test_dryrun_rejects_when_sync_is_running(self) -> None:
        self.write_config(repo_updates={})
        self.pid_file.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "start": "2026-04-21T15:00:00",
                    "config": str(self.config_file),
                    "log": str(self.logs_dir / "running.log"),
                }
            )
        )

        bottle = types.ModuleType("bottle")

        class HTTPError(Exception):
            def __init__(self, status_code: int, body: str = "") -> None:
                super().__init__(body)
                self.status_code = status_code
                self.body = body

        def decorator(*_args: object, **_kwargs: object) -> object:
            return lambda fn: fn

        bottle.HTTPError = HTTPError
        bottle.route = decorator
        bottle.post = decorator
        bottle.view = decorator
        bottle.static_file = lambda *_args, **_kwargs: None
        bottle.redirect = lambda _url: None
        bottle.run = lambda *_args, **_kwargs: None

        status = types.ModuleType("status")
        status.system_state_html = lambda: ""

        with mock.patch.dict(sys.modules, {"bottle": bottle, "status": status}):
            sys.modules.pop("server", None)
            server = importlib.import_module("server")
            try:
                with (
                    mock.patch.object(server, "CONF_FILE", str(self.config_file)),
                    mock.patch.object(server, "run_nightlies") as run_nightlies,
                    mock.patch.object(bottle, "redirect") as redirect,
                ):
                    with self.assertRaises(HTTPError) as ctx:
                        server.dryrun()
            finally:
                sys.modules.pop("server", None)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.body, "Nightly sync already running")
        run_nightlies.assert_not_called()
        redirect.assert_not_called()

    def test_load_normalizes_baseurl_with_trailing_slash(self) -> None:
        self.write_config(repo_updates={}, default_updates={"baseurl": "https://nightlies.example"})
        runner = NightlyRunner(str(self.config_file))
        runner.load()
        self.assertEqual(runner.base_url, "https://nightlies.example/")

    def test_invalid_slack_config_does_not_prevent_load(self) -> None:
        self.write_config(repo_updates={"slack": "foo"})
        runner = NightlyRunner(str(self.config_file))
        runner.load()
        self.assertIsNotNone(runner.repos[0].slack)
        assert runner.repos[0].slack is not None
        self.assertEqual(runner.repos[0].slack.error, "Invalid Slack spec: 'foo'")

    def write_config(
        self,
        repo_updates: dict[str, str],
        default_updates: dict[str, str] | None = None,
    ) -> None:
        conf = configparser.ConfigParser()
        defaults = {
            "repos": str(self.repos_dir),
            "logs": str(self.logs_dir),
            "reports": str(self.reports_dir),
            "baseurl": "https://nightlies.example/",
            "pid": str(self.pid_file),
            "dryrun": "1",
        }
        if default_updates:
            defaults.update(default_updates)
        conf["DEFAULT"] = defaults
        repo_config = {"url": str(self.remote_dir)}
        repo_config.update(repo_updates)
        conf["testrepo"] = repo_config
        with self.config_file.open("w") as f:
            conf.write(f)

    def nightly(
        self,
        repo_updates: dict[str, str] | None = None,
        default_updates: dict[str, str] | None = None,
        complete: bool = False,
        github_name: str | None = None,
    ) -> list[str]:
        if repo_updates is not None or default_updates is not None or not self.config_file.exists():
            self.write_config(repo_updates or {}, default_updates)

        runner = NightlyRunner(str(self.config_file))
        runner.load()
        if github_name is not None:
            runner.repos[0].gh_name = github_name
        old_cwd, _ = self.with_cwd(self.tmpdir)
        try:
            runner.run()
        finally:
            os.chdir(old_cwd)
        repo = runner.repos[0]
        ran = [branch.name for branch in repo.runnable]
        if complete:
            for branch in repo.runnable:
                branch.config["commit"] = branch.current_commit
                branch.save_metadata()
        return ran

    def run_runner(
        self,
        branch: str,
        log_name: str,
        expected_returncode: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["python3", "runner.py", str(self.config_file), "testrepo", branch, log_name],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected_returncode, msg=result.stdout + "\n" + result.stderr)
        return result

    def published_report(self, result: subprocess.CompletedProcess[str]) -> Path:
        marker = "Publishing report directory "
        for line in result.stdout.splitlines():
            if marker in line and " to " in line:
                return Path(line.split(" to ", 1)[1].strip())
        self.fail("Could not find published report directory in runner output")

    def create_branch(self, branch: str, filename: str, contents: str, message: str) -> None:
        self.git(["checkout", "-b", branch], repo=self.work_dir)
        self.commit(self.work_dir, filename, contents, message)
        self.git(["push", "origin", branch], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

    def commit(self, repo: Path, filename: str, contents: str, message: str) -> None:
        file = repo / filename
        file.write_text(contents)
        self.git(["add", filename], repo=repo)
        self.git(["commit", "-m", message], repo=repo)

    def makefile_text(self, commands: list[str], target: str = "nightly") -> str:
        lines = [f"{target}:\n"]
        for command in commands:
            cmd = command.lstrip()
            if not cmd.startswith("@"):
                cmd = "@" + cmd
            lines.append(f"\t{cmd}\n")
        return "".join(lines)

    def makefile(
        self,
        message: str,
        commands: list[str],
        repo: Path | None = None,
        target: str = "nightly",
    ) -> None:
        self.commit(repo or self.work_dir, "Makefile", self.makefile_text(commands, target), message)

    def git(self, cmd: list[str], repo: Path) -> None:
        full_cmd = ["git", "-C", str(repo)] + cmd
        result = subprocess.run(full_cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"git command failed: {' '.join(full_cmd)}\n"
                f"stdout:\n{result.stdout}\n"
                f"stderr:\n{result.stderr}"
            )


class TestServerRunNow(unittest.TestCase):
    def import_server(self) -> Any:
        class FakeHTTPError(Exception):
            def __init__(self, status_code: int, body: str) -> None:
                super().__init__(body)
                self.status_code = status_code
                self.body = body

        class FakeBottleModule:
            def __init__(self) -> None:
                self.request = SimpleNamespace(forms={})
                self.HTTPError = FakeHTTPError

            def route(self, *_args: Any, **_kwargs: Any) -> Any:
                return lambda fn: fn

            def post(self, *_args: Any, **_kwargs: Any) -> Any:
                return lambda fn: fn

            def view(self, *_args: Any, **_kwargs: Any) -> Any:
                return lambda fn: fn

            def redirect(self, *_args: Any, **_kwargs: Any) -> None:
                raise AssertionError("redirect should not be reached in error-path tests")

            def static_file(self, *_args: Any, **_kwargs: Any) -> None:
                raise AssertionError("static_file should not be reached in runnow tests")

        sys.modules.pop("server", None)
        fake_bottle = FakeBottleModule()
        fake_status = SimpleNamespace(system_state_html=lambda: "")
        with mock.patch.dict(sys.modules, {"bottle": fake_bottle, "status": fake_status}):
            return importlib.import_module("server")

    def make_runner(self, repo: str, branches: dict[str, Any]) -> tuple[Any, Any]:
        repo_state = SimpleNamespace(
            name=repo,
            branches=branches,
            read=mock.Mock(),
        )
        runner = SimpleNamespace(
            data=None,
            repos=[repo_state],
            load=mock.Mock(),
            load_pid=mock.Mock(),
            config=configparser.ConfigParser(),
        )
        runner.config["testrepo"] = {}
        return runner, repo_state

    def test_get_nightly_jobs_decodes_escaped_branch_names(self) -> None:
        server = self.import_server()
        result = subprocess.CompletedProcess(
            ["squeue"],
            0,
            stdout="nightly:testrepo:feature_2ftest_25branch 123 run.log 00:03:04 RUNNING\n",
            stderr="",
        )

        with mock.patch.object(server.subprocess, "run", return_value=result):
            jobs = server.get_nightly_jobs(Path("/missing/logs"))

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].branch, "feature/test%branch")

    def test_api_jobs_lists_running_jobs_for_cli(self) -> None:
        server = self.import_server()
        runner = SimpleNamespace(log_dir=Path("/tmp/logs"), load=mock.Mock())
        job = server.NightlyJob("123", "testrepo", "feature/test", "run.log")

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server, "get_nightly_jobs", return_value=[job]) as get_jobs,
        ):
            result = server.api_jobs()

        self.assertEqual(result, {
            "jobs": [{"repo": "testrepo", "branch": "feature/test", "job_id": "123"}],
        })
        runner.load.assert_called_once_with()
        get_jobs.assert_called_once_with(runner.log_dir)

    def test_runnow_rejects_branch_not_available_on_nightly(self) -> None:
        server = self.import_server()
        runner, repo_state = self.make_runner("testrepo", {})

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"repo": "testrepo", "branch": "feature/test"})),
            mock.patch.object(server, "run_nightlies") as run_nightlies,
        ):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.runnow()

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.body, "Branch feature/test is not available on nightly testrepo")
        repo_state.read.assert_called_once_with()
        run_nightlies.assert_not_called()

    def test_runnow_reports_queued_branch_with_job_name(self) -> None:
        server = self.import_server()
        branch = SimpleNamespace(
            badges=["queued"],
            filename="feature_2ftest",
        )
        runner, repo_state = self.make_runner("testrepo", {"feature/test": branch})

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"repo": "testrepo", "branch": "feature/test"})),
            mock.patch.object(server, "run_nightlies") as run_nightlies,
        ):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.runnow()

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.body, "Job nightly:testrepo:feature_2ftest already queued")
        repo_state.read.assert_called_once_with()
        run_nightlies.assert_not_called()

    def test_rmbranch_rejects_empty_branch_without_deleting_repo(self) -> None:
        server = self.import_server()
        repo_dir = Path(tempfile.mkdtemp(prefix="server-repo-"))
        self.addCleanup(shutil.rmtree, repo_dir)
        (repo_dir / ".checkout").mkdir()
        repo_state = SimpleNamespace(
            name="testrepo",
            dir=repo_dir,
            branches={},
            read=mock.Mock(),
        )
        runner = SimpleNamespace(
            repos=[repo_state],
            load=mock.Mock(),
        )

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"repo": "testrepo", "branch": ""})),
            mock.patch.object(server.bottle, "redirect") as redirect,
        ):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.rmbranch()

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertTrue(repo_dir.exists())
        repo_state.read.assert_called_once_with()
        redirect.assert_not_called()

    def test_rmbranch_only_deletes_known_branch_directory(self) -> None:
        server = self.import_server()
        repo_dir = Path(tempfile.mkdtemp(prefix="server-repo-"))
        self.addCleanup(shutil.rmtree, repo_dir)
        branch_dir = repo_dir / "main"
        other_dir = repo_dir / "other"
        branch_dir.mkdir()
        other_dir.mkdir()
        repo_state = SimpleNamespace(
            name="testrepo",
            dir=repo_dir,
            checkout=repo_dir / ".checkout",
            branches={"main": SimpleNamespace(dir=branch_dir)},
            read=mock.Mock(),
        )
        runner = SimpleNamespace(
            repos=[repo_state],
            load=mock.Mock(),
        )

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"repo": "testrepo", "branch": "main"})),
            mock.patch.object(server.subprocess, "run") as run,
            mock.patch.object(server.bottle, "redirect"),
        ):
            server.rmbranch()

        self.assertFalse(branch_dir.exists())
        self.assertTrue(other_dir.exists())
        run.assert_called_once_with(
            ["git", "-C", repo_state.checkout, "worktree", "prune"],
            check=True,
        )

    def test_rmbranch_prunes_when_checkout_was_already_removed(self) -> None:
        server = self.import_server()
        repo_dir = Path(tempfile.mkdtemp(prefix="server-repo-"))
        self.addCleanup(shutil.rmtree, repo_dir)
        repo_state = SimpleNamespace(
            name="testrepo",
            dir=repo_dir,
            checkout=repo_dir / ".checkout",
            branches={"main": SimpleNamespace(dir=repo_dir / "main")},
            read=mock.Mock(),
        )
        runner = SimpleNamespace(
            repos=[repo_state],
            load=mock.Mock(),
        )

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"repo": "testrepo", "branch": "main"})),
            mock.patch.object(server.shutil, "rmtree", side_effect=FileNotFoundError),
            mock.patch.object(server.subprocess, "run") as run,
            mock.patch.object(server.bottle, "redirect"),
        ):
            server.rmbranch()

        run.assert_called_once_with(
            ["git", "-C", repo_state.checkout, "worktree", "prune"],
            check=True,
        )

    def test_killbranch_rejects_job_not_reported_as_nightly(self) -> None:
        server = self.import_server()
        runner = SimpleNamespace(log_dir=Path("/tmp/logs"), load=mock.Mock())

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"job_id": "--user=p92"})),
            mock.patch.object(server, "get_nightly_jobs", return_value=[]),
            mock.patch.object(server.subprocess, "run") as run,
        ):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.killbranch()

        self.assertEqual(ctx.exception.status_code, 404)
        run.assert_not_called()

    def test_killbranch_cancels_only_reported_job(self) -> None:
        server = self.import_server()
        runner = SimpleNamespace(log_dir=Path("/tmp/logs"), load=mock.Mock())
        job = server.NightlyJob("123", "testrepo", "main", "main.log")

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"job_id": "123"})),
            mock.patch.object(server, "get_nightly_jobs", return_value=[job]),
            mock.patch.object(server.subprocess, "run") as run,
            mock.patch.object(server.bottle, "redirect"),
        ):
            server.killbranch()

        run.assert_called_once_with(["scancel", "--", "123"], check=False)

    def test_fullrun_rejects_when_sync_is_running(self) -> None:
        server = self.import_server()
        runner = SimpleNamespace(
            data={"pid": os.getpid()},
            load=mock.Mock(),
            load_pid=mock.Mock(),
        )

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server, "run_nightlies") as run_nightlies,
        ):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.fullrun()

        self.assertEqual(ctx.exception.status_code, 409)
        run_nightlies.assert_not_called()

    def test_delete_pid_rejects_live_sync(self) -> None:
        server = self.import_server()
        pid_file = Path(tempfile.mktemp(prefix="server-pid-"))
        self.addCleanup(pid_file.unlink, missing_ok=True)
        pid_file.write_text("lock")
        runner = SimpleNamespace(
            data={"pid": os.getpid()},
            pid_file=pid_file,
            load=mock.Mock(),
            load_pid=mock.Mock(),
        )

        with mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.delete_pid()

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertTrue(pid_file.exists())

    def test_killsync_leaves_lockfile_until_process_exits(self) -> None:
        server = self.import_server()
        pid_file = Path(tempfile.mktemp(prefix="server-pid-"))
        self.addCleanup(pid_file.unlink, missing_ok=True)
        pid_file.write_text("lock")
        runner = SimpleNamespace(
            data={"pid": 1234},
            pid_file=pid_file,
            load=mock.Mock(),
            load_pid=mock.Mock(),
        )

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.os, "kill"),
            mock.patch.object(server.bottle, "redirect"),
        ):
            server.killsync()

        self.assertTrue(pid_file.exists())

    def test_control_state_matches_web_ui_controls(self) -> None:
        server = self.import_server()
        state = {
            "runner": SimpleNamespace(repos=[SimpleNamespace(
                name="testrepo",
                config={},
                branches={
                    "main": SimpleNamespace(name="main", badges=[], config={}),
                    "feature": SimpleNamespace(name="feature", badges=["queued"], config={}),
                },
            )]),
            "current": None,
        }

        self.assertEqual(server.control_state(state), {
            "sync_disabled": False,
            "start_targets": [
                {
                    "repo": "testrepo",
                    "branch": "main",
                    "disabled": False,
                    "estimate_seconds": None,
                    "estimate_branch": None,
                },
                {
                    "repo": "testrepo",
                    "branch": "feature",
                    "disabled": True,
                    "estimate_seconds": None,
                    "estimate_branch": None,
                },
            ],
        })

    def test_control_state_uses_recent_branch_metadata_and_main_fallback(self) -> None:
        server = self.import_server()
        now = 1_800_000_000

        def branch(name: str, badges: list[str], metadata: dict[str, Any]) -> Any:
            return SimpleNamespace(name=name, badges=badges, config=metadata)

        repo = SimpleNamespace(
            name="testrepo",
            config={"main": "trunk"},
            branches={
                "trunk": branch("trunk", [], {"time": now - 100, "duration_seconds": 90}),
                "recent": branch("recent", [], {"time": now - 10, "duration_seconds": 123}),
                "old": branch("old", [], {
                    "time": now - server.RUNTIME_MAX_AGE - 1,
                    "duration_seconds": 900,
                }),
                "boundary": branch("boundary", [], {
                    "time": now - server.RUNTIME_MAX_AGE,
                    "duration_seconds": 25,
                }),
            },
        )
        no_history_repo = SimpleNamespace(
            name="newrepo",
            config={},
            branches={"new": branch("new", [], {})},
        )

        with mock.patch.object(server.time, "time", return_value=now):
            state = server.control_state({
                "runner": SimpleNamespace(repos=[repo, no_history_repo]),
                "current": None,
            })

        targets = {target["branch"]: target for target in state["start_targets"]}
        self.assertEqual((targets["recent"]["estimate_seconds"], targets["recent"]["estimate_branch"]), (123.0, "recent"))
        self.assertEqual((targets["old"]["estimate_seconds"], targets["old"]["estimate_branch"]), (90.0, "trunk"))
        self.assertEqual((targets["boundary"]["estimate_seconds"], targets["boundary"]["estimate_branch"]), (25.0, "boundary"))
        self.assertIsNone(targets["new"]["estimate_seconds"])
        self.assertIsNone(targets["new"]["estimate_branch"])

    def test_log_entries_lists_newest_logs_with_escaped_urls(self) -> None:
        server = self.import_server()
        log_dir = Path(tempfile.mkdtemp(prefix="server-logs-"))
        self.addCleanup(shutil.rmtree, log_dir)
        old_log = log_dir / "2026-01-01-000000-1-herbie-old.log"
        new_log = log_dir / "2026-01-02-000000-1-herbie-new log.log"
        old_log.touch()
        new_log.touch()
        os.utime(old_log, (1, 1))
        os.utime(new_log, (2, 2))

        self.assertEqual(server.log_entries(SimpleNamespace(log_dir=log_dir, base_url=None), "herbie"), [
            {"name": "2026-01-02-000000-1-herbie-new log.log"},
            {"name": "2026-01-01-000000-1-herbie-old.log"},
        ])

    def test_log_entries_filters_before_selecting_ten(self) -> None:
        server = self.import_server()
        log_dir = Path(tempfile.mkdtemp(prefix="server-logs-"))
        self.addCleanup(shutil.rmtree, log_dir)
        for i in range(20):
            (log_dir / f"2026-01-01-0000{i:02d}-1-herbie-main.log").touch()
        (log_dir / "2026-01-02-000000-1-ruler-main.log").touch()

        entries = server.log_entries(
            SimpleNamespace(log_dir=log_dir, base_url=None),
            repo="herbie",
            branch="main",
            date="2026-01-01",
        )
        self.assertEqual(len(entries), 10)
        self.assertTrue(all("herbie-main" in entry["name"] for entry in entries))


class TestBranchRunner(unittest.TestCase):
    def test_repo_to_url(self) -> None:
        self.assertEqual(
            config.repo_to_url("owner/repo"),
            "git@github.com:owner/repo.git",
        )
        self.assertEqual(
            config.repo_to_url("owner/repo", protocol="https"),
            "https://github.com/owner/repo.git",
        )
        self.assertEqual(
            config.repo_to_url("https://example.com/repo.git", protocol="https"),
            "https://example.com/repo.git",
        )

    def test_northflank_apt_dependencies(self) -> None:
        update = apt.AptPackageUpdate("racket", "8.10", "8.11")
        with (
            mock.patch.object(runner.apt, "add_repositories", return_value=[]) as add_repositories,
            mock.patch.object(runner.apt, "check_updates", return_value=[update]) as check_updates,
            mock.patch.object(runner.apt, "install") as install,
        ):
            runner.install_apt_dependencies(["ppa:plt/racket"], ["racket"])

        apt_runner = add_repositories.call_args.args[0]
        add_repositories.assert_called_once_with(apt_runner, ["ppa:plt/racket"])
        check_updates.assert_called_once_with(apt_runner, ["racket"])
        install.assert_called_once_with(apt_runner, ["racket"])

    def test_northflank_apt_runner_does_not_use_sudo_as_root(self) -> None:
        apt_runner = runner.NorthflankAptRunner()
        with (
            mock.patch.object(runner.os, "geteuid", return_value=0),
            mock.patch.object(runner, "run") as run,
        ):
            apt_runner.exec(2, ["sudo", "apt-get", "install", "--yes", "racket"])

        run.assert_called_once_with(
            [
                "apt-get",
                "-o",
                "Dir::State::extended_states=/dev/shm/apt-state/extended_states",
                "install",
                "--yes",
                "racket",
            ],
            check=True,
        )

    def test_northflank_reads_timeout_and_apt_environment(self) -> None:
        environment = {
            "NIGHTLIES_REPO": "owner/repo",
            "NIGHTLIES_BRANCH": "main",
            "NIGHTLIES_COMMIT": "deadbeef",
            "NIGHTLIES_TIMEOUT": "6hr",
            "NIGHTLIES_PPA": "ppa:plt/racket",
            "NIGHTLIES_APT": "racket",
        }
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(sys, "argv", ["runner.py", "--mode", "northflank"]),
            mock.patch.object(runner, "install_apt_dependencies") as install_dependencies,
            mock.patch.object(runner, "run"),
            mock.patch.object(runner, "run_branch", return_value=0) as run_branch,
        ):
            result = runner.main()

        self.assertEqual(result, 0)
        install_dependencies.assert_called_once_with(["ppa:plt/racket"], ["racket"])
        bc, log_name = run_branch.call_args.args
        self.assertEqual(bc.timeout, "6hr")
        self.assertIsNone(log_name)

    def test_setup_failure_posts_to_slack(self) -> None:
        slack_output = mock.Mock()
        bc = SimpleNamespace(
            secrets=configparser.ConfigParser(),
            slack_spec="workspace/channel",
            repo_name="testrepo",
            branch_name="main",
            revision="origin/main",
            shallow=False,
            branch_dir=Path("/tmp/testrepo/main"),
            base_url="https://nightly.example/",
            warn_branch=None,
            warn_log=None,
            logs_dir=Path("/tmp"),
        )

        with (
            mock.patch.object(runner.slack, "make_output", return_value=slack_output),
            mock.patch.object(
                runner,
                "run",
                side_effect=[
                    subprocess.CompletedProcess(["git"], 0),
                    subprocess.CalledProcessError(128, ["git", "submodule", "update"]),
                ],
            ) as run_mock,
        ):
            rc = runner.run_branch(cast(Any, bc), "setup-failure.log")

        self.assertEqual(rc, 1)
        self.assertEqual(
            run_mock.call_args_list,
            [
                mock.call(
                    ["git", "-C", Path("/tmp/testrepo/main"), "reset", "--hard", "origin/main"],
                    check=True,
                ),
                mock.call(
                    [
                        "git", "-C", Path("/tmp/testrepo/main"), "submodule", "update",
                        "--init", "--recursive", "--force",
                    ],
                    check=True,
                ),
            ],
        )
        slack_output.post.assert_called_once()
        branch, info = slack_output.post.call_args.args
        self.assertEqual(branch, "main")
        self.assertEqual(info["result"], "*failure*")
        self.assertEqual(info["logurl"], "https://nightly.example/logs/setup-failure.log")
        self.assertNotIn("time", info)


if __name__ == "__main__":
    unittest.main()
