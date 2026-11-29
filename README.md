# Bankey Jobs OCI A1 Capacity Retry (adapted)

This is a conservative adaptation of the public `oracle_sniper` retry idea for the **existing Bankey Jobs restored boot volume and existing Mumbai VCN/subnet**.

## Why not use the public script unchanged?

The public repo is a useful retry example, but its current code launches a **fresh Canonical Ubuntu image** and creates a new boot volume (`BOOT_VOLUME_GB` defaults to 100 GB). It does not use the user's restored Bankey Jobs boot volume. With this tenancy already holding three 47 GB boot volumes (about 141 GB total), a new 100 GB boot volume would bring provisioned boot/block storage to about 241 GB, above the 200 GB Always Free combined storage allowance. The public code also treats any non-terminated instance state after a 10-minute wait as success, even if it is still provisioning.

This adaptation:

- Uses the existing `OCI_BOOT_VOLUME_OCID` via `InstanceSourceViaBootVolumeDetails`.
- Does **not** pick a fresh Ubuntu image and does **not** create a new boot volume.
- Uses the existing Bankey public subnet and Mumbai AD-1 explicitly.
- Tries sizes in this order: `2:12`, `1:12`, `1:8` (configurable).
- Does not put SSH private keys, OCIDs, IPs, or credentials in source code or public logs.
- Only marks success after the instance is confirmed `RUNNING`; a merely `PROVISIONING` instance is monitored by the next scheduled run rather than causing another launch.
- Stops on policy/authentication/invalid-parameter/quota errors instead of endlessly retrying them.

**This does not guarantee host capacity.** It only retries the OCI launch API when capacity may become available. GitHub scheduled workflows are best-effort and can be delayed.

## Before enabling GitHub Actions

1. Make a separate public GitHub repository for this automation. Do not place these files or OCI credentials in the Bankey Jobs Flutter application repository.
2. Review every file in this repository. Keep Actions disabled until the OCI user, IAM policy, boot volume and subnet values are verified.
3. Use a dedicated OCI IAM user and group for this automation, not your main Administrator account/API key.
4. Keep the existing restored boot volume `bankey-jobs-api-free-migration-boot-20261118` unattached and `AVAILABLE` before the first launch attempt.
5. Ensure no live/PROVISIONING instance already exists with display name `bankey-jobs-api-free`.

## Recommended least-privilege OCI IAM setup

For safer separation, create a small child compartment named `BankeyJobsAutomation` under `Logicive-bankey-jobs (root)`. The restored boot volume and VCN/subnet can remain in the root compartment; the new compute instance will be created in `BankeyJobsAutomation`.

1. In **Identity & Security → Compartments**, create `BankeyJobsAutomation` under the root compartment.
2. In your Default Identity Domain, create a group named `BankeyJobsLaunchers`.
3. Create a separate user named `bankey-jobs-github-runner` and add it only to `BankeyJobsLaunchers`. Do **not** add this user to `Administrators`.
4. In **Identity & Security → Policies**, create a policy in the root compartment with these statements (if the group is in another Identity Domain, prefix the actual domain name):

```text
Allow group BankeyJobsLaunchers to manage instance-family in compartment BankeyJobsAutomation
Allow group BankeyJobsLaunchers to use volume-family in compartment Logicive-bankey-jobs
Allow group BankeyJobsLaunchers to use virtual-network-family in compartment Logicive-bankey-jobs
```

The first line limits instance management to the new child compartment. The other two allow the launcher to use the already-existing restored boot volume and public subnet in the root compartment. Oracle documents these three resource families as the normal permissions needed to launch instances using an existing network and volumes. Verify the policy is active before enabling the workflow. Do not solve a permissions error by adding the automation user to `Administrators`.

## Create the OCI API key for the automation user

1. Open **Identity & Security → Domains → Default → Users** (menu names may vary slightly).
2. Open `bankey-jobs-github-runner`.
3. Add an API key for this user and download the private key PEM. Copy the configuration preview values locally.
4. Keep the private key only on your computer until you enter it directly into GitHub Repository Secrets. Never send it in chat, email, or commit it to Git.

## GitHub repository setup

1. Create a **separate public repository** owned by you, e.g. `bankey-jobs-oci-capacity`.
2. Upload `oracle_sniper.py`, `requirements.txt`, `.gitignore`, `README.md`, and `.github/workflows/bankey-a1-capacity.yml` with the same paths.
3. Keep Actions disabled until all settings and secrets are verified.
4. Under **Settings → Secrets and variables → Actions → Secrets**, add:

