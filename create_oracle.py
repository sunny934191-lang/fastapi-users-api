import os
import time
import smtplib
from email.mime.text import MIMEText
import oci

# --- SETTINGS ---
RUN_MINUTES = 25
RETRY_INTERVAL_SECONDS = 120  # Har request ke beech poora 120 second ka gap
RATE_LIMIT_WAIT_SECONDS = 120  # 429 aane par 2 minute wait
ALERT_EMAIL = "sunnysocalwork1@gmail.com"

# --- OCI CONFIG (GitHub Secrets se) ---
OCI_USER_OCID = os.environ["OCI_USER_OCID"].strip()
OCI_FINGERPRINT = os.environ["OCI_FINGERPRINT"].strip()
OCI_TENANCY_OCID = os.environ["OCI_TENANCY_OCID"].strip()
OCI_REGION = os.environ["OCI_REGION"].strip()
OCI_PRIVATE_KEY = os.environ["OCI_PRIVATE_KEY"].strip()
SSH_PUBLIC_KEY = os.environ["SSH_PUBLIC_KEY"].strip()

SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()

# --- 3 FREE SHAPES (Round-Robin mein chalenge) ---
SHAPES = [
    {
        "name": "ARM A1 (2 OCPU, 12 GB)",
        "display_name": "delta-oracle-arm",
        "shape": "VM.Standard.A1.Flex",
        "ocpus": 2.0,
        "memory_in_gbs": 12.0,
        "os": "Canonical Ubuntu",
        "os_version": "22.04",
    },
    {
        "name": "ARM A1 (1 OCPU, 6 GB)",
        "display_name": "delta-oracle-arm-1",
        "shape": "VM.Standard.A1.Flex",
        "ocpus": 1.0,
        "memory_in_gbs": 6.0,
        "os": "Canonical Ubuntu",
        "os_version": "22.04",
    },
    {
        "name": "AMD E2 Micro (1 OCPU, 1 GB)",
        "display_name": "delta-oracle-micro",
        "shape": "VM.Standard.E2.1.Micro",
        "ocpus": 1.0,
        "memory_in_gbs": 1.0,
        "os": "Canonical Ubuntu",
        "os_version": "22.04",
    },
]


def send_email(subject: str, body: str):
    if not SMTP_USER or not SMTP_PASS:
        print("SMTP_USER ya SMTP_PASS set nahi hai, email skip kiya.")
        return
    try:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = ALERT_EMAIL
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, [ALERT_EMAIL], msg.as_string())
        print(f"Email alert bhej diya gaya: {ALERT_EMAIL}")
    except Exception as e:
        print(f"Email bhejne mein error: {e}")


def build_oci_config():
    # Key ko temporary file mein likhna
    key_path = "/tmp/oci_api_key.pem"
    with open(key_path, "w") as f:
        f.write(OCI_PRIVATE_KEY.replace("\\n", "\n") + "\n")
    os.chmod(key_path, 0o600)

    config = {
        "user": OCI_USER_OCID,
        "key_file": key_path,
        "fingerprint": OCI_FINGERPRINT,
        "tenancy": OCI_TENANCY_OCID,
        "region": OCI_REGION,
    }
    oci.config.validate_config(config)
    return config


def get_first_subnet_id(network_client, compartment_id):
    vcns = network_client.list_vcns(compartment_id=compartment_id).data
    for vcn in vcns:
        subnets = network_client.list_subnets(
            compartment_id=compartment_id, vcn_id=vcn.id
        ).data
        for subnet in subnets:
            if not subnet.prohibit_public_ip_on_vnic:
                return subnet.id
        if subnets:
            return subnets[0].id
    raise RuntimeError("Koi VCN/Subnet nahi mila. Pehle Oracle Console mein VCN banayein.")


