"""B5/B6 frozen 2.2.32 wheel acceptance; no product/service/build mutations."""
from __future__ import annotations

import ast
import base64
import csv
from email.parser import BytesParser
from collections import Counter
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib
import zipfile

# -I -S child explicitly loads dependencies without processing editable .pth files.
if __name__ == "__main__":
    sys.path[:0] = [sys.argv[2], *json.loads(sys.argv[4])]
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get("QT_COMPAT_SOURCE", REPO))
FROZEN_ACCEPTANCE = REPO / "tests" / "fixtures" / "runtime-2.2.32-acceptance.zip"
VERSION = "2.2.32"
WHEEL_SHA256 = "cfda669badef1499e0bfde5246016de97c8b3095b2a81f08fa0b7c6f0506b125"
WHEEL_NAME = f"xunjia_collector_runtime-{VERSION}-py3-none-any.whl"
DIST_INFO = f"xunjia_collector_runtime-{VERSION}.dist-info"
SOURCE_HASHES = {
    "relay/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "relay/protocol.py": "31f4f7c58ec49b9cbddc123d146f6525f990082bd266e5dee79f71b0f6039534",
    "relay/collector_bridge.py": "03c7108e6f810037643fb9cf6f7a25d0ee82351508817bc3242d538bdb365462",
    "relay/site_egress.py": "739a41f8c5f688efa90943b6a49569844d2cc4d620caf487c3168eb0291b780c",
    "relay/qtrade_native_port.py": "d7292788a41248fcf3bc5fd0afdb028810dcae98b6063ec42f31a78e2290b230",
    "server/__init__.py": "511397f2dd426c5b5e90c38faafa1c2bd431edcdf1ed352fe104f5d1edde5bec",
    "server/receiver_ledger.py": "d0ca7b8980dd691ed4ff4def0ac7732d6a8e4d82216f1184ab830bbcc42cecfb",
    "server/transports.py": "8bd4c4777c0fe4ad7e2da8e9a6791b8f0bb2c6a51a89d415b476e76f9e29c64f",
    "relay/file_gateway.py": "f54968527ce7e7745cb316c475266b8380acfebd05c10407f4934a9fa0bd3118",
    "server/file_gateway_transport.py": "609a82560464dfa36649cfdbb589a65686d311e24b8aeeedc3443b03f480d56c",
    "relay/file_gateway_connection.py": "5addf0c1454c5c9079af73604c24d91feb2e399acc24dc48e59c74ca387c8ead",
    "relay/gateway_paths.py": "e69a4c5175129f3cd139639e2a26b124ddaaf173ea0cf343b2740898621daef7",
    "relay/institution_codec.py": "b87bbe9c68db6e220ed91d8ecfb93d582025b266550dbbe7635e455fafc959d3",
    "relay/institution_directory.py": "7f28fd820c2ae5f6a736fa9f75e95faf364bd54e8d774710ced13cd6334e70e5",
    "relay/institution_archive.py": "acc2d9cb37c5f99af4384a82d83c9f2c032c3ba79336098c7b6e5914b6592a7a",
    "server/institution_transport.py": "a7c6cff3991e9ece67eae15f595b1648a24892d88e2ee0f51779b29f350f5a88",
    "relay/wechat_capture.py": "61adf113fe520fa6366fc854533213ff0ccdf2f4b79c643a5c52387abac2bf76",
    "server/wechat_capture_transport.py": "4a81cce6ffc2edc39aad566b0f806ffd726a82907795c1c2c8ff49f2ab8c1050"
}
TEST_HASHES = {
    "tests/conftest.py": "ca057f9b6bbffa8b4cf550918a34ecd51045ff30a603c1800883cef68ec24705",
    "tests/cutover/file_gateway_fakes.py": "0495e3281e7e6cddb11fa9b201aef5d24d9d6cafc34c1f6b25b8ca0dee6e163b",
    "tests/cutover/fixtures/media_218/generate.py": "91c9c789c27ec6ceeaa94930cd2b4de7f92e2c2b7131ec09ecca2676dfea2eb3",
    "tests/cutover/fixtures/media_218/ledger.sql": "454b972810e499517411a61cbf586d6d3e42fda98845fb23184c5da91c40b03f",
    "tests/cutover/fixtures/media_218/manifest.json": "e69706bf305bd1c76fb6d2a03d66f559480d588c56eaf718d125a02b97506901",
    "tests/cutover/test_collector_replica_retention_20261102.py": "09e9c11351f454a4a868b5ff6b72e96c8bacc16af676fe3da7427b0803c572c3",
    "tests/cutover/test_collector_replica_retention_boundaries_20261102.py": "9e72457f63e3877992569dce1d30e7022245a46bb3ef4c6e14434f1a8efadcbf",
    "tests/cutover/test_institution_path_contract.py": "144db27232cbd07e20a2ec5bfbcedf56ad24fd911576a2c814903fc54e995ae8",
    "tests/cutover/test_manifest_recovery_20261102.py": "2e047ac48a970a322dd7bc9195985eb2254d36c127cef9e92647b11630a4eac3",
    "tests/cutover/test_manifest_recovery_depth_20261102.py": "701b808ef5b463f75d3da24f78b9a674b076b6d12e3da18ff1c21827b0a243eb",
    "tests/cutover/test_replica_keyless_boundaries_20261102.py": "4fa6a4d495588aa6292a77038274c73dfc888e45eb3ef2c0abc2497b5032ce6a",
    "tests/cutover/test_replica_keyless_provenance_20261102.py": "ef4905cd0cafa6b4eed59c156a9b4fc10ead67836eb09a78c6a0c6dfbfaa58c7",
    "tests/cutover/test_replica_keyless_retention_20261102.py": "4e90fc8acf41f581ec123984ca05aba21d00d06608643841cadd28fc84c9ea47",
    "tests/cutover/test_replica_legacy_path_20261102.py": "bffa5597727a773a8fe92375533adfa0661baaac145c58da54658b580f6eadba",
    "tests/cutover/test_replica_live_pending_20261102.py": "096d20da98b0cea8e2e18a5886d874460fbed25a12de835b59dd0675cad94302",
    "tests/cutover/test_replica_media_recovery_boundaries_20261103.py": "860a98f29d0dd893bf020e20971e019631746044419ddde9ec10f106cf567248",
    "tests/cutover/test_replica_media_references_20261103.py": "87c2ebff0408db1ed03366946c0f2775da1156a8c5302057eb705434bc374bbe",
    "tests/cutover/test_replica_media_retry_progress_20261103.py": "828fb540ee4ec10773e3afe106e03440a831a5812699bc698fb9401cfe6f209b",
    "tests/cutover/test_retained_deadline_registration_20261103.py": "c33170d200eee286e77d1c2ee9725e0a18cedcff314c0e3695bf993c02288625",
    "tests/tls_material.py": "14fabe7e24f46162e53d5c6be1a0aff2359c24cfd7df3677f226474d81df294a"
}
EXPECTED_COUNTS = {
    "test_manifest_recovery_20261102.py": 21,
    "test_manifest_recovery_depth_20261102.py": 12,
    "test_collector_replica_retention_20261102.py": 15,
    "test_collector_replica_retention_boundaries_20261102.py": 26,
    "test_replica_legacy_path_20261102.py": 1,
    "test_replica_live_pending_20261102.py": 3,
    "test_replica_keyless_retention_20261102.py": 8,
    "test_replica_keyless_boundaries_20261102.py": 10,
    "test_replica_keyless_provenance_20261102.py": 8,
    "test_retained_deadline_registration_20261103.py": 8,
    "test_replica_media_references_20261103.py": 11,
    "test_replica_media_recovery_boundaries_20261103.py": 7,
    "test_replica_media_retry_progress_20261103.py": 1
}


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _wheel():
    wheel = SOURCE / "vendor" / WHEEL_NAME
    assert wheel.is_file(), f"Missing frozen B5/B6 wheel: {wheel}"
    return wheel


