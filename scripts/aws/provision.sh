#!/usr/bin/env bash
# Idempotent provisioning of the benchmark-wars infra in eu-central-1:
#   S3 bucket, IAM role+instance-profile, security group, key pair, EC2 box.
# Requires: aws CLI configured; run from repo root.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

REGION="${REGION:-eu-central-1}"
BUCKET="${BUCKET:-benchmark-wars-experiment}"
ROLE="${ROLE:-benchmark-wars-ec2-role}"
PROFILE="${PROFILE:-benchmark-wars-ec2-profile}"
SG="${SG:-benchmark-wars-sg}"
KEY="${KEY:-benchmark-wars-key}"
ITYPE="${ITYPE:-c7gd.16xlarge}"
NAME="${NAME:-benchmark-wars}"
KEYFILE="${KEYFILE:-$HOME/.ssh/benchmark-wars-key.pem}"

echo "== S3 bucket =="
if ! aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
    --create-bucket-configuration LocationConstraint="$REGION"
fi

echo "== IAM role + instance profile =="
if ! aws iam get-role --role-name "$ROLE" >/dev/null 2>&1; then
  aws iam create-role --role-name "$ROLE" \
    --assume-role-policy-document "file://$HERE/ec2-trust-policy.json"
fi
aws iam put-role-policy --role-name "$ROLE" --policy-name s3-access \
  --policy-document "file://$HERE/s3-access-policy.json"
if ! aws iam get-instance-profile --instance-profile-name "$PROFILE" >/dev/null 2>&1; then
  aws iam create-instance-profile --instance-profile-name "$PROFILE"
  aws iam add-role-to-instance-profile --instance-profile-name "$PROFILE" --role-name "$ROLE"
  sleep 10  # propagation
fi

echo "== key pair =="
if ! aws ec2 describe-key-pairs --region "$REGION" --key-names "$KEY" >/dev/null 2>&1; then
  aws ec2 create-key-pair --region "$REGION" --key-name "$KEY" \
    --query KeyMaterial --output text > "$KEYFILE"
  chmod 600 "$KEYFILE"
  echo "  wrote $KEYFILE"
fi

echo "== security group (SSH from my IP) =="
VPC=$(aws ec2 describe-vpcs --region "$REGION" --filters Name=isDefault,Values=true \
        --query 'Vpcs[0].VpcId' --output text)
SGID=$(aws ec2 describe-security-groups --region "$REGION" \
         --filters Name=group-name,Values="$SG" Name=vpc-id,Values="$VPC" \
         --query 'SecurityGroups[0].GroupId' --output text 2>/dev/null || echo "None")
if [ "$SGID" = "None" ] || [ -z "$SGID" ]; then
  SGID=$(aws ec2 create-security-group --region "$REGION" --group-name "$SG" \
           --description "benchmark-wars SSH" --vpc-id "$VPC" --query GroupId --output text)
fi
MYIP=$(curl -s https://checkip.amazonaws.com)
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SGID" \
  --protocol tcp --port 22 --cidr "${MYIP}/32" 2>/dev/null || true

echo "== AMI (latest Ubuntu 24.04 arm64) =="
AMI=$(aws ssm get-parameter --region "$REGION" \
  --name /aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id \
  --query Parameter.Value --output text)
echo "  AMI=$AMI"

echo "== launch $ITYPE =="
IID=$(aws ec2 run-instances --region "$REGION" --image-id "$AMI" \
  --instance-type "$ITYPE" --key-name "$KEY" --security-group-ids "$SGID" \
  --iam-instance-profile Name="$PROFILE" \
  --block-device-mappings '[{"DeviceName":"/dev/sda1","Ebs":{"VolumeSize":100,"VolumeType":"gp3"}}]' \
  --user-data "file://$HERE/user-data.sh" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$NAME}]" \
  --query 'Instances[0].InstanceId' --output text)
echo "  instance: $IID"
aws ec2 wait instance-running --region "$REGION" --instance-ids "$IID"
PUBIP=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$IID" \
  --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "== ready =="
echo "InstanceId: $IID"
echo "PublicIP:   $PUBIP"
echo "SSH:        ssh -i $KEYFILE ubuntu@$PUBIP"
