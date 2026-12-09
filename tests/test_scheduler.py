# Copyright lowRISC contributors (OpenTitan project).
# Licensed under the Apache License, Version 2.0, see LICENSE for details.
# SPDX-License-Identifier: Apache-2.0

"""Test the DVSim scheduler."""

import logging
import multiprocessing
import os
import random
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from signal import SIGINT, SIGTERM, signal
from types import FrameType
from typing import Any

import pytest
from hamcrest import assert_that, calling, empty, equal_to, only_contains, raises

from dvsim.job.data import CompletedJobStatus, JobSpec, JobStatusInfo, WorkspaceConfig
from dvsim.job.status import JobStatus
from dvsim.launcher.base import ErrorMessage, Launcher, LauncherBusyError, LauncherError
from dvsim.logging import _VERBOSE_LOG_LEVEL
from dvsim.report.data import IPMeta, ToolMeta
from dvsim.runtime.legacy import LegacyLauncherAdapter
from dvsim.scheduler.core import KILLED_RUNNING_SIGINT, Scheduler
from dvsim.scheduler.resources import ResourceManager, StaticResourceProvider
from dvsim.scheduler.runner import run_scheduler
from dvsim.tool.utils import _SUPPORTED_SIM_TOOLS

__all__ = ()


# Default scheduler test timeout to handle infinite loops in the scheduler
DEFAULT_TIMEOUT = 2
SIGNAL_TEST_TIMEOUT = 5

# Used for randomly selected simulation tool names
SEED = 42
random.seed(SEED)


@dataclass
class MockJob:
    """Mock of a single DVSim job to allow testing of scheduler behaviour.

    Attributes:
        status_thresholds: Ordered list of (count, status) where the job should report <status>
            after being polled <count> or more times.
        default_status: Default status to report when polled, if not using `status_thresholds`.
        launch_count: Number of times launched so far.
        poll_count: Number of times polled so far.
        kill_count: Number of times killed so far.
        kill_time: Time that `kill()` should sleep/block for when called.
        launcher_error: Any error to raise on `launch()`.
        launcher_busy_error: Tuple (count, error) where <error> should be raised for the first
            <count> launch attempts.

    """

    status_thresholds: list[tuple[int, JobStatus]] | None = None
    default_status: JobStatus = JobStatus.PASSED
    launch_count: int = 0
    poll_count: int = 0
    kill_count: int = 0
    kill_time: float | None = None
    launcher_error: LauncherError | None = None
    launcher_busy_error: tuple[int, LauncherBusyError] | None = None

    @property
    def current_status(self) -> JobStatus:
        """The current status of the job, based on its status configuration & poll count."""
        if not self.status_thresholds:
            return self.default_status
        current_status = self.default_status
        for target_count, status in self.status_thresholds:
            if target_count <= self.poll_count:
                current_status = status
            else:
                break
        return current_status


class MockLauncherContext:
    """Context for a mocked launcher to allow testing of scheduler behaviour."""

    def __init__(self) -> None:
        self._configs = {}
        self._running = set()
        self.max_concurrent = 0
        self.order_started = []
        self.order_completed = []

    def update_running(self, job: JobSpec) -> None:
        """Update the mock context to record that a given job is running."""
        job_name = (job.full_name, job.qual_name)
        if job_name not in self._running:
            self._running.add(job_name)
            self.max_concurrent = max(self.max_concurrent, len(self._running))
            self.order_started.append(job)

    def update_completed(self, job: JobSpec) -> None:
        """Update the mock context to record that a given job has completed (stopped running)."""
        job_name = (job.full_name, job.qual_name)
        if job_name in self._running:
            self._running.remove(job_name)
            self.order_completed.append(job)

    def set_config(self, job: JobSpec, config: MockJob) -> None:
        """Configure the behaviour for mocking a specified job."""
        self._configs[(job.full_name, job.qual_name)] = config

    def get_config(self, job: JobSpec) -> MockJob | None:
        """Retrieve the mock configuration/state of a specified job."""
        return self._configs.get((job.full_name, job.qual_name))


class MockLauncher(Launcher):
    """Mock of a launcher, used for testing scheduler behaviour."""

    # Default to polling instantly so we don't wait additional time in tests
    poll_freq = 0

    # The launcher is currently provided to the scheduler as a type that inherits from the
    # Launcher class. As a result of this design, we must store the mock context as a class
    # attribute, which we directly update at the start of each test.
    #
    # TODO: In the future, the scheduler interface should be changed to a `Callable`, so
    # that we can more easily do dependency-injection by providing the context via the
    # constructor using partial arguments.
    mock_context: MockLauncherContext | None = None

    @staticmethod
    def prepare_workspace(cfg: WorkspaceConfig) -> None: ...

    @staticmethod
    def prepare_workspace_for_cfg(cfg: WorkspaceConfig) -> None: ...

    def _do_launch(self) -> None:
        """Launch the job."""
        if self.mock_context is None:
            return
        mock = self.mock_context.get_config(self.job_spec)
        if mock is not None:
            # Emulate any configured launcher errors for the job at this stage
            mock.launch_count += 1
            if mock.launcher_busy_error and mock.launch_count <= mock.launcher_busy_error[0]:
                raise mock.launcher_busy_error[1]
            if mock.launcher_error:
                raise mock.launcher_error
            status = mock.current_status
            if status in (JobStatus.SCHEDULED, JobStatus.QUEUED):
                return  # Do not mark as running if still mocking a queued status.
        self.mock_context.update_running(self.job_spec)

    def poll(self) -> JobStatus:
        """Poll the launched job for completion."""
        # If there is no mock context / job config, just complete & report "PASSED".
        if self.mock_context is None:
            return JobStatus.PASSED
        mock = self.mock_context.get_config(self.job_spec)
        if mock is None:
            self.mock_context.update_completed(self.job_spec)
            return JobStatus.PASSED

        # Increment the poll count, and update the run state based on the reported status
        mock.poll_count += 1
        status = mock.current_status
        if status.is_terminal:
            self.mock_context.update_completed(self.job_spec)
        elif status == JobStatus.RUNNING:
            self.mock_context.update_running(self.job_spec)
        return status

    def kill(self) -> None:
        """Kill the running process."""
        if self.mock_context is not None:
            # Update the kill count and perform any configured kill delay.
            mock = self.mock_context.get_config(self.job_spec)
            if mock is not None:
                mock.kill_count += 1
                if mock.kill_time is not None:
                    time.sleep(mock.kill_time)
            self.mock_context.update_completed(self.job_spec)
        self._post_finish(
            JobStatus.KILLED,
            ErrorMessage(line_number=None, message="Job killed!", context=[]),
        )