def _members(wheel):
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names)), "Duplicate wheel member"
        return {name: archive.read(name) for name in names}


def _assert_inventory(members):
    expected = set(SOURCE_HASHES) | {"server/_collector_build.py"} | {
        f"{DIST_INFO}/{name}" for name in ("METADATA", "WHEEL", "top_level.txt", "RECORD")
    }
    assert set(members) == expected, "Unexpected/missing wheel payload (config, webapp, credentials forbidden)"


def _assert_record(members):
    record_name = f"{DIST_INFO}/RECORD"
    rows = list(csv.reader(io.StringIO(members[record_name].decode())))
    assert all(len(row) == 3 for row in rows)
    assert len(rows) == len({row[0] for row in rows}), "Duplicate RECORD entry"
    assert {row[0] for row in rows} == set(members), "RECORD coverage mismatch"
    for name, digest, size in rows:
        if name == record_name:
            assert digest == size == "", "RECORD must not hash itself"
        else:
            wanted = base64.urlsafe_b64encode(hashlib.sha256(members[name]).digest()).rstrip(b"=").decode()
            assert digest == f"sha256={wanted}", f"RECORD digest mismatch: {name}"
            assert size == str(len(members[name])), f"RECORD size mismatch: {name}"


def _build_literals(members):
    tree = ast.parse(members["server/_collector_build.py"].decode())
    assert len(tree.body) == 2
    assert all(isinstance(node, ast.Assign) and len(node.targets) == 1
               and isinstance(node.targets[0], ast.Name) for node in tree.body)
    values = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body}
    assert values == {"VERSION": VERSION, "SOURCE_HASHES": SOURCE_HASHES}
    return values


