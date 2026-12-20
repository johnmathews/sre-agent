"""Integration tests for the TrueNAS SCALE tools against a fake TrueNAS JSON-RPC server (``truenas_fake``)."""

from collections.abc import Callable, Iterator, Mapping
from typing import Any

import pytest

from src.agent.tools.truenas import (
    truenas_apps,
    truenas_list_shares,
    truenas_pool_status,
    truenas_snapshots,
    truenas_system_status,
)
from src.agent.tools.truenas_fake import METHOD_DOES_NOT_EXIST, Answer, FakeTruenas, RpcError, Silence
from src.agent.tools.truenas_rpc import WSS_REQUIRED_MESSAGE

Install = Callable[..., FakeTruenas]


@pytest.fixture(autouse=True)
def _use_mock_settings(mock_settings: Any) -> None:
    """Automatically use mock settings for all tests in this module."""


@pytest.fixture(autouse=True)
def _fresh_snapshot_method_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """The snapshot tool remembers which query name answered; each test starts from the default order."""
    monkeypatch.setattr("src.agent.tools.truenas.SNAPSHOT_QUERY_METHODS", ["pool.snapshot.query", "zfs.snapshot.query"])


@pytest.fixture
def truenas() -> Iterator[Install]:
    """Install a ``FakeTruenas`` for the test: ``fake = truenas({"pool.query": [...]})``."""
    installed: list[Any] = []

    def install(answers: Mapping[str, Answer] | None = None, **kwargs: Any) -> FakeTruenas:
        fake = FakeTruenas(dict(answers or {}), **kwargs)
        context = fake.installed()
        context.__enter__()
        installed.append(context)
        return fake

    yield install
    for context in reversed(installed):
        context.__exit__(None, None, None)


REFUSED = ConnectionRefusedError(61, "Connection refused")

EMPTY: dict[str, Answer] = {
    method: []
    for method in (
        "pool.query",
        "pool.dataset.query",
        "sharing.nfs.query",
        "sharing.smb.query",
        "pool.snapshottask.query",
        "replication.query",
        "alert.list",
        "core.get_jobs",
        "disk.query",
        "app.query",
    )
} | {"system.info": {}, "pool.snapshot.query": 0}
"""Every method a tool calls, answered with nothing."""


