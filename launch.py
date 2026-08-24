#!/usr/bin/env python3
"""Grab an OCI Always-Free A1.Flex instance in steps.

Phase 1: no instance yet    -> launch at STEP size (1 OCPU / 6 GB) and leave it
         running, because a stopped A1 does not reserve its cores.
Phase 2: instance too small -> wait until a *second* STEP-sized slice is
         actually available, then stop / resize / start the one we hold.

Two instances can't be merged, so growing the one we hold is the only way OCI
supports "add another 1/6 to it".

The wait in phase 2 is a throwaway probe instance rather than a blind
stop-resize-start: stopping a healthy instance to find out there is no capacity
can leave us unable to start it again. The probe is launched, immediately
terminated, and only a successful probe triggers the real resize.
"""
import logging, os, sys, time, oci

# ---- what we want -----------------------------------------------------------
AD_INDEX      = 0                       # AD-1
SHAPE         = "VM.Standard.A1.Flex"
STEP_OCPUS    = int(os.environ.get("STEP_OCPUS", "1"))
STEP_MEM      = int(os.environ.get("STEP_MEM", "6"))
TARGET_OCPUS  = int(os.environ.get("TARGET_OCPUS", "2"))
TARGET_MEM    = int(os.environ.get("TARGET_MEM", "12"))
BOOT_GB       = 50
OS_NAME       = "Canonical Ubuntu"
OS_VERSION    = "24.04 Minimal aarch64"
DISPLAY_NAME  = os.environ.get("DISPLAY_NAME", "free-a1")
PROBE_NAME    = DISPLAY_NAME + "-probe"
SSH_PUB_KEY   = os.environ.get("SSH_PUB_KEY_PATH", "ssh-key-2026-08-24.key.pub")
SLEEP_SECONDS = int(os.environ.get("SLEEP_SECONDS", "90"))
MAX_ATTEMPTS  = int(os.environ.get("MAX_ATTEMPTS", "0"))   # 0 = forever
# A stopped A1 does NOT reserve its cores, so we keep it running by default.
KEEP_STOPPED  = os.environ.get("KEEP_STOPPED", "0") == "1"
# -----------------------------------------------------------------------------

DEAD = ("TERMINATED", "TERMINATING")

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s",
                    datefmt="%H:%M:%S",
                    handlers=[logging.FileHandler("launch.log", encoding="utf-8"),
                              logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)


def load_config():
    """Use OCI_* env vars when present (CI), otherwise ~/.oci/config."""
    if not os.environ.get("OCI_USER"):
        return oci.config.from_file()
    return {
        "user":        os.environ["OCI_USER"],
        "fingerprint": os.environ["OCI_FINGERPRINT"],
        "tenancy":     os.environ["OCI_TENANCY"],
        "region":      os.environ["OCI_REGION"],
        "key_content": os.environ["OCI_KEY"],
    }


cfg         = load_config()
compute     = oci.core.ComputeClient(cfg)
network     = oci.core.VirtualNetworkClient(cfg)
identity    = oci.identity.IdentityClient(cfg)
compartment = cfg["tenancy"]


def is_capacity_error(e):
    """OCI reports 'out of host capacity' as a 500 InternalError."""
    return e.status == 500 or "capacity" in (e.message or "").lower()


def ensure_network():
    """Return a subnet OCID, creating a VCN/subnet/gateway/route if none exists."""
    for vcn in network.list_vcns(compartment).data:
        subnets = network.list_subnets(compartment, vcn_id=vcn.id).data
        if subnets:
            log.info("using existing subnet %s", subnets[0].display_name)
            return subnets[0].id

    log.info("no VCN found - creating one")
    vcn = network.create_vcn(oci.core.models.CreateVcnDetails(
        compartment_id=compartment, cidr_block="10.0.0.0/16",
        display_name="free-vcn", dns_label="freevcn")).data
    oci.wait_until(network, network.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")

    ig = network.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
        compartment_id=compartment, vcn_id=vcn.id,
        is_enabled=True, display_name="free-ig")).data

    network.update_route_table(vcn.default_route_table_id,
        oci.core.models.UpdateRouteTableDetails(route_rules=[
            oci.core.models.RouteRule(destination="0.0.0.0/0",
                                      destination_type="CIDR_BLOCK",
                                      network_entity_id=ig.id)]))

    # open SSH inbound on the default security list
    sl = network.get_security_list(vcn.default_security_list_id).data
    rules = list(sl.ingress_security_rules)
    rules.append(oci.core.models.IngressSecurityRule(
        protocol="6", source="0.0.0.0/0",
        tcp_options=oci.core.models.TcpOptions(
            destination_port_range=oci.core.models.PortRange(min=22, max=22))))
    network.update_security_list(sl.id,
        oci.core.models.UpdateSecurityListDetails(ingress_security_rules=rules))

    subnet = network.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=compartment, vcn_id=vcn.id, cidr_block="10.0.0.0/24",
        display_name="free-subnet", dns_label="freesubnet")).data
    oci.wait_until(network, network.get_subnet(subnet.id), "lifecycle_state", "AVAILABLE")
    log.info("created subnet %s", subnet.id)
    return subnet.id