@pytest.fixture
def mock_ctx() -> MockLauncherContext:
    """Fixture for generating a unique mock launcher context per test."""
    return MockLauncherContext()


@pytest.fixture
def mock_launcher(mock_ctx: MockLauncherContext) -> type[MockLauncher]:
    """Fixture for generating a unique mock launcher class/type per test."""

    class TestMockLauncher(MockLauncher):
        pass

    TestMockLauncher.mock_context = mock_ctx
    return TestMockLauncher


# TODO: we should implement mock runtime backends now that we can give different
# job runtime backends, rather than going through the mock_ctx and mock_launcher
# interfaces. For now, to keep things simple, simply wrap the legacy mock backend
# in the adapter interface. There is value in testing this as well, but ideally we
# also want to test a native mocked runtime backend.
@pytest.fixture
def mock_legacy_backend(mock_launcher: type[MockLauncher]) -> LegacyLauncherAdapter:
    """Legacy runtime backend for the mock launcher."""
    return LegacyLauncherAdapter(mock_launcher)


MOCK_BACKEND: str = "legacy"


@dataclass
class Fxt:
    """Collection of fixtures used for mocking and testing the scheduler."""

    tmp_path: Path
    mock_ctx: MockLauncherContext
    mock_launcher: type[MockLauncher]
    mock_legacy_backend: LegacyLauncherAdapter

    @property
    def backends(self) -> dict[str, LegacyLauncherAdapter]:
        """Get a backend mapping for the mocked legacy backend."""
        return {MOCK_BACKEND: self.mock_legacy_backend}


@pytest.fixture
def fxt(
    tmp_path: Path,
    mock_ctx: MockLauncherContext,
    mock_launcher: type[MockLauncher],
    mock_legacy_backend: LegacyLauncherAdapter,
) -> Fxt:
    """Fixtures used for mocking and testing the scheduler."""
    return Fxt(tmp_path, mock_ctx, mock_launcher, mock_legacy_backend)


def ip_meta_factory(**overrides: str | None) -> IPMeta:
    """Create an IPMeta from a set of default values, for use in testing."""
    meta = {
        "name": "test_ip",
        "variant": None,
        "commit": "test_commit",
        "commit_short": "test",
        "branch": "test_branch",
        "url": "test_url",
        "revision_info": None,
    }
    meta.update(overrides)
    return IPMeta(**meta)


def tool_meta_factory(name: str = "", version: str = "test_version") -> ToolMeta:
    """Create a ToolMeta from a set of default values, for use in testing."""
    if name:
        return ToolMeta(name=name, version=version)
    return ToolMeta(
        name=random.choice([*_SUPPORTED_SIM_TOOLS]),  # noqa: S311
        version=version,
    )


def build_workspace(
    tmp_path: Path, run_name: str = "test", **overrides: str | Path | None
) -> WorkspaceConfig:
    """Create a WorkspaceConfig with a set of defaults and given temp paths for testing."""
    config = {
        "timestamp": "test_timestamp",
        "project_root": tmp_path / "root",
        "scratch_root": tmp_path / "scratch",
        "scratch_path": tmp_path / "scratch" / run_name,
    }
    config.update(overrides)
    return WorkspaceConfig(**config)


@dataclass(frozen=True)
class JobSpecPaths:
    """A bundle of paths for testing a Job / JobSpec."""

    output: Path
    log: Path


def make_job_paths(tmp_path: Path, job_name: str = "test") -> JobSpecPaths:
    """Generate a set of paths to use for testing a job (JobSpec)."""
    root = tmp_path / job_name
    output = root / "out"
    log = root / "log.txt"
    return JobSpecPaths(output=output, log=log)


