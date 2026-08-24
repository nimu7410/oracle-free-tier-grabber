"""Self-check for the two-phase grab/grow logic. Run: python test_launch.py"""
import os, types

for k, v in dict(SLEEP_SECONDS="0", STEP_OCPUS="1", STEP_MEM="6", TARGET_OCPUS="2",
                 TARGET_MEM="12", MAX_ATTEMPTS="0",
                 SSH_PUB_KEY_PATH="ssh-key-2026-08-24.key.pub").items():
    os.environ.setdefault(k, v)   # CI supplies its own ssh.pub path

import oci
import launch

FDS = ["FD-1", "FD-2", "FD-3"]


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
    """In-memory OCI compute.

    launch_fails / probe_fails / start_fails say how many of each call raise a
    capacity error before succeeding.
    """
    def __init__(self, instance=None, launch_fails=0, probe_fails=0,
                 start_fails=0, terminate_fails=0, probes=()):
        self.instances = {}
        if instance:
            self.instances[instance.id] = instance
        for p in probes:
            self.instances[p.id] = p
        self.main = instance
        self.launch_fails, self.probe_fails = launch_fails, probe_fails
        self.start_fails, self.terminate_fails = start_fails, terminate_fails
        self.launch_calls = self.probe_calls = 0
        self.start_calls = self.terminate_calls = 0
        self.shapes, self.fds, self.probe_fds, self.actions = [], [], [], []
        self._n = 0

    # --- reads ---
    def list_instances(self, c):
        return Resp([i for i in self.instances.values()])

    def get_instance(self, iid):
        return Resp(self.instances[iid])

    def list_vnic_attachments(self, c, instance_id=None):
        return Resp([types.SimpleNamespace(vnic_id="v1")])

    # --- writes ---
    def launch_instance(self, details):
        name = details.display_name
        if name == launch.PROBE_NAME:
            self.probe_calls += 1
            self.probe_fds.append(details.fault_domain)
            if self.probe_calls <= self.probe_fails:
                raise svc_err(500)
        else:
            self.launch_calls += 1
            self.fds.append(details.fault_domain)
            if self.launch_calls <= self.launch_fails:
                raise svc_err(500)
        self._n += 1
        o = inst(iid=f"{name}-{self._n}", name=name,
                 ocpus=int(details.shape_config.ocpus),
                 mem=int(details.shape_config.memory_in_gbs))
        self.instances[o.id] = o
        if name != launch.PROBE_NAME:
            self.main = o
        return Resp(o)

    def terminate_instance(self, iid, preserve_boot_volume=None):
        self.terminate_calls += 1
        if self.terminate_calls <= self.terminate_fails:
            raise svc_err(409, code="Conflict", message="still provisioning")
        self.instances[iid].lifecycle_state = "TERMINATED"

    def update_instance(self, iid, details):
        sc = details.shape_config
        self.shapes.append((int(sc.ocpus), int(sc.memory_in_gbs)))
        self.instances[iid].shape_config = types.SimpleNamespace(
            ocpus=sc.ocpus, memory_in_gbs=sc.memory_in_gbs)

    def instance_action(self, iid, action):
        self.actions.append(action)
        if action == "SOFTSTOP":
            self.instances[iid].lifecycle_state = "STOPPED"
        elif action == "START":
            self.start_calls += 1
            if self.start_calls <= self.start_fails:
                raise svc_err(500)
            self.instances[iid].lifecycle_state = "RUNNING"


class FakeNetwork:
    def get_vnic(self, vid): return Resp(types.SimpleNamespace(public_ip="1.2.3.4"))


def use(c):
    launch.compute, launch.network = c, FakeNetwork()
    launch.wait_state = lambda iid, state, secs=1200: (
        setattr(c.instances[iid], "lifecycle_state", state), c.instances[iid])[1]
    launch.MAX_ATTEMPTS = 0
    launch.KEEP_STOPPED = False
    return c


def live(c, name):
    return [i for i in c.instances.values()
            if i.display_name == name and i.lifecycle_state not in launch.DEAD]


# --------------------------------------------------------------------------

def test_find_instance_ignores_dead_and_other_names():
    c = use(FakeCompute(inst(state="TERMINATED")))
    assert launch.find_instance() is None, "terminated instance must not count"
    c.instances.clear(); c.instances["x"] = inst(iid="x", name="other")
    assert launch.find_instance() is None, "other names must not match"
    c.instances.clear(); c.instances["i1"] = inst()
    assert launch.find_instance().id == "i1"


def test_grab_retries_past_capacity_and_rotates_fault_domains():
    c = use(FakeCompute(launch_fails=2))
    got = launch.grab("AD-1", FDS, "img", "sub")
    assert c.launch_calls == 3, c.launch_calls
    assert len(set(c.fds)) == 3, f"fault domains not rotated: {c.fds}"
    assert (int(got.shape_config.ocpus), int(got.shape_config.memory_in_gbs)) == (1, 6)
    assert got.lifecycle_state == "RUNNING", "phase 1 must leave it running"