def find_image():
    images = compute.list_images(compartment, operating_system=OS_NAME,
                                 operating_system_version=OS_VERSION,
                                 shape=SHAPE, sort_by="TIMECREATED").data
    if not images:
        sys.exit(f"no image matching {OS_NAME} {OS_VERSION} for {SHAPE}")
    log.info("image: %s", images[0].display_name)
    return images[0].id


def live_instances(name):
    return [i for i in compute.list_instances(compartment).data
            if i.display_name == name and i.lifecycle_state not in DEAD]


def find_instance():
    """Our instance, or None. Terminated ones don't count."""
    found = live_instances(DISPLAY_NAME)
    return found[0] if found else None


def wait_state(iid, state, secs=1200):
    return oci.wait_until(compute, compute.get_instance(iid), "lifecycle_state",
                          state, max_wait_seconds=secs).data


def set_shape(iid, ocpus, mem):
    compute.update_instance(iid, oci.core.models.UpdateInstanceDetails(
        shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem)))


def terminate(iid):
    """Kill an instance and its boot volume. Never raises."""
    try:
        compute.terminate_instance(iid, preserve_boot_volume=False)
        return True
    except oci.exceptions.ServiceError as e:
        log.error("terminate %s failed: %s - %s", iid, e.status, e.message)
        return False


def cleanup_probes():
    """Drop probe instances a previous run may have left behind.

    A leaked probe eats the very quota we need for the resize, so this runs
    before anything else.
    """
    for p in live_instances(PROBE_NAME):
        log.info("cleaning up stale probe %s", p.id)
        terminate(p.id)


def public_ip(iid):
    for va in compute.list_vnic_attachments(compartment, instance_id=iid).data:
        ip = network.get_vnic(va.vnic_id).data.public_ip
        if ip:
            return ip
    return None


def build_launch_details(ad, name, ocpus, mem, image_id, subnet_id):
    return oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment,
        availability_domain=ad,
        display_name=name,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id, boot_volume_size_in_gbs=BOOT_GB),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": open(SSH_PUB_KEY).read()},
    )


def report(inst):
    """Write the result out for the workflow, then leave it as asked."""
    cores = int(inst.shape_config.ocpus)
    mem = int(inst.shape_config.memory_in_gbs)
    ip = public_ip(inst.id)
    log.info("HAVE %d OCPU / %d GB - %s", cores, mem, ip or "(no public ip)")

    if KEEP_STOPPED and inst.lifecycle_state == "RUNNING":
        log.info("stopping as requested (KEEP_STOPPED=1)")
        compute.instance_action(inst.id, "SOFTSTOP")
        wait_state(inst.id, "STOPPED")

    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            print(f"## Instance at {cores} OCPU / {mem} GB", file=f)
            print("", file=f)
            print(f"`ssh -i ssh-key ubuntu@{ip}`" if ip else "no public IP yet", file=f)
    if out := os.environ.get("GITHUB_OUTPUT"):
        with open(out, "a", encoding="utf-8") as f:
            print(f"ocpus={cores}", file=f)
            print(f"public_ip={ip or ''}", file=f)
            print(f"done={'true' if cores >= TARGET_OCPUS else 'false'}", file=f)


def grab(ad, fds, image_id, subnet_id):
    """Phase 1 - launch a STEP-sized instance, retrying past capacity errors."""
    details = build_launch_details(ad, DISPLAY_NAME, STEP_OCPUS, STEP_MEM,
                                   image_id, subnet_id)
    attempt = 0
    while True:
        attempt += 1
        details.fault_domain = fds[attempt % len(fds)]
        try:
            inst = compute.launch_instance(details).data
            log.info("LAUNCHED %d OCPU / %d GB on attempt %d",
                     STEP_OCPUS, STEP_MEM, attempt)
            return wait_state(inst.id, "RUNNING")
        except oci.exceptions.ServiceError as e:
            if e.status == 429:
                log.info("attempt %d: rate limited, backing off", attempt)
                time.sleep(SLEEP_SECONDS * 3)
            elif is_capacity_error(e):
                log.info("attempt %d: out of host capacity", attempt)
            elif e.status in (400, 401, 404):
                log.error("fatal: %s %s - %s", e.status, e.code, e.message)
                sys.exit(1)
            else:
                log.info("attempt %d: %s %s - %s", attempt, e.status, e.code, e.message)
        if MAX_ATTEMPTS and attempt >= MAX_ATTEMPTS:
            log.info("stopping after %d attempt(s)", attempt)
            return None
        time.sleep(SLEEP_SECONDS)


