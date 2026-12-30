"""Request one Osaka A1 with the existing [OSAKA] profile and public subnet."""
import os
import time
import uuid
from pathlib import Path

import oci
from oci.core import models

SHAPE = "VM.Standard.A1.Flex"
NAME = "osaka-arm-01"
RETRY_INTERVAL = 90


def log(message):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message, flush=True)


def existing_a1(compute, compartment):
    instances = oci.pagination.list_call_get_all_results_generator(
        compute.list_instances, "record", compartment)
    return next((vm for vm in instances
                 if vm.shape == SHAPE and vm.lifecycle_state != "TERMINATED"), None)


def launch_details(config, compute, identity):
    ad = identity.list_availability_domains(config["tenancy"]).data[0].name
    images = oci.pagination.list_call_get_all_results_generator(
        compute.list_images, "record", config["compartment_id"],
        operating_system="Canonical Ubuntu", shape=SHAPE, lifecycle_state="AVAILABLE",
        sort_by="TIMECREATED", sort_order="DESC")
    names = ("Canonical-Ubuntu-24.04-aarch64-", "Canonical-Ubuntu-24.04-Minimal-aarch64-")
    image = next((i for i in images
                  if not i.compartment_id and (i.display_name or "").startswith(names)), None)
    if image is None:
        raise SystemExit("No Ubuntu 24.04 ARM64 platform image found.")
    key = Path(config["ssh_public_key_file"]).expanduser().read_text(encoding="utf-8-sig").strip()
    if not key.startswith(("ssh-rsa ", "ssh-ed25519 ")) or "\n" in key:
        raise SystemExit("Expected a single SSH public key in ssh_public_key_file.")
    return models.LaunchInstanceDetails(
        compartment_id=config["compartment_id"], display_name=NAME,
        availability_domain=ad, shape=SHAPE,
        source_details=models.InstanceSourceViaImageDetails(
            image_id=image.id, boot_volume_size_in_gbs=50, boot_volume_vpus_per_gb=10),
        create_vnic_details=models.CreateVnicDetails(
            subnet_id=config["subnet_id"], assign_public_ip=True),
        metadata={"ssh_authorized_keys": key})


def run(config, compute, identity):
    cpu = 2
    attempt = 0
    details = None
    token = None
    while True:
        delay = RETRY_INTERVAL
        launching = False
        try:
            vm = existing_a1(compute, config["compartment_id"])
            if vm:
                log(f"EXISTING {vm.display_name} {vm.lifecycle_state}. No new request.")
                return
            if details is None:
                details = launch_details(config, compute, identity)
            details.shape_config = models.LaunchInstanceShapeConfigDetails(
                ocpus=cpu, memory_in_gbs=cpu * 6)
            # Keep the same request identity when the previous reply was lost.
            token = token or uuid.uuid4().hex
            attempt += 1
            log(f"LAUNCH #{attempt} {cpu} OCPU / {cpu * 6} GB")
            launching = True
            response = compute.launch_instance(
                details, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy())
            log(f"ACCEPTED {NAME} {response.data.lifecycle_state}. No more requests.")
            return
        except oci.exceptions.ServiceError as err:
            message = (err.message or "").lower()
            capacity = "out of host capacity" in message or "out of capacity" in message
            if launching and (capacity or err.code in ("QuotaExceeded", "LimitExceeded")):
                reason = "Out of host capacity" if capacity else err.code
                log(f"REJECTED #{attempt} {reason} request={err.request_id}")
                cpu = 1 if cpu == 2 else 2
                token = None
            elif err.status == 429:
                hint = str((err.headers or {}).get("retry-after", ""))
                if hint.isdigit():
                    delay = max(delay, int(hint))
                log(f"THROTTLED {err.code}")
            elif err.status >= 500 or err.status == 408:
                log(f"TEMPORARY HTTP {err.status} {err.code}")
            else:
                raise SystemExit(f"OCI HTTP {err.status} {err.code} request={err.request_id}") from None
        except (oci.exceptions.RequestException, TimeoutError, ConnectionError) as err:
            log(f"NETWORK {type(err).__name__}")
        log(f"Retry in {delay}s")
        time.sleep(delay)


def main():
    config = oci.config.from_file(file_location=os.getenv("OCI_CONFIG_FILE", "~/.oci/config"),
                                  profile_name="OSAKA")
    if config["region"] != "ap-osaka-1":
        raise SystemExit("Expected ap-osaka-1 in [OSAKA].")
    run(config, oci.core.ComputeClient(config), oci.identity.IdentityClient(config))


if __name__ == "__main__":
    main()
