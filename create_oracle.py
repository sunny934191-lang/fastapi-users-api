import os
import smtplib
from email.mime.text import MIMEText
import oci

USER_OCID = os.environ["OCI_USER_OCID"]
FINGERPRINT = os.environ["OCI_FINGERPRINT"]
TENANCY_OCID = os.environ["OCI_TENANCY_OCID"]
REGION = os.environ["OCI_REGION"]
SSH_PUBLIC_KEY = os.environ["SSH_PUBLIC_KEY"]
SMTP_USER = os.environ["SMTP_USER"]
SMTP_PASS = os.environ["SMTP_PASS"]
KEY_FILE_PATH = "oci_api_key.pem"

# Secret se .pem file temporarily banana
with open(KEY_FILE_PATH, "w") as f:
    f.write(os.environ["OCI_PRIVATE_KEY"].strip() + "\n")

config = {
    "user": USER_OCID,
    "key_file": KEY_FILE_PATH,
    "fingerprint": FINGERPRINT,
    "tenancy": TENANCY_OCID,
    "region": REGION,
}

identity = oci.identity.IdentityClient(config)
compute = oci.core.ComputeClient(config)
network = oci.core.VirtualNetworkClient(config)

compartment_id = TENANCY_OCID

# Check karein ki kahin server pehle se ban to nahi gaya
existing = compute.list_instances(compartment_id).data
for inst in existing:
    if inst.display_name in ["delta-oracle-arm", "delta-oracle-micro"] and inst.lifecycle_state not in ["TERMINATED", "TERMINATING"]:
        print(f"Server pehle se ban chuka hai: {inst.display_name} ({inst.lifecycle_state})")
        raise SystemExit(0)

ads = identity.list_availability_domains(compartment_id).data
subnets = network.list_subnets(compartment_id).data
if not subnets:
    raise Exception("Koi subnet nahi mila!")
subnet_id = subnets[0].id


def get_image_id(shape_name):
    images = compute.list_images(
        compartment_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=shape_name,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    return images[0].id


shapes_to_try = [
    {
        "name": "ARM A1 (2 OCPU, 12 GB)",
        "shape": "VM.Standard.A1.Flex",
        "display_name": "delta-oracle-arm",
        "image_id": get_image_id("VM.Standard.A1.Flex"),
        "shape_config": oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=2.0, memory_in_gbs=12.0
        ),
        "boot_gb": 100,
    },
    {
        "name": "AMD E2 Micro (1 OCPU, 1 GB)",
        "shape": "VM.Standard.E2.1.Micro",
        "display_name": "delta-oracle-micro",
        "image_id": get_image_id("VM.Standard.E2.1.Micro"),
        "shape_config": None,
        "boot_gb": 50,
    },
]

for s in shapes_to_try:
    print(f"-> Trying {s['name']}...")
    kwargs = {
        "availability_domain": ads[0].name,
        "compartment_id": compartment_id,
        "display_name": s["display_name"],
        "shape": s["shape"],
        "create_vnic_details": oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id, assign_public_ip=True
        ),
        "source_details": oci.core.models.InstanceSourceViaImageDetails(
            image_id=s["image_id"], boot_volume_size_in_gbs=s["boot_gb"]
        ),
        "metadata": {"ssh_authorized_keys": SSH_PUBLIC_KEY},
    }
    if s["shape_config"]:
        kwargs["shape_config"] = s["shape_config"]

    try:
        res = compute.launch_instance(oci.core.models.LaunchInstanceDetails(**kwargs))
        instance_id = res.data.id
        print(f"SUCCESS! {s['name']} ban gaya. Instance ID: {instance_id}")

        msg = MIMEText(f"Oracle Free VM ({s['name']}) ban gaya!\nInstance ID: {instance_id}")
        msg["Subject"] = f"SUCCESS: Oracle {s['shape']} Created!"
        msg["From"] = SMTP_USER
        msg["To"] = SMTP_USER
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        print("Email alert bhej diya gaya!")
        break

    except oci.exceptions.ServiceError as e:
        print(f"   Oracle Error ({s['shape']}): {e.message}")
      