def probe(ad, fd, image_id, subnet_id):
    """Is another STEP-sized slice free right now?

    Launches a throwaway instance and terminates it immediately. Returns True
    only if the launch succeeded - which is the one reliable signal that the
    capacity for the resize exists. The instance we already hold is never
    touched here.
    """
    details = build_launch_details(ad, PROBE_NAME, STEP_OCPUS, STEP_MEM,
                                   image_id, subnet_id)
    details.fault_domain = fd
    try:
        p = compute.launch_instance(details).data
    except oci.exceptions.ServiceError as e:
        if e.status == 429:
            time.sleep(SLEEP_SECONDS * 3)
        elif not is_capacity_error(e):
            log.info("probe: %s %s - %s", e.status, e.code, e.message)
        return False

    log.info("probe succeeded - capacity is free right now")
    if not terminate(p.id):
        # a probe we can't kill blocks the resize; try once more next round
        return False
    return True


def resize(inst, ocpus, mem, fallback):
    """Stop -> change shape -> start. Reverts to `fallback` if the start fails.

    The start is what actually proves the capacity, so a failure there has to
    put the shape back to the size we know works, or we end up holding nothing.
    """
    have_ocpus, have_mem = fallback
    try:
        inst = compute.get_instance(inst.id).data
        if inst.lifecycle_state == "RUNNING":
            compute.instance_action(inst.id, "SOFTSTOP")
        if inst.lifecycle_state != "STOPPED":
            inst = wait_state(inst.id, "STOPPED")

        set_shape(inst.id, ocpus, mem)
        compute.instance_action(inst.id, "START")
        inst = wait_state(inst.id, "RUNNING")
        log.info("RESIZED to %d OCPU / %d GB", ocpus, mem)
        return inst

    except oci.exceptions.ServiceError as e:
        if is_capacity_error(e):
            log.info("resize lost the race - reverting to %d/%d", have_ocpus, have_mem)
        else:
            log.info("resize failed: %s %s - %s", e.status, e.code, e.message)

        try:
            set_shape(inst.id, have_ocpus, have_mem)
            cur = compute.get_instance(inst.id).data
            if cur.lifecycle_state == "STOPPED" and not KEEP_STOPPED:
                compute.instance_action(inst.id, "START")
                cur = wait_state(inst.id, "RUNNING")
            return cur
        except oci.exceptions.ServiceError as re:
            log.error("revert failed: %s - %s", re.status, re.message)
            return compute.get_instance(inst.id).data


def grow(inst, ad, fds, image_id, subnet_id):
    """Phase 2 - wait for a free slice, then resize the instance we hold."""
    fallback = (int(inst.shape_config.ocpus), int(inst.shape_config.memory_in_gbs))
    log.info("have %d OCPU / %d GB, want %d OCPU / %d GB - probing for the rest",
             fallback[0], fallback[1], TARGET_OCPUS, TARGET_MEM)

    attempt = 0
    while True:
        attempt += 1
        if probe(ad, fds[attempt % len(fds)], image_id, subnet_id):
            inst = resize(inst, TARGET_OCPUS, TARGET_MEM, fallback)
            if int(inst.shape_config.ocpus) >= TARGET_OCPUS:
                return inst
        else:
            log.info("attempt %d: no free slice yet", attempt)

        if MAX_ATTEMPTS and attempt >= MAX_ATTEMPTS:
            log.info("stopping after %d attempt(s)", attempt)
            return compute.get_instance(inst.id).data
        time.sleep(SLEEP_SECONDS)


def main():
    ads = identity.list_availability_domains(compartment).data
    ad = ads[AD_INDEX].name
    fds = [f.name for f in identity.list_fault_domains(compartment, ad).data]
    log.info("availability domain: %s  fault domains: %s", ad, fds)

    cleanup_probes()
    image_id = find_image()
    subnet_id = ensure_network()

    inst = find_instance()
    try:
        if inst is None:
            log.info("phase 1: no instance yet")
            inst = grab(ad, fds, image_id, subnet_id)
            if inst is None:
                return                              # ran out of attempts

        if int(inst.shape_config.ocpus) < TARGET_OCPUS:
            log.info("phase 2: growing the instance we hold")
            inst = grow(inst, ad, fds, image_id, subnet_id)
        else:
            log.info("already at target size")
    finally:
        cleanup_probes()                            # never leak quota

    report(inst)


if __name__ == "__main__":
    main()