def job_spec_factory(
    tmp_path: Path, paths: JobSpecPaths | None = None, **overrides: object
) -> JobSpec:
    """Create a JobSpec from a set of default values, for use in testing."""
    spec = {
        "name": "test_job",
        "job_type": "mock_type",
        "target": "mock_target",
        "backend": None,
        "resources": None,
        "seed": None,
        "dependencies": [],
        "needs_all_dependencies_passing": True,
        "weight": 1,
        "timeout_mins": None,
        "cmd": "echo 'test_cmd'",
        "exports": {},
        "dry_run": False,
        "interactive": False,
        "renew_odir": False,
        "pre_launch": lambda: None,
        "post_finish": lambda _: None,
        "pass_patterns": [],
        "fail_patterns": [],
    }
    spec.update(overrides)

    # Add job file paths if they do not exist
    if paths is None:
        paths = make_job_paths(tmp_path, job_name=spec["name"])
    if "odir" not in spec:
        spec["odir"] = paths.output
    if "log_path" not in spec:
        spec["log_path"] = paths.log

    # Define the IP metadata, tool metadata and workspace if they do not exist
    if "block" not in spec:
        spec["block"] = ip_meta_factory()
    if "tool" not in spec:
        spec["tool"] = tool_meta_factory()
    if "workspace_cfg" not in spec:
        spec["workspace_cfg"] = build_workspace(tmp_path)

    # Use the name as the full name & qual name if not manually specified
    if "full_name" not in spec:
        spec["full_name"] = spec["name"]
    if "qual_name" not in spec:
        spec["qual_name"] = spec["name"]

    return JobSpec(**spec)


def make_many_jobs(
    tmp_path: Path,
    n: int,
    *,
    workspace: WorkspaceConfig | None = None,
    per_job: Callable[[int], dict[str, Any]] | None = None,
    interdeps: dict[int, list[int]] | None = None,
    vary_targets: bool = False,
    reverse: bool = False,
    **overrides: object,
) -> list[JobSpec]:
    """Create many JobSpecs at once for scheduler test purposes.

    Arguments:
        tmp_path: The path to the temp dir to use for creating files.
        n: The number of jobs to create.
        workspace: The workspace configuration to use by default for jobs.
        per_job: Given the index of a job, this func returns specific per-job overrides.
        interdeps: A directed edge-list of job dependencies (via their indexes).
        vary_targets: Whether to automatically generate unique targets per job.
        reverse: Optionally reverse the output jobs.
        overrides: Any additional kwargs to apply to *every* created job.

    """
    # Create the workspace to share between jobs if not given one.
    if workspace is None:
        workspace = build_workspace(tmp_path)

    # Create the job parameters
    job_specs = []
    for i in range(n):
        name = f"job_{i}"
        job = {
            "name": name,
            "paths": make_job_paths(tmp_path, job_name=name),
            "target": f"target_{i}" if vary_targets else "mock_target",
            "workspace_cfg": workspace,
        }
        # Apply global overrides
        job.update(overrides)
        # Fetch and apply per-job overrides
        if per_job:
            job.update(per_job(i))
        job_specs.append(job)

    # Create dependencies between the jobs
    jobs = []
    for i, job in enumerate(job_specs):
        if interdeps:
            deps = job.setdefault("dependencies", [])
            deps.extend(job_specs[d]["name"] for d in interdeps.get(i, []))
        jobs.append(job_spec_factory(tmp_path, **job))

    return jobs[::-1] if reverse else jobs


def _assert_result_status(
    result: Sequence[CompletedJobStatus], num: int, expected: JobStatus = JobStatus.PASSED
) -> None:
    """Assert a common result pattern, checking the number & status of scheduler results."""
    assert_that(len(result), equal_to(num))
    statuses = [c.status for c in result]
    assert_that(statuses, only_contains(expected))


