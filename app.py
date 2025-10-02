# app.py
import os
import boto3
from flask import Flask, render_template, request, redirect, url_for, flash, send_from_directory
from git import Repo
from werkzeug.utils import secure_filename
import uuid
import shutil

AWS_REGION = os.environ.get("AWS_REGION", "eu-west-1")  # adapte si besoin
UPLOAD_DIR = "/tmp/infratool_uploads"
GIT_CLONE_DIR = "/tmp/infratool_git"

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "change-me")

# ensure dirs
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(GIT_CLONE_DIR, exist_ok=True)

# boto3 session (utilise ~/.aws/credentials ou env)
session = boto3.Session(region_name=AWS_REGION)
s3_client = session.client("s3", region_name=AWS_REGION)
ec2_client = session.client("ec2", region_name=AWS_REGION)

### --- Routes UI --- ###
@app.route("/")
def index():
    return render_template("index.html")

# EC2 listing
@app.route("/ec2")
def ec2_list():
    resp = ec2_client.describe_instances()
    instances = []
    for r in resp.get("Reservations", []):
        for i in r.get("Instances", []):
            instances.append({
                "InstanceId": i.get("InstanceId"),
                "State": i.get("State", {}).get("Name"),
                "PublicIp": i.get("PublicIpAddress"),
                "InstanceType": i.get("InstanceType"),
                "LaunchTime": str(i.get("LaunchTime"))
            })
    return render_template("ec2.html", instances=instances)

# Launch EC2 (bonus)
@app.route("/ec2/launch", methods=["POST"])
def ec2_launch():
    name = request.form.get("name", "infratool-"+str(uuid.uuid4())[:8])
    key_name = request.form.get("key_name")  # use existing key or create
    # create security group that allows 22 and 80
    sg = ec2_client.create_security_group(
        Description="infratool-sg",
        GroupName=f"infratool-sg-{uuid.uuid4().hex[:6]}"
    )
    sg_id = sg["GroupId"]
    ec2_client.authorize_security_group_ingress(
        GroupId=sg_id,
        IpPermissions=[
            {"IpProtocol":"tcp","FromPort":22,"ToPort":22,"IpRanges":[{"CidrIp":"0.0.0.0/0"}]},
            {"IpProtocol":"tcp","FromPort":80,"ToPort":80,"IpRanges":[{"CidrIp":"0.0.0.0/0"}]}
        ]
    )
    # launch instance (Amazon Linux 2 AMI id varies by region -> we request latest Amazon Linux 2 via image filter)
    amis = ec2_client.describe_images(
        Filters=[{"Name":"name","Values":["amzn2-ami-hvm-2.*-x86_64-gp2"]},{"Name":"owner-alias","Values":["amazon"]}],
        Owners=["amazon"]
    )
    # pick the first sorted by CreationDate
    amis_sorted = sorted(amis['Images'], key=lambda x: x.get('CreationDate', ''), reverse=True)
    image_id = amis_sorted[0]['ImageId'] if amis_sorted else None

    if image_id is None:
        flash("Impossible de trouver une AMI Amazon Linux 2 dans la région.", "danger")
        return redirect(url_for("ec2_list"))

    userdata = """#!/bin/bash
sudo yum update -y
sudo yum install -y httpd
sudo systemctl enable httpd
sudo systemctl start httpd
echo "<h1>Instance launched by infratool</h1>" > /var/www/html/index.html
"""
    inst = ec2_client.run_instances(
        ImageId=image_id,
        MinCount=1,
        MaxCount=1,
        InstanceType="t3.micro",
        SecurityGroupIds=[sg_id],
        KeyName=key_name if key_name else None,
        UserData=userdata
    )
    iid = inst['Instances'][0]['InstanceId']
    flash(f"Instance lancée: {iid} (sg={sg_id}) — attends quelques dizaines de secondes pour qu'elle ait une IP publique.", "success")
    return redirect(url_for("ec2_list"))

# S3 list
@app.route("/s3")
def s3_list():
    resp = s3_client.list_buckets()
    buckets = resp.get("Buckets", [])
    return render_template("s3.html", buckets=buckets)

# Create bucket
@app.route("/s3/create", methods=["POST"])
def s3_create():
    name = request.form.get("bucket_name")
    if not name:
        flash("Nom de bucket requis", "danger")
        return redirect(url_for("s3_list"))
    try:
        s3_client.create_bucket(Bucket=name,
            CreateBucketConfiguration={"LocationConstraint": AWS_REGION})
        flash(f"Bucket créé: {name}", "success")
    except Exception as e:
        flash(f"Erreur création bucket: {e}", "danger")
    return redirect(url_for("s3_list"))

# Upload file
@app.route("/s3/upload", methods=["POST"])
def s3_upload():
    bucket = request.form.get("bucket")
    f = request.files.get("file")
    if not f or not bucket:
        flash("fichier et bucket requis", "danger")
        return redirect(url_for("s3_list"))
    filename = secure_filename(f.filename)
    local_path = os.path.join(UPLOAD_DIR, filename)
    f.save(local_path)
    try:
        s3_client.upload_file(local_path, bucket, filename)
        flash(f"Upload OK: {filename} -> {bucket}", "success")
    except Exception as e:
        flash(f"Erreur upload: {e}", "danger")
    finally:
        try: os.remove(local_path)
        except: pass
    return redirect(url_for("s3_list"))

# Delete bucket (must be empty)
@app.route("/s3/delete", methods=["POST"])
def s3_delete():
    bucket = request.form.get("bucket")
    try:
        # attempt to delete all objects first (simple paginator)
        paginator = s3_client.get_paginator("list_object_versions")
        to_delete = []
        for page in paginator.paginate(Bucket=bucket):
            for k in page.get("Versions", []) + page.get("DeleteMarkers", []):
                to_delete.append({"Key": k["Key"], "VersionId": k.get("VersionId")})
            # batch delete
            if to_delete:
                s3_client.delete_objects(Bucket=bucket, Delete={"Objects": to_delete})
                to_delete = []
        s3_client.delete_bucket(Bucket=bucket)
        flash(f"Bucket supprimé: {bucket}", "success")
    except Exception as e:
        flash(f"Erreur suppression bucket: {e}", "danger")
    return redirect(url_for("s3_list"))

# Git clone + show index.html (bonus)
@app.route("/git/clone", methods=["POST"])
def git_clone():
    repo_url = request.form.get("repo_url")
    if not repo_url:
        flash("URL du repo requise", "danger")
        return redirect(url_for("index"))
    target = os.path.join(GIT_CLONE_DIR, uuid.uuid4().hex)
    try:
        Repo.clone_from(repo_url, target)
        flash(f"Repo cloné dans {target}", "success")
    except Exception as e:
        flash(f"Erreur clone: {e}", "danger")
        return redirect(url_for("index"))
    return redirect(url_for("git_view", path=os.path.basename(target)))

@app.route("/git/view/<path:path>")
def git_view(path):
    root = os.path.join(GIT_CLONE_DIR, path)
    # serve index.html if present
    idx = os.path.join(root, "index.html")
    if os.path.exists(idx):
        return send_from_directory(root, "index.html")
    # otherwise list files
    files = []
    for p in os.listdir(root):
        files.append(p)
    return render_template("git_view.html", files=files, root=path)

if __name__ == "__main__":
    # Dev server (or use gunicorn: gunicorn -w 4 -b 0.0.0.0:5000 app:app)
    app.run(host="0.0.0.0", port=5000)