@pytest.mark.integration
class TestTruenasSession:
    """What every tool shares: the wss URL, the login, the failures."""

    async def test_connects_over_wss_and_logs_in_with_api_key(self, truenas: Install) -> None:
        fake = truenas({"pool.query": [], "pool.dataset.query": []})

        await truenas_pool_status.ainvoke({})

        assert [url for url, _, _ in fake.connections] == ["wss://truenas.test/api/current"]
        assert fake.methods()[0] == "auth.login_ex"
        assert fake.params("auth.login_ex") == [
            [
                {
                    "mechanism": "API_KEY_PLAIN",
                    "username": "sre-agent",
                    "api_key": "1-fake-truenas-api-key",
                    "login_options": {"user_info": False},
                }
            ]
        ]

    @pytest.mark.parametrize(
        "tool", [truenas_pool_status, truenas_list_shares, truenas_snapshots, truenas_system_status, truenas_apps]
    )
    async def test_connect_error(self, truenas: Install, tool: Any) -> None:
        truenas(connect_error=REFUSED)

        result = await tool.ainvoke({})

        assert result.startswith("Cannot connect to TrueNAS at https://truenas.test:")
        assert "Connection refused" in result

    @pytest.mark.parametrize(
        ("tool", "method"),
        [
            (truenas_pool_status, "pool.query"),
            (truenas_list_shares, "sharing.nfs.query"),
            (truenas_snapshots, "pool.snapshottask.query"),
            (truenas_system_status, "system.info"),
            (truenas_apps, "app.query"),
        ],
    )
    async def test_timeout(self, truenas: Install, tool: Any, method: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("src.agent.tools.truenas_rpc.DEFAULT_TIMEOUT_SECONDS", 0.05)
        truenas(EMPTY | {method: Silence()})

        result = await tool.ainvoke({})

        assert "TrueNAS request timed out" in result
        assert method in result

    @pytest.mark.parametrize(
        ("tool", "method"),
        [
            (truenas_pool_status, "pool.query"),
            (truenas_snapshots, "pool.snapshottask.query"),
            (truenas_system_status, "system.info"),
            (truenas_apps, "app.query"),
        ],
    )
    async def test_api_error(self, truenas: Install, tool: Any, method: str) -> None:
        truenas(EMPTY | {method: RpcError("Not authorized", errname="EACCES")})

        result = await tool.ainvoke({})

        assert f"TrueNAS API error: {method}: EACCES - Not authorized" in result

    @pytest.mark.parametrize(
        ("response_type", "hint"),
        [
            ("AUTH_ERR", "TRUENAS_USERNAME names the user the key belongs to"),
            ("EXPIRED", "expired or been revoked"),
            ("OTP_REQUIRED", "one-time password"),
            ("REDIRECT", "another server"),
            ("SURPRISE", "unexpected answer"),
        ],
    )
    async def test_login_refused_says_why_and_calls_nothing_else(
        self, truenas: Install, response_type: str, hint: str
    ) -> None:
        fake = truenas(login=response_type)

        result = await truenas_apps.ainvoke({})

        assert f"TrueNAS login failed ({response_type})" in result
        assert hint in result
        assert fake.methods() == ["auth.login_ex"]

    async def test_missing_username_refused_before_connecting(self, truenas: Install, mock_settings: Any) -> None:
        mock_settings.truenas_username = ""
        fake = truenas()

        result = await truenas_apps.ainvoke({})

        assert "TRUENAS_USERNAME is not set" in result
        assert fake.connections == []


@pytest.mark.integration
class TestTruenasPoolStatus:
    async def test_healthy_pool_with_topology(self, truenas: Install) -> None:
        pool = {
            "name": "tank",
            "status": "ONLINE",
            "healthy": True,
            "size": 16 * 1024**4,
            "allocated": 8 * 1024**4,
            "free": 8 * 1024**4,
            "topology": {
                "data": [{"type": "MIRROR", "children": [{"disk": "sdf"}, {"disk": "sdh"}]}],
                "special": [{"type": "MIRROR", "children": [{"disk": "sdb"}, {"disk": "sdd"}]}],
            },
        }
        fake = truenas({"pool.query": [pool], "pool.dataset.query": []})

        result = await truenas_pool_status.ainvoke({})

        assert "1 pool(s)" in result
        assert "tank (ONLINE, HEALTHY)" in result
        assert "data (MIRROR): sdf, sdh" in result
        assert "special (MIRROR): sdb, sdd" in result
        assert sorted(fake.methods()) == ["auth.login_ex", "pool.dataset.query", "pool.query"]
        assert len(fake.connections) == 1

    async def test_top_level_datasets(self, truenas: Install) -> None:
        datasets = [
            {"id": "tank/media", "pool": "tank", "used": {"rawvalue": "1024"}, "available": {"rawvalue": "2048"}},
            {"id": "tank/media/films", "pool": "tank", "used": {"rawvalue": "1"}, "available": {"rawvalue": "1"}},
        ]
        truenas({"pool.query": [{"name": "tank", "size": 1}], "pool.dataset.query": datasets})

        result = await truenas_pool_status.ainvoke({})

        assert "tank/media: used=1.0 KiB, avail=2.0 KiB" in result
        assert "tank/media/films" not in result


@pytest.mark.integration
class TestTruenasListShares:
    async def test_lists_nfs_and_smb(self, truenas: Install) -> None:
        truenas(
            {
                "sharing.nfs.query": [{"path": "/mnt/tank/media", "enabled": True, "ro": False}],
                "sharing.smb.query": [{"name": "TimeMachine", "path": "/mnt/tank/tm", "enabled": True}],
            }
        )

        result = await truenas_list_shares.ainvoke({})

        assert "NFS shares (1)" in result
        assert "/mnt/tank/media" in result
        assert "SMB shares (1)" in result
        assert "TimeMachine" in result

    async def test_filter_nfs_only(self, truenas: Install) -> None:
        fake = truenas({"sharing.nfs.query": []})

        result = await truenas_list_shares.ainvoke({"share_type": "nfs"})

        assert "NFS shares" in result
        assert "SMB shares" not in result
        assert "sharing.smb.query" not in fake.methods()

    async def test_filter_smb_only(self, truenas: Install) -> None:
        fake = truenas({"sharing.smb.query": []})

        result = await truenas_list_shares.ainvoke({"share_type": "smb"})

        assert "SMB shares" in result
        assert "NFS shares" not in result
        assert "sharing.nfs.query" not in fake.methods()

    async def test_include_sessions(self, truenas: Install) -> None:
        session = {
            "session_id": "123",
            "username": "john",
            "remote_machine": "192.0.2.50",
            "session_dialect": "SMB3_11",
            "encryption": {"cipher": "-", "degree": "none"},
            "signing": {"cipher": "AES-128-GMAC", "degree": "partial"},
            "share_connections": [
                {"service": "photos", "machine": "192.0.2.50"},
                {"service": "IPC$", "machine": "192.0.2.50"},
            ],
        }
        fake = truenas(
            {
                "sharing.nfs.query": [],
                "sharing.smb.query": [{"name": "media", "path": "/mnt/tank/media", "enabled": True}],
                # Like middleware: only the ALL level attaches share_connections to each session.
                "smb.status": lambda params: (
                    [session] if params == ["ALL"] else [{k: v for k, v in session.items() if k != "share_connections"}]
                ),
            }
        )

        result = await truenas_list_shares.ainvoke({"include_sessions": True})

        assert "Active SMB sessions (1)" in result
        assert "john@192.0.2.50 (SMB3_11, sign=AES-128-GMAC) -> photos" in result
        assert "IPC$" not in result
        assert fake.params("smb.status") == [["ALL"]]

    async def test_sessions_without_flag_omitted(self, truenas: Install) -> None:
        fake = truenas({"sharing.nfs.query": [], "sharing.smb.query": []})

        result = await truenas_list_shares.ainvoke({})

        assert "Active SMB sessions" not in result
        assert "smb.status" not in fake.methods()

    async def test_sessions_failure_is_visible_and_shares_still_shown(self, truenas: Install) -> None:
        truenas(
            {
                "sharing.nfs.query": [],
                "sharing.smb.query": [{"name": "media", "path": "/mnt/tank/media", "enabled": True}],
                "smb.status": RpcError("SMB is not running"),
            }
        )

        result = await truenas_list_shares.ainvoke({"include_sessions": True})

        assert "Active SMB sessions: unavailable: TrueNAS API error: smb.status: EFAULT - SMB is not running" in result
        assert "Active SMB sessions (0)" not in result
        assert "media -> /mnt/tank/media" in result

    async def test_sessions_timeout_is_not_zero_sessions(
        self, truenas: Install, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("src.agent.tools.truenas_rpc.DEFAULT_TIMEOUT_SECONDS", 0.05)
        truenas({"sharing.nfs.query": [], "sharing.smb.query": [], "smb.status": Silence()})

        result = await truenas_list_shares.ainvoke({"include_sessions": True})

        assert "Active SMB sessions: unavailable: TrueNAS request timed out after 0.05s (smb.status)" in result

    async def test_sessions_that_are_not_a_list_are_visible(self, truenas: Install) -> None:
        truenas({"sharing.nfs.query": [], "sharing.smb.query": [], "smb.status": {"sessions": {}}})

        result = await truenas_list_shares.ainvoke({"include_sessions": True})

        assert "Active SMB sessions: unavailable: unexpected TrueNAS response (expected a list)" in result


# --- TrueNAS JSON-RPC shapes for the snapshot tool ---
# pool.snapshot.query with {"count": true} answers with an integer.
# pool.snapshottask.query entries carry an optional state {"state": ..., "datetime": {"$date": <ms epoch>}}.
# pool.snapshot.query entries carry createtxg as a string and properties.<name>.rawvalue as strings.

TASK_LAST_RUN_MS = 1794268805000  # 2026-11-10 00:00:05Z


def _pool(name: str) -> dict[str, Any]:
    return {"id": 1, "name": name, "status": "ONLINE", "healthy": True}


def _task(dataset: str, state: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": 1,
        "dataset": dataset,
        "recursive": True,
        "lifetime_value": 14,
        "lifetime_unit": "DAY",
        "enabled": True,
        "naming_schema": "auto-%Y-%m-%d_%H-%M",
        "schedule": {"minute": "0", "hour": "0", "dom": "*", "month": "*", "dow": "*"},
    }
    if state is not None:
        task["state"] = state
    task.update(overrides)
    return task


def _snapshot(dataset: str, name: str, createtxg: str, creation: int, used: int = 1258291) -> dict[str, Any]:
    full = f"{dataset}@{name}"
    return {
        "id": full,
        "name": full,
        "pool": dataset.split("/")[0],
        "dataset": dataset,
        "snapshot_name": name,
        "type": "SNAPSHOT",
        "createtxg": createtxg,
        "properties": {
            "creation": {"value": "-", "rawvalue": str(creation), "source": "NONE"},
            "used": {"value": "-", "rawvalue": str(used), "source": "NONE"},
        },
    }


def _snapshot_query(
    counts: Mapping[tuple[str, str], int | Answer] | None = None,
    listing: list[dict[str, Any]] | Answer | None = None,
) -> Callable[[list[object]], Answer]:
    """Answer ``pool.snapshot.query`` like TrueNAS: ``{"count": true}`` gives an integer (0 for a filter that matches
    nothing), otherwise the listing."""

    def answer(params: list[object]) -> Answer:
        filters: list[list[str]] = params[0]  # type: ignore[assignment]
        options: dict[str, Any] = params[1] if len(params) > 1 else {}  # type: ignore[assignment]
        field, _, value = filters[0]
        if options.get("count"):
            return (counts or {}).get((field, value), 0)
        return listing if listing is not None else []

    return answer


def _snapshot_answers(
    counts: Mapping[tuple[str, str], int | Answer] | None = None,
    listing: list[dict[str, Any]] | Answer | None = None,
    tasks: list[dict[str, Any]] | None = None,
    replications: list[dict[str, Any]] | None = None,
    pools: list[str] | None = None,
    method: str = "pool.snapshot.query",
) -> dict[str, Answer]:
    """Answers for the snapshot tool. ``method`` is the snapshot query's name on this TrueNAS version: 25.04 has
    only ``zfs.snapshot.query``, 26 and later only ``pool.snapshot.query``."""
    return {
        "pool.snapshottask.query": tasks or [],
        "replication.query": replications or [],
        "pool.query": [_pool(p) for p in (pools or ["tank"])],
        method: _snapshot_query(counts, listing),
    }


def _snapshot_calls(fake: FakeTruenas) -> list[list[object]]:
    return fake.params("pool.snapshot.query")


@pytest.mark.integration
class TestTruenasSnapshots:
    async def test_counts_use_query_count_option_with_a_filter(self, truenas: Install) -> None:
        fake = truenas(_snapshot_answers({("pool", "tank"): 3535, ("pool", "backup"): 12}, pools=["tank", "backup"]))

        result = await truenas_snapshots.ainvoke({})

        assert "pool tank: 3535 snapshots" in result
        assert "pool backup: 12 snapshots" in result
        calls = _snapshot_calls(fake)
        assert [["pool", "=", "tank"]] in [c[0] for c in calls]
        assert all(c[1] == {"count": True} for c in calls)
        assert len(fake.connections) == 1

    async def test_shows_task_last_run(self, truenas: Install) -> None:
        state = {"state": "FINISHED", "datetime": {"$date": TASK_LAST_RUN_MS}}
        truenas(
            _snapshot_answers(
                {("pool", "tank"): 3535, ("dataset", "tank/media"): 120}, tasks=[_task("tank/media", state=state)]
            )
        )

        result = await truenas_snapshots.ainvoke({})

        assert "tank/media (enabled, recursive, keep 14 DAY, schedule 0 0 * * *)" in result
        assert "last run: FINISHED at 2026-11-10 00:00:05Z (" in result
        assert " ago)" in result
        assert "snapshots of tank/media itself: 120 snapshots" in result

    async def test_task_without_state(self, truenas: Install) -> None:
        truenas(_snapshot_answers(tasks=[_task("tank/photos")]))

        result = await truenas_snapshots.ainvoke({})

        assert "last run: not reported by TrueNAS" in result

    async def test_task_error_state_shows_error(self, truenas: Install) -> None:
        state = {"state": "ERROR", "datetime": {"$date": TASK_LAST_RUN_MS}, "error": "dataset is busy"}
        truenas(_snapshot_answers(tasks=[_task("tank/media", state=state)]))

        result = await truenas_snapshots.ainvoke({})

        assert "last run: ERROR at 2026-11-10 00:00:05Z" in result
        assert "error: dataset is busy" in result

    async def test_replication_state_with_datetime(self, truenas: Install) -> None:
        repl = {
            "id": 1,
            "name": "tank-to-backup",
            "direction": "PUSH",
            "transport": "LOCAL",
            "source_datasets": ["tank/media"],
            "target_dataset": "backup/media",
            "enabled": True,
            "state": {"state": "FINISHED", "datetime": {"$date": TASK_LAST_RUN_MS}},
        }
        truenas(_snapshot_answers(replications=[repl]))

        result = await truenas_snapshots.ainvoke({})

        assert "tank-to-backup (enabled, PUSH, LOCAL): tank/media -> backup/media" in result
        assert "last run: FINISHED at 2026-11-10 00:00:05Z" in result

    async def test_dataset_adds_exact_and_pool_counts(self, truenas: Install) -> None:
        fake = truenas(_snapshot_answers({("pool", "tank"): 3535, ("dataset", "tank/media"): 120}))

        result = await truenas_snapshots.ainvoke({"dataset": "tank/media"})

        assert "pool tank: 3535 snapshots" in result
        assert "dataset tank/media (this dataset only, not its children): 120 snapshots" in result
        assert [["dataset", "=", "tank/media"]] in [c[0] for c in _snapshot_calls(fake)]
        # counts only: no listing without list_snapshots
        assert all(c[1] == {"count": True} for c in _snapshot_calls(fake))

    async def test_dataset_on_pool_missing_from_pool_list_is_still_counted(self, truenas: Install) -> None:
        truenas(_snapshot_answers({("pool", "backup"): 9}, pools=["tank"]))

        result = await truenas_snapshots.ainvoke({"dataset": "backup/media"})

        assert "pool backup: 9 snapshots" in result

    async def test_count_failure_is_visible(self, truenas: Install) -> None:
        truenas(
            _snapshot_answers({("pool", "tank"): RpcError("boom"), ("pool", "backup"): 12}, pools=["tank", "backup"])
        )

        result = await truenas_snapshots.ainvoke({})

        assert "pool tank: unavailable: TrueNAS API error: pool.snapshot.query: EFAULT - boom" in result
        assert "pool backup: 12 snapshots" in result

    async def test_count_timeout_is_visible(self, truenas: Install, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("src.agent.tools.truenas.SNAPSHOT_COUNT_TIMEOUT_SECONDS", 0.05)
        truenas(_snapshot_answers({("pool", "tank"): Silence()}))

        result = await truenas_snapshots.ainvoke({})

        assert "pool tank: unavailable: timed out after 0.05 s (the pool's disks may be waking from standby)" in result

    def test_count_timeout_is_ten_seconds(self) -> None:
        from src.agent.tools.truenas import SNAPSHOT_COUNT_TIMEOUT_SECONDS

        assert SNAPSHOT_COUNT_TIMEOUT_SECONDS == 10

    def test_description_does_not_promise_speed(self) -> None:
        assert "Always returns (fast)" not in truenas_snapshots.description
        assert "10 s" in truenas_snapshots.description
        assert "unavailable" in truenas_snapshots.description

    async def test_each_count_logs_its_duration(
        self, truenas: Install, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("src.agent.tools.truenas.SNAPSHOT_COUNT_TIMEOUT_SECONDS", 0.05)
        truenas(_snapshot_answers({("pool", "tank"): Silence(), ("pool", "backup"): 12}, pools=["tank", "backup"]))

        with caplog.at_level("INFO", logger="src.agent.tools.truenas"):
            await truenas_snapshots.ainvoke({})

        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("snapshot_count ")]
        assert len(lines) == 2
        slow = next(line for line in lines if "name=tank" in line)
        fast = next(line for line in lines if "name=backup" in line)
        assert "kind=pool" in slow and "outcome=error" in slow and "duration_ms=" in slow
        assert "kind=pool" in fast and "outcome=ok" in fast and "duration_ms=" in fast

    async def test_count_that_is_not_an_integer_is_visible(self, truenas: Install) -> None:
        truenas(_snapshot_answers({("pool", "tank"): []}))

        result = await truenas_snapshots.ainvoke({})

        assert "pool tank: unavailable: unexpected TrueNAS response '[]' (expected an integer)" in result

    async def test_list_snapshots_requires_dataset(self, truenas: Install) -> None:
        fake = truenas()

        result = await truenas_snapshots.ainvoke({"list_snapshots": True})

        assert "list_snapshots needs dataset" in result
        assert fake.connections == []

    async def test_list_snapshots_sorts_by_creation_not_createtxg(self, truenas: Install) -> None:
        # createtxg is a string: as strings "99" sorts above "987614", as integers below "5000".
        # The creation order below matches neither, nor the name order.
        listing = [
            _snapshot("tank/media", "snap-2", createtxg="987614", creation=1794200000),  # oldest
            _snapshot("tank/media", "snap-1", createtxg="5000", creation=1794300000),  # newest
            _snapshot("tank/media", "snap-3", createtxg="99", creation=1794250000),  # middle
        ]
        truenas(_snapshot_answers({("dataset", "tank/media"): 3}, listing=listing))

        result = await truenas_snapshots.ainvoke({"dataset": "tank/media", "list_snapshots": True})

        newest = result.index("tank/media@snap-1 (created 2026-11-10 08:40:00Z")
        middle = result.index("tank/media@snap-3 (created")
        oldest = result.index("tank/media@snap-2 (created")
        assert newest < middle < oldest
        assert "Snapshots of tank/media (all 3):" in result
        assert "used 1.2 MiB" in result

    async def test_list_snapshots_asks_for_two_properties_with_no_limit(self, truenas: Install) -> None:
        fake = truenas(_snapshot_answers())

        await truenas_snapshots.ainvoke({"dataset": "tank/media", "list_snapshots": True, "limit": 5})

        listing_calls = [c for c in _snapshot_calls(fake) if not c[1].get("count")]  # type: ignore[union-attr]
        assert listing_calls == [[[["dataset", "=", "tank/media"]], {"extra": {"properties": ["creation", "used"]}}]]

    async def test_list_snapshots_says_newest_n_of_m(self, truenas: Install) -> None:
        listing = [_snapshot("tank/media", f"auto-{i:02d}", str(i), 1794200000 + i) for i in range(10)]
        truenas(_snapshot_answers(listing=listing))

        result = await truenas_snapshots.ainvoke({"dataset": "tank/media", "list_snapshots": True, "limit": 3})

        assert "Snapshots of tank/media (showing newest 3 of 10):" in result
        assert "tank/media@auto-09" in result
        assert "tank/media@auto-06" not in result

    async def test_list_snapshots_failure_is_visible_and_counts_still_shown(self, truenas: Install) -> None:
        truenas(_snapshot_answers({("pool", "tank"): 3535}, listing=RpcError("middleware busy")))

        result = await truenas_snapshots.ainvoke({"dataset": "tank/media", "list_snapshots": True})

        assert "pool tank: 3535 snapshots" in result
        assert (
            "Snapshots of tank/media: unavailable: TrueNAS API error: pool.snapshot.query: EFAULT - middleware busy"
            in result
        )

    async def test_truenas_25_04_falls_back_to_zfs_snapshot_query_and_remembers(self, truenas: Install) -> None:
        listing = [_snapshot("tank/media", "auto-1", "1", 1794200000)]
        fake = truenas(
            _snapshot_answers({("pool", "tank"): 3535}, listing=listing, tasks=[], method="zfs.snapshot.query")
        )

        first = await truenas_snapshots.ainvoke({"dataset": "tank/media", "list_snapshots": True})
        tried_first = fake.methods().count("pool.snapshot.query")
        second = await truenas_snapshots.ainvoke({"dataset": "tank/media", "list_snapshots": True})

        for result in (first, second):
            assert "pool tank: 3535 snapshots" in result
            assert "Snapshots of tank/media (all 1):" in result
            assert "unavailable" not in result
        assert tried_first >= 1
        assert fake.methods().count("pool.snapshot.query") == tried_first  # the second run went straight to zfs

    async def test_fallback_holds_when_another_call_reorders_the_shared_list(self, truenas: Install) -> None:
        """A concurrent call may move ``zfs.snapshot.query`` first while this one waits for its -32601. This call
        must still fall back along its own order, not give up because ``pool.snapshot.query`` is now last."""
        from src.agent.tools import truenas as truenas_module

        def not_found_after_a_reorder(params: list[object]) -> Answer:
            truenas_module.SNAPSHOT_QUERY_METHODS[:] = ["zfs.snapshot.query", "pool.snapshot.query"]
            return METHOD_DOES_NOT_EXIST

        answers = _snapshot_answers({("pool", "tank"): 3535}, method="zfs.snapshot.query")
        answers["pool.snapshot.query"] = not_found_after_a_reorder
        truenas(answers)

        result = await truenas_snapshots.ainvoke({})

        assert "pool tank: 3535 snapshots" in result
        assert "unavailable" not in result

    async def test_truenas_27_uses_pool_snapshot_query_only(self, truenas: Install) -> None:
        fake = truenas(_snapshot_answers({("pool", "tank"): 7}))

        result = await truenas_snapshots.ainvoke({})

        assert "pool tank: 7 snapshots" in result
        assert "zfs.snapshot.query" not in fake.methods()

    async def test_no_snapshot_query_at_all_is_visible(self, truenas: Install) -> None:
        answers = _snapshot_answers()
        del answers["pool.snapshot.query"]
        truenas(answers)

        result = await truenas_snapshots.ainvoke({})

        assert "pool tank: unavailable: TrueNAS API error: zfs.snapshot.query: -32601 - Method does not exist" in result

    async def test_listing_that_is_not_a_list_is_visible(self, truenas: Install) -> None:
        truenas(_snapshot_answers(listing={"oops": 1}))

        result = await truenas_snapshots.ainvoke({"dataset": "tank/media", "list_snapshots": True})

        assert "Snapshots of tank/media: unavailable: unexpected TrueNAS response (expected a list)" in result


@pytest.mark.integration
class TestTruenasSystemStatus:
    async def test_full_system_status(self, truenas: Install) -> None:
        info = {
            "version": "25.04.2.6",
            "hostname": "truenas",
            "uptime_seconds": 864000.0,
            "system_product": "Supermicro",
            "physmem": 64 * 1024**3,
            "cores": 4,
            "loadavg": [0.5, 0.3, 0.2],
            "ecc_memory": False,
        }
        job = {"method": "pool.scrub", "state": "RUNNING", "progress": {"percent": 42, "description": "scrubbing"}}
        fake = truenas(
            {
                "system.info": info,
                "alert.list": [{"level": "WARNING", "formatted": "Pool 80% full", "dismissed": False}],
                "core.get_jobs": [job],
                "disk.query": [{"name": "sda", "model": "WDC", "serial": "ABC", "type": "HDD", "size": 8 * 1024**4}],
            }
        )

        result = await truenas_system_status.ainvoke({})

        assert "Version: 25.04.2.6" in result
        assert "10d 0h" in result
        assert "[WARNING] Pool 80% full" in result
        assert "pool.scrub (42% — scrubbing)" in result
        assert "sda: WDC (HDD" in result
        assert fake.params("core.get_jobs") == [[[["state", "=", "RUNNING"]]]]


@pytest.mark.integration
class TestTruenasApps:
    async def test_lists_apps(self, truenas: Install) -> None:
        truenas(
            {
                "app.query": [
                    {"name": "alloy", "state": "RUNNING", "human_version": "1.5.0"},
                    {"name": "disk-status-exporter", "state": "STOPPED", "version": "0.3.0"},
                ]
            }
        )

        result = await truenas_apps.ainvoke({})

        assert "2 app(s) (1 running, 1 stopped)" in result
        assert "+ alloy (RUNNING) v1.5.0" in result
        assert "- disk-status-exporter (STOPPED) v0.3.0" in result

    async def test_empty_apps(self, truenas: Install) -> None:
        truenas({"app.query": []})

        result = await truenas_apps.ainvoke({})

        assert "No apps found" in result


@pytest.mark.integration
class TestTruenasNotConfigured:
    @pytest.mark.parametrize(
        "tool", [truenas_pool_status, truenas_list_shares, truenas_snapshots, truenas_system_status, truenas_apps]
    )
    async def test_not_configured(self, truenas: Install, mock_settings: Any, tool: Any) -> None:
        mock_settings.truenas_url = ""
        fake = truenas()

        result = await tool.ainvoke({})

        assert "not configured" in result.lower()
        assert fake.connections == []


@pytest.mark.integration
class TestTruenasTlsOnly:
    """The API key goes only over TLS: a ws:// login revoked the key on 2026-11-11. The refusal comes before any
    connection is opened."""

    @pytest.mark.parametrize(
        "url", ["http://truenas.test", "ws://truenas.test", "WS://truenas.test", "truenas.test", "ftp://truenas.test"]
    )
    async def test_non_tls_url_refused_and_nothing_sent(self, truenas: Install, mock_settings: Any, url: str) -> None:
        mock_settings.truenas_url = url
        fake = truenas()

        result = await truenas_snapshots.ainvoke({})

        assert result == WSS_REQUIRED_MESSAGE
        assert fake.connections == []
        assert fake.requests == []

    @pytest.mark.parametrize(
        ("url", "endpoint"),
        [
            ("HTTPS://truenas.test", "wss://truenas.test/api/current"),
            ("wss://truenas.test:8443/", "wss://truenas.test:8443/api/current"),
        ],
    )
    async def test_tls_urls_connect_over_wss(
        self, truenas: Install, mock_settings: Any, url: str, endpoint: str
    ) -> None:
        mock_settings.truenas_url = url
        fake = truenas({"app.query": []})

        await truenas_apps.ainvoke({})

        assert [u for u, _, _ in fake.connections] == [endpoint]
