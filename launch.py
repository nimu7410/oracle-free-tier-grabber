#!/usr/bin/env python3
"""Grab an OCI Always-Free A1.Flex instance in steps.

Phase 1: no instance yet    -> launch at STEP size (1 OCPU / 6 GB), easy to get.
Phase 2: instance too small -> resize it up to TARGET (2 OCPU / 12 GB), retrying
         until the extra capacity exists. Reverts to the working size on
         failure, so the box we already hold is never lost.

Two instances can't be merged; growing the one we have is the only way OCI
supports "add another 1/6 to it".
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
SSH_PUB_KEY   = os.environ.get("SSH_PUB_KEY_PATH", "ssh-key-2026-08-24.key.pub")
SLEEP_SECONDS = int(os.environ.get("SLEEP_SECONDS", "90"))
MAX_ATTEMPTS  = int(os.environ.get("MAX_ATTEMPTS", "0"))   # 0 = forever
# Leaving it stopped does NOT reserve the cores - a stopped A1 can fail to
# restart. Default keeps it running so the capacity stays ours.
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


def find_instance():
    """Our instance, or None. Terminated ones don't count."""
    for i in compute.list_instances(compartment).data:
        if i.display_name == DISPLAY_NAME and i.lifecycle_state not in DEAD:
            return i
    return None


def wait_state(iid, state, secs=1200):
    return oci.wait_until(compute, compute.get_instance(iid), "lifecycle_state",
                          state, max_wait_seconds=secs).data


def set_shape(iid, ocpus, mem):
    compute.update_instance(iid, oci.core.models.UpdateInstanceDetails(
        shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem)))


def public_ip(iid):
    for va in compute.list_vnic_attachments(compartment, instance_id=iid).data:
        ip = network.get_vnic(va.vnic_id).data.public_ip
        if ip:
            return ip
    return None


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


def grab(ad, fds):
    """Phase 1 - launch a STEP-sized instance, retrying past capacity errors."""
    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment,
        availability_domain=ad,
        display_name=DISPLAY_NAME,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=STEP_OCPUS, memory_in_gbs=STEP_MEM),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=find_image(), boot_volume_size_in_gbs=BOOT_GB),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=ensure_network(), assign_public_ip=True),
        metadata={"ssh_authorized_keys": open(SSH_PUB_KEY).read()},
    )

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


def grow(inst):
    """Phase 2 - resize up to TARGET, reverting if the capacity isn't there.

    A flex resize is stop -> change shape -> start. The start is what proves
    the capacity exists, so a failure there means putting the shape back to
    the size we know works and trying again later - otherwise a failed grow
    would leave us holding nothing.
    """
    have_ocpus = int(inst.shape_config.ocpus)
    have_mem = int(inst.shape_config.memory_in_gbs)
    log.info("have %d OCPU / %d GB, want %d OCPU / %d GB",
             have_ocpus, have_mem, TARGET_OCPUS, TARGET_MEM)

    attempt = 0
    while True:
        attempt += 1
        try:
            inst = compute.get_instance(inst.id).data
            if inst.lifecycle_state == "RUNNING":
                compute.instance_action(inst.id, "SOFTSTOP")
            if inst.lifecycle_state != "STOPPED":
                inst = wait_state(inst.id, "STOPPED")

            set_shape(inst.id, TARGET_OCPUS, TARGET_MEM)
            compute.instance_action(inst.id, "START")
            inst = wait_state(inst.id, "RUNNING")
            log.info("RESIZED to %d OCPU / %d GB on attempt %d",
                     TARGET_OCPUS, TARGET_MEM, attempt)
            return inst

        except oci.exceptions.ServiceError as e:
            if e.status == 429:
                log.info("attempt %d: rate limited, backing off", attempt)
                time.sleep(SLEEP_SECONDS * 3)
            elif is_capacity_error(e):
                log.info("attempt %d: no capacity to grow, reverting", attempt)
            else:
                log.info("attempt %d: %s %s - %s", attempt, e.status, e.code, e.message)

            # always put it back the way it was, or we lose what we hold
            try:
                set_shape(inst.id, have_ocpus, have_mem)
                cur = compute.get_instance(inst.id).data
                if cur.lifecycle_state == "STOPPED" and not KEEP_STOPPED:
                    compute.instance_action(inst.id, "START")
                    wait_state(inst.id, "RUNNING")
            except oci.exceptions.ServiceError as re:
                log.error("revert failed: %s - %s", re.status, re.message)

        if MAX_ATTEMPTS and attempt >= MAX_ATTEMPTS:
            log.info("stopping after %d attempt(s)", attempt)
            return compute.get_instance(inst.id).data
        time.sleep(SLEEP_SECONDS)


def main():
    ads = identity.list_availability_domains(compartment).data
    ad = ads[AD_INDEX].name
    fds = [f.name for f in identity.list_fault_domains(compartment, ad).data]
    log.info("availability domain: %s  fault domains: %s", ad, fds)

    inst = find_instance()

    if inst is None:
        log.info("phase 1: no instance yet")
        inst = grab(ad, fds)
        if inst is None:
            return                                  # ran out of attempts

    if int(inst.shape_config.ocpus) < TARGET_OCPUS:
        log.info("phase 2: growing existing instance")
        inst = grow(inst)
    else:
        log.info("already at target size")

    report(inst)


if __name__ == "__main__":
    main()
