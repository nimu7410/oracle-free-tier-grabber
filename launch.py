#!/usr/bin/env python3
"""Retry-launch an OCI Always-Free A1.Flex instance until capacity frees up."""
import logging, os, sys, time, oci

# ---- what we want -----------------------------------------------------------
AD_INDEX      = 0                       # AD-1
SHAPE         = "VM.Standard.A1.Flex"
OCPUS         = 2
MEMORY_GB     = 12
BOOT_GB       = 50
OS_NAME       = "Canonical Ubuntu"
OS_VERSION    = "24.04 Minimal aarch64"
DISPLAY_NAME  = "free-a1"
SSH_PUB_KEY   = os.environ.get("SSH_PUB_KEY_PATH", "ssh-key-2026-08-24.key.pub")
SLEEP_SECONDS = int(os.environ.get("SLEEP_SECONDS", "90"))
MAX_ATTEMPTS  = int(os.environ.get("MAX_ATTEMPTS", "0"))  # 0 = forever
# -----------------------------------------------------------------------------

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


cfg       = load_config()
compute   = oci.core.ComputeClient(cfg)
network   = oci.core.VirtualNetworkClient(cfg)
identity  = oci.identity.IdentityClient(cfg)
compartment = cfg["tenancy"]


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


def main():
    ads = identity.list_availability_domains(compartment).data
    ad = ads[AD_INDEX].name
    fds = [f.name for f in identity.list_fault_domains(compartment, ad).data]
    log.info("availability domain: %s  fault domains: %s", ad, fds)

    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment,
        availability_domain=ad,
        display_name=DISPLAY_NAME,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS, memory_in_gbs=MEMORY_GB),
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
            log.info("LAUNCHED on attempt %d - %s", attempt, inst.id)
            break
        except oci.exceptions.ServiceError as e:
            if e.status == 500 and e.code == "InternalError":
                log.info("attempt %d: out of host capacity", attempt)
            elif e.status == 429:
                log.info("attempt %d: rate limited, backing off", attempt)
                time.sleep(SLEEP_SECONDS * 3)
            elif e.status in (400, 401, 404):
                log.error("fatal: %s %s - %s", e.status, e.code, e.message)
                sys.exit(1)
            else:
                log.info("attempt %d: %s %s - %s", attempt, e.status, e.code, e.message)
        if MAX_ATTEMPTS and attempt >= MAX_ATTEMPTS:
            log.info("stopping after %d attempt(s)", attempt)
            return
        time.sleep(SLEEP_SECONDS)

    # instance is provisioning - wait for the public IP
    oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING",
                   max_wait_seconds=600)
    vnics = compute.list_vnic_attachments(compartment, instance_id=inst.id).data
    ip = network.get_vnic(vnics[0].vnic_id).data.public_ip
    log.info("RUNNING - ssh ubuntu@%s", ip)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            print("## Instance created", file=f)
            print("", file=f)
            print(f"`ssh -i ssh-key ubuntu@{ip}`", file=f)
    if out := os.environ.get("GITHUB_OUTPUT"):
        with open(out, "a", encoding="utf-8") as f:
            print("launched=true", file=f)
            print(f"public_ip={ip}", file=f)


if __name__ == "__main__":
    main()
