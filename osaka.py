"""OCI operations for one VM in an existing Osaka subnet. No network mutations."""
import hashlib
import os
import re
from pathlib import Path

import oci
from cryptography.hazmat.primitives.serialization import load_ssh_public_key
from oci.core import models

NAME = "osaka-arm-01"
REGION = "ap-osaka-1"
SHAPE = "VM.Standard.A1.Flex"
SPECS = (2, 1)  # OCPUs. Memory is always 6 GB per OCPU.
TAG = "osaka-arm-job"
BOOT_GB = 50
BALANCED = 10
IMAGE = re.compile(r"Canonical-Ubuntu-24\.04-(?:Minimal-)?aarch64-\d")


class Guard(Exception):
    """Only raise with a message suitable for public logs."""


def capacity_error(err):
    return (err.status == 500 and err.code in ("InternalError", "InternalServerError")
            and re.match(r"out of (?:host )?capacity\b", err.message.strip(), re.I) is not None)


def read_ssh_public_key(path):
    key = Path(path).expanduser().read_text(encoding="utf-8-sig").strip()
    if "\n" in key or not key.startswith(("ssh-rsa ", "ssh-ed25519 ")):
        raise Guard("Expected one SSH public key (.pub), never a private key.")
    load_ssh_public_key(key.encode("utf-8"))
    return " ".join(key.split()[:2])  # avoid sending identifying comments


def rows(method, *args, **kwargs):
    return oci.pagination.list_call_get_all_results_generator(
        method, "record", *args, **kwargs)