| Secret | Value |
|---|---|
| `OCI_USER_OCID` | API-key user's OCID |
| `OCI_TENANCY_OCID` | Root tenancy OCID |
| `OCI_FINGERPRINT` | Fingerprint shown when the API key is added |
| `OCI_PRIVATE_KEY` | Full contents of that user's PEM private key, including BEGIN/END lines |
| `OCI_COMPARTMENT_OCID` | OCID of the new `BankeyJobsAutomation` child compartment |
| `OCI_SUBNET_OCID` | Existing `public subnet-bankey-vcn` subnet OCID |
| `OCI_BOOT_VOLUME_OCID` | Existing 18-Nov restored boot volume OCID |
| `OCI_AVAILABILITY_DOMAIN` | `rTEv:AP-MUMBAI-1-AD-1` |
| `OCI_KEY_PASSPHRASE` | Only if the OCI API private key is encrypted with a passphrase |

Optional email secrets:

| Secret | Value |
|---|---|
| `SMTP_USER` | Sender email address |
| `SMTP_PASS` | Gmail App Password (not normal Gmail password) |
| `EMAIL_TO` | Recipient address; defaults to SMTP_USER |

Do not add secrets named `USER_ID`, `FINGERPRINT`, or `SMTP_PASSWORD`: those are not the names this workflow reads. It uses `OCI_USER_OCID`, `OCI_FINGERPRINT`, and `SMTP_PASS`.

5. Under **Settings → Secrets and variables → Actions → Variables**, add:

| Variable | Value |
|---|---|
| `OCI_REGION` | `ap-mumbai-1` |
| `SHAPE` | `VM.Standard.A1.Flex` |
| `SHAPE_CONFIGS` | `2:12,1:12,1:8` |
| `DISPLAY_NAME` | `bankey-jobs-api-free` |
| `VNIC_DISPLAY_NAME` | `bankey-jobs-vnic` |
| `HOSTNAME_LABEL` | `bankey-jobs-vnic` |
| `RETRY_INTERVAL_SECONDS` | `60` |
| `RUN_MINUTES` | `10` |
| `WAIT_RUNNING_SECONDS` | `240` |
| `SMTP_HOST` | `smtp.gmail.com` (optional) |
| `SMTP_PORT` | `465` (optional) |

The workflow is scheduled at 7, 22, 37, and 52 minutes past each hour to avoid the top-of-hour load period. It retries for up to 10 minutes per run, then the next scheduled/manual run can try again. It is not a continuous one-minute 24/7 process and GitHub cron is not guaranteed to run exactly on time.

## First-run safety procedure

1. Before enabling Actions, verify in OCI that the 18-Nov boot volume is `AVAILABLE` and has **no attached instance**.
2. Verify that there is no live/PROVISIONING instance named `bankey-jobs-api-free` in the `BankeyJobsAutomation` compartment.
3. Verify the subnet OCID points to `public subnet-bankey-vcn` and the AD matches the restored boot volume.
4. Enable GitHub Actions for the repository.
5. Go to **Actions → Bankey Jobs OCI A1 Capacity Retry → Run workflow** and run once manually.
6. Review the run logs. An `OUT_OF_HOST_CAPACITY` message means no capacity for that attempt; it does not mean your API key is wrong. `NotAuthorized`, `InvalidParameter`, or volume-in-use errors require stopping and correcting configuration/policies.
7. The workflow disables itself only after OCI reports the target instance as `RUNNING`. If the instance is still PROVISIONING, it leaves the workflow enabled and the next run checks the same named instance to avoid duplicates.
8. After success, verify the instance in OCI Console. Do not run Terraform Apply from the old Resource Manager stack after this workflow has created the instance; Terraform state would not know about this VM and could attempt to create another one.

## Critical: what this automation does NOT do

- It does not deploy or start the Bankey Jobs app; it only launches the existing restored boot volume.
- It does not update DuckDNS. After success, check the new public IP and update the DuckDNS record manually before app testing.
- It does not guarantee capacity or guarantee an acquisition time.
- It does not keep an instance from Oracle's idle-instance reclamation. Deploy/verify the real Bankey Jobs service promptly and monitor usage.
- It does not run the tutorial's `fastapi-users-api` dummy application. That repository is an unauthenticated dummy CRUD API and must not be used for real Bankey Jobs data or exposed publicly.

## Terraform note

Keep the existing Resource Manager stack saved, but do not Apply it if this GitHub workflow launches the VM. Terraform state would not automatically know about the workflow-created VM. Use one provisioning mechanism at a time. Do not run both Terraform Apply and this GitHub launcher against the same instance name/boot volume.