class TestScheduling:
    """Unit tests for the scheduling decisions of the scheduler."""

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_empty(fxt: Fxt) -> None:
        """Test that the scheduler can handle being given no jobs."""
        result = await Scheduler([], fxt.backends, MOCK_BACKEND).run()
        assert_that(result, empty())

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_job_run(fxt: Fxt) -> None:
        """Small smoketest that the scheduler can actually run a valid job."""
        job = job_spec_factory(fxt.tmp_path)
        result = await Scheduler([job], fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 1)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_many_jobs_run(fxt: Fxt) -> None:
        """Smoketest that the scheduler can run multiple valid jobs."""
        job_specs = make_many_jobs(fxt.tmp_path, n=5)
        result = await Scheduler(job_specs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 5)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_duplicate_jobs(fxt: Fxt) -> None:
        """Test that the scheduler does not double-schedule jobs with duplicate names."""
        workspace = build_workspace(fxt.tmp_path)
        job_specs = make_many_jobs(fxt.tmp_path, n=3, workspace=workspace)
        job_specs += make_many_jobs(fxt.tmp_path, n=6, workspace=workspace)
        for _ in range(10):
            job_specs.append(job_spec_factory(fxt.tmp_path, name="extra_job"))
            job_specs.append(job_spec_factory(fxt.tmp_path, name="extra_job_2"))
        result = await Scheduler(job_specs, fxt.backends, MOCK_BACKEND).run()
        # Current behaviour expects duplicate jobs to be *silently ignored*.
        # We should therefore have 3 + 3 + 2 = 8 jobs.
        _assert_result_status(result, 8)
        names = [c.name for c in result]
        # Check names of all jobs are unique (i.e. no duplicates are returned).
        assert_that(len(names), equal_to(len(set(names))))

    @staticmethod
    async def _parallelism_test_helper(
        fxt: Fxt, scheduler: Scheduler, num_jobs: int, expected_parallelism: int
    ) -> None:
        """Test helper to check that scheduler parallelism reaches the expected level."""
        assert_that(fxt.mock_ctx.max_concurrent, equal_to(0))
        result = await scheduler.run()
        _assert_result_status(result, num_jobs)
        assert_that(fxt.mock_ctx.max_concurrent, equal_to(expected_parallelism))

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("num_jobs", [2, 3, 5, 10, 20, 100])
    async def test_parallel_dispatch(fxt: Fxt, num_jobs: int) -> None:
        """Test that many jobs can be dispatched in parallel."""
        jobs = make_many_jobs(fxt.tmp_path, num_jobs)
        scheduler = Scheduler(jobs, fxt.backends, MOCK_BACKEND)
        await TestScheduling._parallelism_test_helper(fxt, scheduler, num_jobs, num_jobs)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("num_jobs", [5, 10, 20])
    @pytest.mark.parametrize("max_parallel", [1, 5, 15, 25])
    @pytest.mark.parametrize("on_scheduler", [True, False])
    async def test_max_parallel(
        fxt: Fxt, num_jobs: int, max_parallel: int, *, on_scheduler: bool
    ) -> None:
        """Test that max parallel limits of launchers & the scheduler are used & respected."""
        jobs = make_many_jobs(fxt.tmp_path, num_jobs)
        if on_scheduler:
            fxt.mock_legacy_backend.max_parallelism = 0
            scheduler = Scheduler(jobs, fxt.backends, MOCK_BACKEND, max_parallelism=max_parallel)
        else:
            fxt.mock_legacy_backend.max_parallelism = max_parallel
            scheduler = Scheduler(jobs, fxt.backends, MOCK_BACKEND)
        expected_parallel = min(num_jobs, max_parallel)
        await TestScheduling._parallelism_test_helper(fxt, scheduler, num_jobs, expected_parallel)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("num_a_jobs", [5, 10, 20])
    @pytest.mark.parametrize("num_b_jobs", [7, 13, 26])
    @pytest.mark.parametrize("limit", [2, 20, 35])
    async def test_resource_parallelism(
        fxt: Fxt, num_a_jobs: int, num_b_jobs: int, limit: int
    ) -> None:
        """Test that the parallelism limits imposed via scheduler resources are respected."""
        num_jobs = num_a_jobs + num_b_jobs
        resource = ["A" if i < num_a_jobs else "B" for i in range(num_jobs)]
        jobs = make_many_jobs(
            fxt.tmp_path, num_a_jobs + num_b_jobs, per_job=lambda i: {"resources": {resource[i]: 1}}
        )
        # Ensure there are no parallelism limits in the launcher/backend.
        fxt.mock_legacy_backend.max_parallelism = 0
        resource_manager = ResourceManager(StaticResourceProvider({"A": limit, "B": limit}))
        scheduler = Scheduler(jobs, fxt.backends, MOCK_BACKEND, resource_manager=resource_manager)
        expected_parallel = min(num_a_jobs, limit) + min(num_b_jobs, limit)
        await TestScheduling._parallelism_test_helper(fxt, scheduler, num_jobs, expected_parallel)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("num_resources", [1, 2, 5])
    @pytest.mark.parametrize("limit", [5, 16, 33, None])
    async def test_resource_usage(fxt: Fxt, num_resources: int, limit: int | None) -> None:
        """Test that job resource limits allow jobs to use multiples of resources."""
        num_jobs = limit * 2 if limit else num_resources * 2
        jobs = make_many_jobs(fxt.tmp_path, num_jobs, resources={"TEST": num_resources})
        # Ensure there are no parallelism limits in the launcher/backend.
        fxt.mock_legacy_backend.max_parallelism = 0
        resource_manager = ResourceManager(StaticResourceProvider({"TEST": limit}))
        scheduler = Scheduler(jobs, fxt.backends, MOCK_BACKEND, resource_manager=resource_manager)
        expected_parallel = limit // num_resources if limit else num_jobs
        await TestScheduling._parallelism_test_helper(fxt, scheduler, num_jobs, expected_parallel)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("polls", [5, 10, 50])
    @pytest.mark.parametrize("final_status", [JobStatus.PASSED, JobStatus.FAILED, JobStatus.KILLED])
    async def test_repeated_poll(fxt: Fxt, polls: int, final_status: JobStatus) -> None:
        """Test that the scheduler will repeatedly poll for a dispatched job."""
        job = job_spec_factory(fxt.tmp_path)
        fxt.mock_ctx.set_config(
            job, MockJob(status_thresholds=[(0, JobStatus.RUNNING), (polls, final_status)])
        )
        result = await Scheduler([job], fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 1, expected=final_status)
        config = fxt.mock_ctx.get_config(job)
        if config is not None:
            assert_that(config.poll_count, equal_to(polls))

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_no_over_poll(fxt: Fxt) -> None:
        """Test that the schedule stops polling when it sees `PASSED`, and does not over-poll."""
        jobs = make_many_jobs(fxt.tmp_path, 10)
        polls = [(i + 1) * 10 for i in range(10)]
        for i in range(10):
            fxt.mock_ctx.set_config(
                jobs[i],
                MockJob(status_thresholds=[(0, JobStatus.RUNNING), (polls[i], JobStatus.PASSED)]),
            )
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 10)
        # Check we do not unnecessarily over-poll the jobs
        for i in range(10):
            config = fxt.mock_ctx.get_config(jobs[i])
            if config is not None:
                assert_that(config.poll_count, equal_to(polls[i]))

    @staticmethod
    @pytest.mark.asyncio
    async def test_launcher_error(fxt: Fxt) -> None:
        """Test that the launcher correctly handles an error during job launching."""
        job = job_spec_factory(fxt.tmp_path, paths=make_job_paths(fxt.tmp_path))
        fxt.mock_ctx.set_config(
            job,
            MockJob(
                status_thresholds=[(0, JobStatus.RUNNING), (10, JobStatus.PASSED)],
                launcher_error=LauncherError("abc"),
            ),
        )
        result = await Scheduler([job], fxt.backends, MOCK_BACKEND).run()
        # On a launcher error, the job has failed and should be killed.
        _assert_result_status(result, 1, expected=JobStatus.KILLED)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.parametrize("busy_polls", [1, 2, 5, 10])
    async def test_launcher_busy_error(fxt: Fxt, busy_polls: int) -> None:
        """Test that the launcher correctly handles the launcher busy case."""
        job = job_spec_factory(fxt.tmp_path)
        err_mock = (busy_polls, LauncherBusyError("abc"))
        fxt.mock_ctx.set_config(
            job,
            MockJob(
                status_thresholds=[(0, JobStatus.RUNNING), (10, JobStatus.PASSED)],
                launcher_busy_error=err_mock,
            ),
        )
        result = await Scheduler([job], fxt.backends, MOCK_BACKEND).run()
        # We expect to have successfully launched and ran, eventually.
        _assert_result_status(result, 1)
        # Check that the scheduler tried to `launch()` the correct number of times.
        config = fxt.mock_ctx.get_config(job)
        if config is not None:
            assert_that(config.launch_count, equal_to(busy_polls + 1))