def test_runtime_pin_and_vendor_are_one_exact_release():
    project = tomllib.loads((SOURCE / "pyproject.toml").read_text())
    runtime = [Requirement(dep) for dep in project["project"]["dependencies"]
               if canonicalize_name(Requirement(dep).name) == "xunjia-collector-runtime"]
    assert len(runtime) == 1
    assert str(runtime[0].specifier) == f"=={VERSION}"
    assert runtime[0].url is None and runtime[0].marker is None and not runtime[0].extras
    assert project["tool"]["uv"]["sources"]["xunjia-collector-runtime"] == {"path": f"vendor/{WHEEL_NAME}"}
    assert sorted(p.name for p in (SOURCE / "vendor").glob("xunjia*collector*runtime*.whl")) == [WHEEL_NAME]
    assert _wheel().stat().st_size < 200_000
    assert sha256(_wheel().read_bytes()) == WHEEL_SHA256


@pytest.mark.parametrize("name", ["requirements.in", "requirements.lock", "wheels.expected"])
def test_rootfs_inputs_pin_exact_version_and_artifact_hash(name):
    text = (SOURCE / "installer/rootfs" / name).read_text()
    entries = [line.strip() for line in text.replace("\\\n", " ").splitlines()
               if re.match(r"^xunjia[-_]collector[-_]runtime(?:[=\s]|$)", line)]
    assert len(entries) == 1, f"Runtime must have one entry in {name}"
    if name == "requirements.in":
        assert entries[0] == f"xunjia-collector-runtime=={VERSION}"
    elif name == "requirements.lock":
        assert entries[0].split() == [f"xunjia-collector-runtime=={VERSION}",
                                     f"--hash=sha256:{sha256(_wheel().read_bytes())}"]
    else:
        assert entries[0].split() == ["xunjia-collector-runtime", VERSION, WHEEL_NAME,
                                     sha256(_wheel().read_bytes())]


def test_wheel_contains_only_frozen_runtime_and_distribution_metadata():
    members = _members(_wheel())
    _assert_inventory(members)
    _build_literals(members)
    metadata = BytesParser().parsebytes(members[f"{DIST_INFO}/METADATA"])
    assert metadata.get_all("Name") == ["xunjia-collector-runtime"]
    assert metadata.get_all("Version") == [VERSION]
    assert metadata.get_all("Requires-Python") == [">=3.11"]
    requirements = metadata.get_all("Requires-Dist")
    assert len(requirements) == 2
    assert {str(Requirement(dep)) for dep in requirements} == {"cryptography>=50.0.2", "PyYAML>=6"}
    wheel_metadata = BytesParser().parsebytes(members[f"{DIST_INFO}/WHEEL"])
    assert wheel_metadata.get_all("Root-Is-Purelib") == ["true"]
    assert wheel_metadata.get_all("Tag") == ["py3-none-any"]
    assert members[f"{DIST_INFO}/top_level.txt"].decode().splitlines() == ["relay", "server"]


def test_record_covers_and_authenticates_every_member():
    _assert_record(_members(_wheel()))


@pytest.mark.parametrize("name", sorted(SOURCE_HASHES))
def test_packaged_source_matches_frozen_candidate(name):
    raw = _members(_wheel())[name]
    assert sha256(raw) == SOURCE_HASHES[name], f"Wheel differs from frozen shared source: {name}"


