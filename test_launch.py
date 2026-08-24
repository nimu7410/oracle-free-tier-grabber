"""Self-check for the two-phase grab/grow logic. Run: python test_launch.py"""
import os, sys, types

for k, v in dict(SLEEP_SECONDS="0", STEP_OCPUS="1", STEP_MEM="6", TARGET_OCPUS="2",
                 TARGET_MEM="12", MAX_ATTEMPTS="0",
                 SSH_PUB_KEY_PATH="ssh-key-2026-08-24.key.pub").items():
    os.environ.setdefault(k, v)   # CI supplies its own ssh.pub path

import oci
import launch


def svc_err(status, code="InternalError", message="Out of host capacity."):
    return oci.exceptions.ServiceError(status, code, {}, message)


class Resp:
    def __init__(self, data): self.data = data


def inst(iid="i1", name="free-a1", state="RUNNING", ocpus=1, mem=6):
    o = types.SimpleNamespace()
    o.id, o.display_name, o.lifecycle_state = iid, name, state
    o.shape_config = types.SimpleNamespace(ocpus=ocpus, memory_in_gbs=mem)
    return o


class FakeCompute:
    """Tracks shape/state; `fail` scripts errors per (action, nth-call)."""
    def __init__(self, instance=None, launch_fails=0, start_fails=0):
        self.i = instance
        self.launch_fails, self.start_fails = launch_fails, start_fails
        self.launch_calls, self.start_calls = 0, 0
        self.shapes, self.fds = [], []

    def list_instances(self, c): return Resp([self.i] if self.i else [])
    def get_instance(self, iid): return Resp(self.i)
    def list_vnic_attachments(self, c, instance_id=None):
        return Resp([types.SimpleNamespace(vnic_id="v1")])

    def launch_instance(self, details):
        self.launch_calls += 1
        self.fds.append(details.fault_domain)
        if self.launch_calls <= self.launch_fails:
            raise svc_err(500)
        self.i = inst(ocpus=int(details.shape_config.ocpus),
                      mem=int(details.shape_config.memory_in_gbs))
        return Resp(self.i)

    def update_instance(self, iid, details):
        sc = details.shape_config
        self.shapes.append((int(sc.ocpus), int(sc.memory_in_gbs)))
        self.i.shape_config = types.SimpleNamespace(
            ocpus=sc.ocpus, memory_in_gbs=sc.memory_in_gbs)

    def instance_action(self, iid, action):
        if action == "SOFTSTOP":
            self.i.lifecycle_state = "STOPPED"
        elif action == "START":
            self.start_calls += 1
            if self.start_calls <= self.start_fails:
                raise svc_err(500)
            self.i.lifecycle_state = "RUNNING"


class FakeNetwork:
    def get_vnic(self, vid): return Resp(types.SimpleNamespace(public_ip="1.2.3.4"))


def use(compute, network=None):
    launch.compute = compute
    launch.network = network or FakeNetwork()
    launch.wait_state = lambda iid, state, secs=1200: (
        setattr(compute.i, "lifecycle_state", state), compute.i)[1]
    launch.ensure_network = lambda: "subnet1"
    launch.find_image = lambda: "image1"


FDS = ["FD-1", "FD-2", "FD-3"]


def test_find_instance_ignores_dead_and_other_names():
    c = FakeCompute(inst(state="TERMINATED")); use(c)
    assert launch.find_instance() is None, "terminated instance must not count"
    c.i = inst(name="something-else")
    assert launch.find_instance() is None, "other names must not match"
    c.i = inst()
    assert launch.find_instance().id == "i1"


def test_grab_retries_past_capacity_and_rotates_fault_domains():
    c = FakeCompute(launch_fails=2); use(c)
    launch.MAX_ATTEMPTS = 0
    got = launch.grab("AD-1", FDS)
    assert c.launch_calls == 3, c.launch_calls
    assert len(set(c.fds)) == 3, f"fault domains not rotated: {c.fds}"
    assert (int(got.shape_config.ocpus), int(got.shape_config.memory_in_gbs)) == (1, 6)


def test_grab_gives_up_at_max_attempts():
    c = FakeCompute(launch_fails=99); use(c)
    launch.MAX_ATTEMPTS = 4
    assert launch.grab("AD-1", FDS) is None
    assert c.launch_calls == 4, c.launch_calls
    launch.MAX_ATTEMPTS = 0


def test_grow_reverts_shape_when_capacity_missing_then_succeeds():
    c = FakeCompute(inst(ocpus=1, mem=6), start_fails=1); use(c)
    launch.MAX_ATTEMPTS = 0
    got = launch.grow(c.i)
    # first try goes up, fails, comes back down; second try sticks
    assert (2, 12) in c.shapes and (1, 6) in c.shapes, c.shapes
    assert c.shapes.index((2, 12)) < c.shapes.index((1, 6)), "must revert after failing"
    assert c.shapes[-1] == (2, 12), f"should end at target: {c.shapes}"
    assert (int(got.shape_config.ocpus), int(got.shape_config.memory_in_gbs)) == (2, 12)
    assert got.lifecycle_state == "RUNNING"


def test_grow_never_leaves_instance_shrunk_when_out_of_attempts():
    c = FakeCompute(inst(ocpus=1, mem=6), start_fails=99); use(c)
    launch.MAX_ATTEMPTS = 3
    got = launch.grow(c.i)
    assert c.shapes[-1] == (1, 6), f"must end back at the size we hold: {c.shapes}"
    assert (int(got.shape_config.ocpus), int(got.shape_config.memory_in_gbs)) == (1, 6)
    launch.MAX_ATTEMPTS = 0


def test_report_writes_outputs(tmp="_out.txt"):
    c = FakeCompute(inst(ocpus=2, mem=12)); use(c)
    os.environ["GITHUB_OUTPUT"] = tmp
    try:
        launch.report(c.i)
        body = open(tmp).read()
        assert "ocpus=2" in body and "public_ip=1.2.3.4" in body and "done=true" in body, body
    finally:
        os.environ.pop("GITHUB_OUTPUT", None)
        os.path.exists(tmp) and os.remove(tmp)

    c = FakeCompute(inst(ocpus=1, mem=6)); use(c)
    os.environ["GITHUB_OUTPUT"] = tmp
    try:
        launch.report(c.i)
        assert "done=false" in open(tmp).read()
    finally:
        os.environ.pop("GITHUB_OUTPUT", None)
        os.path.exists(tmp) and os.remove(tmp)


def test_keep_stopped_stops_after_reporting():
    c = FakeCompute(inst(ocpus=2, mem=12, state="RUNNING")); use(c)
    launch.KEEP_STOPPED = True
    try:
        launch.report(c.i)
        assert c.i.lifecycle_state == "STOPPED"
    finally:
        launch.KEEP_STOPPED = False


def test_capacity_error_detection():
    assert launch.is_capacity_error(svc_err(500))
    assert launch.is_capacity_error(svc_err(400, message="Out of host capacity"))
    assert not launch.is_capacity_error(svc_err(401, code="NotAuthenticated", message="bad key"))


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"\n{len(tests)} passed")