class TestSchedulingStructure:
    """Unit tests for scheduling decisions related to the job specification structure.

    (i.e. the dependencies between jobs and the targets that jobs lie within).
    """

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("needs_all_passing", [True, False])
    async def test_no_deps(fxt: Fxt, *, needs_all_passing: bool) -> None:
        """Tests scheduling of jobs without any listed dependencies."""
        job = job_spec_factory(fxt.tmp_path, needs_all_dependencies_passing=needs_all_passing)
        result = await Scheduler([job], fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 1)

    @staticmethod
    async def _dep_test_case(
        fxt: Fxt,
        dep_list: dict[int, list[int]],
        passes: list[int],
        *,
        all_passing: bool,
    ) -> None:
        """Run a simple dependency test, with 5 jobs where jobs 2 & 4 will fail."""
        jobs = make_many_jobs(
            fxt.tmp_path,
            5,
            needs_all_dependencies_passing=all_passing,
            interdeps=dep_list,
        )
        fxt.mock_ctx.set_config(jobs[2], MockJob(default_status=JobStatus.FAILED))
        fxt.mock_ctx.set_config(jobs[4], MockJob(default_status=JobStatus.FAILED))
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        assert_that(len(result), equal_to(5))
        for job in range(5):
            if job in passes:
                expected = JobStatus.PASSED
            elif job in (2, 4):
                expected = JobStatus.FAILED
            else:
                expected = JobStatus.KILLED
            assert_that(result[job].status, equal_to(expected))

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize(
        ("dep_list", "passes"),
        [
            ({0: [1]}, [0, 1, 3]),
            ({1: [2]}, [0, 3]),
            ({3: [2, 4]}, [0, 1]),
            ({3: [1, 2, 4]}, [0, 1, 3]),
            ({0: [1, 2, 3, 4]}, [0, 1, 3]),
        ],
    )
    async def test_needs_any_dep(
        fxt: Fxt,
        dep_list: dict[int, list[int]],
        passes: list[int],
    ) -> None:
        """Tests scheduling of jobs with dependencies that don't need all passing."""
        await TestSchedulingStructure._dep_test_case(fxt, dep_list, passes, all_passing=False)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize(
        ("dep_list", "passes"),
        [
            ({0: [1]}, [0, 1, 3]),
            ({1: [0, 3]}, [0, 1, 3]),
            ({3: [2]}, [0, 1]),
            ({0: [3, 4]}, [1, 3]),
            ({3: [0, 1, 2]}, [0, 1]),
            ({1: [0, 2, 3, 4]}, [0, 3]),
        ],
    )
    async def test_needs_all_deps(
        fxt: Fxt,
        dep_list: dict[int, list[int]],
        passes: list[int],
    ) -> None:
        """Tests scheduling of jobs with dependencies that need all passing."""
        await TestSchedulingStructure._dep_test_case(fxt, dep_list, passes, all_passing=True)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize(
        ("dep_list"),
        [
            {0: [1], 1: [0]},
            {0: [1], 1: [2], 2: [0]},
            {0: [1], 1: [2], 2: [3], 3: [4], 4: [0]},
            {0: [1, 2], 1: [2], 2: [3, 4, 0]},
            {0: [1, 2, 3, 4], 1: [2, 3, 4], 2: [3, 4], 3: [4], 4: [0]},
        ],
    )
    async def test_dep_cycle(fxt: Fxt, dep_list: dict[int, list[int]]) -> None:
        """Test that the scheduler can detect and handle cycles in dependencies."""
        jobs = make_many_jobs(fxt.tmp_path, 5, interdeps=dep_list)
        # Expect that we get a ValueError when trying to make the scheduler,
        # due to the cycle(s) in the dependencies
        assert_that(
            calling(Scheduler).with_args(jobs, fxt.backends, MOCK_BACKEND),
            raises(ValueError, "cycle"),
        )

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize(
        ("dep_list"),
        [
            {0: [1, 2, 3, 4], 1: [2, 3, 4], 2: [3, 4], 3: [4]},
            {0: [1, 2], 4: [2, 3]},
            {0: [1], 1: [2], 2: [3], 3: [4]},
            {0: [1, 2, 3, 4], 1: [2], 3: [2, 4], 4: [2]},
        ],
    )
    async def test_dep_resolution(fxt: Fxt, dep_list: dict[int, list[int]]) -> None:
        """Test that the scheduler can correctly resolve complex job dependencies."""
        jobs = make_many_jobs(fxt.tmp_path, 5, interdeps=dep_list)
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 5)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_deps_across_polls(fxt: Fxt) -> None:
        """Test that the scheduler can resolve multiple deps that complete at different times."""
        jobs = make_many_jobs(fxt.tmp_path, 5, interdeps={4: [0, 1, 2, 3]})
        polls = [i * 5 for i in range(5)]
        for i in range(1, 5):
            fxt.mock_ctx.set_config(
                jobs[i],
                MockJob(status_thresholds=[(0, JobStatus.RUNNING), (polls[i], JobStatus.PASSED)]),
            )
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 5)
        # Sanity check that we did poll each job the correct number of times as well
        for i in range(1, 5):
            config = fxt.mock_ctx.get_config(jobs[i])
            if config is not None:
                assert_that(config.poll_count, equal_to(polls[i]))

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_multiple_targets(fxt: Fxt) -> None:
        """Test that the scheduler can handle jobs across many targets."""
        # Create 15 jobs across 5 targets (3 jobs per target), with no dependencies.
        jobs = make_many_jobs(fxt.tmp_path, 15, per_job=lambda i: {"target": f"target_{i // 3}"})
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 15)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("num_deps", range(2, 6))
    async def test_cross_target_deps(fxt: Fxt, num_deps: int) -> None:
        """Test that the scheduler can handle dependencies across targets."""
        deps = {i: [i - 1] for i in range(1, num_deps)}
        jobs = make_many_jobs(fxt.tmp_path, num_deps, interdeps=deps, vary_targets=True)
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, num_deps)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("num_deps", range(2, 6))
    async def test_dep_fan_in(fxt: Fxt, num_deps: int) -> None:
        """Test that job dependencies can fan-in from multiple other jobs."""
        num_jobs = num_deps + 1
        deps = {0: list(range(1, num_jobs))}
        jobs = make_many_jobs(fxt.tmp_path, num_jobs, interdeps=deps)
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, num_jobs)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("num_deps", range(2, 6))
    async def test_dep_fan_out(fxt: Fxt, num_deps: int) -> None:
        """Test that job dependencies can fan-out to multiple other jobs."""
        num_jobs = num_deps + 1
        deps = {i: [num_deps] for i in range(num_deps)}
        jobs = make_many_jobs(fxt.tmp_path, num_jobs, interdeps=deps, vary_targets=True)
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, num_jobs)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_non_consecutive_targets(fxt: Fxt) -> None:
        """Test that jobs can have non-consecutive dependencies (deps in non-adjacent targets)."""
        jobs = make_many_jobs(fxt.tmp_path, 4, interdeps={3: [0]}, vary_targets=True)
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 4)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_target_out_of_order(fxt: Fxt) -> None:
        """Test that the scheduler can handle targets being given out-of-dependency-order."""
        jobs = make_many_jobs(fxt.tmp_path, 4, interdeps={1: [0], 2: [3]}, vary_targets=True)
        # First test jobs 0 and 1 (0 -> 1). Then test jobs 2 and 3 (2 <- 3).
        for order in (jobs[:2], jobs[2:]):
            result = await Scheduler(order, fxt.backends, MOCK_BACKEND).run()
            _assert_result_status(result, 2)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_bidirectional_deps(fxt: Fxt) -> None:
        """Test that the scheduler handles bidirectional cross-target deps."""
        # job_0 (target_0) -> job_1 (target_1) -> job_2 (target_0)
        targets = ["target_0", "target_1", "target_0"]
        jobs = make_many_jobs(
            fxt.tmp_path, 3, interdeps={0: [1], 1: [2]}, per_job=lambda i: {"target": targets[i]}
        )
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, 3)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    @pytest.mark.parametrize("error_status", [JobStatus.FAILED, JobStatus.KILLED])
    async def test_dep_fail_propagation(fxt: Fxt, error_status: JobStatus) -> None:
        """Test that failures in job dependencies propagate."""
        deps = {i: [i - 1] for i in range(1, 5)}
        jobs = make_many_jobs(fxt.tmp_path, n=5, interdeps=deps)
        fxt.mock_ctx.set_config(jobs[0], MockJob(default_status=error_status))
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        assert_that(len(result), equal_to(5))
        # The job that we configured to error should show the error status
        assert_that(result[0].status, equal_to(error_status))
        # All other jobs should be "KILLED" due to failure propagation
        _assert_result_status(result[1:], 4, expected=JobStatus.KILLED)