@pytest.mark.parametrize("case", ["changed_payload", "missing_member", "extra_config", "missing_record", "wrong_build_version"])
def test_acceptance_rejects_tampered_wheel_copy(case):
    members = _members(_wheel())
    _assert_inventory(members)
    _assert_record(members)
    _build_literals(members)
    if case == "changed_payload":
        members["relay/protocol.py"] += b"\n# altered\n"
        check = _assert_record
    elif case == "missing_member":
        del members["relay/protocol.py"]
        check = _assert_inventory
    elif case == "extra_config":
        members["config/customer.yaml"] = b"synthetic: true\n"
        check = _assert_inventory
    elif case == "missing_record":
        rows = list(csv.reader(io.StringIO(members[f"{DIST_INFO}/RECORD"].decode())))
        output = io.StringIO()
        csv.writer(output).writerows(row for row in rows if row[0] != "relay/protocol.py")
        members[f"{DIST_INFO}/RECORD"] = output.getvalue().encode()
        check = _assert_record
    else:
        members["server/_collector_build.py"] = members["server/_collector_build.py"].replace(VERSION.encode(), b"0.0.0")
        check = _build_literals
    with pytest.raises(AssertionError):
        check(members)


def _assert_runtime_origin(wheel):
    origins = {}
    for name, expected in SOURCE_HASHES.items():
        module_name = name.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
        module = importlib.import_module(module_name)
        filename = str(module.__file__)
        assert filename == f"{wheel}/{name}", f"Runtime escaped wheel: {module_name}: {filename}"
        assert sha256(module.__loader__.get_data(filename)) == expected
        origins[module_name] = {"file": filename, "sha256": expected}
    build = importlib.import_module("server._collector_build")
    assert build.VERSION == VERSION and build.SOURCE_HASHES == SOURCE_HASHES
    for name, module in tuple(sys.modules.items()):
        if name in ("relay", "server") or name.startswith(("relay.", "server.")):
            assert str(module.__file__).startswith(f"{wheel}/"), f"Foreign runtime module: {name}"
    for package in ("relay", "server"):
        assert list(sys.modules[package].__path__) == [f"{wheel}/{package}"]
    return origins


def _forbid_network():
    import socket
    def no_network(*args, **kwargs):
        raise AssertionError("B5/B6 wheel acceptance forbids real network")
    socket.socket.connect = no_network
    socket.socket.connect_ex = no_network
    socket.create_connection = no_network


def _verified_spawn_target(target, args, kwargs, wheel, report):
    """Audit the actual business child, without replacing its target or cases."""
    _forbid_network()
    before = _assert_runtime_origin(wheel)
    target(*args, **kwargs)
    assert before == _assert_runtime_origin(wheel), "Spawn child runtime origin changed"
    Path(report).write_text(json.dumps({
        "pid": os.getpid(), "ppid": os.getppid(),
        "target": f"{target.__module__}.{target.__name__}",
        "version": VERSION, "origins_before": before,
        "origins_after": _assert_runtime_origin(wheel),
    }, sort_keys=True))


def _staged_fixture_path(staged, name):
    """Keep upstream imports and fixture-relative data paths intact."""
    relative = Path(name)
    assert not relative.is_absolute() and ".." not in relative.parts
    return staged / relative


def _acceptance_members(archive_path):
    assert archive_path.is_file(), f"Missing frozen behavior test archive: {archive_path}"
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert len(names) == len(TEST_HASHES) and set(names) == set(TEST_HASHES), "Frozen behavior inventory mismatch"
        members = {name: archive.read(name) for name in names}
    for name, expected in TEST_HASHES.items():
        assert sha256(members[name]) == expected, f"Frozen shared test/fixture drift: {name}"
    return members


@pytest.mark.parametrize("change", ["altered", "extra", "missing"])
def test_frozen_behavior_archive_rejects_modified_inputs(tmp_path, change):
    members = _acceptance_members(FROZEN_ACCEPTANCE)
    name = next(iter(members))
    if change == "altered":
        members[name] += b"\n# altered\n"
    elif change == "extra":
        members["extra.py"] = b""
    else:
        del members[name]
    candidate = tmp_path / "changed.zip"
    with zipfile.ZipFile(candidate, "w") as archive:
        for path, raw in members.items():
            archive.writestr(path, raw)
    with pytest.raises(AssertionError, match="Frozen "):
        _acceptance_members(candidate)


