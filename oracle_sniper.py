#!/usr/bin/env python3
"""Bankey Jobs OCI A1 capacity retry launcher.

Uses the already-restored Bankey Jobs boot volume, existing VCN subnet and
existing OCI SSH authorization on that volume. It never creates a fresh OS
image/boot volume. Configure only through environment variables / GitHub
Secrets and Variables.
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import sys
import time
from email.message import EmailMessage
from typing import Any

import oci

# ------------------------------ log safety ---------------------------------
REDACT_PATTERNS = [
    (re.compile(r"ocid1\.[A-Za-z0-9._-]+"), "ocid1.***"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "x.x.x.x"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    (re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----"), "[private key redacted]"),
]
IN_GITHUB = os.getenv("GITHUB_ACTIONS", "").lower() == "true"


def redact(value: Any) -> str:
    text = str(value)
    for pattern, replacement in REDACT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}] {redact(message)}", flush=True)


def mask(value: str | None) -> None:
    if IN_GITHUB and value:
        print(f"::add-mask::{value}", flush=True)


def set_output(name: str, value: str) -> None:
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required setting: {name}")
    return value


def optional(name: str, default: str = "") -> str:
    # GitHub Actions may define an environment variable as an empty string
    # when an optional repository variable/secret is not configured. Treat
    # empty values as missing so documented defaults (for example SMTP_PORT)
    # continue to work when email notifications are skipped.
    return (os.getenv(name) or default).strip()


# ------------------------------ configuration ------------------------------
TENANCY_OCID = required("OCI_TENANCY_OCID")
USER_OCID = required("OCI_USER_OCID")
FINGERPRINT = required("OCI_FINGERPRINT")
PRIVATE_KEY = required("OCI_PRIVATE_KEY")
REGION = optional("OCI_REGION", "ap-mumbai-1")
COMPARTMENT_OCID = required("OCI_COMPARTMENT_OCID")
SUBNET_OCID = required("OCI_SUBNET_OCID")
BOOT_VOLUME_OCID = required("OCI_BOOT_VOLUME_OCID")
AVAILABILITY_DOMAIN = required("OCI_AVAILABILITY_DOMAIN")
DISPLAY_NAME = optional("DISPLAY_NAME", "bankey-jobs-api-free")
VNIC_DISPLAY_NAME = optional("VNIC_DISPLAY_NAME", "bankey-jobs-vnic")
HOSTNAME_LABEL = optional("HOSTNAME_LABEL", "bankey-jobs-vnic")
SHAPE = optional("SHAPE", "VM.Standard.A1.Flex")
SHAPE_CONFIGS_RAW = optional("SHAPE_CONFIGS", "2:12,1:12,1:8")
RETRY_SECONDS = int(optional("RETRY_INTERVAL_SECONDS", "60"))
RUN_MINUTES = int(optional("RUN_MINUTES", "10"))
WAIT_RUNNING_SECONDS = int(optional("WAIT_RUNNING_SECONDS", "240"))

SMTP_USER = optional("SMTP_USER")
SMTP_PASS = optional("SMTP_PASS")
SMTP_TO = optional("EMAIL_TO", SMTP_USER)
SMTP_HOST = optional("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(optional("SMTP_PORT", "465"))


def parse_shapes(raw: str) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    try:
        for item in raw.split(","):
            ocpu_text, memory_text = item.strip().split(":", 1)
            ocpu, memory = float(ocpu_text), float(memory_text)
            if ocpu <= 0 or memory <= 0:
                raise ValueError("shape values must be positive")
            # Guard against accidentally requesting more than the user's
            # Always Free A1 allocation in this automation.
            if ocpu > 2 or memory > 12:
                raise ValueError("shape exceeds the configured Always Free A1 ceiling (2 OCPU / 12 GB)")
            result.append((ocpu, memory))
    except ValueError as exc:
        raise RuntimeError(f"Invalid SHAPE_CONFIGS={raw!r}: {exc}") from exc
    if not result:
        raise RuntimeError("SHAPE_CONFIGS is empty")
    return result


SHAPE_CONFIGS = parse_shapes(SHAPE_CONFIGS_RAW)
if RETRY_SECONDS < 60:
    raise RuntimeError("RETRY_INTERVAL_SECONDS must be at least 60 to avoid aggressive API polling")
if RUN_MINUTES < 1 or RUN_MINUTES > 12:
    raise RuntimeError("RUN_MINUTES must be between 1 and 12 for the scheduled workflow")

OCI_CONFIG = {
    "user": USER_OCID,
    "tenancy": TENANCY_OCID,
    "fingerprint": FINGERPRINT,
    "key_content": PRIVATE_KEY,
    "region": REGION,
}
passphrase = optional("OCI_KEY_PASSPHRASE")
if passphrase:
    OCI_CONFIG["pass_phrase"] = passphrase


# ------------------------------ notifications -----------------------------
def send_email(subject: str, body: str) -> None:
    if not (SMTP_USER and SMTP_PASS and SMTP_TO):
        log("Email notification is not configured; check the OCI Console / GitHub Actions run.")
        return
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = SMTP_USER
    message["To"] = SMTP_TO
    message.set_content(body)
    try:
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=25) as server:
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(message)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=25) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(message)
        log("Success email sent.")
    except Exception as exc:  # Do not undo a successfully-created VM because SMTP failed.
        log(f"Email notification failed: {type(exc).__name__}")


# ------------------------------ OCI helpers --------------------------------
def list_named_instances(compute: oci.core.ComputeClient) -> list[Any]:
    response = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=COMPARTMENT_OCID,
        display_name=DISPLAY_NAME,
    )
    return [x for x in response.data if x.lifecycle_state not in ("TERMINATED",)]


def wait_for_state(compute: oci.core.ComputeClient, instance_id: str, timeout: int) -> str:
    deadline = time.monotonic() + timeout
    last_state = "UNKNOWN"
    while time.monotonic() < deadline:
        instance = compute.get_instance(instance_id).data
        last_state = instance.lifecycle_state
        if last_state in ("RUNNING", "TERMINATED", "TERMINATING", "STOPPED"):
            return last_state
        time.sleep(10)
    return last_state


def public_ip_for_instance(
    compute: oci.core.ComputeClient,
    network: oci.core.VirtualNetworkClient,
    instance_id: str,
) -> str | None:
    attachments = compute.list_vnic_attachments(
        compartment_id=COMPARTMENT_OCID,
        instance_id=instance_id,
    ).data
    for attachment in attachments:
        if attachment.lifecycle_state != "ATTACHED":
            continue
        vnic = network.get_vnic(attachment.vnic_id).data
        if vnic.public_ip:
            return vnic.public_ip
    return None


def verify_boot_volume(block_storage: oci.core.BlockstorageClient) -> None:
    volume = block_storage.get_boot_volume(BOOT_VOLUME_OCID).data
    mask(volume.id)
    log(f"Boot volume state: {volume.lifecycle_state}; size: {volume.size_in_gbs} GB")
    if volume.availability_domain != AVAILABILITY_DOMAIN:
        raise RuntimeError("The selected boot volume is not in the configured Availability Domain")
    if volume.lifecycle_state != "AVAILABLE":
        raise RuntimeError(
            f"The selected boot volume is {volume.lifecycle_state}, not AVAILABLE. "
            "No launch was attempted; inspect its attachment first."
        )


def verify_subnet(network: oci.core.VirtualNetworkClient) -> None:
    # Preflight the exact subnet using the same dedicated OCI identity that
    # will call LaunchInstance. This separates subnet OCID/access problems
    # from failures that occur inside LaunchInstance.
    subnet = network.get_subnet(SUBNET_OCID).data
    mask(subnet.id)
    mask(subnet.vcn_id)
    log(
        f"Subnet preflight: name={subnet.display_name}; "
        f"state={subnet.lifecycle_state}; CIDR={subnet.cidr_block}; "
        f"prohibit_public_ip_on_vnic={subnet.prohibit_public_ip_on_vnic}"
    )
    if subnet.lifecycle_state != "AVAILABLE":
        raise RuntimeError(
            f"Selected subnet is {subnet.lifecycle_state}, not AVAILABLE; no launch attempted."
        )
    if subnet.prohibit_public_ip_on_vnic:
        raise RuntimeError(
            "Selected subnet prohibits public IP assignment, but the launcher requests a public IP; no launch attempted."
        )
        
def verify_source_image(
    compute: oci.core.ComputeClient,
    block_storage: oci.core.BlockstorageClient,
) -> None:
    volume = block_storage.get_boot_volume(BOOT_VOLUME_OCID).data

    if not volume.image_id:
        log("Source image: no image_id recorded")
        return

    mask(volume.image_id)

    image = compute.get_image(volume.image_id).data

    log(
        "Automation identity GetImage PASS: "
        f"name={image.display_name}; "
        f"state={image.lifecycle_state}; "
        f"platform_image={image.compartment_id is None}"
    )

def request_id_from_error(error: oci.exceptions.ServiceError) -> str | None:
    request_id = getattr(error, "request_id", None)
    if request_id:
        return str(request_id)
    headers = getattr(error, "headers", None) or {}
    for key, value in headers.items():
        if str(key).lower() == "opc-request-id":
            return str(value)
    return None


def existing_instance_action(
    compute: oci.core.ComputeClient,
    network: oci.core.VirtualNetworkClient,
    instances: list[Any],
) -> bool:
    """Return True only when a named instance is confirmed RUNNING."""
    active = [x for x in instances if x.lifecycle_state not in ("TERMINATING", "TERMINATED")]
    if not active:
        return False
    if len(active) > 1:
        raise RuntimeError("More than one non-terminated instance has the target name; manual review required")
    instance = active[0]
    mask(instance.id)
    log(f"An instance named {DISPLAY_NAME} already exists; current state: {instance.lifecycle_state}")
    if instance.lifecycle_state == "RUNNING":
        ip = public_ip_for_instance(compute, network, instance.id)
        if ip:
            mask(ip)
        send_email(
            "Bankey Jobs OCI instance is running",
            f"Instance: {DISPLAY_NAME}\nState: RUNNING\nPublic IP: {ip or 'Check OCI Console'}\n\n"
            "The retry workflow is stopping to avoid duplicate instances.",
        )
        set_output("done", "true")
        return True
    if instance.lifecycle_state in ("STOPPED", "STOPPING"):
        raise RuntimeError("A target instance exists but is stopped/stopping. Manual review required; no duplicate launched.")

    state = wait_for_state(compute, instance.id, WAIT_RUNNING_SECONDS)
    log(f"Existing instance state after waiting: {state}")
    if state == "RUNNING":
        ip = public_ip_for_instance(compute, network, instance.id)
        if ip:
            mask(ip)
        send_email(
            "Bankey Jobs OCI instance is running",
            f"Instance: {DISPLAY_NAME}\nState: RUNNING\nPublic IP: {ip or 'Check OCI Console'}\n\n"
            "The retry workflow is stopping to avoid duplicate instances.",
        )
        set_output("done", "true")
        return True
    if state in ("TERMINATING", "TERMINATED"):
        log("The previous launch did not survive. The next retry will re-check the boot volume state.")
        return False
    # Still provisioning/starting: do not create a second instance and do not
    # disable the workflow. The next scheduled run will inspect it again.
    log("Instance is still provisioning. No duplicate launch will be attempted in this run.")
    return True  # means an in-progress instance exists; caller should stop this run without done=true.


def capacity_error(error: oci.exceptions.ServiceError) -> bool:
    return "capacity" in f"{error.code} {error.message}".lower()


def main() -> int:
    compute = oci.core.ComputeClient(OCI_CONFIG)
    network = oci.core.VirtualNetworkClient(OCI_CONFIG)
    block_storage = oci.core.BlockstorageClient(OCI_CONFIG)

    mask(TENANCY_OCID)
    mask(USER_OCID)
    mask(COMPARTMENT_OCID)
    mask(SUBNET_OCID)
    mask(BOOT_VOLUME_OCID)

    log(f"Region {REGION}; shape {SHAPE}; requested sizes: {SHAPE_CONFIGS_RAW}")
    log(f"Target instance name: {DISPLAY_NAME}; existing subnet and restored boot volume will be used")

    existing = list_named_instances(compute)
    if existing:
        running_or_pending = existing_instance_action(compute, network, existing)
        if running_or_pending:
            return 0

    
    verify_boot_volume(block_storage)
    verify_subnet(network)
    verify_source_image(compute, block_storage)

    deadline = time.monotonic() + RUN_MINUTES * 60

    attempt = 0
    rate_limit_wait = RETRY_SECONDS


    while time.monotonic() < deadline:
        attempt += 1
        for ocpus, memory in SHAPE_CONFIGS:
            if time.monotonic() >= deadline:
                break
            log(f"Attempt {attempt}: requesting {ocpus:g} OCPU / {memory:g} GB")
            launch_details = oci.core.models.LaunchInstanceDetails(
                compartment_id=COMPARTMENT_OCID,
                availability_domain=AVAILABILITY_DOMAIN,
                display_name=DISPLAY_NAME,
                shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=ocpus,
                    memory_in_gbs=memory,
                ),
                # Critical adaptation: reuse the already-restored Bankey Jobs
                # boot volume. Do NOT create a fresh image/100 GB boot volume.
                source_details=oci.core.models.InstanceSourceViaBootVolumeDetails(
                    boot_volume_id=BOOT_VOLUME_OCID,
                ),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=SUBNET_OCID,
                ),
                is_pv_encryption_in_transit_enabled=True,
            )
            payload = oci.util.to_dict(launch_details)

            log(
                "LaunchInstance payload (OCIDs redacted): "
                + json.dumps(payload, sort_keys=True, default=str)
            )
            try:
                instance = compute.launch_instance(
                    launch_details,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
                mask(instance.id)
                log(f"Launch accepted for {ocpus:g} OCPU / {memory:g} GB. Waiting for RUNNING.")
                state = wait_for_state(compute, instance.id, WAIT_RUNNING_SECONDS)
                log(f"New instance state after wait: {state}")
                if state == "RUNNING":
                    ip = public_ip_for_instance(compute, network, instance.id)
                    if ip:
                        mask(ip)
                    send_email(
                        "Bankey Jobs OCI instance is RUNNING",
                        f"Instance: {DISPLAY_NAME}\nShape: {SHAPE}\nOCPU: {ocpus:g}\nMemory: {memory:g} GB\n"
                        f"Region: {REGION}\nAvailability Domain: {AVAILABILITY_DOMAIN}\n"
                        f"Public IP: {ip or 'Check OCI Console'}\n\n"
                        "The workflow will disable itself. Verify the VM and update DuckDNS before announcing service recovery.",
                    )
                    set_output("done", "true")
                    return 0
                if state in ("TERMINATED", "TERMINATING"):
                    log("Oracle terminated/reclaimed the just-launched instance. Rechecking boot volume before retry.")
                    try:
                        verify_boot_volume(block_storage)
                    except Exception:
                        log("Boot volume is not ready for another attempt; stopping this run safely.")
                        return 0
                    continue
                # Launch was accepted but is still progressing. The next
                # scheduled workflow run will find this named instance and
                # continue monitoring it rather than creating a duplicate.
                log("Launch was accepted but is not RUNNING yet. Leaving the workflow enabled; next run will monitor it.")
                return 0
            except oci.exceptions.ServiceError as error:
                if capacity_error(error):
                    log(f"{ocpus:g}/{memory:g}: Oracle reports no host capacity for this attempt.")
                    time.sleep(3)
                    continue
                if error.status == 429:
                    rate_limit_wait = min(max(rate_limit_wait * 3, 180), 900)
                    log(f"OCI rate limit (429). Backing off for {rate_limit_wait} seconds.")
                    time.sleep(min(rate_limit_wait, max(1, int(deadline - time.monotonic()))))
                    break
                # Do not retry authentication, policy, invalid parameter,
                # quota, or other errors indefinitely.
                request_id = request_id_from_error(error)
                suffix = f"; opc-request-id={request_id}" if request_id else ""
                raise RuntimeError(
                    f"OCI request failed: HTTP {error.status} {error.code}: {error.message}{suffix}"
                ) from None
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(RETRY_SECONDS, remaining))

    log("This run ended without capacity. The next scheduled run may try again.")
    set_output("done", "false")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"FAILED: {type(exc).__name__}: {exc}")
        sys.exit(1)