class TestSchedulingPriority:
    """Unit tests for scheduler decisions related to job/target weighting/priority."""

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_job_priority(fxt: Fxt) -> None:
        """Test that jobs across targets are prioritised according to their weight by default."""
        start_job = job_spec_factory(fxt.tmp_path, name="start")
        weighted_jobs = make_many_jobs(
            fxt.tmp_path,
            n=6,
            per_job=lambda n: {"weight": n + 1},
            dependencies=["start"],
            vary_targets=True,
        )
        jobs = [start_job, *weighted_jobs]
        by_weight_dec = sorted(weighted_jobs, key=lambda job: job.weight, reverse=True)
        # Set max parallel = 1 so that order dispatched becomes the priority order
        # With max parallel > 1, jobs of many priorities are dispatched "at once".
        fxt.mock_legacy_backend.max_parallelism = 1
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        _assert_result_status(result, len(jobs))
        expected_order = [start_job, *by_weight_dec]
        assert_that(fxt.mock_ctx.order_started, equal_to(expected_order))

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_zero_weight(fxt: Fxt) -> None:
        """Test that the scheduler can handle the case where jobs have a total weight of zero."""
        jobs = make_many_jobs(fxt.tmp_path, 5, weight=0)
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND).run()
        # Zero weight should just mark a job as the lowest priority, but the jobs should still run.
        _assert_result_status(result, 5)

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_blocked_weight_starvation(fxt: Fxt) -> None:
        """Test that high weight jobs without fulfilled deps do not block lower weight jobs."""
        # All jobs spawn from a start job.
        # There is one chain "start -> long_blocker -> high" where we have a high weight job
        # blocked by some blocker that takes a long time.
        # There are then 5 other jobs that depend on "start -> short_blocker -> low", which
        # are low weight jobs blocked by some blocker that takes a short time.
        start_job = job_spec_factory(fxt.tmp_path, name="start")
        short_blocker = job_spec_factory(fxt.tmp_path, name="short", dependencies=["start"])
        long_blocker = job_spec_factory(fxt.tmp_path, name="long", dependencies=["start"])
        high = job_spec_factory(fxt.tmp_path, name="high", dependencies=["long"], weight=1000000)
        jobs = [start_job, short_blocker, long_blocker, high]
        jobs += make_many_jobs(
            fxt.tmp_path,
            n=5,
            weight=1,
            dependencies=["short"],
            vary_targets=True,
        )
        # The blockers should take a bit of time, to let the non-blocked jobs progress
        fxt.mock_ctx.set_config(
            short_blocker,
            MockJob(status_thresholds=[(0, JobStatus.RUNNING), (1, JobStatus.PASSED)]),
        )
        fxt.mock_ctx.set_config(
            long_blocker,
            MockJob(status_thresholds=[(0, JobStatus.RUNNING), (5, JobStatus.PASSED)]),
        )
        # Do not coalesce nearby events, as otherwise the blockers may complete close
        # enough with a low/zero polling frequency that they get batched and the
        # high priority job is scheduled first.
        result = await Scheduler(jobs, fxt.backends, MOCK_BACKEND, coalesce_window=None).run()
        _assert_result_status(result, len(jobs))
        # We expect that the high weight job should have been scheduled last, since
        # it was blocked by the blocker (unlike all the other lower weight jobs)
        assert_that(fxt.mock_ctx.order_started[0], equal_to(start_job))
        assert_that(fxt.mock_ctx.order_started[-1], equal_to(high))

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_custom_priority(fxt: Fxt) -> None:
        """Test that a custom prioritization function can be given to and used by the scheduler."""
        jobs = make_many_jobs(
            fxt.tmp_path, n=5, per_job=lambda n: {"name": str(n), "weight": n + 1}
        )
        # Prioritizes jobs via their names (lower names have higher priority, so come first).
        # So jobs should be scheduled in the order created, instead of the opposite default order
        # by decreasing weight.
        result = await Scheduler(
            jobs, fxt.backends, MOCK_BACKEND, priority_fn=lambda job: -int(job.spec.name)
        ).run()
        _assert_result_status(result, len(jobs))
        assert_that(fxt.mock_ctx.order_started, equal_to(jobs))