def test_grab_gives_up_at_max_attempts():
    c = use(FakeCompute(launch_fails=99))
    launch.MAX_ATTEMPTS = 4
    assert launch.grab("AD-1", FDS, "img", "sub") is None
    assert c.launch_calls == 4, c.launch_calls


def test_probe_is_always_terminated_and_reports_true():
    c = use(FakeCompute(inst()))
    assert launch.probe("AD-1", "FD-1", "img", "sub") is True
    assert c.terminate_calls == 1
    assert live(c, launch.PROBE_NAME) == [], "probe must not be left running"


def test_probe_false_when_no_capacity_and_creates_nothing():
    c = use(FakeCompute(inst(), probe_fails=99))
    assert launch.probe("AD-1", "FD-1", "img", "sub") is False
    assert c.terminate_calls == 0
    assert live(c, launch.PROBE_NAME) == []


def test_probe_that_cannot_be_terminated_reports_false():
    """A probe we can't kill eats the quota the resize needs - don't proceed."""
    c = use(FakeCompute(inst(), terminate_fails=1))
    assert launch.probe("AD-1", "FD-1", "img", "sub") is False


def test_grow_never_touches_the_instance_while_capacity_is_absent():
    c = use(FakeCompute(inst(ocpus=1, mem=6), probe_fails=99))
    launch.MAX_ATTEMPTS = 3
    got = launch.grow(c.main, "AD-1", FDS, "img", "sub")
    assert c.actions == [], f"held instance must be untouched: {c.actions}"
    assert c.shapes == [], f"shape must not change: {c.shapes}"
    assert got.lifecycle_state == "RUNNING"
    assert len(set(c.probe_fds)) == 3, f"probe should rotate FDs: {c.probe_fds}"


def test_grow_resizes_once_a_slice_frees_up():
    c = use(FakeCompute(inst(ocpus=1, mem=6), probe_fails=2))
    got = launch.grow(c.main, "AD-1", FDS, "img", "sub")
    assert c.probe_calls == 3, c.probe_calls
    assert c.shapes[-1] == (2, 12), c.shapes
    assert (int(got.shape_config.ocpus), int(got.shape_config.memory_in_gbs)) == (2, 12)
    assert got.lifecycle_state == "RUNNING"
    assert live(c, launch.PROBE_NAME) == []


def test_resize_losing_the_race_reverts_and_restarts():
    """Probe said yes but someone took it first - we must end back at 1/6 up."""
    c = use(FakeCompute(inst(ocpus=1, mem=6), start_fails=1))
    got = launch.resize(c.main, 2, 12, (1, 6))
    assert c.shapes == [(2, 12), (1, 6)], c.shapes
    assert (int(got.shape_config.ocpus), int(got.shape_config.memory_in_gbs)) == (1, 6)
    assert got.lifecycle_state == "RUNNING", "must be restarted after revert"


def test_grow_keeps_retrying_after_a_lost_race():
    c = use(FakeCompute(inst(ocpus=1, mem=6), start_fails=1))
    launch.MAX_ATTEMPTS = 4
    got = launch.grow(c.main, "AD-1", FDS, "img", "sub")
    assert (2, 12) in c.shapes and c.shapes[-1] == (2, 12), c.shapes
    assert (int(got.shape_config.ocpus), int(got.shape_config.memory_in_gbs)) == (2, 12)


def test_cleanup_removes_stale_probes():
    stale = inst(iid="p-old", name="free-a1-probe")
    c = use(FakeCompute(inst(), probes=[stale]))
    launch.cleanup_probes()
    assert stale.lifecycle_state == "TERMINATED"
    assert live(c, launch.PROBE_NAME) == []


def test_report_writes_outputs(tmp="_out.txt"):
    for ocpus, mem, expected in ((2, 12, "done=true"), (1, 6, "done=false")):
        c = use(FakeCompute(inst(ocpus=ocpus, mem=mem)))
        os.environ["GITHUB_OUTPUT"] = tmp
        try:
            launch.report(c.main)
            body = open(tmp).read()
            assert expected in body, body
            assert f"ocpus={ocpus}" in body and "public_ip=1.2.3.4" in body, body
        finally:
            os.environ.pop("GITHUB_OUTPUT", None)
            os.path.exists(tmp) and os.remove(tmp)


def test_keep_stopped_stops_after_reporting():
    c = use(FakeCompute(inst(ocpus=2, mem=12)))
    launch.KEEP_STOPPED = True
    try:
        launch.report(c.main)
        assert c.main.lifecycle_state == "STOPPED"
    finally:
        launch.KEEP_STOPPED = False


def test_capacity_error_detection():
    assert launch.is_capacity_error(svc_err(500))
    assert launch.is_capacity_error(svc_err(400, message="Out of host capacity"))
    assert not launch.is_capacity_error(
        svc_err(401, code="NotAuthenticated", message="bad key"))


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"\n{len(tests)} passed")