class Cloud:
    def __init__(self):
        config = oci.config.from_file(
            file_location=os.environ.get("OCI_CONFIG_FILE", "~/.oci/config"),
            profile_name="OSAKA")
        if config.get("region") != REGION or config.get("log_requests"):
            raise Guard("Use [OSAKA], region=ap-osaka-1, log_requests=false.")
        self.tenancy = config["tenancy"]
        self.compartment = config["compartment_id"]
        self.subnet = config["subnet_id"]
        if not self.compartment or not self.subnet:
            raise Guard("Set compartment_id and subnet_id explicitly.")
        self.key = read_ssh_public_key(config["ssh_public_key_file"])
        self.scope = hashlib.sha256("\n".join(
            [REGION, self.tenancy, self.compartment, self.subnet, self.key]
        ).encode()).hexdigest()
        self.compute = oci.core.ComputeClient(config)
        self.network = oci.core.VirtualNetworkClient(config)
        self.storage = oci.core.BlockstorageClient(config)
        self.identity = oci.identity.IdentityClient(config)
        self.limits = oci.limits.LimitsClient(config)

    def get_availability_domain(self):
        regions = self.identity.list_region_subscriptions(self.tenancy).data
        if not any(r.region_name == REGION and r.is_home_region for r in regions):
            raise Guard("Osaka must be the home region.")
        ads = self.identity.list_availability_domains(self.tenancy).data
        if len(ads) != 1 or not ads[0].name.endswith("-AD-1"):
            raise Guard("Expected Osaka AD-1. Verify tenancy.")
        return ads[0].name

    def get_ubuntu_arm_image(self):
        images = rows(self.compute.list_images, self.compartment,
                      operating_system="Canonical Ubuntu", shape=SHAPE,
                      lifecycle_state="AVAILABLE", sort_by="TIMECREATED", sort_order="DESC")
        for image in images:
            if not image.compartment_id and IMAGE.match(image.display_name or ""):
                return image
        raise Guard("No official Ubuntu 24.04 ARM64 A1 image found.")

    def find(self, state):
        """A persisted OCID, or the launch tag, identifies the job across VM restarts."""
        if state.get("instance_id"):
            instance = self.compute.get_instance(state["instance_id"]).data
            if (instance.freeform_tags or {}).get(TAG) != state["job"]:
                raise Guard("Instance tag changed. Inspect OCI.")
            return instance
        found = None
        for vm in rows(self.compute.list_instances, self.compartment):
            if state.get("job") and (vm.freeform_tags or {}).get(TAG) == state["job"]:
                if found:
                    raise Guard("Multiple instances for this job. Inspect OCI.")
                found = vm
            elif vm.lifecycle_state != "TERMINATED" and (
                    vm.display_name == NAME or vm.shape == SHAPE or TAG in (vm.freeform_tags or {})):
                raise Guard("Existing A1 or conflicting instance. No new request.")
        return found

    def check_limits(self, ad, cpu):
        # A tenancy-wide guard plus any stricter compartment quotas.
        for service, name, need, ceiling in (
            ("compute", "standard-a1-core-count", cpu, 2),
            ("compute", "standard-a1-memory-count", cpu * 6, 12),
            ("block-storage", "total-storage-gb", BOOT_GB, 200),
        ):
            for cid in dict.fromkeys((self.tenancy, self.compartment)):
                try:
                    info = self.limits.get_resource_availability(
                        service, name, cid, availability_domain=ad).data
                except oci.exceptions.ServiceError as err:
                    if err.status == 404:
                        raise Guard(f"Cannot read {name}. Verify limit support and IAM.") from err
                    raise
                if info is None or info.used is None or info.available is None:
                    raise Guard(f"Unknown usage or quota for {name}.")
                if info.available < need or info.used + need > ceiling:
                    raise Guard(f"Insufficient quota or configured budget for {name}.")
                if service == "compute" and info.used:
                    raise Guard(f"Existing A1 usage for {name}. Check all compartments.")

    def preflight(self, cpu):
        ad = self.get_availability_domain()
        subnet = self.network.get_subnet(self.subnet).data
        if (subnet.lifecycle_state != "AVAILABLE" or subnet.availability_domain not in (None, ad)
                or subnet.prohibit_public_ip_on_vnic is not False or subnet.prohibit_internet_ingress):
            raise Guard("Expected an available public subnet compatible with Osaka AD-1.")
        table = self.network.get_route_table(subnet.route_table_id).data
        if not any(rule.destination == "0.0.0.0/0"
                   and rule.network_entity_id.startswith("ocid1.internetgateway.")
                   for rule in table.route_rules):
            raise Guard("No existing public IPv4 default route to an internet gateway.")
        boots = rows(self.storage.list_boot_volumes, availability_domain=ad,
                     compartment_id=self.compartment)
        if any(v.lifecycle_state != "TERMINATED" for v in boots):
            raise Guard("Existing boot volume. Inspect the target compartment first.")
        self.check_limits(ad, cpu)
        return self.get_ubuntu_arm_image(), ad

    def check(self):
        # No LaunchInstance. A report is an observation, not a capacity reservation.
        self.find({})
        image, ad = self.preflight(SPECS[0])
        print(f"Preflight OK: {REGION}, AD-1, {image.display_name}")
        for cpu in SPECS:
            shape = models.CreateCapacityReportShapeAvailabilityDetails(
                instance_shape=SHAPE, instance_shape_config=models.CapacityReportInstanceShapeConfig(
                    ocpus=cpu, memory_in_gbs=cpu * 6))
            report = self.compute.create_compute_capacity_report(
                models.CreateComputeCapacityReportDetails(
                    compartment_id=self.tenancy, availability_domain=ad,
                    shape_availabilities=[shape])).data
            for row in report.shape_availabilities:
                print(f"{cpu} OCPU / {6 * cpu} GB: {row.availability_status}, count={row.available_count}")

    def details(self, job, cpu, image, ad):
        if cpu not in SPECS:
            raise Guard("Invalid size.")
        return models.LaunchInstanceDetails(
            compartment_id=self.compartment,
            display_name=NAME,
            freeform_tags={TAG: job},
            availability_domain=ad,
            shape=SHAPE,
            shape_config=models.LaunchInstanceShapeConfigDetails(
                ocpus=cpu, memory_in_gbs=cpu * 6),
            source_details=models.InstanceSourceViaImageDetails(
                image_id=image, boot_volume_size_in_gbs=BOOT_GB,
                boot_volume_vpus_per_gb=BALANCED),
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=self.subnet, assign_public_ip=True),
            metadata={"ssh_authorized_keys": self.key},
        )

    def launch(self, details, token):
        return self.compute.launch_instance(
            details, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy()).data

    def verify(self, instance, intent):
        spec = instance.shape_config
        if (instance.shape != SHAPE or instance.compartment_id != self.compartment
                or instance.availability_domain != intent["ad"]
                or instance.image_id != intent["image"] or instance.display_name != NAME
                or spec.ocpus != intent["cpu"] or spec.memory_in_gbs != intent["cpu"] * 6):
            raise Guard("Unexpected VM settings. Inspect the existing instance.")
        mounts = rows(self.compute.list_boot_volume_attachments, intent["ad"],
                      self.compartment, instance_id=instance.id)
        boot_id = next((m.boot_volume_id for m in mounts if m.lifecycle_state == "ATTACHED"), None)
        if not boot_id:
            return None
        boot = self.storage.get_boot_volume(boot_id).data
        if boot.size_in_gbs != BOOT_GB or boot.vpus_per_gb != BALANCED:
            raise Guard("Unexpected boot volume size or performance.")
        links = rows(self.compute.list_vnic_attachments, self.compartment, instance_id=instance.id)
        for link in links:
            if link.lifecycle_state == "ATTACHED":
                vnic = self.network.get_vnic(link.vnic_id).data
                if vnic.is_primary:
                    if vnic.subnet_id != self.subnet:
                        raise Guard("Unexpected primary subnet.")
                    return vnic.public_ip
        return None