def _wheel_probe():
    import multiprocessing.context
    wheel = Path(sys.argv[2]).resolve()
    staged = Path(sys.argv[3]).resolve()
    _forbid_network()
    assert not any(name in sys.modules for name in ("relay", "server"))
    before = _assert_runtime_origin(wheel)
    sys.path[1:1] = [str(staged), str(staged / "tests/cutover")]
    child_reports = []
    original_start = multiprocessing.context.SpawnProcess.start

    def start_with_origin_audit(process):
        # Keep the real spawn context, original target/args/IPC and all assertions.
        report = staged / f"spawn-origin-{len(child_reports)}.json"
        child_reports.append(report)
        process._args = (process._target, process._args, process._kwargs,
                         str(wheel), str(report))
        process._kwargs = {}
        process._target = _verified_spawn_target
        return original_start(process)

    class Results:
        def __init__(self):
            self.passed = Counter()
            self.bad = []

        def pytest_collection_finish(self, session):
            counts = Counter(Path(item.path).name for item in session.items)
            assert counts == EXPECTED_COUNTS, f"Frozen 131-case collection mismatch: {counts}"
            assert len({item.nodeid for item in session.items}) == 131

        def pytest_runtest_logreport(self, report):
            if report.failed or report.skipped:
                self.bad.append(report.nodeid)
            if report.when == "call" and report.passed:
                self.passed[Path(report.nodeid.split("::", 1)[0]).name] += 1

    result = Results()
    assert set(EXPECTED_COUNTS) <= {Path(name).name for name in TEST_HASHES}, "Missing frozen behavior test input"
    targets = [str(staged / "tests/cutover" / name) for name in EXPECTED_COUNTS]
    multiprocessing.context.SpawnProcess.start = start_with_origin_audit
    try:
        rc = pytest.main(["-q", "-s", "--tb=short", "-c", str(staged / "pytest.ini"),
                          "--confcutdir", str(staged), "--import-mode=importlib", *targets],
                         plugins=[result])
    finally:
        multiprocessing.context.SpawnProcess.start = original_start
    assert rc == 0 and result.passed == EXPECTED_COUNTS and not result.bad
    assert before == _assert_runtime_origin(wheel), "Runtime origin changed during shared behavior tests"
    for name, expected in TEST_HASHES.items():
        assert sha256(_staged_fixture_path(staged, name).read_bytes()) == expected
    assert len(child_reports) == 1, "Boundary gate must actually spawn its fresh business process"
    child = json.loads(child_reports[0].read_text())
    assert child["pid"] != os.getpid() and child["ppid"] == os.getpid()
    assert child["target"] == "tests.cutover.test_collector_replica_retention_boundaries_20261102._stale_process"
    assert child["version"] == VERSION
    assert child["origins_before"] == child["origins_after"] == before
    print("B6_WHEEL_CHILD_ORIGINS=" + json.dumps(child, sort_keys=True))
    print("B6_WHEEL_ORIGINS=" + json.dumps(before, sort_keys=True))
    print("B6_WHEEL_COUNTS=" + json.dumps(result.passed, sort_keys=True))
    print("B6_WHEEL_131_PASSED_B5_33_INCLUDED")