class TestSignals:
    """Integration tests for the signal-handling of the scheduler."""

    @staticmethod
    async def _run_signal_test(tmp_path: Path, sig: int, *, repeat: bool, long_poll: bool) -> None:
        """Test that the scheduler can be gracefully killed by incoming signals."""

        # We cannot access the fixtures from the separate process, so define a minimal
        # mock launcher class here.
        class SignalTestMockLauncher(MockLauncher):
            pass

        mock_ctx = MockLauncherContext()
        SignalTestMockLauncher.mock_context = mock_ctx
        SignalTestMockLauncher.max_parallel = 2
        if long_poll:
            # Set a very long poll frequency to be sure that the signal interrupts the
            # scheduler from a sleep if configured with infrequent polls.
            SignalTestMockLauncher.poll_freq = 360000

        # TODO: use a mocked runtime backend instead of a wrapper around the launcher
        backend = LegacyLauncherAdapter(SignalTestMockLauncher)

        jobs = make_many_jobs(tmp_path, 3)
        # When testing non-graceful exits, we make `kill()` hang and send two signals.
        kill_time = None if not repeat else 100.0
        # Job 0 is permanently "running", it never completes.
        mock_ctx.set_config(jobs[0], MockJob(default_status=JobStatus.RUNNING, kill_time=kill_time))
        # Job 1 will pass, but after a long time (a large number of polls).
        mock_ctx.set_config(
            jobs[1],
            MockJob(
                status_thresholds=[(0, JobStatus.RUNNING), (1000000000, JobStatus.PASSED)],
                kill_time=kill_time,
            ),
        )
        # Job 2 is also permanently "running", but will never run due to the
        # max paralellism limit on the launcher. It will instead be cancelled.
        mock_ctx.set_config(jobs[2], MockJob(default_status=JobStatus.RUNNING, kill_time=kill_time))
        scheduler = Scheduler(jobs, {MOCK_BACKEND: backend}, MOCK_BACKEND)

        def _get_signal(sig_received: int, _: FrameType | None) -> None:
            assert_that(sig_received, equal_to(sig))
            assert_that(repeat)
            sys.exit(0)

        if repeat:
            # Sending multiple signals will call the regular signal handler
            # which will kill the process. Register a mock handler to stop
            # that happening and we can check that we "killed the process".
            signal(sig, _get_signal)

        def _send_signals() -> None:
            # Give time for the handler to be installed and jobs to dispatch
            # and for the main loop to enter a sleep/wait.
            wait_time = 0.1
            time.sleep(wait_time)
            pid = os.getpid()
            os.kill(pid, sig)
            if repeat:
                time.sleep(wait_time)
                os.kill(pid, sig)

        # Send signals from a separate thread
        threading.Thread(target=_send_signals).start()
        result = await scheduler.run()

        # If we didn't reach `_get_signal`, this should be a graceful exit
        assert_that(not repeat)
        _assert_result_status(result, 3, expected=JobStatus.KILLED)

    @staticmethod
    @pytest.mark.parametrize("long_poll", [False, True])
    @pytest.mark.parametrize(("sig", "repeat"), [(SIGTERM, False), (SIGINT, False), (SIGINT, True)])
    def test_signal_kill(tmp_path: Path, *, sig: int, repeat: bool, long_poll: bool) -> None:
        """Test that the scheduler can be gracefully killed by incoming signals."""
        # We must test in a separate process, otherwise pytest interprets the SIGINT and SIGTERM
        # signals using its own signal handlers as signals to quit pytest itself...
        proc = multiprocessing.Process(
            target=TestSignals._run_signal_test,
            args=(tmp_path, sig),
            kwargs={"repeat": repeat, "long_poll": long_poll},
        )
        proc.start()
        proc.join(timeout=SIGNAL_TEST_TIMEOUT)
        if proc.is_alive():
            proc.kill()  # SIGKILL instead of SIGINT or SIGTERM
            proc.join()
            pytest.fail("Scheduler hung and was terminated")
        assert_that(proc.exitcode, equal_to(0))

    @staticmethod
    @pytest.mark.parametrize(
        ("reported", "expected", "expected_reason"),
        [
            (JobStatus.FAILED, JobStatus.KILLED, KILLED_RUNNING_SIGINT),
            (JobStatus.KILLED, JobStatus.KILLED, KILLED_RUNNING_SIGINT),
            (JobStatus.PASSED, JobStatus.PASSED, None),
        ],
    )
    def test_kill_requested_status(
        fxt: Fxt, reported: JobStatus, expected: JobStatus, expected_reason: JobStatusInfo | None
    ) -> None:
        """Test that a job the scheduler kills is KILLED, whatever its backend reports.

        A job that is killed may still exit with a failure (e.g. from the same signal), which
        must not be reported as the job's own failure. A job that passed before the kill keeps
        its result.
        """
        job = job_spec_factory(fxt.tmp_path)
        scheduler = Scheduler([job], fxt.backends, MOCK_BACKEND)
        record = scheduler._jobs[job.id]  # noqa: SLF001
        record.kill_requested = True
        scheduler._shutdown_signal = SIGINT  # noqa: SLF001
        reason = None if reported == JobStatus.PASSED else JobStatusInfo(message="Exit code 130")
        scheduler._mark_job_completed(record, reported, reason)  # noqa: SLF001
        assert_that(record.status, equal_to(expected))
        assert_that(record.status_info, equal_to(expected_reason))


