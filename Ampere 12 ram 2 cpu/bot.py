"""Check or request the one configured OCI instance, once per Actions run."""
import argparse
import os
import sys
import uuid

import oci


class SettingError(Exception):
    pass


def setting(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SettingError(f"Missing setting {name}")
    return value


def target():
    models = oci.core.models
    cpu = int(setting("OCI_OCPUS"))
    ram = int(setting("OCI_MEMORY_GB"))
    disk = int(setting("OCI_BOOT_VOLUME_GB"))
    shape = setting("OCI_SHAPE")
    public = setting("ASSIGN_PUBLIC_IP").lower()
    if shape != "VM.Standard.A1.Flex" or not (1 <= cpu <= 2 and 1 <= ram <= 12):
        raise SettingError("Shape exceeds the local watcher's configured A1 budget")
    if not 50 <= disk <= 200 or public not in {"true", "false"}:
        raise SettingError("Invalid boot volume size or public IP setting")
    return models.LaunchInstanceDetails(
        availability_domain=setting("OCI_AVAILABILITY_DOMAIN"),
        compartment_id=setting("OCI_COMPARTMENT_ID"),
        display_name=setting("OCI_INSTANCE_NAME"),
        shape=shape,
        shape_config=models.LaunchInstanceShapeConfigDetails(ocpus=cpu, memory_in_gbs=ram),
        source_details=models.InstanceSourceViaImageDetails(
            image_id=setting("OCI_IMAGE_ID"), boot_volume_size_in_gbs=disk
        ),
        create_vnic_details=models.CreateVnicDetails(
            subnet_id=setting("OCI_SUBNET_ID"), assign_public_ip=(public == "true")
        ),
        metadata={"ssh_authorized_keys": setting("OCI_PUBLIC_SSH_KEY")},
        instance_options=models.InstanceOptions(are_legacy_imds_endpoints_disabled=True),
        is_pv_encryption_in_transit_enabled=True,
    )


def provision(compute, details, region, apply):
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances, compartment_id=details.compartment_id
    ).data
    active = [vm for vm in instances if vm.lifecycle_state != "TERMINATED"]
    if any(vm.display_name == details.display_name for vm in active):
        print("An instance with the configured name already exists. No launch requested.")
        return
    other = [vm.shape_config for vm in active if vm.shape == details.shape]
    if (sum(s.ocpus for s in other) + details.shape_config.ocpus > 2 or
            sum(s.memory_in_gbs for s in other) + details.shape_config.memory_in_gbs > 12):
        raise SettingError("Existing A1 usage exceeds the remaining configured budget")
    if not apply:
        print("Preflight passed. No matching active instance. No launch requested.")
        return

    # Reuse the token across runners if OCI accepted a request but its response was lost.
    identity = "/".join((region, details.compartment_id, details.display_name))
    token = str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
    try:
        compute.launch_instance(details, opc_retry_token=token,
                                retry_strategy=oci.retry.NoneRetryStrategy())
    except oci.exceptions.ServiceError as exc:
        reason = f"{exc.code} {exc.message}".lower()
        if any(term in reason for term in ("out of host capacity", "outofhostcapacity",
                                           "insufficient capacity", "capacity is not available",
                                           "out of capacity")):
            print("OCI has no host capacity. The next scheduled run can try again.")
            return
        raise
    print("OCI accepted the launch request. Later runs will check for the instance.")


def run(apply):
    config = {k: setting(v) for k, v in {
        "user": "OCI_USER_ID", "tenancy": "OCI_TENANCY_ID", "region": "OCI_REGION",
        "fingerprint": "OCI_FINGERPRINT", "key_content": "OCI_PRIVATE_KEY",
    }.items()}
    details = target()
    compute = oci.core.ComputeClient(config)
    identity = oci.identity.IdentityClient(config)
    domains = identity.list_availability_domains(details.compartment_id).data
    if details.availability_domain not in {ad.name for ad in domains}:
        raise SettingError("Availability domain does not match the OCI region")
    subnet = oci.core.VirtualNetworkClient(config).get_subnet(details.create_vnic_details.subnet_id).data
    if subnet.lifecycle_state != "AVAILABLE":
        raise SettingError("Subnet is unavailable")
    if subnet.availability_domain and subnet.availability_domain != details.availability_domain:
        raise SettingError("Subnet belongs to another availability domain")
    if subnet.prohibit_public_ip_on_vnic and details.create_vnic_details.assign_public_ip:
        raise SettingError("Subnet prohibits public IPs")
    image = compute.get_image(details.source_details.image_id).data
    if image.lifecycle_state != "AVAILABLE":
        raise SettingError("Image is unavailable")
    provision(compute, details, config["region"], apply)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Allow one launch request")
    try:
        run(parser.parse_args().apply)
    except oci.exceptions.ServiceError as exc:
        sys.exit(f"OCI returned HTTP {exc.status} ({exc.code}).")
    except SettingError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(f"Provisioning check failed ({type(exc).__name__}).")