def _strict_path_probe():
    """Public behavior checks for opt-in strictness, using only actual wheel code."""
    wheel = Path(sys.argv[2]).resolve()
    staged = Path(sys.argv[3]).resolve()
    kind, scenario = sys.argv[5:7]
    _forbid_network()
    before_origins = _assert_runtime_origin(wheel)
    sys.path[1:1] = [str(staged), str(staged / "tests/cutover")]
    from relay.protocol import ProtocolError
    from test_collector_replica_retention_20261102 import local, event, START
    from test_collector_replica_retention_boundaries_20261102 import receiver, reopened, scope, snapshot

    real_root = staged / "real-data"
    real_root.mkdir()
    configured_root = staged / "configured-data"
    if scenario == "symlink_opt_in":
        configured_root.symlink_to(real_root, target_is_directory=True)
    else:
        configured_root.mkdir()
    fixture = local.__wrapped__(configured_root)
    port = fixture.port
    obj = port.store if kind == "transport" else receiver(fixture)

    def operate(target, transport):
        if kind == "transport":
            return transport.queue_event(event())
        return target.stage_out(event(direction="out", role="human"), 1)

    operate(obj, port)
    other = None
    other_port = None
    if scenario == "other_instance_opt_in":
        other_port = reopened(fixture)
        other = other_port.store if kind == "transport" else receiver(fixture)
        operate(other, other_port)  # A prior default read must not cache a permanent opt-out.

    def opt_in():
        return obj.scrub_replica_bodies(owner_scope=scope(obj),
            source_deadlines={"event:event-one": START + 100}, now=START, limit=100)

    if scenario == "symlink_opt_in":
        before = snapshot(obj.path)
        with pytest.raises(ProtocolError, match="^REPLICA_PATH_IDENTITY_CHANGED$"):
            opt_in()
        assert snapshot(obj.path) == before, "Rejected opt-in changed body/control/policy state"
    else:
        opt_in()
        displaced = staged / "displaced-data"
        configured_root.rename(displaced)
        configured_root.symlink_to(displaced, target_is_directory=True)
        actual_db = displaced / obj.path.name
        before = snapshot(actual_db)
        with pytest.raises(ProtocolError, match="^REPLICA_PATH_IDENTITY_CHANGED$"):
            operate(other if other is not None else obj,
                    other_port if other_port is not None else port)
        assert snapshot(actual_db) == before, "Rejected path replacement mutated the retired owner DB"
    assert _assert_runtime_origin(wheel) == before_origins
    print("B6_STRICT_PATH_CHECK=" + json.dumps({
        "kind": kind, "scenario": scenario, "version": VERSION,
        "origins_before": before_origins, "origins_after": _assert_runtime_origin(wheel),
        "result": "PASS",
    }, sort_keys=True))


def _run_isolated_wheel_probe(tmp_path, mode, *extra):
    wheel = _wheel().resolve()
    staged = tmp_path / "frozen-tests"
    staged.mkdir()
    for name, raw in _acceptance_members(FROZEN_ACCEPTANCE).items():
        target = _staged_fixture_path(staged, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    for package in ("tests", "tests/cutover"):
        (staged / package / "__init__.py").touch()
    (staged / "pytest.ini").write_text("[pytest]\n")
    # Hostile package candidates also prove ordinary site-packages cannot win.
    shadow = tmp_path / "old-site-packages"
    for package in ("relay", "server"):
        path = shadow / package
        path.mkdir(parents=True)
        (path / "__init__.py").write_text("raise AssertionError('shadow runtime imported')\n")
    sites = [str(shadow), *[p for p in sys.path if p.endswith("site-packages")]]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    env.pop("PYTHONPATH", None)
    process = subprocess.run(
        [sys.executable, "-I", "-S", str(Path(__file__).resolve()), mode,
         str(wheel), str(staged), json.dumps(sites), *extra],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env=env,
    )
    print(process.stdout)
    assert process.returncode == 0, process.stdout[-6000:] + process.stderr[-6000:]
    return process.stdout


def test_frozen_131_behavior_gates_run_from_wheel_without_source_shadowing(tmp_path):
    output = _run_isolated_wheel_probe(tmp_path, "--wheel-probe")
    assert "131 passed" in output and "B6_WHEEL_131_PASSED_B5_33_INCLUDED" in output
    assert "B6_WHEEL_ORIGINS=" in output
    assert "B6_WHEEL_CHILD_ORIGINS=" in output


@pytest.mark.parametrize("kind", ["transport", "receiver"])
@pytest.mark.parametrize("scenario", ["symlink_opt_in", "activated_path_swap", "other_instance_opt_in"])
def test_opt_in_keeps_strict_path_boundaries_in_actual_wheel(tmp_path, kind, scenario):
    output = _run_isolated_wheel_probe(tmp_path, "--strict-path-probe", kind, scenario)
    record = json.loads(next(line.split("=", 1)[1] for line in output.splitlines()
                             if line.startswith("B6_STRICT_PATH_CHECK=")))
    assert (record["kind"], record["scenario"], record["version"], record["result"]) == (
        kind, scenario, VERSION, "PASS")


if __name__ == "__main__":
    if sys.argv[1] == "--wheel-probe":
        _wheel_probe()
    else:
        assert sys.argv[1] == "--strict-path-probe"
        _strict_path_probe()