class TestLogging:
    """Tests for the logging functionality of the scheduler."""

    @staticmethod
    @pytest.mark.asyncio
    @pytest.mark.timeout(DEFAULT_TIMEOUT)
    async def test_resource_logging(fxt: Fxt, caplog: pytest.LogCaptureFixture) -> None:
        """Test logging of job status counts per tool.

        This test modifies TestSchedulingPriority::test_blocked_weight_starvation
        """
        start_job = job_spec_factory(fxt.tmp_path, name="start")
        short_blocker = job_spec_factory(fxt.tmp_path, name="short", dependencies=["start"])
        long_blocker = job_spec_factory(fxt.tmp_path, name="long", dependencies=["start"])
        high = job_spec_factory(fxt.tmp_path, name="high", dependencies=["long"], weight=1000000)
        jobs = [start_job, short_blocker, long_blocker, high]
        jobs += make_many_jobs(
            fxt.tmp_path,
            n=5,
            weight=1,
            dependencies=["short"],
            vary_targets=True,
        )
        # Status counts are tracked per resource, so have each job use its tool as a resource
        jobs = [job.model_copy(update={"resources": {job.tool.name: 1}}) for job in jobs]
        fxt.mock_ctx.set_config(
            short_blocker,
            MockJob(status_thresholds=[(0, JobStatus.RUNNING), (1, JobStatus.PASSED)]),
        )
        fxt.mock_ctx.set_config(
            long_blocker,
            MockJob(status_thresholds=[(0, JobStatus.RUNNING), (5, JobStatus.PASSED)]),
        )

        # Capture logging and set debug level
        dvsim_logger = logging.getLogger("dvsim")
        dvsim_logger.addHandler(caplog.handler)
        caplog.set_level(_VERBOSE_LOG_LEVEL, logger="dvsim")
        try:
            result = await run_scheduler(
                jobs=jobs,
                max_parallel=len(jobs),
                interactive=True,
                backend=fxt.mock_legacy_backend,
                resource_manager=ResourceManager(StaticResourceProvider({"A": 5, "B": 10})),
            )
        finally:
            dvsim_logger.removeHandler(caplog.handler)

        _assert_result_status(result, len(jobs))

        expected_tools = {job.tool.name for job in jobs}
        logged_tools = set()
        for record in caplog.records:
            if record.module == "resources" and record.levelno == _VERBOSE_LOG_LEVEL:
                args = record.args
                if isinstance(args, tuple) and args:
                    logged_tools.add(str(args[0]).strip())

        assert_that(logged_tools, equal_to(expected_tools))