def get_ubuntu_image_id(compute_client, compartment_id, shape_name, os_name, os_version):
    images = compute_client.list_images(
        compartment_id=compartment_id,
        operating_system=os_name,
        operating_system_version=os_version,
        shape=shape_name,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise RuntimeError(f"Image nahi mili: {os_name} {os_version} ({shape_name})")
    return images[0].id


def main():
    config = build_oci_config()
    compartment_id = OCI_TENANCY_OCID

    identity_client = oci.identity.IdentityClient(config)
    network_client = oci.core.VirtualNetworkClient(config)
    compute_client = oci.core.ComputeClient(config)

    # Availability Domain & Subnet ek baar fetch karna (API calls bachane ke liye)
    ads = identity_client.list_availability_domains(compartment_id=compartment_id).data
    if not ads:
        raise RuntimeError("Availability domain nahi mila.")
    ad_name = ads[0].name
    subnet_id = get_first_subnet_id(network_client, compartment_id)

    # Check if already created
    existing = compute_client.list_instances(compartment_id=compartment_id).data
    target_names = {s["display_name"] for s in SHAPES}
    for inst in existing:
        if inst.display_name in target_names and inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            print(f"Instance pehle se ban chuka hai: {inst.display_name} ({inst.lifecycle_state})")
            return

    # Images cache karna (har shape ke liye sirf ek baar)
    image_cache = {}
    for s in SHAPES:
        try:
            image_cache[s["shape"]] = get_ubuntu_image_id(
                compute_client, compartment_id, s["shape"], s["os"], s["os_version"]
            )
        except Exception as e:
            print(f"Image fetch warning ({s['shape']}): {e}")

    end_time = time.time() + (RUN_MINUTES * 60)
    attempt = 0
    shape_index = 0

    while time.time() < end_time:
        attempt += 1
        time_left = max(0, int((end_time - time.time()) / 60))

        # Round-Robin: Har minute sirf 1 shape select karega
        target = SHAPES[shape_index % len(SHAPES)]
        shape_index += 1

        shape_name = target["shape"]
        if shape_name not in image_cache:
            print(f"Skip {target['name']} (image ID nahi mili).")
            continue

        print(f"\n=== Attempt #{attempt} | Time left: {time_left}m ===")
        print(f"-> Trying {target['name']}...")

        shape_config = None
        if shape_name == "VM.Standard.A1.Flex":
            shape_config = oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=target["ocpus"],
                memory_in_gbs=target["memory_in_gbs"],
            )

        launch_details = oci.core.models.LaunchInstanceDetails(
            availability_domain=ad_name,
            compartment_id=compartment_id,
            display_name=target["display_name"],
            shape=shape_name,
            shape_config=shape_config,
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet_id,
                assign_public_ip=True,
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                source_type="image",
                image_id=image_cache[shape_name],
                boot_volume_size_in_gbs=50,
            ),
            metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
        )

        try:
            response = compute_client.launch_instance(launch_details)
            instance = response.data
            msg = (
                f"SUCCESS! Oracle Free Server ban gaya!\n"
                f"Name: {instance.display_name}\n"
                f"Shape: {target['name']}\n"
                f"ID: {instance.id}\n"
                f"Region: {OCI_REGION}\n"
                f"State: {instance.lifecycle_state}\n"
            )
            print(msg)
            send_email("Oracle Free Server Created!", msg)
            return

        except oci.exceptions.ServiceError as e:
            print(f"   Oracle Error ({shape_name}): {e.status} - {e.message}")
            if e.status == 429:
                print(f"Waiting {RATE_LIMIT_WAIT_SECONDS}s (Rate limit 429)...")
                time.sleep(RATE_LIMIT_WAIT_SECONDS)
                continue

        except Exception as ex:
            print(f"   Unexpected Error: {ex}")

        if time.time() < end_time:
            print(f"Waiting {RETRY_INTERVAL_SECONDS}s before next attempt...")
            time.sleep(RETRY_INTERVAL_SECONDS)

    print("25-minute run poora hua. Agla scheduled run continue karega.")


if __name__ == "__main__":
    main()
    
